#!/usr/bin/env python3
"""
Redline generation — issue #83: wires the reconciled issue list (#82) into
the tracked-changes docx writer end-to-end. Issue #628 removed the
quote-based patcher this module used to drive on the REQUEST_CHANGE path
(issue #379's, deleted along with its locator). Under the Candidate E
cutover (#627) an edit is addressed by a proven block transcript and
compiled by `generate_redline_from_blocks` below; what is left of
`generate_redline` is the no-edit path -- ACCEPT, and a REQUEST_CHANGE that
carries no block transcript at all because every issue is flag-only.

Implements ARCHITECTURE.md -> "Redlining" and docs/output-contract.md's
fail-closed / marker / leakage-scan / output-OOXML-scan rules as a single
pure orchestration function, `generate_redline()`. This module owns no I/O
of its own (no S3, no DynamoDB) -- it takes the reconciled review result
and the current draft's normalized docx bytes, and returns a result dict a
caller persists. That keeps the same pure-logic/I/O separation as every
other module in this pipeline (`redline_block_apply.py`, `leakage_scan.py`,
`reconciliation.py`).

## Pipeline (in order -- every gate is fail-closed, never a sanitized
## partial result)

1. **Leakage scan gates generation AND the ACCEPT summary** (issue #26).
   `leakage_scan.run_leakage_gate()` runs over the FULL reconciled result
   (`verdict_summary`, every issue field, `critic_delta`) before anything
   else -- a positive detection routes straight to
   `ERROR` with no document produced, on *either*
   the ACCEPT or the REQUEST_CHANGE path (docs/output-contract.md ->
   "Leakage scan scope").
2. **ACCEPT path produces no document.** Per docs/output-contract.md ->
   "ACCEPT summary shape", the ACCEPT result is `verdict_summary` prose
   only (already leakage-scanned in step 1) -- there is nothing to redline.
3. **REQUEST_CHANGE path -- no patcher of its own (issue #628).** Every
   issue on this path is flag-only by construction: an issue that proposes
   an edit arrives as a block transcript and is compiled by
   `generate_redline_from_blocks`, never here. Each issue becomes one
   labelled `flag_only` entry (its own
   `replacement_text_enforcement.REPLACEMENT_TEXT_OUTCOME_FIELD`, or
   `REASON_LEGACY_UNLABELLED_FLAG_ONLY` for an issue that never passed
   through that enforcement) and is surfaced in
   `analysis_report.changes_not_applied` for the attorney -- never touched
   in the delivered document (never a bare `<w:del>` with no `<w:ins>`,
   issue #260).
4. **No document is produced on this path.** `status="OK"` with
   `docx_bytes=None`: nothing was attempted against the uploaded document,
   so this is a clean outcome, not a failure (issue #585 finding 1 -- the
   report is a `"flag_only_report"`, never an apply-failure report). It
   carries `FLAGS_ONLY_KEY`, and the runner delivers it `DONE` with no
   document (owner decision 2026-12-02, issue #24).
5. **Every issue still reaches the attorney** through the ordinary
   `findings` list the caller (`scripts/review_spine.py::run_review`)
   surfaces, independently of this artifact.
6. **Output OOXML scan** (docs/threat-model.md -> "Generated redline
   output hygiene"): the assembled `.docx` is subjected to the SAME
   external-relationship / embedded-object / macro-template scan as an
   uploaded input document (`backend/src/upload_validation.py` stage 7,
   reused directly here rather than re-implemented, so the two directions
   can never drift), plus a field-code/hyperlink structural check specific
   to output hygiene. A positive detection routes to
   `ERROR` and the document is NOT written anywhere.
7. **Word round-trip check**: re-verified on the FINAL assembled bytes
   (defense-in-depth alongside `redline_block_apply.apply_block_transcript`'s
   own internal check, reusing the SAME `verify_docx_round_trip` function so
   the two calls can never drift) before ever being handed to a caller -- a
   document that fails to open is never delivered. A failure here routes to
   `ERROR` (`reason="round_trip_verification_failed"`),
   fail-closed like every other gate above -- never an uncaught exception
   (issue #263).

MOCKED-MODEL slice (owner-approved, issues #81/#82/#83): this module has no
model-invocation dependency of its own -- it consumes `reconciled_result`,
the already-reconciled `output-schema-v1`-shaped dict `reconciliation.py`
produces. No live Bedrock, no network.
"""

from __future__ import annotations

import io
import logging
import posixpath
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable, Optional  # noqa: UP035

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC_DIR = REPO_ROOT / "backend" / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"

for _dir in (BACKEND_SRC_DIR, SCRIPTS_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import block_transcript  # noqa: E402, I001
import extraction_normalization_stage  # noqa: E402
import docx_parts  # noqa: E402
import footnote_audience  # noqa: E402
import leakage_scan  # noqa: E402
import ooxml_util  # noqa: E402
import replacement_text_enforcement as _rte  # noqa: E402
import text_fold  # noqa: E402
import upload_validation  # noqa: E402

_LOG = logging.getLogger(__name__)

# NOTE (issue #626): `scripts/redline_block_apply.py` is NOT imported here.
# That module imports THIS one (it reuses `verify_docx_round_trip` and the
# `_max_rel_id`/`_max_footnote_id` id-offset helpers rather than copying
# them), so a module-level import in this direction closes an import cycle
# whose resolution would depend on which of the two a process happened to
# import first. `generate_redline_from_blocks` imports it locally instead --
# the cycle is real and load-bearing in the other direction, so the lazy
# import is the fix, not a workaround for a missing dependency.

# Issue #585 finding 2: a flag-only issue with no `replacement_text_
# outcome` marker at all is one that reached this module BEFORE issue #585
# (or via any caller that bypasses `check_issues_replacement_text`/
# `demote_issue_to_flag_only`) -- keep it labelled rather than silently
# unlabelled so `_build_analysis_report`'s `reason` field is never
# blank.
REASON_LEGACY_UNLABELLED_FLAG_ONLY = "legacy_unlabelled_flag_only"

# Issue #133 (owner decision 2026-09-16): a review never concludes as "manual
# review required". Every fail-closed result this module returns is `ERROR`,
# and its `reason` token is what tells the attorney what to do next.
STATUS_ERROR = "ERROR"

# The gates that used to be told apart by their STATUS (the retired
# ERROR_MANUAL_REVIEW_REQUIRED, as against plain manual review) -- a leakage
# hit, a failed output OOXML scan, a failed round trip, a change-set that
# would not settle -- are the ones whose result must surface NO model-derived
# output at all: `review_spine.run_review` withholds `findings` and
# `critic_delta` for them. With one status left, that distinction is carried
# by this flag instead, set only on those returns. It is read in-process by
# `output_withheld` and never persisted.
OUTPUT_WITHHELD_KEY = "output_withheld"


def output_withheld(result: dict[str, Any]) -> bool:
    """True when `result` came from a gate whose output must not be surfaced
    in any form (see `OUTPUT_WITHHELD_KEY`)."""
    return bool(result.get(OUTPUT_WITHHELD_KEY))


# Owner decision 2026-12-02 (issue #24): a correct flag-only review is
# delivered as complete. Set (always `True`) on exactly the `status="OK"`,
# `decision="REQUEST_CHANGE"`, `docx_bytes=None` results that have no
# redline BECAUSE every issue is flag-only -- deliberately (no edit
# proposed: `replacement_text.mode` `none`, a demoted retry, a ledger entry
# with no standard language) or because its edit could not be applied (a
# compile refusal, a pen-rule refusal of its derived text, a rolled-back
# change set). Each such issue is listed in `analysis_report
# .changes_not_applied` for the attorney. It is what lets the runner tell
# this result from a redline that was produced and then lost (#584's
# `redline_not_persisted`, which stands); it is never set on a result whose
# compiled document a gate withheld. Read through `flags_only`; never
# persisted.
FLAGS_ONLY_KEY = "flags_only_review"


#: Per-edit compile reasons that are not about the edit at all: the
#: assembled redline failed its round trip, or the document does not
#: normalize. Restated from `redline_block_apply` (this module cannot import
#: it at module level -- see the NOTE on the import cycle below);
#: `tests/test_flag_only_review_done_24.py` pins them equal.
_PRODUCED_REDLINE_FAILURE_REASONS = frozenset(
    {"round_trip_verification_failed", "document_not_normalizable"}
)


def flags_only(result: dict[str, Any]) -> bool:
    """True when `result` is a REQUEST_CHANGE with no redline because every
    issue is flag-only or unappliable (see `FLAGS_ONLY_KEY`)."""
    return bool(result.get(FLAGS_ONLY_KEY))


# Issue #585 finding 1 (review round 2): the umbrella reason for a batch
# whose `analysis_report` carries ONLY deliberate, never-attempted
# flag-only issues (mode='none', retry-exhausted, ...) -- NOT a single
# attempted-and-failed edit among them. Distinct from
# `REASON_BLOCK_EDITS_NOT_APPLIED` on purpose: that reason and its
# `fail_closed_path` prose describe a SYSTEM apply failure ("could not be
# safely compiled ... apply by hand"), which mischaracterizes a
# playbook-mandated flag as if the system had tried and failed. See
# `_build_analysis_report`'s `has_attempted_failure` parameter.
REASON_FLAG_ONLY_ISSUES_PRESENT = "flag_only_issues_present"

# ---------------------------------------------------------------------------
# Block mode (issue #626). Block mode never LOCATES anything -- the model
# names a code-assigned `block_id` -- so its failures are compile failures,
# not lookup failures. One umbrella reason per terminal outcome, with the
# per-edit detail in `analysis_report.changes_not_applied[]`.
# ---------------------------------------------------------------------------

#: Umbrella `reason` when the transcript proved but NOTHING compiled: every
#: edit the batch attempted was refused by the writer, so there is no
#: partial document to deliver.
REASON_BLOCK_EDITS_NOT_APPLIED = "block_edits_not_applied"

#: Umbrella `reason` when `block_transcript.validate_block_patches` REJECTED
#: the transcript. All-or-nothing by that module's own contract ("a redline
#: assembled from the half that happened to prove is a redline nobody
#: authored"), so no issue is deliverable and there is nothing to partially
#: deliver alongside. Distinct from `REASON_BLOCK_EDITS_NOT_APPLIED`: that
#: one means the transcript described this document and the WRITER could not
#: write it; this one means the transcript did not describe this document.
REASON_BLOCK_TRANSCRIPT_REJECTED = "block_transcript_rejected"

#: `transcript_failures` reason for an edit whose `issue_key` resolves to no
#: issue in the response. Not a `validate_block_patches` reason: that module
#: is given the transcript and the block map, never the issue list, so this
#: cross-array check has nowhere else to live. See
#: `generate_redline_from_blocks`.
REASON_UNATTRIBUTED_BLOCK_EDIT = "unattributed_block_edit"

#: Per-ENTRY reason (never a top-level one) for an issue whose change set was
#: rolled back whole because at least one of its patches failed to compile
#: while at least one other landed -- the change-set atomicity rule. The
#: entry also carries `patch_reasons`, the per-patch failures that caused
#: the rollback, so an operator sees WHICH patch cost the issue its redline.
REASON_ISSUE_CHANGESET_FAILED = "issue_changeset_failed"

#: Per-ENTRY reason for an issue whose DERIVED `proposed_replacement_text`
#: (see `derived_replacement_text_by_issue`) failed its topic's pen rules
#: (`replacement_text_enforcement`, issue #216). Its edits are dropped
#: before the compiler ever runs -- there is no bounded retry left at this
#: stage, and text a pen rule forbids must not reach the document.
REASON_DERIVED_REPLACEMENT_TEXT_REJECTED = "derived_replacement_text_rejected"

#: Per-ENTRY reason for an issue whose change the leakage scan's per-change
#: drop withheld (issue #250, owner decision 2026-12-07:
#: `leakage_scan.drop_leaking_changes`): its edits were rolled back and the
#: fields that repeated protected wording emptied before stage 5. Listed with
#: `patch_reasons` (field name and category only, never text) so the
#: console's refused-edits note counts it; the attorney drafts it by hand.
REASON_LEAKAGE_WITHHELD = "leakage_withheld"

#: The separator `derived_replacement_text_by_issue` joins one issue's
#: several insert texts with. A single space, so the common case -- one
#: issue, one insertion -- is EXACTLY the inserted text with nothing added,
#: and a multi-insert issue reads as prose rather than as a run-on.
DERIVED_REPLACEMENT_TEXT_JOIN = " "

# Notes modes (epic #519 axis 1, `backend/src/reviews.py::NOTES_MODES`) in
# which a review's document is allowed to carry internal-audience content --
# and therefore the only modes in which the export marker belongs on the
# generated document at all (issue #513: the marker is no longer
# unconditional; it is a "this document contains internal notes" signpost,
# present iff internal notes are actually included). Mirrors
# `primary_review_pass._NOTES_MODES_WITH_INTERNAL_CONTENT` -- duplicated
# rather than imported, same as that module's own copy of this small
# constant, to keep this module free of a dependency on the prompt-assembly
# layer for one boolean.
_NOTES_MODES_WITH_INTERNAL_CONTENT = ("internal", "both")

# The one INTERNAL-audience field of `playbooks/output-schema-v2.json`'s
# `Issue` (issue #522, epic #519 item D). Optional in the schema and
# audience-declared in `leakage_scan._FIELD_CHANNELS` as `CHANNEL_INTERNAL`
# -- the first and only field that resolves to the scan's permissive
# column, and it is scanned there rather than skipped, so the
# never-acceptable set (system-prompt leakage, excessive verbatim precedent
# quotation) still blocks it. It reaches the delivered `.docx` ONLY through
# `footnote_texts_for_notes_mode`, behind
# `footnote_audience.INTERNAL_FOOTNOTE_PREFIX`, and only in the
# `internal`/`both` modes -- which #572's `NOTES_MODE_ENABLED` kill switch
# keeps unreachable in production until epic #519 ships whole.
#
# Its PRODUCER is gated on the same two modes, in the same two places the
# notes mode already reaches: `primary_review_pass.
# render_binary_decision_overlay_block` puts the key in the issue-object
# output contract, and `model_output_schema.model_facing_output_schema`
# keeps it in the projected request schema. Both halves matter -- prose
# alone cannot produce a field a provider-enforced schema omits -- and
# `primary_review_pass.INTERNAL_RATIONALE_FIELD` is the same name spelled
# on that side.
INTERNAL_RATIONALE_FIELD = "internal_rationale_for_footnote"

# Internal-notes marker text (docs/output-contract.md -> "Export marker",
# ARCHITECTURE.md -> "Export / misuse marker"). Issue #513 retired the
# attorney-approval framing this string used to carry everywhere -- the
# premise that justified it (a haste-prone reviewer distinct from an
# approving attorney) was withdrawn; see docs/threat-model.md ->
# "External-communication guardrail". The marker's only remaining job is an
# honest signpost: this document carries internal-audience notes, so it is
# not the version to send externally. It is present on a generated document
# iff that review's notes mode actually included internal content -- the
# `include_marker` parameter of `inject_export_marker_and_footnotes` below
# -- never unconditional.
#
# It lives here, next to that seam, rather than in `scripts/docx_parts.py`
# with the header/footer builders it is stamped into: those builders take
# the text as a required argument precisely so no default can quietly
# stamp a marker nobody asked for (issue #631 moved it here when the
# writer module that used to own it was deleted).
MARKER_TEXT = "contains internal notes — not for external transmission"


def _notes_mode_includes_internal_content(notes_mode: str) -> bool:
    """Whether `notes_mode` puts internal-audience content in scope for this
    review, and therefore whether the export marker belongs on the
    generated `.docx`. Same fail-closed direction as
    `primary_review_pass._notes_mode_includes_internal`: an
    unrecognized/blank value is treated as NOT including internal content,
    so a caller that fails to validate upstream still gets the
    no-marker-needed default rather than an unexplained marker."""
    return (notes_mode or "").strip().lower() in _NOTES_MODES_WITH_INTERNAL_CONTENT


# NOTE: there is no anchor/hash-joined patch path here any more. It was
# retired by issue #380 alongside the deterministic detector engine and the
# standard-form comparison that fed it; the quote-based patcher that
# briefly replaced it (issue #379) was deleted by issue #628; and issue
# #631 deleted the whole retired subsystem -- the anchor-map builder, the
# standard-form line diff, the anchor/hash patcher, the in-place patcher
# and the standalone whole-document writer -- outright. Edits now compile
# through `redline_block_apply.apply_block_transcript`; the OOXML parts
# this module still writes come from `scripts/docx_parts.py`, the audience
# rule from `scripts/footnote_audience.py`, and the namespace-preservation
# helpers from `scripts/ooxml_util.py`.

WORD_NS = ooxml_util.WORD_NS
REL_NS = ooxml_util.REL_NS
XML_NS = ooxml_util.XML_NS
PKG_RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

# OOXML constructs that would mean model text was serialized as document
# STRUCTURE rather than DATA (docs/output-contract.md -> "Literal-runs-only
# insertion"). This module's own writer never emits these -- it only ever
# creates <w:t>/<w:delText> text nodes -- so this check exists as the
# structural proof of that guarantee (and the regression catch if a future
# writer change ever stops being literal-runs-only).
_FIELD_CODE_TAGS = ("fldChar", "instrText", "fldSimple", "hyperlink")


class OutputScanError(Exception):
    """Raised by `run_output_ooxml_scan` on any positive detection.

    Carries a stable `reason_code` (mirrors
    `backend.src.upload_validation.HostileFileError`'s convention) so
    callers/tests can assert on the failure class without pattern-matching
    prose.
    """

    def __init__(self, reason_code: str, detail: str) -> None:
        self.reason_code = reason_code
        self.detail = detail
        super().__init__(f"{reason_code}: {detail}")


def _field_code_counts(zf: zipfile.ZipFile) -> dict[tuple[str, str], int]:
    """`(part name, tag) -> count` of every field-code / hyperlink element in
    a package's `word/*.xml` parts. Raises `OutputScanError` on a part that
    does not parse, exactly as the scan always has."""
    counts: dict[tuple[str, str], int] = {}
    for name in zf.namelist():
        if not (name.startswith("word/") and name.endswith(".xml")):
            continue
        xml_bytes = zf.read(name)
        try:
            root = ET.fromstring(xml_bytes)  # noqa: S314
        except ET.ParseError as exc:
            raise OutputScanError("malformed_output_part", f"{name} did not parse: {exc}") from exc
        inserted: set[int] = set()
        for ins in root.iter(f"{{{WORD_NS}}}ins"):
            inserted.update(id(el) for el in ins.iter())
        for tag in _FIELD_CODE_TAGS:
            # A struck field instruction is renamed `w:delInstrText` by the
            # writer (redline_block_apply delete path). It shares
            # `instrText`'s budget, or striking a source field would free a
            # slot a newly added instruction could take.
            elements = list(root.iter(f"{{{WORD_NS}}}{tag}"))
            if tag == "instrText":
                elements += list(root.iter(f"{{{WORD_NS}}}delInstrText"))
            for el in elements:
                # Elements inside a tracked insertion are counted
                # separately, so a field the redline inserts can never be
                # offset against one the source document already carried.
                key = (name, tag + (" (inside <w:ins>)" if id(el) in inserted else ""))
                counts[key] = counts.get(key, 0) + 1
    return counts


def _check_no_field_codes(
    zf: zipfile.ZipFile,
    baseline: Optional[zipfile.ZipFile] = None,  # noqa: UP045
) -> None:
    """Defense-in-depth structural check that model-generated text
    (`proposed_replacement_text`, `external_rationale_for_footnote`) reached
    this document only as literal `<w:t>`/`<w:delText>` runs, never as
    `<w:fldChar>`, `<w:instrText>`, `<w:fldSimple>` or `<w:hyperlink>`
    structure -- so hostile replacement text containing field syntax (e.g.
    `{ HYPERLINK "https://attacker.example" }`) lands as inert characters.

    Issue #153: the check is about what the redline ADDED. A counterparty's
    own document routinely carries page-number fields, cross-references, a
    table of contents and hyperlinks; refusing those made every ordinary
    contract fail closed after both model passes were paid for. With a
    `baseline` (the document the redline was compiled from), each part may
    hold at most as many elements of each tag as the baseline held, and a
    part absent from the baseline may hold none. Elements inside a
    `<w:ins>` are counted separately from the rest, so a field the redline
    inserts can never hide behind one the source already carried. Without a
    baseline every field element is refused, as before."""
    output_counts = _field_code_counts(zf)
    baseline_counts = _field_code_counts(baseline) if baseline is not None else {}
    for (name, tag), count in sorted(output_counts.items()):
        allowed = baseline_counts.get((name, tag), 0)
        if count > allowed:
            raise OutputScanError(
                "field_code_in_output",
                f"{name} contains {count} w:{tag} element(s) where the "
                f"source document had {allowed} -- model text must be "
                "inserted as literal runs only.",
            )


def run_output_ooxml_scan(
    docx_bytes: bytes,
    baseline_docx_bytes: Optional[bytes] = None,  # noqa: UP045
) -> None:
    """Subject a just-assembled redline `.docx` to the same
    external-relationship / embedded-object / macro-template scan as an
    uploaded input document (docs/threat-model.md -> "Generated redline
    output hygiene (output OOXML scan)"). Reuses
    `backend.src.upload_validation._check_no_macro_enabled_parts` /
    `_check_relationships` directly -- the same pipeline step adapted for
    the output direction, per the spec, not a re-implementation that could
    drift from the input-side gauntlet -- plus `_check_no_field_codes`
    (this module) for the field-code/hyperlink structural check.

    Raises `OutputScanError` on any positive detection; never returns a
    sanitized document. Runs AFTER the leakage scan, never instead of it
    (docs/output-contract.md -> "Literal-runs-only insertion and output
    OOXML scan").

    `baseline_docx_bytes` (issue #153) is the document the redline was
    compiled from; field codes and hyperlinks it already carried are
    allowed to survive, and only additions are refused.
    """
    buf = io.BytesIO(docx_bytes)
    with zipfile.ZipFile(buf) as zf:
        try:
            # W7-5: the same duplicate-entry rule as the input gauntlet, so
            # no check below can read a different copy of a part than a
            # consumer opens; `_check_relationships` already matches `.rels`
            # case-insensitively through the shared helpers.
            upload_validation.check_part_names(zf)
            upload_validation._check_no_macro_enabled_parts(zf)
            upload_validation._check_relationships(zf)
        except upload_validation.HostileFileError as exc:
            raise OutputScanError(exc.reason_code, exc.detail) from exc
        if baseline_docx_bytes is None:
            _check_no_field_codes(zf)
        else:
            with zipfile.ZipFile(io.BytesIO(baseline_docx_bytes)) as baseline_zf:
                _check_no_field_codes(zf, baseline_zf)


def verify_docx_round_trip(docx_bytes: bytes) -> None:
    """The writer's own output must open cleanly before it is ever
    delivered: a valid ZIP whose `word/document.xml` (and every other
    `.xml`/`.rels` part actually present) parses as well-formed XML.
    Raises ValueError on any failure -- required verification item 5
    ("a Word round-trip check -- the docx writer opens its own output
    cleanly")."""
    buf = io.BytesIO(docx_bytes)
    if not zipfile.is_zipfile(buf):
        raise ValueError("generated docx is not a valid ZIP archive")
    with zipfile.ZipFile(buf) as zf:
        names = zf.namelist()
        if "word/document.xml" not in names:
            raise ValueError("generated docx is missing word/document.xml")
        for name in names:
            if name.endswith(".xml") or name.endswith(".rels"):
                try:
                    ET.fromstring(zf.read(name))  # noqa: S314
                except ET.ParseError as exc:
                    raise ValueError(f"{name} did not parse: {exc}") from exc


def _w(tag: str) -> str:
    return f"{{{WORD_NS}}}{tag}"


def _r(tag: str) -> str:
    return f"{{{REL_NS}}}{tag}"


def _pkg(tag: str) -> str:
    return f"{{{PKG_RELS_NS}}}{tag}"


def _ct(tag: str) -> str:
    return f"{{{CT_NS}}}{tag}"


def _max_rel_id(rels_root: ET.Element) -> int:
    """Highest numeric suffix among a `.rels` part's existing `Id="rIdN"`
    attributes (0 if none) -- new relationship ids for the marker/footnote
    parts this function may add start one past this, so they never collide
    with a relationship an uploaded document already carries (e.g. to its
    own `styles.xml`, `theme1.xml`, ...)."""
    max_id = 0
    for rel in rels_root.findall(_pkg("Relationship")):
        rid = rel.get("Id", "")
        if rid.startswith("rId"):
            try:
                max_id = max(max_id, int(rid[3:]))
            except ValueError:
                continue
    return max_id


def _max_footnote_id(footnotes_root: ET.Element) -> int:
    """Highest `w:id` among an existing `word/footnotes.xml`'s `<w:footnote>`
    elements (0 if none, or only the special -1/0 separator footnotes) --
    reused by `_compute_new_footnote_entries` to offset new ids past
    whatever an uploaded, already-footnoted document carries (issue #291
    scope item 3: 'extend with ids offset past the existing max')."""
    max_id = 0
    for fn in footnotes_root.findall(_w("footnote")):
        try:
            max_id = max(max_id, int(fn.get(_w("id"), "0")))
        except ValueError:
            continue
    return max_id


def _find_patched_paragraph(body: ET.Element, source_text: str) -> Optional[ET.Element]:  # noqa: UP045
    """Locate the paragraph the compiler just rewrote for one applied
    patch, by its now-unique `<w:del>` delText.

    Compared STRIPPED on both sides (issue #291 review, second pass), for
    the same reason the writer itself locates a target paragraph by
    stripped comparison (issue #291 review
    finding 1): `source_text` here is the caller's NORMALIZED/stripped hunk
    text, while the `<w:delText>` the writer wrote is the paragraph's
    ACTUAL raw text (edge whitespace included). Comparing raw
    delText to stripped source_text unstripped would never match for any
    paragraph whose runs carry leading/trailing whitespace, silently
    dropping the `<w:footnoteReference>` injection for that class of
    paragraph even though the patch itself applied cleanly. Safe by
    construction: the in-place patcher only ever applies a patch whose
    STRIPPED `source_text` matched EXACTLY ONE body paragraph's STRIPPED
    text (two-or-more matches fail closed as 'ambiguous' and are never
    rewritten), so this stripped delText can never collide with a
    different paragraph either."""
    normalized_source = (source_text or "").strip()
    for p in body:
        if p.tag != _w("p"):
            continue
        del_el = p.find(_w("del"))
        if del_el is None:
            continue
        del_text = "".join(t.text or "" for t in del_el.iter(_w("delText")))
        if del_text.strip() == normalized_source:
            return p
    return None


def _section_properties(body: ET.Element) -> list[ET.Element]:
    """Every section's `<w:sectPr>`, in document order (W7-6): one inside
    each section-ending paragraph's `<w:pPr>`, then the body's own final
    one. Only when the document carries no section properties anywhere is
    one created, so the marker always has somewhere to attach without ever
    adding a section to a document that has its own."""
    sections = [
        ppr_sect
        for p in body.iter(_w("p"))
        for ppr_sect in [p.find(f"{_w('pPr')}/{_w('sectPr')}")]
        if ppr_sect is not None
    ]
    final = body.find(_w("sectPr"))
    if final is not None:
        sections.append(final)
    elif not sections:
        sections.append(ET.SubElement(body, _w("sectPr")))
    return sections


def _related_part_name(target: str) -> str:
    """A `word/_rels/document.xml.rels` Target, as a package part name."""
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join("word", target))


def _free_part_name(names: set[str], stem: str) -> str:
    """`word/<stem>1.xml`, or the first free `word/<stem>N.xml` after it --
    never a part the package already holds, whatever that part is wired as."""
    folded = {name.casefold() for name in names}
    index = 1
    while f"word/{stem}{index}.xml".casefold() in folded:
        index += 1
    return f"word/{stem}{index}.xml"


def _plan_marker_wiring(
    sections: list[ET.Element],
    rels_root: ET.Element,
    names: set[str],
    *,
    ref_tag: str,
    rel_type: str,
) -> tuple[list[str], list[ET.Element]]:
    """`(existing_parts, unwired_sections)` for one of header/footer (W7-6).

    `existing_parts` is every header (or footer) part any section actually
    references, of any type (`default`, `first`, `even`), resolved through
    the document's relationships -- so the marker reaches every page that
    shows one, whatever the part is called. Before W7-6 only a part NAMED
    `header1.xml` was ever looked at: a package whose real header was
    `header2.xml` gained a second `default` reference on its final section
    (two in one `w:sectPr`, which Word resolves arbitrarily), and every
    earlier section got no marker at all.

    `unwired_sections` are the sections that show NO default header at all:
    a section without its own `default` reference inherits the previous
    section's, so only the leading run of sections before the first one that
    has its own reference shows nothing. Those -- and only those -- get a
    reference to a new marker part; wiring a later section would REPLACE the
    header it inherits."""
    targets = {
        rel.get("Id"): _related_part_name(rel.get("Target") or "")
        for rel in rels_root.findall(_pkg("Relationship"))
        if rel.get("Type") == rel_type and (rel.get("TargetMode") or "").lower() != "external"
    }
    existing_parts: list[str] = []
    unwired_sections: list[ET.Element] = []
    inherited = False
    for sect_pr in sections:
        has_default = False
        for ref in sect_pr.findall(ref_tag):
            part = targets.get(ref.get(_r("id")))
            if part is None or part not in names:
                continue
            if part not in existing_parts:
                existing_parts.append(part)
            if (ref.get(_w("type")) or "default") == "default":
                has_default = True
        if has_default:
            inherited = True
        elif not inherited:
            unwired_sections.append(sect_pr)
    return existing_parts, unwired_sections


def _append_marker_paragraph(part_bytes: bytes, marker_text: str) -> bytes:
    """Append one marker paragraph to an EXISTING `word/header1.xml` or
    `word/footer1.xml` part (issue #291 scope item 2: 'if headers exist,
    append the marker paragraph to them') -- the part's own existing content
    is otherwise untouched."""
    root = ET.fromstring(part_bytes)  # noqa: S314
    p = ET.SubElement(root, _w("p"))
    run = ET.SubElement(p, _w("r"))
    text_el = ET.SubElement(run, _w("t"))
    text_el.set(f"{{{XML_NS}}}space", "preserve")
    text_el.text = marker_text
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + ET.tostring(
        root, encoding="unicode"
    ).encode("utf-8")


def _compute_new_footnote_entries(
    inplace_applied_patches: list[dict[str, Any]],
    footnote_text_by_anchor: dict[str, Any],
    next_footnote_id: int,
) -> list[dict[str, Any]]:
    """Deterministic anchor -> footnote-id/text assignment, in
    `inplace_applied_patches` order, skipping any anchor with no footnote
    text, starting numbering at `next_footnote_id` (1 for a package with no
    pre-existing footnotes, or one past the existing max for a package that
    already has some). The only such assignment left in the repo: the
    standalone whole-document writer that carried the other one was deleted
    by issue #631.

    An anchor's value may be a single text or a LIST of texts (issue #522:
    `notes_mode="both"` renders an external and an internal footnote
    against the same patch), normalized by
    `footnote_audience.normalize_footnote_texts` -- each text becomes its
    own entry, in order."""
    entries = []
    for patch in inplace_applied_patches:
        texts = footnote_audience.normalize_footnote_texts(
            footnote_text_by_anchor.get(patch["anchor"])
        )
        for text in texts:
            entries.append({"id": next_footnote_id, "anchor": patch["anchor"], "text": text})
            next_footnote_id += 1
    return entries


def inject_export_marker_and_footnotes(
    docx_bytes: bytes,
    inplace_applied_patches: list[dict[str, Any]],
    footnote_text_by_anchor: dict[str, Any],
    *,
    include_marker: bool = True,
    marker_text: str = MARKER_TEXT,
) -> bytes:
    """Issue #291 scope items 2-3: inject the export marker (header/footer)
    and footnoted rationales into an ALREADY-edited package (the output of
    `redline_block_apply.apply_block_transcript`).

    Every zip entry the block compiler didn't touch is preserved as-is.
    This function only ever ADDS to `[Content_Types].xml` and
    `word/_rels/document.xml.rels` -- it never replaces either wholesale, so
    an uploaded document's own existing declarations (`styles.xml`,
    `theme1.xml`, ...) survive untouched. `word/header1.xml`,
    `word/footer1.xml`, and `word/footnotes.xml` are created fresh (reusing
    `scripts/docx_parts.py`'s part builders) only when the uploaded
    package doesn't already carry them; when it does, the marker paragraph
    or footnote entries are appended to the EXISTING part instead.

    `include_marker` (issue #513, default `True`): whether to touch
    `word/header1.xml`/`word/footer1.xml` at all. The caller
    (`generate_redline`, below) passes `False` whenever this review's notes
    mode carries no internal-audience content -- the marker's only
    remaining purpose is an honest "this document contains internal notes"
    signpost, so a document with none gets no marker in any part, and an
    uploaded document's own pre-existing header/footer (if any) is left
    completely untouched rather than gaining an appended marker paragraph.

    Footnoted rationales are not governed by this flag. They ARE governed
    by the review's notes mode (issue #522) -- but upstream, where the
    texts are resolved (`_issues_to_quote_patches` ->
    `footnote_audience.footnote_texts_for_notes_mode`), never here: this
    function injects exactly the texts `footnote_text_by_anchor` carries,
    and a `notes_mode="none"` review reaches it with an empty mapping, so
    no `word/footnotes.xml` part, relationship, or content-type override is
    written at all rather than an empty one. Deciding the audience here
    instead would be the post-hoc "strip the internal footnotes on the way
    out" design epic #519 rules out.

    `inplace_applied_patches` is the `{"anchor", "source_text", "new_text"}`
    list, filtered to just the anchors `InplaceResult.applied` reports --
    used both to locate each patched paragraph (by its now-unique `<w:del>`
    delText) and to assign footnote ids in deterministic order (see
    `_compute_new_footnote_entries` above). An anchor may carry several
    footnotes (`notes_mode="both"`), in which case one
    `<w:footnoteReference>` run per footnote is appended to that patch's
    `<w:ins>`, external first.
    """
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        infos = zf.infolist()
        originals = {info.filename: zf.read(info.filename) for info in infos}
    names = set(originals.keys())

    # ---- word/document.xml: parse with the same root-namespace-preservation
    # technique ooxml_util.py owns (see that module's docstring,
    # "Preserve") -- this is a SECOND rewrite pass over document.xml, after
    # the block compiler's own pass, so the same care applies.
    doc_xml_text = originals[ooxml_util.DOCUMENT_PART].decode("utf-8")
    original_root_open_tag = ooxml_util.root_open_tag(doc_xml_text)
    ooxml_util.register_declared_namespaces(ooxml_util.declared_namespaces(original_root_open_tag))
    doc_root = ET.fromstring(originals[ooxml_util.DOCUMENT_PART])  # noqa: S314
    body = doc_root.find(_w("body"))

    # ---- Footnotes: compute the id assignment before touching any XML, so
    # a patch batch with nothing to footnote is a true no-op.
    have_footnotes = "word/footnotes.xml" in names
    if have_footnotes:
        footnotes_root = ET.fromstring(originals["word/footnotes.xml"])  # noqa: S314
        next_footnote_id = _max_footnote_id(footnotes_root) + 1
    else:
        footnotes_root = None
        next_footnote_id = 1

    footnote_entries = _compute_new_footnote_entries(
        inplace_applied_patches, footnote_text_by_anchor, next_footnote_id
    )
    source_text_by_anchor = {p["anchor"]: p["source_text"] for p in inplace_applied_patches}

    # ---- Wire a <w:footnoteReference> run into each footnoted patch's
    # <w:ins> (issue #291 scope item 3: "append a footnote reference run
    # inside that patch's <w:ins>").
    for entry in footnote_entries:
        target_p = _find_patched_paragraph(body, source_text_by_anchor[entry["anchor"]])
        if target_p is None:  # pragma: no cover - defensive; can't happen given the caller contract
            continue
        ins_el = target_p.find(_w("ins"))
        if ins_el is None:  # pragma: no cover - defensive
            continue
        ref_run = ET.SubElement(ins_el, _w("r"))
        ref = ET.SubElement(ref_run, _w("footnoteReference"))
        ref.set(_w("id"), str(entry["id"]))

    # ---- word/_rels/document.xml.rels: merge in, never replace.
    if "word/_rels/document.xml.rels" in names:
        rels_root = ET.fromstring(originals["word/_rels/document.xml.rels"])  # noqa: S314
    else:
        rels_root = ET.Element(_pkg("Relationships"))
    next_rid = _max_rel_id(rels_root) + 1

    # ---- The export marker (issue #291 scope item 2; W7-6). Every header/
    # footer part a section actually references gets the marker appended,
    # and only the sections that show NO default header/footer at all get a
    # reference to one new marker part -- see `_plan_marker_wiring`.
    marker_parts: dict[str, bytes] = {}
    new_marker_parts: list[tuple[str, str]] = []  # (part name, content type)
    new_marker_rids: list[str] = []
    if include_marker:
        sections = _section_properties(body)
        for ref_name, rel_type, stem, content_type, build in (
            (
                "headerReference",
                docx_parts.HEADER_REL_TYPE,
                "header",
                docx_parts.HEADER_CONTENT_TYPE,
                docx_parts.build_header_xml,
            ),
            (
                "footerReference",
                docx_parts.FOOTER_REL_TYPE,
                "footer",
                docx_parts.FOOTER_CONTENT_TYPE,
                docx_parts.build_footer_xml,
            ),
        ):
            existing_parts, unwired = _plan_marker_wiring(
                sections, rels_root, names, ref_tag=_w(ref_name), rel_type=rel_type
            )
            for part in existing_parts:
                marker_parts[part] = _append_marker_paragraph(originals[part], marker_text)
            if not unwired:
                continue
            part = _free_part_name(names | set(marker_parts), stem)
            rid = f"rId{next_rid}"
            next_rid += 1
            rel = ET.SubElement(rels_root, _pkg("Relationship"))
            rel.set("Id", rid)
            rel.set("Type", rel_type)
            rel.set("Target", part[len("word/") :])
            marker_parts[part] = build(marker_text)
            new_marker_parts.append((part, content_type))
            new_marker_rids.append(rid)
            for sect_pr in unwired:
                # headerReference/footerReference must precede sectPr's other
                # children (pgSz, pgMar, ...) per the CT_SectPr schema order.
                ref = ET.Element(_w(ref_name))
                ref.set(_w("type"), "default")
                ref.set(_r("id"), rid)
                sect_pr.insert(0, ref)

    new_footnotes_rid = None
    if footnote_entries and not have_footnotes:
        new_footnotes_rid = f"rId{next_rid}"
        next_rid += 1
        rel = ET.SubElement(rels_root, _pkg("Relationship"))
        rel.set("Id", new_footnotes_rid)
        rel.set("Type", docx_parts.FOOTNOTES_REL_TYPE)
        rel.set("Target", "footnotes.xml")

    # A <w:headerReference>/<w:footerReference> we just added carries an
    # `r:id` attribute -- if the ORIGINAL root open tag (spliced back in
    # verbatim below, see ooxml_util.py's "Preserve") never declared
    # the relationships namespace at all (a document with no existing
    # r:-prefixed attribute never needed to), splicing it back unmodified
    # would leave `r:id` an unbound-prefix parse error. Add the declaration
    # only in that case -- never touch a root tag that already has it.
    if new_marker_rids:
        already_declared = any(
            uri == REL_NS for _prefix, uri in ooxml_util.declared_namespaces(original_root_open_tag)
        )
        if not already_declared:
            original_root_open_tag = original_root_open_tag[:-1] + f' xmlns:r="{REL_NS}">'

    # ---- Re-serialize document.xml, splicing the ORIGINAL root open tag
    # back in verbatim (same technique as ooxml_util.py documents).
    serialized = ET.tostring(doc_root, encoding="unicode")
    auto_root_open_tag = ooxml_util.root_open_tag(serialized)
    body_and_close = serialized[len(auto_root_open_tag) :]
    new_document_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + original_root_open_tag.encode("utf-8")
        + body_and_close.encode("utf-8")
    )

    new_parts: dict[str, bytes] = {ooxml_util.DOCUMENT_PART: new_document_xml}

    # ---- Header/footer parts (issue #513: only ever touched when
    # include_marker -- an uploaded document's own pre-existing header/footer
    # is left completely untouched otherwise, never gaining an appended
    # marker paragraph it wasn't asked for).
    new_parts.update(marker_parts)

    # ---- word/footnotes.xml
    if footnote_entries:
        if have_footnotes:
            for entry in footnote_entries:
                fn = ET.SubElement(footnotes_root, _w("footnote"))
                fn.set(_w("id"), str(entry["id"]))
                p = ET.SubElement(fn, _w("p"))
                ref_run = ET.SubElement(p, _w("r"))
                ET.SubElement(ref_run, _w("footnoteRef"))
                text_run = ET.SubElement(p, _w("r"))
                text_el = ET.SubElement(text_run, _w("t"))
                text_el.set(f"{{{XML_NS}}}space", "preserve")
                text_el.text = " " + entry["text"]
            new_parts["word/footnotes.xml"] = (
                b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                + ET.tostring(footnotes_root, encoding="unicode").encode("utf-8")
            )
        else:
            new_parts["word/footnotes.xml"] = docx_parts.build_footnotes_xml(footnote_entries)

    # ---- word/_rels/document.xml.rels (only rewritten if it actually changed)
    if new_marker_rids or new_footnotes_rid:
        new_parts["word/_rels/document.xml.rels"] = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            + ET.tostring(rels_root, encoding="unicode").encode("utf-8")
        )

    # ---- [Content_Types].xml: append Overrides for whatever parts are new
    # this pass -- never replace the original wholesale (a real upload's
    # content-types already declares styles.xml, settings.xml, etc.).
    new_ct_parts = [(f"/{part}", content_type) for part, content_type in new_marker_parts]
    if new_footnotes_rid:
        new_ct_parts.append(("/word/footnotes.xml", docx_parts.FOOTNOTES_CONTENT_TYPE))
    if new_ct_parts:
        ct_root = ET.fromstring(originals["[Content_Types].xml"])  # noqa: S314
        for part_name, content_type in new_ct_parts:
            override = ET.SubElement(ct_root, _ct("Override"))
            override.set("PartName", part_name)
            override.set("ContentType", content_type)
        new_parts["[Content_Types].xml"] = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            + ET.tostring(ct_root, encoding="unicode").encode("utf-8")
        )

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as zf_out:
        written = set()
        for info in infos:
            data = new_parts.get(info.filename, originals[info.filename])
            zf_out.writestr(info, data)
            written.add(info.filename)
        # Parts that did not exist in the original package at all (header/
        # footer/footnotes on an upload that had none) need a fresh ZipInfo.
        for name, data in new_parts.items():
            if name not in written:
                zf_out.writestr(name, data)

    return out_buf.getvalue()


def _flag_only_entry(
    issue: dict[str, Any],
    reason: str,
    *,
    patch_reasons: "Optional[list[dict[str, Any]]]" = None,  # noqa: UP037, UP045
    rationale: "Optional[str]" = None,  # noqa: UP037, UP045
) -> dict[str, Any]:
    """One `flag_only` entry -- the shape BOTH redline paths produce and
    every consumer of `flag_only` reads (`{new_text, rationale, reason,
    _source_issue}`).

    `new_text` is the issue's own `proposed_replacement_text` (empty for a
    true flag-only issue). `_source_issue` is the ORIGINAL issue dict, BY
    REFERENCE, so `_build_analysis_report` can recover `section_ref` /
    `section_title` / `counterparty_change_summary` without a separate
    id-matching scheme; it is read back out there, never copied wholesale,
    and never reaches the `.docx` or any public return value.

    There is no address key on this entry. Issue #628 deleted the quote
    machinery that used to carry one, and inventing an address from a block
    transcript would report a span the model never named. `patch_reasons`
    is present only on an entry whose edits were attempted and refused.

    `rationale` replaces the issue's own `external_rationale_for_footnote`
    when that would misstate the outcome: a hard-rejection ledger issue's
    says its standard language "has been inserted", so a refused insertion
    carries `_LEDGER_NOT_INSERTED_RATIONALE` instead (issue #169).
    """
    entry: dict[str, Any] = {
        "new_text": issue.get("proposed_replacement_text") or "",
        "rationale": (
            rationale if rationale is not None else issue.get("external_rationale_for_footnote")
        ),
        "reason": reason,
        "_source_issue": issue,
    }
    if patch_reasons is not None:
        entry["patch_reasons"] = patch_reasons
    return entry


def _labelled_flag_only_reason(issue: dict[str, Any]) -> str:
    """An issue's OWN flag-only label (issue #585 finding 2).

    `replacement_text_enforcement.REPLACEMENT_TEXT_OUTCOME_FIELD` carries
    `FLAG_ONLY_MODE_NONE` / `FLAG_ONLY_RETRY_EXHAUSTED`, set by
    `check_issues_replacement_text` / `demote_issue_to_flag_only`.
    `REASON_LEGACY_UNLABELLED_FLAG_ONLY` is the fail-safe label for an issue
    that reached a redline path without ever passing through that
    enforcement -- never expected on the primary/critic-pass path, kept so
    the report's `reason` is never blank rather than raising a `KeyError`.
    """
    return issue.get(_rte.REPLACEMENT_TEXT_OUTCOME_FIELD) or REASON_LEGACY_UNLABELLED_FLAG_ONLY


def _unedited_issue_entry(issue: dict[str, Any]) -> dict[str, Any]:
    """The flag-only entry of an issue that carries no edit. An issue whose
    change the leakage scan withheld (issue #250,
    `leakage_scan.ISSUE_WITHHELD_KEY`) is a REFUSED change, not a deliberate
    flag: it is listed as `REASON_LEAKAGE_WITHHELD` with `patch_reasons`
    naming each field and category (never the text), so the console's
    refused-edits note counts it. Every other one keeps its own #585 label."""
    withheld = issue.get(leakage_scan.ISSUE_WITHHELD_KEY)
    if not withheld:
        return _flag_only_entry(issue, _labelled_flag_only_reason(issue))
    return _flag_only_entry(
        issue,
        REASON_LEAKAGE_WITHHELD,
        patch_reasons=[
            {
                "issue_key": issue.get("issue_key"),
                "reason": REASON_LEAKAGE_WITHHELD,
                "field_name": entry.get("field_name"),
                "category": entry.get("category"),
            }
            for entry in withheld
            if isinstance(entry, dict)
        ],
    )


def generate_redline(
    *,
    reconciled_result: dict[str, Any],
    corpus: "leakage_scan.ConfidentialCorpus",  # noqa: UP037
    normalized_docx_bytes: bytes,
    review_id: Optional[str] = None,  # noqa: UP045
    audit_write: Optional[Callable[..., None]] = None,  # noqa: UP045
    current_counterparty_name: Optional[str] = None,  # noqa: UP045
    author: str = docx_parts.DEFAULT_AUTHOR,
    date: Any = None,
    notes_mode: str = "external",
) -> dict[str, Any]:
    """Produce the final review deliverable for a reconciled result that
    carries NO block transcript -- an ACCEPT, or a REQUEST_CHANGE whose
    issues are every one of them flag-only.

    `reconciled_result` is `reconciliation.reconcile()`'s output. A result
    that DOES carry the v3 `block_patches`/`block_ops`
    (`review_spine.uses_block_mode`) is an edit-bearing review and goes to
    `generate_redline_from_blocks` instead -- that is the only path in this
    module that writes a document, and `scripts/review_spine.py::run_review`
    is what routes between the two.

    ## Why this function no longer writes a `.docx` (issue #628)

    It used to patch the upload through the quote-based patcher
    (issue #379), which located each
    issue's model-authored verbatim address. Issue #627's hard cutover
    removed that field from the output contract entirely -- an edit is now a
    block transcript proven against the document's own bytes -- and issue
    #628 deleted the locator and the patcher with it. So every issue reaching
    THIS function is one that proposed no compilable edit, and the honest
    deliverable is the labelled analysis report, not a document.

    `normalized_docx_bytes` is therefore unused on every path below. It
    stays a required parameter so both redline entry points take the same
    inputs and a caller threads the same arguments through regardless of
    which one a given review takes; the same is true of `author`/`date`,
    which only a writer would consume.

    `notes_mode` (issues #513/#522) likewise governs the delivered `.docx`
    only, so it is inert here -- see `generate_redline_from_blocks`, where
    it decides the export marker and which rationales become footnotes.

    Returns one of:

      ACCEPT, clean leakage scan:
        {"status": "OK", "decision": "ACCEPT", "docx_bytes": None,
         "verdict_summary": ..., "analysis_report": None}

      REQUEST_CHANGE (every issue flag-only): `analysis_report` is populated
      iff there is at least one issue (`None` only when `issues` itself is
      empty). Since NOTHING was attempted against the document, its
      `report_type` is always `"flag_only_report"` (`reason`
      `"flag_only_issues_present"`) -- issue #585 finding 1: there is no
      apply failure to mischaracterize as one. `flag_only` mirrors
      `analysis_report`'s presence, same raw list, each entry still carrying
      the private `_source_issue` correlation key:
        {"status": "OK", "decision": "REQUEST_CHANGE", "docx_bytes": None,
         "analysis_report": {"report_type": "flag_only_report", ...} | None,
         "verdict_summary": ..., "flag_only": [...] (only when present)}

      Leakage scan positive detection (either path):
        {"status": "ERROR", "output_withheld": True, "reason": "leakage_detected",
         "field_name": ..., "category": ..., "rule_id": ...,
         "docx_bytes": None, "analysis_report": None}

    Never raises for ANY of the fail-closed conditions above -- every gate
    is reported back as a status dict so a caller
    (`scripts/review_spine.py::run_review`, in turn
    `backend/src/pipeline_runner.py::run_real_pipeline`, the Docker Compose
    in-process runner's real-pipeline body) can persist a terminal,
    stage-attributed review state without relying on catching an
    unexpected exception.
    """
    try:
        leakage_scan.run_leakage_gate(
            reconciled_result,
            corpus,
            review_id=review_id,
            audit_write=audit_write,
            current_counterparty_name=current_counterparty_name,
        )
    except leakage_scan.LeakageDetectedError as exc:
        return {
            "status": STATUS_ERROR,
            OUTPUT_WITHHELD_KEY: True,
            "reason": "leakage_detected",
            "field_name": exc.field_name,
            "category": exc.category,
            "rule_id": exc.rule_id,
            "docx_bytes": None,
            "analysis_report": None,
        }

    if reconciled_result.get("decision") == "ACCEPT":
        # No document -- there is nothing to redline on the ACCEPT path
        # (docs/output-contract.md -> "ACCEPT summary shape").
        # verdict_summary already passed the leakage gate above.
        return {
            "status": "OK",
            "decision": "ACCEPT",
            "docx_bytes": None,
            "verdict_summary": reconciled_result.get("verdict_summary"),
            "analysis_report": None,
        }

    # REQUEST_CHANGE with no transcript: every issue is flag-only. Nothing
    # is attempted against the document, so this is a clean OK with no
    # bytes -- not a failure (issue #585 finding 1). Every issue still
    # reaches the attorney via the ordinary `findings` list the caller
    # (scripts/review_spine.py::run_review) surfaces; this artifact adds
    # the LABELLED reason a caller would otherwise have to re-derive from
    # `reconciled_result["issues"]` itself (issue #585 finding 2).
    issues = reconciled_result.get("issues") or []
    flag_only = [_unedited_issue_entry(issue) for issue in issues]
    return {
        "status": "OK",
        "decision": "REQUEST_CHANGE",
        "docx_bytes": None,
        "analysis_report": (
            _build_analysis_report(flag_only, has_attempted_failure=False) if flag_only else None
        ),
        "verdict_summary": reconciled_result.get("verdict_summary"),
        # Owner decision 2026-12-02 (issue #24): a flag-only review is a
        # complete one -- but only with an issue to flag.
        **({"flag_only": flag_only, FLAGS_ONLY_KEY: True} if flag_only else {}),
    }


# ---------------------------------------------------------------------------
# Block mode (issue #626): the v3 block-transcript result path.
#
# LIVE. This is THE production redline path as of issue #627's hard cutover:
# `scripts/primary_review_pass.py` validates against
# `playbooks/output-schema-v3.json` and both passes' prompts ask for block
# transcripts, so every real review's edits arrive as the
# `block_patches`/`block_ops` this path consumes. It landed dormant one
# ticket earlier only so the prompt and the validator could flip together in
# one commit (the model-output-contract-drift lesson: moving one without the
# other breaks every real review while CI stays green on fixtures).
#
# `review_spine` still routes to the quote path above when a reconciled
# result carries NO block carriers at all (`uses_block_mode` is False) -- an
# ACCEPT, or a REQUEST_CHANGE whose issues are all flag-only -- so that
# branch is reachable and not deleted here. But every EDIT a first-party
# review delivers now comes through this section. Do not read it as dead
# code, and do not "clean up" the block path on the strength of this header.
# ---------------------------------------------------------------------------


def derived_replacement_text_by_issue(proven: dict[str, Any]) -> dict[str, str]:
    """The DERIVED `proposed_replacement_text` for every issue that authored
    an edit in `proven` (`block_transcript.validate_block_patches`'s success
    shape).

    ## The rule

    One issue's derived text is that issue's INSERT texts AS DELIVERED
    (`block_transcript.collapse_boundary_spaces`, so the duplicative boundary
    space issue #644 drops is not in the field either -- read the ops raw and
    this string would carry a leading space the .docx does not have), joined
    in DOCUMENT ORDER with `DERIVED_REPLACEMENT_TEXT_JOIN` (a single space):

      - segment inserts first, walked block by block in the order
        `validate_block_patches` sorted the blocks into (by the block's
        `index`, i.e. document order) and, within a block, in transcript
        order -- which is document order too, because every op carries a
        proven offset and the ops tile the block;
      - then each `insert_block_after`'s `new_text`, in transcript order.
        A whole-block insertion has no offset into any existing block, so
        it cannot be interleaved with the segment inserts by position; it
        is appended, which is the only ordering that is stable.

    An issue that only DELETES -- every one of its ops is a `delete` segment
    or a `delete_block` -- proposes no replacement language of its own, and
    what it derives depends on what the DOCUMENT is then left saying:

      - a pure deletion that strikes text INSIDE a block derives the EMPTY
        STRING. That is the honest answer: it proposes a striking.
      - a pure deletion that strikes a WHOLE block (`delete_block`) derives
        `block_transcript.OMITTED_CLAUSE_PLACEHOLDER` --
        `[Intentionally omitted.]`. Under issue #646 that is the language the
        compiler leaves standing where the clause was, so it is the
        replacement text in the only sense this field has ever meant: what
        the counterparty ends up reading there.

    The two are told apart by the transcript's SHAPE, never by the string --
    see `pure_deletion_issue_keys`, which is what the pen-rule filter in
    `generate_redline_from_blocks` reads so that compiler-authored
    boilerplate is never judged as though the model had drafted it.

    ## Where the placeholder can overstate what shipped

    `redline_block_apply._plan_omitted_clause_placeholders` gates the
    placeholder on the block having a heading that the batch empties. This
    function is computed BEFORE the compiler runs -- the pen rules judge its
    output, and a failed judgment drops the issue's edits -- so it cannot
    consult that gate, and two shapes derive the placeholder without
    receiving one: a block with no heading paragraph at all (the document's
    preamble), and a heading whose live text no longer matches the record it
    was extracted from. Both keep the pre-#645 outcome in the document -- the
    clause is struck and nothing is left in its place -- so the field is a
    sentence more generous than the artifact, never less. Nothing between
    here and delivery reads this string back as a fact about the bytes: the
    accept-all proof reads the COMPILER's own record
    (`redline_projections._expected_accept_all_texts`), not this mapping.

    ## Why derived rather than model-supplied

    v3 makes `proposed_replacement_text` optional precisely so the model
    stops restating in prose what it already expressed as segments. Any
    value the model does supply is IGNORED in block mode (see
    `generate_redline_from_blocks`, which overwrites the key): the field is
    what the UI shows, the leakage scan reads, and the pen rules judge, and
    a model-supplied value can differ from what the transcript actually
    writes into the document. Deriving it makes that drift unrepresentable --
    which is why the derivation reads the ops through the same issue #644
    boundary trim the compiler applies, and not the raw transcript: a rule
    anchored at the start of this string has to judge the language the
    document actually carries.

    ## Empty string means two different things in v2 and v3

    Under v1/v2 an empty `proposed_replacement_text` means TRUE flag-only
    ("the model proposed no replacement at all", issue #260) -- see
    `_issues_to_quote_patches`. Under v3 it means EITHER that (an issue with
    no edits at all, which never appears in this mapping) or a pure deletion
    INSIDE a block (an issue with real, deliverable edits). The two are told
    apart by PRESENCE in this mapping, never by the string, which is why
    `generate_redline_from_blocks` uses `proven["by_issue"]` and not
    `== ""` to decide which issues are flag-only.
    """
    inserts = _insert_texts_by_issue(proven)
    strikes_a_whole_block = {
        block_op.get("issue_key")
        for block_op in proven.get("block_ops") or []
        if block_op.get("op") == block_transcript.OP_DELETE_BLOCK
    }

    derived: dict[str, str] = {}
    for issue_key, texts in inserts.items():
        if not texts and issue_key in strikes_a_whole_block:
            # A whole-block strike leaves language behind (issue #646), and
            # this field is what the counterparty will read where the clause
            # was.
            derived[issue_key] = block_transcript.OMITTED_CLAUSE_PLACEHOLDER
            continue
        derived[issue_key] = DERIVED_REPLACEMENT_TEXT_JOIN.join(texts)
    return derived


def _insert_texts_by_issue(proven: dict[str, Any]) -> dict[str, list[str]]:
    """`issue_key -> its INSERT texts as delivered, in document order` for
    every issue that authored an edit in `proven`.

    The shared spine of `derived_replacement_text_by_issue` and
    `pure_deletion_issue_keys`: an issue is present here iff it authored an
    edit at all, and its list is EMPTY iff every one of those edits is a
    deletion. Both facts are read off the transcript's shape, so neither
    caller has to interrogate a derived string.
    """
    inserts: dict[str, list[str]] = {}

    def bucket(issue_key: Any) -> list[str]:
        return inserts.setdefault(issue_key, [])

    for block in proven.get("blocks") or []:
        for op in block_transcript.collapse_boundary_spaces(block.get("ops") or []):
            issue_key = op.get("issue_key")
            if issue_key is None:  # a `keep` is not an edit and has no author
                continue
            texts = bucket(issue_key)
            if op["op"] == "insert":
                texts.append(op.get("text") or "")

    for block_op in proven.get("block_ops") or []:
        texts = bucket(block_op.get("issue_key"))
        if block_op.get("op") == block_transcript.OP_INSERT_BLOCK_AFTER:
            texts.append(block_op.get("new_text") or "")

    return inserts


def pure_deletion_issue_keys(proven: dict[str, Any]) -> set:
    """The issue keys in `proven` whose every edit is a DELETION -- they
    author no replacement language at all.

    This is the shape test the pen rules are filtered on
    (`generate_redline_from_blocks`), and it exists because the derived
    string can no longer answer the question. Before issue #646 a pure
    deletion derived `""` and `if text` was enough; now a whole-block strike
    derives `[Intentionally omitted.]`, which the compiler authored and no
    model drafted. Judging that boilerplate against a topic's pen rules would
    burn the issue's whole change set over language nobody proposed, and
    would do it to every whole-clause striking the pipeline ever produces.
    """
    return {issue_key for issue_key, texts in _insert_texts_by_issue(proven).items() if not texts}


def pen_checked_text_by_issue(
    proven: dict[str, Any], ledger_standards: Iterable[str] = ()
) -> dict[Any, str]:
    """The text stage 5's pen rules judge for each issue in `proven`: its
    derived replacement text (`derived_replacement_text_by_issue`) with every
    insertion that is a faithful copy of one of `ledger_standards` left out
    (issue #164).

    `ledger_standards` is `hard_ledger.standard_texts`: the playbook's own
    `our_standard.text` for each asserted hard-rejection ledger entry. The
    pen rules bound language a MODEL drafted; a copy of a signed standard is
    not that, and `hard_ledger.enforce` lets the critic's copy stand in for
    the ledger's own (exempt) insertion of it, so judging the copy would
    gate the same protection through the dedupe. A copy is an insertion
    whose `text_fold.fold_text` equals a standard's -- the comparison
    `enforce` makes. An issue whose every insertion is such a copy maps to
    the empty string (nothing of its own to judge); every other issue maps
    to its derived text exactly as before, or to the join of the insertions
    left once the copies are out."""
    derived = derived_replacement_text_by_issue(proven)
    folded_standards = {text_fold.fold_text(text) for text in ledger_standards or ()}
    if not folded_standards:
        return derived
    pen_texts: dict[Any, str] = {}
    for issue_key, texts in _insert_texts_by_issue(proven).items():
        own = [text for text in texts if text_fold.fold_text(text) not in folded_standards]
        pen_texts[issue_key] = (
            derived.get(issue_key, "")
            if len(own) == len(texts)
            else DERIVED_REPLACEMENT_TEXT_JOIN.join(own)
        )
    return pen_texts


def _transcript_has_edits(proven: dict[str, Any]) -> bool:
    """Whether `proven` still carries anything a writer could apply. A block
    whose ops are all `keep` is not an edit (`_pair_ops_into_edits` yields
    nothing for it), which is exactly the state `_prune_proven_transcript`
    leaves behind when an issue's whole change set is rolled back."""
    for block in proven.get("blocks") or []:
        if any(op.get("issue_key") is not None for op in block.get("ops") or []):
            return True
    return bool(proven.get("block_ops"))


def _prune_proven_transcript(proven: dict[str, Any], drop_issue_keys: set) -> dict[str, Any]:
    """A PROVEN transcript with every edit authored by `drop_issue_keys`
    rolled back -- the change-set atomicity primitive.

    Rolling back is not the same as deleting the op. A `delete` segment that
    is dropped means that text STAYS, so it becomes a `keep` covering the
    same proven span; only an `insert` disappears outright. That keeps the
    invariant `block_transcript._prove_patch` establishes and this function
    must not break: the ops tile the block's real text end to end, so
    `final_text` is still the accept-all projection of what is left, and
    `redline_projections` can still prove the result.

    Returns a transcript in the same success shape (`status="proven"`), with
    `by_issue` regrouped and blocks that no longer carry any edit dropped
    entirely. `proven` itself is never mutated -- the caller compiles
    against a working copy and keeps the original as the record of what the
    model authored.
    """
    blocks: list[dict[str, Any]] = []
    for block in proven.get("blocks") or []:
        ops: list[dict[str, Any]] = []
        for op in block.get("ops") or []:
            issue_key = op.get("issue_key")
            if issue_key is None or issue_key not in drop_issue_keys:
                ops.append(dict(op))
                continue
            if op["op"] == "insert":
                continue  # the insertion simply does not happen
            # A rolled-back `delete` leaves the text in place: same proven
            # span, now unowned, so nothing downstream reads it as an edit.
            kept = dict(op)
            kept["op"] = "keep"
            kept.pop("issue_key", None)
            ops.append(kept)
        if not any(op.get("issue_key") is not None for op in ops):
            continue
        pruned_block = dict(block)
        pruned_block["ops"] = ops
        pruned_block["final_text"] = "".join(
            op["text"] for op in ops if op["op"] in ("keep", "insert")
        )
        blocks.append(pruned_block)

    block_ops = [
        dict(block_op)
        for block_op in proven.get("block_ops") or []
        if block_op.get("issue_key") not in drop_issue_keys
    ]
    return {
        "status": "proven",
        "blocks": blocks,
        "block_ops": block_ops,
        "by_issue": block_transcript._group_by_issue(blocks, block_ops),
        "failures": [],
    }


def _build_analysis_report(
    flag_only: list[dict[str, Any]],
    *,
    has_attempted_failure: bool,
    transcript_failures: Optional[list[dict[str, Any]]] = None,  # noqa: UP045
) -> dict[str, Any]:
    """The `analysis_report` artifact (docs/output-contract.md ->
    "Fail-closed internal analysis report" -> "Format") for the issues that
    never became a delivered redline. Shared by BOTH redline entry points --
    `generate_redline` (no transcript at all, so every entry is a
    deliberate flag) and `generate_redline_from_blocks` (which can also
    carry real compile failures).

    `has_attempted_failure` (issue #585 finding 1) decides the report's
    TOP-LEVEL `report_type`/`reason`/`fail_closed_path`: `True` only when at
    least one entry is a real system failure (a patch that was attempted and
    did not compile, or a change set rolled back), so the
    `flag_only_report` / `analysis_report` labelling never
    mischaracterizes a deliberate, playbook-mandated flag as an apply
    failure. Each entry's OWN `reason` is preserved per-entry either way, so
    a reader inspecting `changes_not_applied` never loses the distinction
    regardless of which top-level wording applies.

    Never carries a `decision` field (ACCEPT/REQUEST_CHANGE): this artifact
    describes a system- or playbook-level outcome, never a legal decision.

    `transcript_failures` is `validate_block_patches`' structured rejection
    list, surfaced verbatim when the transcript itself was rejected. It says
    WHICH proof rejected WHICH block -- a gate that can only report
    "something failed" costs an operator the whole diagnosis.

    Each entry keeps `patch_reasons` when it has one, so an
    `issue_changeset_failed` entry names the per-patch failures that cost
    the issue its whole change set rather than just asserting that one did.
    """
    changes_not_applied = []
    for entry in flag_only:
        issue = entry.get("_source_issue") or {}
        record: dict[str, Any] = {
            "section_ref": issue.get("section_ref"),
            "section_title": issue.get("section_title"),
            "counterparty_change_summary": issue.get("counterparty_change_summary"),
            "proposed_replacement_text": entry.get("new_text"),
            "external_rationale_for_footnote": entry.get("rationale"),
            "reason": entry.get("reason"),
        }
        if entry.get("patch_reasons") is not None:
            record["patch_reasons"] = entry["patch_reasons"]
        changes_not_applied.append(record)

    if has_attempted_failure:
        report_type = "analysis_report"
        reason = REASON_BLOCK_EDITS_NOT_APPLIED
        fail_closed_path = (
            "One or more proposed edits could not be safely compiled into "
            "the uploaded document -- the block no longer held the text the "
            "transcript was proven against, the edit crossed a paragraph "
            "boundary the editor cannot write across, or one patch of an "
            "issue's change set failed and the whole change set was rolled "
            "back so the document never carries half an edit. Each is "
            "listed below for the attorney to apply by hand, with its own "
            "reason."
        )
    else:
        report_type = "flag_only_report"
        reason = REASON_FLAG_ONLY_ISSUES_PRESENT
        fail_closed_path = (
            "One or more issues were deliberately left flag-only by the "
            "playbook or the model -- no edit was ever proposed for them, "
            "and nothing was attempted against the uploaded document. This "
            "is not a system apply failure. Each is listed below, with its "
            "own reason, for the attorney to review and draft by hand if "
            "warranted."
        )

    report: dict[str, Any] = {
        "report_type": report_type,
        "reason": reason,
        "fail_closed_path": fail_closed_path,
        "changes_not_applied": changes_not_applied,
    }
    if transcript_failures:
        report["transcript_failures"] = [dict(entry) for entry in transcript_failures]
    return report


#: `critic_delta.overrides[].change` on an entry `reconciliation.reconcile`
#: COMPUTED (`CHANGE_DROPPED` / `CHANGE_ADDED` / `CHANGE_REPLACED`), restated
#: so this module stays free of the reconciler's import, as the ledger
#: constants below are. `tests/test_critic_delta_internal_footnotes_132.py`
#: pins each equal to the reconciler's own.
_OVERRIDE_CHANGE_DROPPED = "dropped"
_OVERRIDE_CHANGE_ADDED = "added"
_OVERRIDE_CHANGE_REPLACED = "replaced"

#: How a critic-stated override's `field` (the v3 schema's enum) is named in
#: its note. An unknown value is named "issue" rather than echoed: the
#: field is a schema token, never prose to quote.
_OVERRIDE_FIELD_WORDS = {
    "replacement_text": "replacement text",
    "rationale": "rationale",
    "decision": "decision",
}

#: The note a primary hard rejection that guard 1 retained opens with (issue
#: #140). The critic left it out of its final issues; the rule put it back.
RETAINED_HARD_REJECTION_NOTE = "Reviewer's hard rejection retained by rule (the critic omitted it)"


def _override_kind(entry: dict[str, Any]) -> str:
    """`"dropped"`, `"retained"`, `"added"` or `"override"` -- which of the
    receipt's counts (`frontend/src/toaster/receipt.ts`, `overrideCounts`)
    and which internal-note wording an override record falls under. Only a
    COMPUTED entry can be dropped, retained or added; every critic-stated
    entry, and a computed `replaced`, is an override."""
    if entry.get("source") == leakage_scan.OVERRIDE_SOURCE_COMPUTED:
        change = entry.get("change")
        if change == _OVERRIDE_CHANGE_DROPPED:
            return "retained" if entry.get("retained") is True else "dropped"
        if change == _OVERRIDE_CHANGE_ADDED:
            return "added"
    return "override"


def _rendered_override_records(critic_delta: Any) -> list[dict[str, Any]]:
    """The override records `_critic_delta_internal_notes` explains, one per
    note, in `critic_delta.overrides` order -- each record shown ONCE.

    `reconciliation.reconcile` can record one change twice: a critic that
    REVISEs an issue's wording states the override itself AND the reconciler
    computes a `replaced` entry off the two transcripts; a critic that DROPs
    an issue states a `decision` override AND the reconciler computes a
    `dropped` one. The computed entry is the one kept -- its values are
    derived from the edits the two passes actually authored, not from the
    critic's account of them -- so dropped here are:

      - a critic-stated entry on an issue the reconciler recorded as
        dropped (the drop, or the retention, says it);
      - a critic-stated `replacement_text` entry on an issue the reconciler
        recorded as `replaced`. Its `reason` is carried onto the computed
        entry (as `stated_reason`), since that is the critic's own reason for
        that very change and a computed entry's may be a fixed sentence.

    The receipt's counts line applies the same two rules, so "N overrides"
    on the slip is the number of override notes in the document."""
    if not isinstance(critic_delta, dict):
        return []
    entries = [entry for entry in critic_delta.get("overrides") or [] if isinstance(entry, dict)]
    computed = [
        entry for entry in entries if entry.get("source") == leakage_scan.OVERRIDE_SOURCE_COMPUTED
    ]
    dropped_ids = {
        entry.get("issue_id")
        for entry in computed
        if entry.get("change") == _OVERRIDE_CHANGE_DROPPED
        and isinstance(entry.get("issue_id"), str)
    }
    replaced_ids = {
        entry.get("issue_id")
        for entry in computed
        if entry.get("change") == _OVERRIDE_CHANGE_REPLACED
        and isinstance(entry.get("issue_id"), str)
    }
    stated_text_reasons: dict[str, str] = {}
    records: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("source") != leakage_scan.OVERRIDE_SOURCE_COMPUTED:
            issue_id = entry.get("issue_id")
            if isinstance(issue_id, str) and issue_id in dropped_ids:
                continue
            if (
                isinstance(issue_id, str)
                and issue_id in replaced_ids
                and entry.get("field") == "replacement_text"
            ):
                reason = entry.get("reason")
                if isinstance(reason, str) and reason.strip():
                    stated_text_reasons.setdefault(issue_id, reason)
                continue
        records.append(entry)
    return [
        {**entry, "stated_reason": stated_text_reasons[entry["issue_id"]]}
        if entry.get("source") == leakage_scan.OVERRIDE_SOURCE_COMPUTED
        and entry.get("change") == _OVERRIDE_CHANGE_REPLACED
        and entry.get("issue_id") in stated_text_reasons
        else entry
        for entry in records
    ]


def _describe_rendered_edits(record: Any) -> str:
    """A computed override's rendered edit record (`reconciliation
    ._render_edits`) as note prose: the ADDED text of each edit, quoted, in
    order. Only the `+` lines are rendered -- the model's own writing, which
    `leakage_scan._scan_rendered_edit_record` scanned. A `-` line is the
    document's own words and is never scanned, so it is never quoted here
    either: an edit that only removes text is described, not quoted."""
    added: list[str] = []
    removes = False
    for line in record.split("\n") if isinstance(record, str) else []:
        if line.startswith(leakage_scan.RENDERED_EDIT_ADDED_PREFIX):
            text = line[len(leakage_scan.RENDERED_EDIT_ADDED_PREFIX) :].strip()
            if text:
                added.append(text)
        elif line.startswith(leakage_scan.RENDERED_EDIT_REMOVED_PREFIX):
            removes = True
    if added:
        return " ".join(f"“{text}”" for text in added)
    if removes:
        return "a deletion only, with no new text."
    return "no edit (a flag only)."


def _quoted_value(value: Any) -> str:
    """A critic-stated override's `primary_value` / `critic_value`, quoted;
    a blank one says so rather than printing an empty pair of quotes."""
    text = value.strip() if isinstance(value, str) else ""
    return f"“{text}”" if text else "nothing."


#: What an internal note says in place of the reviewer's version when the
#: leakage scan withheld it from the override record (issue #238). Fixed
#: text: it names no field, category or rule, and quotes nothing.
WITHHELD_REVIEWER_VERSION_NOTE = (
    "withheld: it repeated confidential material, so it is not reproduced here."
)

#: The same, for the critic's side of a computed override whose change the
#: per-change drop withheld (issue #250, `leakage_scan.drop_leaking_changes`):
#: the change is not in the document, and its text is not reproduced.
WITHHELD_CRITIC_VERSION_NOTE = (
    "withheld: it repeated confidential material, so it was not applied and is not reproduced here."
)


def _critic_delta_internal_notes(critic_delta: Any) -> list[dict[str, Any]]:
    """Every critic override in `critic_delta.overrides`, explained in full,
    as `{"section_ref", "text"}` entries -- the fulsome half of the owner's
    2026-09-16 decision on #96 (issue #132), presented as OVERRIDES since
    issue #140: under ADR 0001 the critic has the last word, so what the
    attorney needs is what the reviewer proposed, what the critic changed it
    to, and why -- not a dispute left open. The deprecated
    `contested_replacements` / `rationale_objections` / `added_issues` arrays
    are no longer rendered: every change they described is an override
    record (`reconciliation.reconcile`'s guard 2).

    One note per record of `_rendered_override_records`, in its order:

      - an override (a critic-stated entry, or a computed `replaced`):
        "Critic override on the <field> for <section>. Reviewer proposed: …
        Critic replaced with: … Reason: …";
      - a dropped issue: the same, the critic's side reading "nothing (the
        critic dropped the issue)";
      - a critic-added issue: "Critic added an issue the reviewer did not
        raise, at <section>.", then the same three parts, the reviewer's
        side reading "nothing (the reviewer did not raise it)", the reason its
        `external_rationale_for_footnote` then its
        `internal_rationale_for_footnote` when it carries one;
      - a hard rejection guard 1 retained: `RETAINED_HARD_REJECTION_NOTE`,
        its section, and the critic's stated reason for omitting it.

    Every text names its own section (the `section_ref` the reconciler
    stamps on each record), because the entry may be HOSTED on a footnote
    that belongs to a different section (see `_host_critic_notes`) and must
    never read as a statement about the clause it hangs on.

    The texts are UNMARKED here; `_joined_footnote_text` wraps each one in
    `footnote_audience.mark_internal_footnote`, the one place an internal
    note is ever built.

    Rendered, never generated: the critic delta exists on every two-pass
    review regardless of notes mode, so nothing here asks a model for
    content. Whether it reaches a document is the caller's notes-mode
    decision (`_notes_mode_includes_internal_content`).

    Every field read here passes the leakage gate before anything compiles
    (`leakage_scan._scan_critic_delta_audit_record`, run by
    `generate_redline_from_blocks` over the whole reconciled result), on the
    EXTERNAL channel `leakage_scan._FIELD_CHANNELS` declares for it --
    `overrides[]`' `reason`, `primary_value`, `critic_value`, `section_ref`
    and, on a computed entry, the added lines of its edit records, and its
    `critic_issue` scanned as an issue (whose
    `internal_rationale_for_footnote` alone is internal-bound, still blocked
    by the never-acceptable checks). A field added to these texts must be
    added to that walk and that table first.
    """
    notes: list[dict[str, Any]] = []
    for entry in _rendered_override_records(critic_delta):
        section = entry.get("section_ref")
        section = section.strip() if isinstance(section, str) else ""
        where = section or "an unnamed section"
        reason = entry.get("stated_reason") or entry.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        kind = _override_kind(entry)
        computed = entry.get("source") == leakage_scan.OVERRIDE_SOURCE_COMPUTED

        if kind == "retained":
            text = f"{RETAINED_HARD_REJECTION_NOTE}, at {where}."
            if reason:
                text += f" Critic's reason for omitting it: {reason}"
            notes.append({"section_ref": section, "text": text})
            continue

        if kind == "added":
            issue = entry.get("critic_issue")
            issue = issue if isinstance(issue, dict) else {}
            reasons = [
                value.strip()
                for value in (
                    issue.get("external_rationale_for_footnote"),
                    issue.get(INTERNAL_RATIONALE_FIELD),
                )
                if isinstance(value, str) and value.strip()
            ]
            replaced_with = _describe_rendered_edits(entry.get("critic_edits"))
            # Issue #250: the change was withheld by the per-change drop.
            if entry.get(leakage_scan.OVERRIDE_CRITIC_WITHHELD_KEY):
                replaced_with = WITHHELD_CRITIC_VERSION_NOTE
            reason = " ".join(reasons) or reason
            text = (
                f"Critic added an issue the reviewer did not raise, at {where}. "
                f"Reviewer proposed: nothing (the reviewer did not raise it). "
                f"Critic replaced with: {replaced_with}"
            )
        else:
            if kind == "dropped":
                what = "the issue"
                proposed = _describe_rendered_edits(entry.get("primary_edits"))
                replaced_with = "nothing (the critic dropped the issue)."
            elif computed:
                what = "the replacement text"
                proposed = _describe_rendered_edits(entry.get("primary_value"))
                replaced_with = _describe_rendered_edits(entry.get("critic_value"))
            else:
                what = f"the {_OVERRIDE_FIELD_WORDS.get(entry.get('field'), 'issue')}"
                proposed = _quoted_value(entry.get("primary_value"))
                replaced_with = _quoted_value(entry.get("critic_value"))
            # Issue #238: the reviewer's version was withheld by the leakage
            # scan (`leakage_scan.withhold_leaking_superseded_values`); say so
            # rather than describe the emptied value as "nothing".
            if entry.get(leakage_scan.OVERRIDE_WITHHELD_KEY):
                proposed = WITHHELD_REVIEWER_VERSION_NOTE
            # Issue #250: the critic's change itself was withheld by the
            # per-change drop (`leakage_scan.drop_leaking_changes`).
            if entry.get(leakage_scan.OVERRIDE_CRITIC_WITHHELD_KEY):
                replaced_with = WITHHELD_CRITIC_VERSION_NOTE
            text = (
                f"Critic override on {what} for {where}. Reviewer proposed: {proposed} "
                f"Critic replaced with: {replaced_with}"
            )
        if reason:
            text += f" Reason: {reason}"
        notes.append({"section_ref": section, "text": text})
    return notes


#: Provenance prefix of a hard-rejection ledger issue (issue #147;
#: `hard_ledger.PROVENANCE_PREFIX`, restated to keep this module free of the
#: ledger's import).
_LEDGER_PROVENANCE_PREFIX = "ledger:"

#: The closing sentence of an inserting ledger issue's internal note, and
#: the one that replaces it when this compile does not carry that insertion
#: (issue #147): `hard_ledger.internal_note` with `OUTCOME_INSERTED` /
#: `OUTCOME_REFUSED`, restated like the prefix above.
#: `tests/test_hard_ledger.py` pins both equal to the ledger's own sentences.
_LEDGER_INSERTED_OUTCOME = "its standard language was inserted."
_LEDGER_REFUSED_OUTCOME = (
    "its standard language did not pass the redline's checks and was not "
    "inserted, so it is flagged only."
)

#: Issue #169: the external rationale a ledger issue's
#: `analysis_report.changes_not_applied` row carries when its insertion did
#: not compile -- `hard_ledger._EXTERNAL_RATIONALE_NOT_INSERTED`, restated
#: like the sentences above. The issue's own rationale says the standard
#: language "has been inserted", which that row must never claim.
_LEDGER_NOT_INSERTED_RATIONALE = (
    "This protection was not found in the agreement. The standard language "
    "could not be inserted, so it must be added."
)

#: Issue #147: the result key `generate_redline_from_blocks` lists the issue
#: keys whose edits the delivered document carries under. Read through
#: `delivered_issue_keys`, never directly.
DELIVERED_ISSUE_KEYS_KEY = "delivered_issue_keys"


def delivered_issue_keys(result: dict[str, Any]) -> set:
    """The issue keys whose edits the document a redline `result` DELIVERED
    carries -- the final compile's applied edits, after every pen-rule
    refusal and change-set rollback. Empty for every result that delivered
    no document: an `ERROR`, an ACCEPT, a REQUEST_CHANGE with nothing to
    compile, and the no-transcript path (`generate_redline`), which never
    lists any. `hard_ledger.settle` reads this so the ledger record counts
    only insertions the delivered document has (issue #147)."""
    if not (isinstance(result, dict) and result.get("docx_bytes")):
        return set()
    return set(result.get(DELIVERED_ISSUE_KEYS_KEY) or ())


def ledger_issue_keys(issues: list[dict[str, Any]]) -> set:
    """The issue keys of the hard-rejection ledger's pipeline-built issues
    (provenance `ledger:<rule_id>`, issue #147), which the pen rules do not
    judge (issue #164): their edit inserts the playbook's own standard
    language, not model-drafted text.

    Provenance is the trustworthy marker here because no model can set it:
    `playbooks/output-schema-v3.json`'s `provenance` pattern admits no
    `ledger:` value, `reconciliation.reconcile` stamps every model issue's
    provenance itself, and `hard_ledger.enforce` gives each ledger issue a
    fresh key no model issue, block op or transcript segment already names
    (`hard_ledger._reserved_issue_keys`) -- so the only edit a ledger key
    authors is the ledger's own insertion."""
    keys: set = set()
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        provenance = issue.get("provenance")
        issue_key = issue.get("issue_key")
        if (
            isinstance(provenance, str)
            and provenance.startswith(_LEDGER_PROVENANCE_PREFIX)
            and issue_key
        ):
            keys.add(issue_key)
    return keys


def _proposes_ledger_protection(
    proven: dict[str, Any], ledger_keys: set, ledger_standards: Iterable[str] = ()
) -> bool:
    """Whether `proven` inserts a hard-rejection ledger protection, by
    either of its two carriers (issue #165): the ledger's own insertion (an
    edit authored by one of `ledger_keys`), or the critic's faithful copy of
    an asserted standard that `hard_ledger.enforce` let stand in for it
    (`OUTCOME_COVERED`) -- an insertion of any issue whose `text_fold`
    folded form equals one of `ledger_standards`', the comparison `enforce`
    and `pen_checked_text_by_issue` make. Read before stage 5 compiles, so
    it names what was PROPOSED; the caller decides whether it landed."""
    folded_standards = {text_fold.fold_text(text) for text in ledger_standards or ()}
    for issue_key, texts in _insert_texts_by_issue(proven).items():
        for text in texts:
            if not (text or "").strip():
                continue
            if issue_key in ledger_keys or text_fold.fold_text(text) in folded_standards:
                return True
    return False


def _ledger_flag_only_notes(
    issues: list[dict[str, Any]],
    working: dict[str, Any],
    proven: Optional[dict[str, Any]] = None,  # noqa: UP045
) -> list[dict[str, Any]]:
    """Issue #147: the internal note of every hard-rejection ledger issue
    that inserts nothing in the document compiled from `working`, as
    `{"section_ref", "text"}` entries for `_host_critic_notes`.

    An asserted ledger entry is flag-only when its rule has no standard
    language, or when its clause's standard language is already proposed (by
    another asserted rule on the same clause, or by the critic's own
    transcript), or when its own insertion was rolled out of this compile.
    Its issue then authors no surviving `<w:ins>`, so it has no footnote of
    its own -- yet the rule id and reason must reach the internal footnotes.
    Hosting it like a critic note puts it on the clause's own insertion when
    there is one (same `section_ref`), else on the first inserting issue,
    and the text names its own section so it never reads as a remark about
    its host. Fixed sentences only: `hard_ledger.internal_note` built the
    note, and the leakage gate scanned it as an issue field before anything
    compiled. Nothing to host on (no insertion at all) leaves it unrendered,
    as for a critic note; it still reaches the reviewer through the issue
    and the counts-only `verdict_summary`.

    A ledger issue whose insertion `proven` carries but `working` does not
    -- rolled out of the compile after its op failed to compile (the pen
    rules never judge it, issue #164; the compile loop rolls it out even
    when it hosts nothing, issue #165, since its own footnote has no
    `<w:ins>` to hang on) -- was
    noted as inserted before stage 5 ran. Its hosted note says instead that
    its standard language did not pass the redline's checks and was not
    inserted (`_LEDGER_REFUSED_OUTCOME`), so the delivered document never
    claims an insertion it lacks."""
    inserts = _insert_texts_by_issue(working)
    proposed = _insert_texts_by_issue(proven) if proven is not None else {}
    notes: list[dict[str, Any]] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        provenance = issue.get("provenance")
        if not (isinstance(provenance, str) and provenance.startswith(_LEDGER_PROVENANCE_PREFIX)):
            continue
        issue_key = issue.get("issue_key")
        if any((text or "").strip() for text in inserts.get(issue_key) or []):
            continue
        internal = issue.get(INTERNAL_RATIONALE_FIELD)
        if not (isinstance(internal, str) and internal.strip()):
            continue
        text = internal.strip()
        refused = any((value or "").strip() for value in proposed.get(issue_key) or [])
        if refused and text.endswith(_LEDGER_INSERTED_OUTCOME):
            text = text[: -len(_LEDGER_INSERTED_OUTCOME)] + _LEDGER_REFUSED_OUTCOME
        section = (issue.get("section_ref") or "").strip()
        notes.append(
            {
                "section_ref": section,
                "text": (
                    f"Hard-rejection ledger entry for {section or 'an unnamed section'}: {text}"
                ),
            }
        )
    return notes


def _host_critic_notes(
    notes: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    working: dict[str, Any],
) -> dict[Any, list[str]]:
    """`issue_key -> [critic note texts]`: which issue's footnote carries
    each of `_critic_delta_internal_notes`' entries in the document compiled
    from `working` (issue #132).

    A footnote can only hang on an issue's own `<w:ins>`
    (`redline_block_apply.inject_issue_footnotes` anchors by revision id, and
    skips an issue none of whose insertions survived), so a host must be an
    issue that INSERTS text in `working` -- never a pure deletion, and never
    an issue rolled out of this compile. Candidates are taken in `issues`
    order, so the assignment is deterministic. For each note:

      1. the first candidate whose `section_ref` is the note's -- the
         disagreement sits on the clause it is about;
      2. otherwise the first candidate at all. A critic-added issue the
         critic raised flag-only has no edits of its own (since issue #138
         `reconciliation.reconcile` forwards the critic's transcript, so an
         issue the critic DID edit is an ordinary candidate), so unless
         another issue edited its section it has no clause to hang on; its
         explanation still reaches the document, and names its own section
         so it cannot be read as a remark about its host.

    No candidate at all (nothing in the document inserts text) leaves the
    notes unrendered: there is no tracked insertion to attach a footnote to,
    and anchoring one anywhere else would be an untracked change to the
    counterparty's text. The disagreement still reaches the reviewer
    through `critic_delta` on the result.
    """
    if not notes:
        return {}
    inserts = _insert_texts_by_issue(working)
    candidates: list[Any] = []
    for issue in issues:
        issue_key = issue.get("issue_key")
        if issue_key in candidates:
            continue
        if any((text or "").strip() for text in inserts.get(issue_key) or []):
            candidates.append(issue_key)
    if not candidates:
        return {}
    section_by_key = {
        issue.get("issue_key"): (issue.get("section_ref") or "").strip()
        for issue in issues
        if issue.get("issue_key") in candidates
    }

    hosted: dict[Any, list[str]] = {}
    for note in notes:
        host = None
        if note.get("section_ref"):
            host = next(
                (key for key in candidates if section_by_key.get(key) == note["section_ref"]),
                None,
            )
        if host is None:
            host = candidates[0]
        hosted.setdefault(host, []).append(note["text"])
    return hosted


def _joined_footnote_text(issue, notes_mode: str, critic_notes=None) -> str:
    """One issue's footnote body under `notes_mode`, as the SINGLE string
    `redline_block_apply.inject_issue_footnotes` accepts.

    The audience resolution itself is
    `footnote_audience.footnote_texts_for_notes_mode` (issue #522) --
    the same function the quote path resolves with, so the two can never
    disagree about what `"internal"` or `"both"` means. That function
    returns an ordered LIST, and `"both"` returns two entries; the block
    writer anchors ONE footnote per issue by revision id, so the two are
    joined into one footnote body, external first, with the internal half
    still carrying `INTERNAL_FOOTNOTE_PREFIX`. Joining keeps the internal
    note (dropping it would silently lose content a `"both"` review asked
    for) and keeps its marking unmissable.

    `notes_mode="none"` resolves to `[]` and therefore to `""`, which the
    caller filters out so no footnote part is written at all.

    `critic_notes` (issue #132) are the critic-disagreement explanations
    `_host_critic_notes` assigned to this issue. They are appended AFTER the
    issue's own text, each wrapped in its OWN `[INTERNAL NOTE: ...]`
    marking. The notes-mode decision is the caller's and is made once:
    `generate_redline_from_blocks` builds no notes at all unless
    `_notes_mode_includes_internal_content(notes_mode)`, so in
    `none`/`external` this parameter is always empty.
    """
    issue = issue or {}
    texts = footnote_audience.footnote_texts_for_notes_mode(
        issue.get("external_rationale_for_footnote"),
        issue.get(INTERNAL_RATIONALE_FIELD),
        notes_mode,
    )
    texts.extend(
        footnote_audience.mark_internal_footnote(note.strip())
        for note in critic_notes or []
        if note and note.strip()
    )
    return "  ".join(texts)


def generate_redline_from_blocks(
    *,
    reconciled_result: dict[str, Any],
    corpus: "leakage_scan.ConfidentialCorpus",  # noqa: UP037
    normalized_docx_bytes: bytes,
    review_id: Optional[str] = None,  # noqa: UP045
    audit_write: Optional[Callable[..., None]] = None,  # noqa: UP045
    current_counterparty_name: Optional[str] = None,  # noqa: UP045
    author: str = docx_parts.DEFAULT_AUTHOR,
    date: Any = None,
    notes_mode: str = "external",
    pen_rules_bundle: Optional[dict[str, Any]] = None,  # noqa: UP045
    ledger_standards: Iterable[str] = (),
) -> dict[str, Any]:
    """Block-mode (v3) analogue of `generate_redline` -- issue #626.

    Same inputs, same gates, IN THE SAME ORDER, and the same status-dict
    vocabulary; only the patcher differs. `reconciled_result` is
    `reconciliation.reconcile()`'s output carrying the v3 top-level
    `block_patches`/`block_ops` it forwards from the CRITIC pass (issue #138,
    ADR 0001 -- before it, the primary's).

    ## Gate order (identical to `generate_redline`, see its docstring)

    1. `leakage_scan.run_leakage_gate()` over the FULL reconciled result,
       BEFORE anything else -- including, in v3, every `insert` segment text
       and every `insert_block_after` `new_text` (issue #626 extended
       `leakage_scan.scan_model_output` to walk them; they are the
       replacement text under this contract).
    2. ACCEPT produces no document.
    3. `block_transcript.validate_block_patches()` -- prove the transcript
       against THIS document's own bytes. All-or-nothing by that module's
       contract; a rejection is terminal for the whole batch.
    4. `redline_block_apply.apply_block_transcript()` -- compile the proven
       transcript, fail-closed per edit.
    5. The issue #623 projection proofs. Run INSIDE step 4 (that module
       gates its own return on them and hands back `docx_bytes=None` with a
       batch-level `projection_verification_failed` when they reject), which
       is why they are not a separate call here -- one implementation, so
       the two can never drift.
    6. `run_output_ooxml_scan()` on the delivered bytes.
    7. `verify_docx_round_trip()` on the delivered bytes.

    ## Change-set atomicity (per issue, never per patch)

    ALL of one `issue_key`'s proven patches and block ops compile together
    or none of them do. The compiler is fail-closed PER EDIT, so a batch
    where one of an issue's three patches is refused would otherwise deliver
    a document carrying two thirds of a legal edit -- a clause changed in a
    way no lawyer wrote. After each compile this function looks for an issue
    with BOTH an applied edit and a failed one, rolls that issue's whole
    change set back (`_prune_proven_transcript`), and recompiles against the
    ORIGINAL bytes.

    Recompiling from the original is what makes the rollback exact, and it
    is the reason this is not implemented as "apply issue by issue to a
    working copy": the transcript is proof about the document it was proven
    against, and applying one issue's tracked changes REWRITES the block
    text a later issue's transcript would be re-proven against (stage 1's
    accept-all disposition reads a pending `<w:ins>` as part of the
    paragraph), so every subsequent issue would fail `block_text_changed`.
    The externally observable contract is the one the ticket names -- one
    issue's edits are all-or-nothing, and every OTHER issue is still
    delivered (partial-delivery doctrine, issue #203).

    An issue whose edits ALL failed is not a rollback -- nothing of it
    landed -- so it keeps its own per-edit reasons rather than the
    `issue_changeset_failed` label, exactly as the quote path reports a
    patch that simply did not locate.

    ## Derived `proposed_replacement_text`

    After the transcript proves, every edit-bearing issue's
    `proposed_replacement_text` is OVERWRITTEN in place with
    `derived_replacement_text_by_issue`'s value -- see that function for the
    rule and for why a model-supplied value is ignored. The pen rules
    (`replacement_text_enforcement`, issue #216) then run against the
    DERIVED text, and an issue that fails them loses its edits before the
    compiler ever runs.

    Pen rules are run here only over issues that actually PROPOSED language
    -- `pure_deletion_issue_keys`'s complement, read off the transcript's
    shape and never off the derived string. A pure deletion is not a
    proposal: under v1/v2's "empty means flag-only" convention
    `check_issues_replacement_text` would read its empty derived text as a
    mode violation, burn the issue's redline and mislabel it, and under
    issue #646 a whole-block strike does not even derive an empty string any
    more -- it derives the compiler's own `[Intentionally omitted.]`, which
    no model drafted and no topic's pen rules should judge. A genuinely
    flag-only issue -- one with no edits at all -- is identified by absence
    from `proven["by_issue"]`, never by the string, and reaches the report
    with the same #585 labelling (`FLAG_ONLY_MODE_NONE` /
    `FLAG_ONLY_RETRY_EXHAUSTED` / the legacy fallback) the quote path gives
    it. Nor are they run over a hard-rejection ledger issue
    (`ledger_issue_keys`, issue #164): its insertion is the playbook's own
    standard language, not model-drafted text, and it passes every other
    gate in this function. For the same reason an insertion of any issue
    that IS one of `ledger_standards` (`hard_ledger.standard_texts`: the
    asserted entries' standard language, compared in `text_fold`'s folded
    form, as `hard_ledger.enforce` compares it when it lets the critic's
    copy stand in for its own) is left out of that issue's pen-checked text
    (`pen_checked_text_by_issue`); an issue left with no text of its own is
    not judged at all.

    ## Notes mode

    `notes_mode` resolves each issue's footnote text exactly as the quote
    path does (`footnote_audience.footnote_texts_for_notes_mode`, issue
    #522). `redline_block_apply.inject_issue_footnotes` writes ONE footnote
    per issue, so the `"both"` mode's two resolved texts are joined into one
    footnote body, external first, with the internal half still behind
    `INTERNAL_FOOTNOTE_PREFIX` -- nothing is dropped.

    In the same two modes (`internal`/`both`) every critic override in
    `reconciled_result["critic_delta"]` is explained inside an internal
    footnote (issues #132, #140): `_critic_delta_internal_notes` words each one,
    `_host_critic_notes` picks the footnote it rides on, and
    `_joined_footnote_text` appends it behind its own `[INTERNAL NOTE: ...]`
    marking. Internal footnotes are the only channel it reaches: `none` and
    `external` render none of it, and nothing of it is written into the
    body. A host whose edits all fail to compile is rolled out and its
    notes re-hosted, so a compile failure on one clause does not lose the
    explanation of a dispute about another. So is a hard-rejection ledger
    issue whose insertion failed to compile (issue #165): its own internal
    note then re-hosts as flag-only (`_ledger_flag_only_notes`), so its
    rule id still reaches the internal footnotes; with no insertion left to
    host it (the other edits are pure deletions) the review fails closed as
    `REASON_BLOCK_EDITS_NOT_APPLIED` rather than deliver it unnoted. The
    same holds when the protection's carrier was the critic's copy standing
    in for the ledger's insertion (`OUTCOME_COVERED`) and that copy failed
    to compile (`_proposes_ledger_protection` names both carriers).

    The export marker
    (issue #513) is injected iff this notes mode carries internal content,
    the same condition `generate_redline` applies, reusing the same
    `inject_export_marker_and_footnotes` helper in marker-only form.

    Returns the same result shapes `generate_redline` documents, plus two
    block-mode-only `reason` values on the fail-closed paths
    (`REASON_BLOCK_TRANSCRIPT_REJECTED`, `REASON_BLOCK_EDITS_NOT_APPLIED`),
    and, on a result that delivers a document, `DELIVERED_ISSUE_KEYS_KEY`:
    the issue keys whose edits it carries (issue #147; read through
    `delivered_issue_keys`). Never raises for any gate.

    When NO edit lands -- every issue flag-only, or every attempted edit
    refused -- and no compiled document was withheld, the result is
    `status="OK"`, `docx_bytes=None` and `FLAGS_ONLY_KEY` (owner decision
    2026-12-02, issue #24): a complete flag-only review, its issues listed
    in `analysis_report.changes_not_applied`. `REASON_BLOCK_EDITS_NOT_APPLIED`
    is left for a compiled document a gate withheld (the issue #165 guard).
    """
    # Local import: see the module-level NOTE about the redline_generate <->
    # redline_block_apply cycle.
    import redline_block_apply  # noqa: PLC0415

    try:
        leakage_scan.run_leakage_gate(
            reconciled_result,
            corpus,
            review_id=review_id,
            audit_write=audit_write,
            current_counterparty_name=current_counterparty_name,
        )
    except leakage_scan.LeakageDetectedError as exc:
        return {
            "status": STATUS_ERROR,
            OUTPUT_WITHHELD_KEY: True,
            "reason": "leakage_detected",
            "field_name": exc.field_name,
            "category": exc.category,
            "rule_id": exc.rule_id,
            "docx_bytes": None,
            "analysis_report": None,
        }

    if reconciled_result.get("decision") == "ACCEPT":
        return {
            "status": "OK",
            "decision": "ACCEPT",
            "docx_bytes": None,
            "verdict_summary": reconciled_result.get("verdict_summary"),
            "analysis_report": None,
        }

    issues = reconciled_result.get("issues") or []
    verdict_summary = reconciled_result.get("verdict_summary")

    # Block addresses only resolve against the normalized view of the exact
    # bytes the writer will edit. Defensive: `review_spine.run_review`
    # already fail-closed on an unnormalizable document at stage 1, so this
    # branch is unreachable from the real pipeline -- but this module is
    # callable on its own and must not raise.
    normalized = extraction_normalization_stage.extract_and_normalize(normalized_docx_bytes)
    if normalized.get("status") != "normalized":
        return {
            "status": STATUS_ERROR,
            "reason": "unnormalizable_input",
            "docx_bytes": None,
            "analysis_report": normalized.get("analysis_report"),
        }
    block_map = extraction_normalization_stage.build_block_map(normalized["paragraphs"])

    proven = block_transcript.validate_block_patches(
        reconciled_result.get("block_patches"),
        reconciled_result.get("block_ops"),
        block_map,
    )
    if proven.get("status") != "proven":
        # Terminal for the batch: `validate_block_patches` never returns a
        # partial transcript, so there is no proven half to deliver.
        all_flag_only = [
            _flag_only_entry(issue, REASON_BLOCK_TRANSCRIPT_REJECTED) for issue in issues
        ]
        return {
            "status": STATUS_ERROR,
            "reason": REASON_BLOCK_TRANSCRIPT_REJECTED,
            "docx_bytes": None,
            "analysis_report": _build_analysis_report(
                all_flag_only,
                has_attempted_failure=True,
                transcript_failures=proven.get("failures"),
            ),
            "flag_only": all_flag_only,
        }

    by_issue = proven.get("by_issue") or {}
    issues_by_key = {issue.get("issue_key"): issue for issue in issues if issue.get("issue_key")}

    # ---- Every edit must name an issue that EXISTS. `block_transcript`
    # proves an edit against the document and `_duplicate_issue_key_error`
    # proves the issue keys are mutually unique, but nothing upstream checks
    # that a segment's `issue_key` actually resolves to one of `issues` --
    # `playbooks/output-schema-v3.json` cannot express a cross-array foreign
    # key. An edit whose author does not exist would otherwise be written
    # into the counterparty's document with no rationale, no footnote and no
    # entry in any report: an unattributed change, which is the one thing
    # this whole contract exists to make impossible. Fail closed for the
    # BATCH, like any other transcript rejection -- an unresolvable
    # attribution means the transcript as a whole is not what it claims.
    unattributed = sorted(
        str(issue_key) for issue_key in by_issue if issue_key not in issues_by_key
    )
    if unattributed:
        all_flag_only = [
            _flag_only_entry(issue, REASON_BLOCK_TRANSCRIPT_REJECTED) for issue in issues
        ]
        return {
            "status": STATUS_ERROR,
            "reason": REASON_BLOCK_TRANSCRIPT_REJECTED,
            "docx_bytes": None,
            "analysis_report": _build_analysis_report(
                all_flag_only,
                has_attempted_failure=True,
                transcript_failures=[
                    {
                        "reason": REASON_UNATTRIBUTED_BLOCK_EDIT,
                        "detail": (
                            f"issue_key {issue_key!r} authors one or more edits but "
                            "names no issue in this response"
                        ),
                        "issue_key": issue_key,
                    }
                    for issue_key in unattributed
                ],
            ),
            "flag_only": all_flag_only,
        }

    # ---- Derived replacement text, stamped in place (see the docstring).
    derived = derived_replacement_text_by_issue(proven)
    for issue_key, text in derived.items():
        issue = issues_by_key.get(issue_key)
        if issue is not None:
            issue["proposed_replacement_text"] = text

    # ---- Pen rules over the DERIVED text (issue #216), for the issues that
    # proposed language. A pure deletion proposed none: its derived text is
    # either empty or the compiler's own `[Intentionally omitted.]` (issue
    # #646), and neither is language a topic's pen rules may judge. The test
    # is the transcript's SHAPE, never the string.
    #
    # Issue #164: a hard-rejection ledger issue is not judged by them either.
    # Its only edit is the playbook's own `our_standard.text` (the manifest's
    # `fallback_language`), inserted by code -- not language a model drafted,
    # which is what `max_chars` and `must_not_introduce` bound. Gating it
    # refused a long or banned-phrase-bearing standard and, when it was the
    # review's only edit, ended the review `ERROR` with the required
    # protection undelivered. It still passes every other stage-5 gate --
    # the leakage scan above, the block proof, the projection proofs, the
    # OOXML scan and the round trip -- and every model-drafted issue in the
    # same review is still pen-checked. Nor is the critic's faithful copy of
    # a ledger standard: `hard_ledger.enforce` lets it stand in for the
    # ledger's own insertion (`OUTCOME_COVERED`), so judging it would gate the
    # same protection through the dedupe. Each such insertion is left out of
    # its issue's pen-checked text; whatever else the issue drafts is judged.
    pure_deletions = pure_deletion_issue_keys(proven)
    ledger_keys = ledger_issue_keys(issues)
    # Read twice: here and by the issue #165 guard after the compile loop.
    ledger_standards = tuple(ledger_standards or ())
    pen_texts = pen_checked_text_by_issue(proven, ledger_standards)
    pen_failures: dict[Any, Any] = {}
    checkable = [
        {**issues_by_key[issue_key], "proposed_replacement_text": pen_texts[issue_key]}
        for issue_key, text in derived.items()
        if text
        and issue_key in issues_by_key
        and issue_key not in pure_deletions
        and issue_key not in ledger_keys
        and pen_texts.get(issue_key)
    ]
    if checkable:
        for issue, result in _rte.check_issues_replacement_text(checkable, pen_rules_bundle):
            pen_failures[issue.get("issue_key")] = result

    # ---- Compile, rolling one issue's whole change set back at a time.
    dropped: set = set(pen_failures)
    changeset_failures: dict[Any, list[dict[str, Any]]] = {}
    edit_failures: dict[Any, list[dict[str, Any]]] = {}
    # Issues #132/#140: in a notes mode that carries internal content, every
    # critic override is explained inside an internal footnote. Every
    # field rendered was leakage-scanned by the gate at the top of this
    # function, before anything compiled (`leakage_scan.
    # _scan_critic_delta_fields`), on the channel `leakage_scan.
    # _FIELD_CHANNELS` declares for it -- see `_critic_delta_internal_notes`
    # for the list. A block there produced no document at all.
    critic_notes = (
        _critic_delta_internal_notes(reconciled_result.get("critic_delta"))
        if _notes_mode_includes_internal_content(notes_mode)
        else []
    )
    compile_result: Optional[dict[str, Any]] = None  # noqa: UP045
    attempted = _transcript_has_edits(proven)

    # One iteration per issue that could still be rolled back, plus the
    # settling pass. `dropped` grows strictly every time round, so this is a
    # bound, never a retry budget.
    for _ in range(len(by_issue) + 1):
        working = _prune_proven_transcript(proven, dropped)
        if not _transcript_has_edits(working):
            compile_result = None
            break
        # Hosts are re-chosen against THIS compile's transcript, so a note
        # never rides on an issue that has been rolled back.
        # Issue #147: a flag-only ledger issue's rule id and reason ride on
        # an inserting issue's internal footnote, chosen against this same
        # compile (`_ledger_flag_only_notes`); one whose insertion this
        # compile rolled out says so rather than that it was inserted.
        ledger_notes = (
            _ledger_flag_only_notes(issues, working, proven)
            if _notes_mode_includes_internal_content(notes_mode)
            else []
        )
        hosted = _host_critic_notes(critic_notes + ledger_notes, issues, working)
        rationale_by_issue = {
            issue_key: _joined_footnote_text(
                issues_by_key.get(issue_key), notes_mode, hosted.get(issue_key)
            )
            for issue_key in working["by_issue"]
        }
        compile_result = redline_block_apply.apply_block_transcript(
            normalized_docx_bytes,
            working,
            author=author,
            timestamp_iso=docx_parts.iso_date(date),
            rationale_by_issue={key: text for key, text in rationale_by_issue.items() if text},
        )
        batch_failures = [
            failure for failure in compile_result["failures"] if not failure.get("issue_key")
        ]
        if batch_failures:
            # Batch-level and fail-closed for the whole document: the
            # projection proofs and the round-trip check are statements
            # about the WHOLE package, not about one edit (issue #623).
            failure = batch_failures[0]
            blocked: dict[str, Any] = {
                "status": STATUS_ERROR,
                OUTPUT_WITHHELD_KEY: True,
                "reason": failure["reason"],
                "detail": failure["detail"],
                "docx_bytes": None,
                "analysis_report": None,
            }
            if failure.get("proof_failures") is not None:
                blocked["proof_failures"] = failure["proof_failures"]
            return blocked

        fresh: dict[Any, list[dict[str, Any]]] = {}
        for failure in compile_result["failures"]:
            fresh.setdefault(failure["issue_key"], []).append(failure)
        if not fresh:
            break

        applied_keys = {entry["issue_key"] for entry in compile_result["applied"]}
        # An issue with BOTH an applied edit and a failed one is a partial
        # change set -- the one condition atomicity exists to prevent.
        partial = {issue_key for issue_key in fresh if issue_key in applied_keys}
        for issue_key, entries in fresh.items():
            if issue_key in partial:
                changeset_failures[issue_key] = entries
            else:
                edit_failures[issue_key] = entries
        if not partial:
            # Nothing of these issues landed, so there is nothing to roll
            # back and the compiled document already stands as delivered --
            # unless one of them was HOSTING critic notes (issue #132). An
            # issue none of whose edits compiled has no `<w:ins>` to hang a
            # footnote on, so those notes were silently lost. Rolling it out
            # changes nothing in the document (none of it landed) and lets
            # the next compile re-host its notes on an issue that did.
            #
            # Issue #165: the same holds for a hard-rejection ledger issue
            # whose insertion did not compile, even when it hosts nothing.
            # Its own internal footnote hangs on that `<w:ins>`, so with
            # nothing landed its rule id would reach no footnote at all.
            # Rolled out, the next compile treats it as flag-only
            # (`_ledger_flag_only_notes`, which says its standard language
            # was not inserted) and hosts its note on an issue that did
            # insert. With no other insertion left to host it -- no other
            # edit, or deletions only -- the review ends `ERROR` /
            # `block_edits_not_applied`, the ledger record still naming it.
            stranded = {
                issue_key
                for issue_key in fresh
                if issue_key in hosted
                or (issue_key in ledger_keys and _notes_mode_includes_internal_content(notes_mode))
            }
            if not stranded:
                break
            dropped |= stranded
            continue
        dropped |= set(fresh)
    else:  # pragma: no cover - defensive: `dropped` grows every iteration
        return {
            "status": STATUS_ERROR,
            OUTPUT_WITHHELD_KEY: True,
            "reason": REASON_BLOCK_EDITS_NOT_APPLIED,
            "detail": "change-set rollback did not settle within its bound",
            "docx_bytes": None,
            "analysis_report": None,
        }

    docx_bytes = compile_result["docx_bytes"] if compile_result is not None else None

    # Issue #165: a ledger issue whose insertion failed to compile was
    # rolled out above so its note re-hosts on another insertion; so was
    # the critic's copy standing in for that insertion (`OUTCOME_COVERED`)
    # when it failed while hosting the covered entry's note, which then
    # re-hosts the same way. When the final compile inserts nothing at all
    # -- the other delivered edits are pure deletions -- that note has no
    # `<w:ins>` to ride on, and the document would be delivered with the
    # refused protection named in no footnote. The ledger's own issue need
    # not have failed for this: under the dedupe it authored no edit, and
    # only the critic's copy did. So the guard keys on the protection
    # having been PROPOSED by either carrier (`_proposes_ledger_protection`)
    # -- with nothing inserted at all, none of it landed. In a notes mode
    # with internal content that is never delivered silently: the review
    # fails closed below (`ERROR` / `block_edits_not_applied`), the ledger
    # record still naming the rule. A redline WAS produced here and is
    # withheld, so this stays an error under the owner decision of
    # 2026-12-02 (issue #24), which delivers only a review that produced no
    # redline at all.
    withheld_compiled_document = False
    if (
        docx_bytes is not None
        and _notes_mode_includes_internal_content(notes_mode)
        and _proposes_ledger_protection(proven, ledger_keys, ledger_standards)
        and not any(
            (text or "").strip()
            for texts in _insert_texts_by_issue(working).values()
            for text in texts or []
        )
    ):
        docx_bytes = None
        withheld_compiled_document = True

    if docx_bytes is not None and _notes_mode_includes_internal_content(notes_mode):
        # Marker only: no patches, no footnote texts (issue #626 --
        # `apply_block_transcript` already wrote this batch's footnotes,
        # keyed by revision id). Same condition and same helper as
        # `generate_redline`, so the issue #513 invariant "the marker is
        # present iff internal notes are actually included" holds on both
        # paths rather than only on the quote path.
        docx_bytes = inject_export_marker_and_footnotes(docx_bytes, [], {}, include_marker=True)

    if docx_bytes is not None:
        try:
            run_output_ooxml_scan(docx_bytes, normalized_docx_bytes)
        except OutputScanError as exc:
            return {
                "status": STATUS_ERROR,
                OUTPUT_WITHHELD_KEY: True,
                "reason": "output_ooxml_scan_failed",
                "detail": exc.detail,
                "docx_bytes": None,
                "analysis_report": None,
            }
        try:
            verify_docx_round_trip(docx_bytes)
        except ValueError as exc:
            return {
                "status": STATUS_ERROR,
                OUTPUT_WITHHELD_KEY: True,
                "reason": "round_trip_verification_failed",
                "detail": str(exc),
                "docx_bytes": None,
                "analysis_report": None,
            }

    # ---- One labelled flag-only list, in issues order.
    all_flag_only: list[dict[str, Any]] = []
    for issue in issues:
        issue_key = issue.get("issue_key")
        # Issue #169: a ledger issue that reaches a failure branch below
        # authored an insertion that did not land, so its row must not keep
        # the issue's own "has been inserted" rationale. Fixed copy only --
        # no rule id, no clause text. (The pen rules never judge a ledger
        # issue, #164, so it never reaches `pen_failures`.)
        refused_rationale = _LEDGER_NOT_INSERTED_RATIONALE if issue_key in ledger_keys else None
        if issue_key in changeset_failures:
            all_flag_only.append(
                _flag_only_entry(
                    issue,
                    REASON_ISSUE_CHANGESET_FAILED,
                    patch_reasons=changeset_failures[issue_key],
                    rationale=refused_rationale,
                )
            )
        elif issue_key in edit_failures:
            all_flag_only.append(
                _flag_only_entry(
                    issue,
                    edit_failures[issue_key][0]["reason"],
                    patch_reasons=edit_failures[issue_key],
                    rationale=refused_rationale,
                )
            )
        elif issue_key in pen_failures:
            all_flag_only.append(
                _flag_only_entry(
                    issue,
                    REASON_DERIVED_REPLACEMENT_TEXT_REJECTED,
                    patch_reasons=[
                        {
                            "issue_key": issue_key,
                            "reason": pen_failures[issue_key].failure,
                            "detail": pen_failures[issue_key].detail,
                        }
                    ],
                )
            )
        elif issue_key not in by_issue:
            # A TRUE flag-only issue: the model authored no edit for it at
            # all. Same #585 labelling the quote path gives it.
            all_flag_only.append(_unedited_issue_entry(issue))

    has_attempted_failure = bool(changeset_failures or edit_failures or pen_failures)
    analysis_report = (
        _build_analysis_report(all_flag_only, has_attempted_failure=has_attempted_failure)
        if all_flag_only
        else None
    )

    if docx_bytes is not None:
        return {
            "status": "OK",
            "decision": "REQUEST_CHANGE",
            "docx_bytes": docx_bytes,
            "analysis_report": analysis_report,
            "verdict_summary": verdict_summary,
            "flag_only": all_flag_only,
            # Issue #147: the issues whose edits this document carries -- the
            # FINAL compile's applied edits (the rollback loop above leaves
            # no partial change set in it), read by `delivered_issue_keys`.
            DELIVERED_ISSUE_KEYS_KEY: sorted(
                {entry["issue_key"] for entry in (compile_result or {}).get("applied") or []},
                key=str,
            ),
        }

    # A compile whose ASSEMBLED package failed the compiler's own round trip
    # reports every edit back as refused with `round_trip_verification_failed`
    # (`redline_block_apply.apply_block_transcript`): that is a redline that
    # WAS produced and failed, not an edit that could not be applied -- as is
    # a document the compiler cannot normalize at all. Neither is a
    # flag-only review; both stay `ERROR` / `block_edits_not_applied`.
    if any(
        failure.get("reason") in _PRODUCED_REDLINE_FAILURE_REASONS
        for failures in (*changeset_failures.values(), *edit_failures.values())
        for failure in failures
    ):
        withheld_compiled_document = True

    if not withheld_compiled_document and all_flag_only:
        # No redline, and none was produced: every issue is flag-only --
        # nothing was ever attempted against the document (`attempted` is
        # False), or every edit attempted was refused (a compile failure, a
        # pen-rule refusal, a rolled-back change set). Owner decision
        # 2026-12-02 (issue #24): that is a complete review, not an error.
        # Every issue is listed in `analysis_report.changes_not_applied` with
        # its own reason -- the report a partial delivery already carries --
        # and the runner delivers it `DONE` with no document. Before it, an
        # attempted-and-refused batch ended `ERROR` /
        # `block_edits_not_applied` here, and a never-attempted one ended
        # `ERROR` / `redline_not_persisted` in the runner (#584).
        #
        # Operator signal (review of #225): when edits WERE attempted and all
        # were refused, a systemic compiler fault (e.g. lost paragraph
        # identity) would now look like a finished flag-only review. Log the
        # refusal reason tokens -- never substance -- so it stays visible.
        # A pen-rule refusal of an edit's derived text is a refused attempt
        # too (follow-up to #225): without it, a batch refused only by the
        # pen rules delivered flags-only with no operator line at all.
        refused_reasons = sorted(
            {
                str(failure.get("reason"))
                for failures in (*changeset_failures.values(), *edit_failures.values())
                for failure in failures
            }
            | {str(refusal.failure) for refusal in pen_failures.values()}
        )
        if refused_reasons:
            _LOG.warning(
                "flags-only delivery after every attempted edit was refused: "
                "review_id=%s reasons=%s",
                review_id,
                ",".join(refused_reasons),
            )
        return {
            "status": "OK",
            "decision": "REQUEST_CHANGE",
            "docx_bytes": None,
            "analysis_report": analysis_report,
            "verdict_summary": verdict_summary,
            "flag_only": all_flag_only,
            FLAGS_ONLY_KEY: True,
        }

    if not attempted:
        # Nothing attempted and no issue to flag: a clean OK with no
        # document, exactly like the quote path's empty-issues branch. The
        # runner still refuses a REQUEST_CHANGE that delivers nothing (#584).
        return {
            "status": "OK",
            "decision": "REQUEST_CHANGE",
            "docx_bytes": None,
            "analysis_report": analysis_report,
            "verdict_summary": verdict_summary,
        }

    # A compiled document was withheld -- issue #165: a refused ledger
    # insertion's note had no insertion left to ride on -- so a human needs
    # to see why. No "decision" key: a SYSTEM status is never a legal
    # decision.
    return {
        "status": STATUS_ERROR,
        "reason": REASON_BLOCK_EDITS_NOT_APPLIED,
        "docx_bytes": None,
        "analysis_report": analysis_report,
        "flag_only": all_flag_only,
    }


_SMOKE_CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)

_SMOKE_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    "</Relationships>"
)


def _smoke_docx_bytes(paragraph_text: str) -> bytes:
    """Build a minimal, stdlib-only (no python-docx) one-paragraph `.docx`
    for the CLI smoke entry point below -- this module has no python-docx
    dependency of its own (that stays test-only, per issue #290)."""
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{paragraph_text}</w:t></w:r></w:p><w:sectPr/></w:body>"
        "</w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _SMOKE_CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _SMOKE_RELS_XML)
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


def main() -> None:  # pragma: no cover - manual/CLI smoke entry point
    """CLI smoke test: run a trivial REQUEST_CHANGE reconciled result through
    the LIVE block-transcript path and report the outcome. The gate test
    (tests/redline/test_redline_generation_83.py) is the authoritative check.

    The transcript is built here against the smoke fixture's own block map --
    the same `extraction_normalization_stage.build_block_map` a real review
    addresses through -- rather than a hardcoded id, so this entry point can
    never drift from how block ids are actually stamped. `docx_bytes` is
    expected to be non-empty: the transcript proves against the fixture's
    single paragraph and compiles cleanly.
    """
    sec8_text = "Each party's liability shall not exceed $150,000."
    docx_bytes = _smoke_docx_bytes(sec8_text)
    normalized = extraction_normalization_stage.extract_and_normalize(docx_bytes)
    block_id = next(iter(extraction_normalization_stage.build_block_map(normalized["paragraphs"])))
    issue_key = "LOL-1"
    reconciled_result = {
        "schema_version": "output-schema-v3",
        "decision": "REQUEST_CHANGE",
        "confidence_state": "OK",
        "confidence_band": None,
        "issues": [
            {
                "issue_key": issue_key,
                "section_ref": "sec-8",
                "section_title": "Limitation on Liability",
                "counterparty_change_summary": "Lowers the liability cap.",
                "decision": "REQUEST_CHANGE",
                "external_rationale_for_footnote": "Restores the standard liability cap.",
                "playbook_topic_id": "limitation-of-liability",
                "internal_precedent_citation": None,
                "provenance": "model",
            }
        ],
        "block_patches": [
            {
                "block_id": block_id,
                "segments": [
                    {"op": "keep", "text": "Each party's liability shall not exceed "},
                    {"op": "delete", "text": "$150,000", "issue_key": issue_key},
                    {"op": "insert", "text": "$1,000,000", "issue_key": issue_key},
                    {"op": "keep", "text": "."},
                ],
            }
        ],
        "block_ops": [],
        "critic_delta": None,
        "verdict_summary": None,
    }
    corpus = leakage_scan.ConfidentialCorpus()
    result = generate_redline_from_blocks(
        reconciled_result=reconciled_result,
        corpus=corpus,
        normalized_docx_bytes=docx_bytes,
    )
    print(f"status={result['status']} docx_bytes={len(result['docx_bytes'] or b'')} bytes")


if __name__ == "__main__":
    main()
    sys.exit(0)
