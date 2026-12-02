#!/usr/bin/env python3
"""
Extraction and normalization stage (issue #80, BLOCKING GATE head of the
review-pipeline "brain" chain -- #81/#194 depend on this).

## Problem this solves

ARCHITECTURE.md's data-flow step 11 ("Extract text (owned docx library); run
the input-normalization pass") and `scripts/normalize_input.py`'s own
docstring both name this module's job explicitly: normalize_input.py is the
DECISION layer over an already-parsed `{"paragraphs": [{"heading", "text",
"revisions"}, ...]}` document; the actual OOXML `<w:ins>`/`<w:del>`/
`<w:commentReference>` EXTRACTION from a real `.docx` -- reading only the
allowlisted parts (ARCHITECTURE.md -> "Input normalization (before review)" ->
"OOXML part allowlist") -- is this module's job.

This module therefore has two halves:

  1. `extract_document_paragraphs()` -- allowlisted OOXML extraction. Opens
     the `.docx` ZIP and reads ONLY `word/document.xml` (the main document
     body, including tables and table-nested tables -- both explicitly
     "Allowed" per the ARCHITECTURE.md table). Every other part --
     `docProps/core.xml` / `docProps/app.xml` / `docProps/custom.xml`
     (document properties), `word/header*.xml` / `word/footer*.xml`
     (headers/footers), `word/comments.xml` (comment TEXT -- only the
     structural fact "a comment exists here" is used, never its content,
     matching normalize_input.py's "Comments never gate ... REGARDLESS of
     ... content"), any drawing/chart/diagram part -- is never opened at
     all, so payload text planted there cannot structurally reach this
     function's output. Within `word/document.xml` itself, textbox body
     text (`w:txbxContent`) stays excluded by construction: the walker
     below only recurses into a fixed, explicit set of tags (`w:p`, `w:tbl`/
     `w:tr`/`w:tc`, `w:r`, `w:ins`, `w:del`, `w:fldSimple`, `w:hyperlink`,
     `w:moveTo`, `w:sdt`, `w:smartTag`, and since QA remediation W7-1
     `w:dir`, `w:bdo`, `w:customXml`) -- it is not a generic "recurse into
     every child" walk, so an unrecognized wrapper tag (`w:drawing`,
     `mc:AlternateContent`, ...) is simply never descended into. Since W7-1
     an unrecognised element that CARRIES TEXT is no longer skipped in
     silence: it is counted, and the result is marked
     `extraction_status: "degraded"` with a counts-only disclosure in
     `normalization_notes` (`_is_unrecognised_text_carrier`).
     `mc:AlternateContent` -- the textbox/drawing payload shape -- stays
     excluded by design and is not counted.
     `w:hyperlink` joined that set in issue #663: it is a transparent
     wrapper around ordinary runs whose text a reader sees inline (a
     cross-reference, a defined-term link, a URL), so excluding it was not
     a security boundary but silent content loss -- the model reviewed a
     clause with words missing from the middle of it. `w:sdt`/`w:sdtContent`
     and `w:smartTag` joined it in issue #94, same reason: a content control
     a template or the counterparty actually FILLED IN (a party name, a
     date, sometimes a whole controlled clause) and a smart tag (Word's own
     auto-detected date/address/name markup) are both transparent wrappers
     around ordinary visible text, not payload containers -- see
     `_walk_content`'s docstring for the one shape that still stays
     excluded (a content control genuinely showing its DISPLAY-ONLY
     placeholder text, `w:sdtPr/w:showingPlcHdr`) and why.

     COMPLEX fields -- `<w:fldChar>`/`<w:instrText>` run sequences rather
     than a self-contained `<w:fldSimple>` -- are modelled by
     `_partition_field_result_paragraphs` (issue #114). Their cached result
     is ordinary `<w:t>` run text and stays inline for every field code
     but two: a `TOC`/`INDEX` field's result is a GENERATED block of
     body-shaped paragraphs (Word's own copy of the headings further down),
     which is dropped before grouping -- with one disclosure line -- rather
     than allowed to open one empty, heading-named logical paragraph per
     entry.

     Image alt text (`wp:docPr/@descr`, `@title`) is an XML
     ATTRIBUTE, not run text, and this module never reads attributes other
     than the few named ones it explicitly looks up (`w:author`, `w:val`,
     `w:instr`), so alt text cannot reach the output either.

     Footnotes/endnotes (`word/footnotes.xml`, `word/endnotes.xml`) are
     "Allowed only when deliberately surfaced" per ARCHITECTURE.md; this
     slice does not implement footnote surfacing, so -- consistent with the
     allowlist's narrow-by-design, default-deny stance -- they are treated
     as un-surfaced and excluded (the part is simply never opened), not a
     silent gap: a document whose reviewable substance lives only in a
     footnote is out of scope for this slice, same as any other
     not-yet-implemented surfacing rule.

  2. `normalize_paragraphs()` / `extract_and_normalize()` -- calls
     `scripts/normalize_input.py`'s per-paragraph decision function
     (`_normalize_paragraph`, the exact function normalize_input.py's
     docstring designates this stage as the caller of) over each extracted
     paragraph, and returns a STRUCTURED paragraph list -- `[{"heading":
     ..., "text": ...}, ...]` -- not `normalize_input.normalize()`'s single
     lossy joined `clean_body` string. This is the SAME shape
     the retired standard-form diff
     draft parameter and `backend/src/corpus.py`'s `extract_clauses()`
     already consume (see corpus.py's module docstring: "issue #80's output
     shape"), so each paragraph stays independently anchorable by the
     downstream diff stage instead of being flattened into one string that
     discards paragraph boundaries.

     A document normalizes iff every paragraph normalizes (same
     all-or-nothing rule as `normalize_input.normalize()`). If any paragraph
     fails closed, the stage fails closed to the issue #38 internal analysis
     report (`normalize_input.build_unnormalizable_report()`), never a
     partial/guessed body.

## Pointer-only pipeline-stage entry point

`run_stage()` is the Step Functions task-shaped entry point, matching the
POINTER-ONLY PAYLOAD RULE (issue #19) documented in
`infra/lambda/review_stage/handler.py`: its input event and returned dict
carry `review_id` / `owner_sub` / S3 keys / status / reason only -- never
document text. Document bytes are read and normalized-output JSON is written
via two injected callables (`fetch_docx_bytes`, `store_json`) so this stage
is fully testable offline (no live AWS/Bedrock/network -- moto/fakes only,
per this issue's Required verification) without this module taking on a
hard boto3 dependency or any infra wiring of its own; a caller (a future
Lambda handler, out of scope for this pure-Python slice) supplies real S3
reads/writes.

See: ARCHITECTURE.md -> "Input normalization (before review)",
`scripts/normalize_input.py`, `docs/output-contract.md` -> "Fail-closed
internal analysis report".
"""

from __future__ import annotations

import contextlib
import contextvars
import io
import posixpath
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Callable  # noqa: UP035

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import clause_boundaries  # noqa: E402
import normalize_input  # noqa: E402
import ooxml_util  # noqa: E402
import redline_generate  # noqa: E402

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

# The ONE OOXML part this module ever opens -- the allowlist is enforced by
# construction (every other part is simply never read), not by filtering
# already-extracted content. See module docstring.
ALLOWED_DOCUMENT_PART = "word/document.xml"


def _w(tag: str) -> str:
    return f"{{{WORD_NS}}}{tag}"


# ---------------------------------------------------------------------------
# Low-level OOXML paragraph walking
# ---------------------------------------------------------------------------


def sdt_is_placeholder(sdt_el: ET.Element) -> bool:
    """True iff `sdt_el` (a `<w:sdt>`) is currently showing its DISPLAY-ONLY
    placeholder text -- `<w:sdtPr><w:showingPlcHdr/></w:sdtPr>`, Word's own
    marker that this content control has not been filled in. This is the
    ONE shape ARCHITECTURE.md's OOXML part allowlist documents as excluded
    ("`w:sdt` with display-only content"); every other `w:sdt` -- which in
    practice is every FILLED-IN content control -- is a transparent wrapper,
    same as `w:hyperlink`/`w:moveTo` (issue #94).

    This carve-out is EXTRACTION-ONLY and must stay that way.
    `redline_block_apply._accepted_text_runs` deliberately does NOT apply
    it, because that walk mirrors `docx_editor.xml_editor.build_text_map`,
    which collects a placeholder's runs like any others -- and it is that
    mirror, not agreement with this module, that makes an offset mean the
    same span to the library that actually writes the tracked change. The
    consequence is recorded there and in ARCHITECTURE.md: a paragraph that
    carries an unfilled control does not resolve, so edits touching it fail
    closed per-edit (`paragraph_not_resolved`) instead of landing on the
    wrong span. Public (no leading underscore) so that reader can find the
    one definition of the flag from either side."""
    sdt_pr = sdt_el.find(_w("sdtPr"))
    if sdt_pr is None:
        return False
    return sdt_pr.find(_w("showingPlcHdr")) is not None


def _vanish_value(rpr: ET.Element | None) -> bool | None:
    """The explicit `w:vanish` setting in run properties `rpr`: True/False
    when a `<w:vanish>` is present (`w:val` "0"/"false"/"off" turns it
    off), None when nothing is said and the value is inherited."""
    if rpr is None:
        return None
    vanish = rpr.find(_w("vanish"))
    if vanish is None:
        return None
    val = vanish.get(_w("val"))
    if val is None:
        return True
    return val.lower() not in ("0", "false", "off")


class VanishStyles:
    """Effective `w:vanish` resolution over a package's styles part (W7-3).

    Word hides a run whose EFFECTIVE `vanish` is on, and the effective value
    is the most specific one stated: the run's direct formatting, then its
    character style (`w:rStyle`, following `w:basedOn`), then its paragraph's
    style (`w:pStyle`, or the default paragraph style when none is named,
    following `w:basedOn`), then `w:docDefaults/w:rPrDefault`. Before W7-3
    only DIRECT `w:vanish` was read, so text hidden by a style reached the
    model while staying invisible to the attorney -- and was missed by the
    injection scan too.

    Only `w:vanish` is read from the styles part: no style NAME, no other
    property and no text. Public because `document_injection_scan` resolves
    the same flag through the same object. A `basedOn` cycle or a dangling
    style id ends the chain as "not stated"."""

    def __init__(self, styles_root: ET.Element | None) -> None:
        self._styles: dict[str, tuple[str | None, bool | None]] = {}
        self.default_paragraph_style: str | None = None
        self.doc_default: bool | None = None
        if styles_root is None:
            return
        self.doc_default = _vanish_value(
            styles_root.find(f"{_w('docDefaults')}/{_w('rPrDefault')}/{_w('rPr')}")
        )
        for style in styles_root.findall(_w("style")):
            style_id = style.get(_w("styleId"))
            if not style_id:
                continue
            based_on_el = style.find(_w("basedOn"))
            based_on = based_on_el.get(_w("val")) if based_on_el is not None else None
            self._styles[style_id] = (based_on, _vanish_value(style.find(_w("rPr"))))
            if style.get(_w("type")) == "paragraph" and (
                style.get(_w("default")) or ""
            ).lower() in ("1", "true", "on"):
                self.default_paragraph_style = style_id

    @classmethod
    def from_package(cls, zf: zipfile.ZipFile) -> VanishStyles:
        """The styles part the main document's relationships name -- not a
        fixed path, so a package that keeps its styles somewhere other than
        `word/styles.xml` cannot hide text from this resolver while Word
        applies it -- falling back to `word/styles.xml`. No styles part, or
        one that does not parse, resolves every inherited value to "not
        stated" (the pre-W7-3 behaviour) rather than failing extraction;
        the hostile-file gauntlet owns refusing a malformed package."""
        names = set(zf.namelist())
        part = _styles_part_name(zf, names)
        if part is None:
            return cls(None)
        try:
            return cls(ET.fromstring(zf.read(part)))  # noqa: S314 - gauntlet-hardened upload
        except ET.ParseError:
            return cls(None)

    def _chain(self, style_id: str | None) -> bool | None:
        seen: set[str] = set()
        while style_id and style_id not in seen:
            seen.add(style_id)
            entry = self._styles.get(style_id)
            if entry is None:
                return None
            based_on, value = entry
            if value is not None:
                return value
            style_id = based_on
        return None

    def inherited_vanish(self, run_style: str | None, paragraph_style: str | None) -> bool:
        for value in (
            self._chain(run_style),
            self._chain(paragraph_style or self.default_paragraph_style),
            self.doc_default,
        ):
            if value is not None:
                return value
        return False


_STYLES_REL_SUFFIX = "/relationships/styles"
_DOCUMENT_RELS_PART = "word/_rels/document.xml.rels"


def _styles_part_name(zf: zipfile.ZipFile, names: set[str]) -> str | None:
    if _DOCUMENT_RELS_PART in names:
        try:
            rels = ET.fromstring(zf.read(_DOCUMENT_RELS_PART))  # noqa: S314 - gauntlet-hardened upload
        except ET.ParseError:
            rels = None
        if rels is not None:
            for rel in rels:
                if not (rel.get("Type") or "").endswith(_STYLES_REL_SUFFIX):
                    continue
                if (rel.get("TargetMode") or "").lower() == "external":
                    continue
                target = rel.get("Target") or ""
                resolved = (
                    target.lstrip("/")
                    if target.startswith("/")
                    else posixpath.normpath(posixpath.join("word", target))
                )
                if resolved in names:
                    return resolved
    return "word/styles.xml" if "word/styles.xml" in names else None


#: `(styles, paragraph_style_id)` for the walk in progress (W7-3). Set for a
#: whole extraction by `extract_document_paragraphs` / `scan_paragraphs`
#: and per paragraph by `_paragraph_style_scope`; the default -- no styles
#: -- is the pre-W7-3 direct-formatting-only reading, which is what a
#: caller that hands `_build_paragraph_record` a bare `<w:p>` gets.
_VANISH_CONTEXT: contextvars.ContextVar[tuple[VanishStyles | None, str | None]] = (
    contextvars.ContextVar("extraction_vanish_context", default=(None, None))
)


def _paragraph_style_raw(p_el: ET.Element) -> str | None:
    ppr = p_el.find(_w("pPr"))
    pstyle = ppr.find(_w("pStyle")) if ppr is not None else None
    return pstyle.get(_w("val")) if pstyle is not None else None


@contextlib.contextmanager
def _paragraph_style_scope(p_el: ET.Element) -> Iterator[None]:
    styles, _ = _VANISH_CONTEXT.get()
    token = _VANISH_CONTEXT.set((styles, _paragraph_style_raw(p_el)))
    try:
        yield
    finally:
        _VANISH_CONTEXT.reset(token)


@contextlib.contextmanager
def _styles_scope(styles: VanishStyles) -> Iterator[None]:
    token = _VANISH_CONTEXT.set((styles, None))
    try:
        yield
    finally:
        _VANISH_CONTEXT.reset(token)


def _run_is_hidden(run_el: ET.Element) -> bool:
    """True if this run's EFFECTIVE `w:vanish` is on (hidden text): its own
    `<w:rPr><w:vanish/>` when it says anything, otherwise what its character
    style, paragraph style and the document defaults say (W7-3, see
    `VanishStyles`)."""
    rpr = run_el.find(_w("rPr"))
    direct = _vanish_value(rpr)
    if direct is not None:
        return direct
    styles, paragraph_style = _VANISH_CONTEXT.get()
    if styles is None:
        return False
    rstyle_el = rpr.find(_w("rStyle")) if rpr is not None else None
    run_style = rstyle_el.get(_w("val")) if rstyle_el is not None else None
    return styles.inherited_vanish(run_style, paragraph_style)


#: The two tracked PARAGRAPH-MARK revisions (issue #113), keyed by the tag
#: Word writes inside `<w:pPr><w:rPr>`, mapped to the `operation` value
#: `scripts/normalize_input.py::_normalize_paragraph` dispatches on. A
#: `<w:ins>`/`<w:del>` there does NOT wrap run content -- it marks the
#: paragraph MARK (the pilcrow) itself as inserted or deleted, which is how
#: Word records "split this paragraph in two" / "merge this paragraph with
#: the next one".
_PARAGRAPH_MARK_OPERATIONS = {_w("del"): "deleted", _w("ins"): "inserted"}


def _paragraph_mark_revisions(p_el: ET.Element) -> list[dict[str, Any]]:
    """Every pending tracked PARAGRAPH-MARK revision on `p_el`, as
    `{"type": "paragraph_mark", "status", "operation", "author"}` records
    (issue #113).

    Word records a proposed paragraph MERGE as `<w:pPr><w:rPr><w:del/>
    </w:rPr></w:pPr>` (the paragraph mark is struck, so this `<w:p>` runs
    on into the next one) and a proposed SPLIT as the same shape with
    `<w:ins/>`. Neither wraps any run, so `_walk_content` -- which walks
    only `list(p_el)`'s run-level content and never descends into `w:pPr`
    at all -- produces no cluster for it and neither text stream changes.
    Before this issue that meant the proposal reached the attorney NOWHERE:
    no cluster, no note, and `_splice_accept_all` stripped the marker in
    byte space (tallied indistinguishably as a plain `del`/`ins`) without
    ever merging or splitting the `<w:p>` siblings it named. A revision
    accepted with no disclosure at all is exactly what ARCHITECTURE.md's
    accept-all contract ("never silent") forbids.

    These records are therefore DISCLOSURE-ONLY: `_normalize_paragraph`
    turns each into a normalization note and changes no text, because the
    semantics still are not applied on either side (see
    `_splice_accept_all`'s and `materialize_accept_all_with_report`'s KNOWN
    LIMITATION sections). Status is always `"unresolved"` for the same
    reason every other revision this extractor emits is: markup still
    present in a real `.docx` is by definition pending.

    Only DIRECT `<w:ins>`/`<w:del>` children of the paragraph mark's own
    `<w:rPr>` count. A `w:rPrChange` sitting beside them is an ordinary
    tracked FORMATTING change to the pilcrow, already accepted and disclosed
    by `PROPERTY_CHANGE_TAGS`, and is deliberately not re-reported here.
    """
    ppr = p_el.find(_w("pPr"))
    if ppr is None:
        return []
    rpr = ppr.find(_w("rPr"))
    if rpr is None:
        return []
    records: list[dict[str, Any]] = []
    for child in rpr:
        operation = _PARAGRAPH_MARK_OPERATIONS.get(child.tag)
        if operation is None:
            continue
        records.append(
            {
                "type": "paragraph_mark",
                "status": "unresolved",
                "operation": operation,
                "author": child.get(_w("author")) or "unknown",
            }
        )
    return records


class _ParaBuilder:
    """Accumulates a single logical paragraph's dual text streams (pre-edit
    "original" vs. accept-all "resulting"), pending-tracked-change clusters,
    and comment/hidden-text/field signals, while `_walk_content` walks its
    OOXML children in document order."""

    def __init__(self) -> None:
        self.original_parts: list[str] = []
        self.resulting_parts: list[str] = []
        # The accept-all text again, but each run read as it was before issue
        # #97: its `w:t` text, then one `\t` per `w:tab`, and nothing for a
        # `w:br`/`w:cr`/`w:noBreakHyphen`/`w:sym`. Appended exactly where
        # `resulting_parts` is, so it is the same accept-all view run for run.
        # Only `clause_boundaries` reads it -- see `_build_paragraph_record`.
        self.boundary_parts: list[str] = []
        self.clusters: list[dict[str, Any]] = []
        self._current_cluster: dict[str, Any] | None = None
        self.has_hidden_text = False
        self.has_comment = False
        self.fields: list[dict[str, str]] = []
        # Text-bearing elements `_walk_content` met but does not recognise
        # (issue W7-1). Counted, never read: see `_count_unrecognised`.
        self.unrecognised_markup = 0
        # `(text, hidden)` per text-bearing run of the ACCEPT-ALL view, in
        # document order, hidden runs included and flagged (W7-3). Read only
        # by `scan_paragraphs`, for the injection scan.
        self.scan_runs: list[tuple[str, bool]] = []

    def _close_cluster(self) -> None:
        if self._current_cluster is not None:
            self.clusters.append(self._current_cluster)
            self._current_cluster = None

    def _ensure_cluster(self, author: str | None, inside_field_code: bool) -> None:
        # A cluster is a maximal run of CONTIGUOUS w:ins/w:del elements from
        # ONE author -- any intervening plain run (add_plain), hidden run
        # (add_hidden), or a DIFFERENT author's revision closes it and opens
        # a new one. Two different authors editing back-to-back with no
        # intervening plain text must still surface as two distinct
        # clusters, not silently merge into the first author seen -- this is
        # what lets `normalize_input.py`'s disclosure note report an
        # accurate cluster/author count for the multi-cluster/multi-author
        # accept-all case (issue #563), even though neither more than one
        # cluster nor a cluster inside a field code (issue #530) gates
        # normalization on its own any more.
        if (
            self._current_cluster is not None
            and author is not None
            and self._current_cluster.get("author") is not None
            and self._current_cluster.get("author") != author
        ):
            self._close_cluster()
        if self._current_cluster is None:
            self._current_cluster = {
                "author": author,
                "inside_field_code": inside_field_code,
            }
        else:
            if author and not self._current_cluster.get("author"):
                self._current_cluster["author"] = author
            if inside_field_code:
                self._current_cluster["inside_field_code"] = True

    def add_plain(self, text: str, boundary_text: str) -> None:
        self._close_cluster()
        self.original_parts.append(text)
        self.resulting_parts.append(text)
        self.boundary_parts.append(boundary_text)

    def add_ins(
        self, text: str, boundary_text: str, author: str | None, inside_field_code: bool
    ) -> None:
        self._ensure_cluster(author, inside_field_code)
        self.resulting_parts.append(text)
        self.boundary_parts.append(boundary_text)

    def add_del(self, text: str, author: str | None, inside_field_code: bool) -> None:
        self._ensure_cluster(author, inside_field_code)
        self.original_parts.append(text)

    def add_hidden(self) -> None:
        self._close_cluster()
        self.has_hidden_text = True

    def finish(self) -> None:
        self._close_cluster()


def sym_char(char_attr: str | None) -> str:
    """`<w:sym w:char="F0E0"/>` -- the literal character at that hex
    codepoint, best-effort. Anything this cannot turn into one ordinary
    character falls back to a single space (issue #97's documented
    fallback) rather than vanishing the way the element did before this
    fix, so the run's neighbours never fuse.

    `w:char` is the ONLY channel by which an arbitrary codepoint can reach
    the extracted text: `w:t`/`w:delText` content is parsed XML, so the
    parser has already refused C0 control characters and lone surrogates
    there. This attribute has had no such filter, so the fallback below is
    a fail-closed one, not decoration -- a malformed or hostile value must
    not raise here, and must not hand downstream (JSON payloads, the
    prompt, the block transcript, the stored review row) a string that
    cannot be UTF-8 encoded or that smuggles in a `\\n`/NUL. Hence:

      - a missing, non-hex, negative or out-of-range `w:char` -> a space;
      - a surrogate (category `Cs`) -> a space; `"\\ud800".encode()` raises
        `UnicodeEncodeError`, which downstream would surface as a bare 500;
      - a control character (category `Cc`) -> a space; a `w:char="000A"`
        would otherwise inject a line break that no `w:br` put there, and
        newlines are load-bearing (the paragraph-boundary rule).

    Everything else is kept verbatim, Word's Symbol-font private-use range
    (F020-F0FF, e.g. F0E0) included: it is what the document actually
    carries, and the extractor's job is to report the document.

    PUBLIC because `redline_block_apply._extractor_view_runs` rebuilds this
    same accepted-view text over the live `<w:p>` it is about to write
    into, and the two must not be free to disagree about one character (see
    that module's `_resolve_physical_paragraphs`)."""
    if not char_attr:
        return " "
    try:
        code = int(char_attr, 16)
    except ValueError:
        return " "
    try:
        char = chr(code)
    except (ValueError, OverflowError):
        return " "
    if unicodedata.category(char) in ("Cc", "Cs"):
        return " "
    if char == normalize_input.SOFT_HYPHEN:
        # W7-2: an optional break point, never a visible character -- the
        # same disposition as a `<w:softHyphen/>` element and as U+00AD
        # inside `<w:t>` (`_strip_soft_hyphens`). Decided HERE, the one
        # place the writer shares, so the two cannot disagree about it.
        return ""
    return char


def _strip_soft_hyphens(text: str) -> str:
    """`text` with every U+00AD SOFT HYPHEN removed (W7-2). Word writes
    them into ordinary paper as optional break points, so they are stripped
    -- never refused (`normalize_input.SOFT_HYPHEN`) and never passed to
    the model, where one could split a trigger phrase past the injection
    scan. `redline_block_apply._extractor_view_runs` deliberately does NOT
    strip them: its `<w:t>` entries count `docx_editor`'s coordinates
    character for character, so a paragraph carrying one fails its text
    guard and edits to it fail closed (`paragraph_not_resolved`) rather
    than land on a shifted span."""
    return text.replace(normalize_input.SOFT_HYPHEN, "")


def _process_run(
    run_el: ET.Element,
    builder: _ParaBuilder,
    mode: str,
    author: str | None,
    inside_field_code: bool,
) -> None:
    # Issue #97: walk this run's direct children IN DOCUMENT ORDER, exactly
    # once, so `(a)<w:tab/>Buyer pays<w:br/>Seller.` comes out
    # `"(a)\tBuyer pays\nSeller."` -- not the pre-fix `"(a)Buyer paysSeller."`
    # (every `w:tab` moved to the end of the run, `w:br`/`w:cr` dropped
    # entirely, and words on either side fused). The text-bearing tag
    # selected by `mode` (`w:delText` for a rejected/deleted run, `w:t`
    # otherwise) interleaves with the mode-independent structural children
    # below -- a `w:tab`/`w:br`/`w:cr`/`w:noBreakHyphen`/`w:softHyphen`/
    # `w:sym` inside a `<w:del>` run is still part of the ORIGINAL text a
    # rejection restores, and inside a `<w:ins>` run is still part of the
    # RESULTING text an acceptance keeps, same as the `w:t`/`w:delText`
    # content it sits beside.
    #
    # `boundary_text` is the run read for `clause_boundaries` alone (see
    # `_build_paragraph_record`): its text children and its `w:tab`s, each
    # IN DOCUMENT ORDER, and nothing for a `w:br`/`w:cr`/`w:noBreakHyphen`/
    # `w:sym` (those stay out of it exactly as they did before #97). Until
    # W7-4 every tab was appended at the END of its run here, so the
    # boundary decision depended on where Word happened to split runs -- and
    # on where the WRITER split them: a tracked change that cut
    # `(a)<w:tab/>Pay in 30 days.` after its tab moved the tab next to the
    # marker in the projected document, promoted the paragraph to a heading
    # there, and voided the whole redline (`projection_verification_failed`).
    # Tabs now sit where they occur, so any run split of the same visible
    # paragraph yields the same string; `_boundary_decision_text` applies the
    # one rule that keeps a lettered sub-clause body text. Every character it
    # carries is one `text` carries too, so whenever `text` is empty so is
    # this, and the `if not text` return below never drops any of it.
    text_tag = _w("delText") if mode == "del" else _w("t")
    parts: list[str] = []
    boundary_parts: list[str] = []
    for child in run_el:
        tag = child.tag
        if tag == text_tag:
            raw = _strip_soft_hyphens(child.text or "")
            parts.append(raw)
            boundary_parts.append(raw)
        elif tag == _w("tab"):
            parts.append("\t")
            boundary_parts.append("\t")
        elif tag == _w("br") or tag == _w("cr"):
            parts.append("\n")
        elif tag == _w("noBreakHyphen"):
            parts.append("\u2011")
        elif tag == _w("softHyphen"):
            pass  # DROP -- an optional break point, not a visible character
        elif tag == _w("sym"):
            parts.append(sym_char(child.get(_w("char"))))
    text = "".join(parts)
    boundary_text = "".join(boundary_parts)

    if _run_is_hidden(run_el):
        # STRIP: hidden text never reaches either stream, regardless of
        # content (ARCHITECTURE.md -> "Input normalization (before
        # review)"). Direct children only (the child walk above iterates
        # `run_el` itself), never `.//`, so a run's own nested
        # drawing/textbox content (if any were hostilely nested inside a
        # run) cannot leak in via this path. Hidden is EFFECTIVE `w:vanish`
        # since W7-3 -- a hiding character or paragraph style counts, see
        # `VanishStyles`. The text is kept for the injection scan's view
        # only (`scan_paragraphs`), flagged hidden.
        if mode != "del" and text:
            builder.scan_runs.append((text, True))
        builder.add_hidden()
        return

    if run_el.find(_w("commentReference")) is not None:
        # Structural signal only -- comment TEXT lives in word/comments.xml,
        # a part this module never opens. See module docstring.
        builder.has_comment = True

    if not text:
        return

    if mode != "del":
        builder.scan_runs.append((text, False))
    if mode == "plain":
        builder.add_plain(text, boundary_text)
    elif mode == "ins":
        builder.add_ins(text, boundary_text, author, inside_field_code)
    elif mode == "del":
        builder.add_del(text, author, inside_field_code)


def _process_fld_simple(fld_el: ET.Element, builder: _ParaBuilder) -> None:
    """`<w:fldSimple w:instr="...">` -- a field whose cached result is the
    element's own child content. If that content is plain (static) text,
    RESOLVE it into the visible stream plus a `field` revision note. If a
    pending tracked change lives INSIDE the result region instead (the
    counterparty is live-editing the field's displayed text), that is the
    documented `inside_field_code` ambiguity -- no `field` revision is
    emitted (there is no static result to resolve); the pending change
    bubbles up as an ordinary cluster with `inside_field_code=True`, plus
    `field_resulting_text` -- THIS field's own accept-all display text
    (issue #99), which is what the disposition note names.

    `field_resulting_text` exists because the paragraph-level
    `resulting_text` `_build_paragraph_record` stamps on every cluster is
    the WHOLE paragraph's accept-all text: the right value to fold into the
    operative draft, but a false answer to "what does the field now
    resolve to" for any field that sits inside a longer sentence. The two
    coincide only when the field IS the entire paragraph, which is why the
    difference stayed invisible for so long."""
    instr = (fld_el.get(_w("instr")) or "").strip()

    field_builder = _ParaBuilder()
    _walk_content(list(fld_el), field_builder, mode="plain", author=None, inside_field_code=True)
    field_builder.finish()

    builder.has_hidden_text = builder.has_hidden_text or field_builder.has_hidden_text
    builder.has_comment = builder.has_comment or field_builder.has_comment
    builder.unrecognised_markup += field_builder.unrecognised_markup
    builder.scan_runs.extend(field_builder.scan_runs)

    if field_builder.clusters:
        # Issue #99. `.strip()`ped to match the paragraph-level
        # `resulting_text` convention -- the field's DISPLAYED result is its
        # own literal text, and whatever spacing separates it from the
        # surrounding sentence is not part of it. Stamped on every cluster
        # the field's result region produced (two authors editing one
        # field's text back-to-back are two clusters, one field), so
        # `normalize_input._normalize_paragraph` can read it off whichever
        # cluster it is looking at.
        #
        # Text-space output is deliberately UNCHANGED here: only this new
        # key is added. `original_parts` / `resulting_parts` -- and so the
        # paragraph `text` that `clause_boundaries.is_boundary_paragraph`
        # segments on and `redline_block_apply._resolve_physical_paragraphs`
        # matches against -- are extended exactly as before.
        field_resulting_text = "".join(field_builder.resulting_parts).strip()
        for cluster in field_builder.clusters:
            cluster["field_resulting_text"] = field_resulting_text
        builder.clusters.extend(field_builder.clusters)
        builder.original_parts.extend(field_builder.original_parts)
        builder.resulting_parts.extend(field_builder.resulting_parts)
        builder.boundary_parts.extend(field_builder.boundary_parts)
        return

    # No cluster means every run in the result region was plain, so its
    # original and accept-all text are the same string, and
    # `boundary_parts` is that string's pre-#97 reading.
    result_text = "".join(field_builder.original_parts)
    if result_text:
        builder.add_plain(result_text, "".join(field_builder.boundary_parts))
    if instr:
        builder.fields.append({"field_code": f"{{ {instr} }}", "field_result": result_text})


MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"

#: Inline wrappers `_walk_content` descends into transparently: each one's
#: children are ordinary paragraph content a reader sees inline. `w:dir` /
#: `w:bdo` (bidirectional embedding and override, ECMA-376 17.3.2.8/17.3.2.3)
#: and `w:customXml` (17.5.1.3) joined `w:hyperlink`/`w:moveTo`/`w:smartTag`
#: in W7-1: skipping them dropped visible words out of the middle of a
#: sentence -- "Supplier shall <w:dir>not</w:dir> be liable" reached the
#: model as "Supplier shall  be liable". `w:customXml`'s `w:customXmlPr`
#: child holds properties, never text, so walking `list(el)` reads it as an
#: ordinary skipped element.
_TRANSPARENT_INLINE_TAGS = frozenset(
    {
        _w("hyperlink"),
        _w("moveTo"),
        _w("smartTag"),
        _w("dir"),
        _w("bdo"),
        _w("customXml"),
    }
)

#: Containers deliberately NOT descended into whose text is excluded BY
#: DESIGN (textbox/drawing payloads -- see the module docstring), so meeting
#: one carrying text is not news. Every other unrecognised element that
#: carries text is counted (`_count_unrecognised`) and disclosed.
_EXCLUDED_BY_DESIGN_TAGS = frozenset({f"{{{MC_NS}}}AlternateContent"})

_TEXT_TAGS = (_w("t"), _w("delText"))


def _carries_text(el: ET.Element) -> bool:
    """True when `el` has a `w:t`/`w:delText` descendant with any text."""
    return any(node.text for tag in _TEXT_TAGS for node in el.iter(tag))


def _is_unrecognised_text_carrier(el: ET.Element) -> bool:
    """The fail-closed half of W7-1. The walkers here are an explicit
    allowlist -- that is what keeps textbox bodies out by construction --
    but an allowlist also drops, silently, any text-bearing wrapper nobody
    has listed yet (`w:dir`/`w:bdo`/`w:customXml` were exactly that). Such an
    element is now counted instead: `extract_document_paragraphs` turns the
    count into a disclosure note and `normalize_paragraphs` marks the result
    `extraction_status: "degraded"`. The element's text still does not
    reach the model -- an unknown container could be a payload one -- but
    the attorney is told some document text was not read."""
    return el.tag not in _EXCLUDED_BY_DESIGN_TAGS and _carries_text(el)


def _walk_content(
    elements: list[ET.Element],
    builder: _ParaBuilder,
    *,
    mode: str,
    author: str | None,
    inside_field_code: bool,
) -> None:
    """Walks a fixed, explicit set of OOXML content tags. Any tag not
    explicitly handled (`w:drawing`, `mc:AlternateContent`, `w:pict`,
    bookmarks, proofing marks, ...) is skipped WITHOUT recursion -- this is
    what keeps textbox bodies and any other non-allowlisted nested content
    out of the output by construction rather than by an after-the-fact
    filter. Skipped, but since W7-1 not in silence: one that carries text
    (other than `mc:AlternateContent`, excluded by design) is counted on the
    builder and disclosed one level up (`_is_unrecognised_text_carrier`).
    `w:dir`, `w:bdo` and `w:customXml` joined the transparent set in W7-1
    (`_TRANSPARENT_INLINE_TAGS`).

    `w:hyperlink` IS on that allowlist (issue #663). It is a transparent
    wrapper around ordinary `w:r`/`w:ins`/`w:del` children that a reader
    sees as part of the sentence -- Word emits it for cross-references,
    defined-term links, and plain URLs -- so skipping it dropped visible
    words out of the middle of a clause, silently. Descending is also what
    keeps this walk in agreement with the writer side:
    `redline_block_apply._accepted_text_runs` recurses into every container
    except `w:del`/`w:moveFrom`, so hyperlink text was already addressable
    by the block-apply path while being invisible to extraction. Recursion
    carries `mode`/`author` through unchanged, so a `w:hyperlink` nested in
    a pending `w:ins`/`w:del` -- and an `ins`/`del` nested in a hyperlink --
    both land in the right stream via the existing revision handlers.

    Neither of the hyperlink's own attributes is read: `r:id` (external,
    into `word/_rels/document.xml.rels`) and `w:anchor` (internal
    cross-reference) are both ignored, and the rels part is never opened,
    so a hyperlink's TARGET can no more reach the model than image alt text
    can. Only the text a reader sees does.

    `w:moveTo` is on the allowlist for the SAME reason (issue #686), and as
    the same kind of transparent wrapper: it is a tracked MOVE's new
    location, which Word renders as ordinary visible text and
    `redline_block_apply._accepted_text_runs` reads as ordinary visible
    text. Skipping it left the block map built from the uploaded bytes --
    the one `review_spine` hands the model and proves every transcript
    against -- missing a sentence the delivered document contains. Its
    counterpart `w:moveFrom` (the move's OLD location) stays excluded from
    BOTH streams, matching the writer's walk, which skips exactly `w:del`
    and `w:moveFrom`. The four range markers (`w:moveFromRangeStart` and
    friends) are empty and fall through to the generic skip.

    `w:moveFrom` is deliberately NOT routed into `del` mode, which is the
    obvious reading of "moveFrom is removed text" and is a trap (issue
    #686): `del` mode puts text in the pre-edit stream only, which
    manufactures a pending tracked-change record whose `resulting_text` is
    empty for any paragraph moved away WHOLE -- the shape Word writes when a
    clause is dragged elsewhere -- and the text would then be reported as
    DELETED (issue #93) at its old location while also appearing at its new
    one. A move is not a proposal about what a clause should SAY: the text
    is present in the document either way, at its new location, so both move
    halves are resolved here rather than surfaced as a pending revision.
    The disposition is not silent -- `accepted_revision_disclosure` names
    the `moveFrom`/`moveTo` counts the materializer accepted (issue #685).
    An ordinary `w:del` covering a whole paragraph is a different shape:
    since issue #93 it normalizes as a whole-paragraph DELETION (the
    paragraph is dropped from the operative draft, with the disposition
    recorded in a normalization note) rather than failing the upload closed
    as a malformed record -- deleted text leaves the document, moved text
    does not, and the two must not be reported the same way.

    `w:sdt` (an inline content control) and `w:smartTag` are on the
    allowlist for issue #94, and for the same reason as `w:hyperlink`: both
    are transparent wrappers Word renders as ordinary visible text -- a
    content control around a filled-in party name, date, or address; a
    smart tag around auto-detected text like a date or address -- not a
    security boundary. Dropping them silently produced exactly the
    `w:hyperlink` bug again: "This Agreement is between  and Buyer." with
    the party name gone from the middle of the sentence, or "Pay ." with a
    date gone entirely. `w:smartTag`'s children are ordinary paragraph
    content directly (no separate content wrapper), so it recurses on
    `list(el)` the same way `w:hyperlink` does.

    `w:sdt` is different: its actual content lives one level down, in a
    `<w:sdtContent>` child (`<w:sdtPr>`, the sibling that carries the
    control's properties, holds no reader-visible text and is never
    descended into). And unlike `w:hyperlink`, `w:sdt` has a genuine
    excluded shape: a content control currently showing its DISPLAY-ONLY
    placeholder text -- `<w:sdtPr><w:showingPlcHdr/></w:sdtPr>`, Word's own
    marker that nobody has filled this control in -- is guidance copy
    ("Click here to enter a date"), never text a reader would take as part
    of the agreement, and ARCHITECTURE.md's OOXML part allowlist has always
    scoped the exclusion to exactly that shape ("`w:sdt` with display-only
    content"). `sdt_is_placeholder` above is the one place that flag is
    read; every other `w:sdt` -- which in practice is every FILLED-IN
    content control, the overwhelming majority in a real negotiated
    document -- recurses into its `w:sdtContent` like any other transparent
    wrapper.

    For a FILLED-IN control that makes this walk and
    `redline_block_apply._accepted_text_runs` (the writer's "what does a
    reader see" walk, which has always recursed into `w:sdtContent`) agree
    where before only the writer saw the text -- which is the whole point:
    an edit anchored against clean text the writer cannot find is dropped
    to `paragraph_not_resolved`. For a PLACEHOLDER the two deliberately
    disagree, and `_accepted_text_runs`'s docstring holds the reason: it
    mirrors `docx_editor.xml_editor.build_text_map`, which keeps a
    placeholder's runs, and that mirror is what makes an offset mean the
    same span to the library that writes. So a paragraph carrying an
    unfilled control resolves nowhere and its edits fail closed one at a
    time -- a narrow, recorded limitation (ARCHITECTURE.md's OOXML part
    allowlist) rather than a tracked change written into an empty control.
    """
    for el in elements:
        tag = el.tag
        if tag == _w("r"):
            _process_run(el, builder, mode, author, inside_field_code)
        elif tag in _TRANSPARENT_INLINE_TAGS:
            _walk_content(
                list(el), builder, mode=mode, author=author, inside_field_code=inside_field_code
            )
        elif tag == _w("sdt"):
            if not sdt_is_placeholder(el):
                content_el = el.find(_w("sdtContent"))
                if content_el is not None:
                    _walk_content(
                        list(content_el),
                        builder,
                        mode=mode,
                        author=author,
                        inside_field_code=inside_field_code,
                    )
            # A true placeholder (`w:sdtPr/w:showingPlcHdr`) is
            # display-only guidance text -- excluded, matching
            # ARCHITECTURE.md's OOXML part allowlist. Falls through to
            # nothing further to do; the loop moves to the next element.
        elif tag == _w("ins"):
            ins_author = el.get(_w("author")) or author
            _walk_content(
                list(el),
                builder,
                mode="ins",
                author=ins_author,
                inside_field_code=inside_field_code,
            )
        elif tag == _w("del"):
            del_author = el.get(_w("author")) or author
            _walk_content(
                list(el),
                builder,
                mode="del",
                author=del_author,
                inside_field_code=inside_field_code,
            )
        elif tag == _w("moveFrom"):
            # EXPLICIT (issue #686), not left to the generic skip below: the
            # move's old location is excluded from BOTH streams, exactly as
            # `redline_block_apply._accepted_text_runs` excludes it. See this
            # function's docstring for why `del` mode would be wrong here.
            continue
        elif tag == _w("fldSimple"):
            _process_fld_simple(el, builder)
        elif _is_unrecognised_text_carrier(el):
            # W7-1: never a silent `continue` for text we do not read.
            builder.unrecognised_markup += 1


def _build_paragraph_record(p_el: ET.Element) -> dict[str, Any]:
    """Extracts one raw `<w:p>` into `{"text", "revisions"}` (no `heading`
    key -- heading-vs-body grouping happens one level up, in
    `extract_document_paragraphs`, the same convention
    the retired standard-form docx loader used for the
    canonical standard form)."""
    builder = _ParaBuilder()
    with _paragraph_style_scope(p_el):
        _walk_content(list(p_el), builder, mode="plain", author=None, inside_field_code=False)
    builder.finish()

    original_text = "".join(builder.original_parts).strip()
    resulting_text = "".join(builder.resulting_parts).strip()

    revisions: list[dict[str, Any]] = []
    for cluster in builder.clusters:
        entry: dict[str, Any] = {
            "type": "tracked_change",
            # Any w:ins/w:del still present in a real .docx is, by
            # definition, PENDING -- accepting a change strips the markup
            # entirely (see scripts/normalize_input.py's module docstring,
            # issue #199). This extractor therefore never emits
            # status="accepted"; that status exists in normalize_input.py's
            # schema for completeness / other callers only.
            "status": "unresolved",
            "author": cluster.get("author") or "unknown",
            "original_text": original_text,
            "resulting_text": resulting_text,
        }
        if cluster.get("inside_field_code"):
            entry["inside_field_code"] = True
            # Issue #99. THIS field's own resolved display text, as distinct
            # from the paragraph-level `resulting_text` stamped above. Every
            # `inside_field_code` cluster originates in `_process_fld_simple`
            # (the `inside_field_code=True` walk happens nowhere else), so in
            # practice the key is always present here; the membership test
            # keeps the record shape honest rather than inventing an empty
            # field result for a cluster that never carried one.
            if "field_resulting_text" in cluster:
                entry["field_resulting_text"] = cluster["field_resulting_text"]
        revisions.append(entry)

    if builder.has_comment:
        revisions.append({"type": "comment", "status": "open"})
    if builder.has_hidden_text:
        revisions.append({"type": "hidden_text", "status": "n/a"})
    for field in builder.fields:
        revisions.append({"type": "field", "status": "n/a", **field})
    # Issue #113. A tracked paragraph-mark insertion/deletion lives in
    # `<w:pPr><w:rPr>`, which `_walk_content` never visits, so it
    # contributes to NEITHER text stream above -- only to this list, and
    # only so `_normalize_paragraph` can disclose it. See
    # `_paragraph_mark_revisions`.
    revisions.extend(_paragraph_mark_revisions(p_el))

    record: dict[str, Any] = {
        "text": original_text,
        "resulting_text": resulting_text,
        # Issue #97 / W7-4. `resulting_text` without the
        # `w:br`/`w:cr`/`w:noBreakHyphen`/`w:sym` characters #97 started
        # reading (so correcting the text the model reads moved no clause
        # boundary -- `clause_boundaries`' module docstring lists what judging
        # the corrected text would have gained and lost), tabs in place, and
        # passed through `_boundary_decision_text`. It is what
        # `extract_document_paragraphs` hands `clause_boundaries`. An
        # internal key: it reaches no block, prompt, note or review row.
        "boundary_text": _boundary_decision_text("".join(builder.boundary_parts).strip()),
        "revisions": revisions,
    }
    if builder.unrecognised_markup:
        # W7-1. Additive and absent whenever zero, so every record shape a
        # caller already compares stays byte-identical.
        record["unrecognised_markup"] = builder.unrecognised_markup
    return record


#: A manually-lettered sub-clause lead-in -- `(a)` -- followed by whitespace
#: that contains at least one TAB. See `_boundary_decision_text`.
_LETTERED_TAB_LEAD_IN_RE = re.compile(r"^(\([a-z]\))[ \t]*\t[ \t]*")


def _boundary_decision_text(boundary_text: str) -> str:
    """The text `clause_boundaries` decides a paragraph's boundary on (W7-4).

    `boundary_text` carries each `w:tab` where it occurs, so the decision no
    longer depends on how runs were split. That alone would flip one shape
    the suite pins as body text (issue #97, `test_short_tab_separated_sub_
    clauses_stay_body_text`): a SHORT manually-lettered sub-clause
    `(a)<tab>Buyer shall pay ...` would match `LETTERED_LEAD_IN_RE` and be
    lifted into a heading, leaving its block with no reviewable text and
    nothing to redline. Before W7-4 that shape stayed body text only when
    the tab shared a run with the sentence after it, and became a heading
    whenever the tab sat at the end of the marker's run -- including when
    the writer itself split it there.

    So one rule, stated for the visible text rather than the run layout: a
    lettered marker followed by a TAB is a sub-clause, never a lead-in, and
    the tab is dropped from the decision text (`(a)Buyer shall pay ...`,
    exactly the string a one-run paragraph produced before). A lettered
    marker followed by an ordinary SPACE, and every NUMBERED marker however
    it is separated (`1.<tab>Definitions`, issue #97 round 1's pinned
    heading shape), decide exactly as before."""
    return _LETTERED_TAB_LEAD_IN_RE.sub(r"\1", boundary_text, count=1)


def _iter_sdt_transparent_children(
    container: ET.Element, tag: str, unrecognised: list[int] | None = None
):
    """Yields every direct `tag` child of `container`, descending
    transparently through a non-placeholder `<w:sdt>` wrapper in between
    (issue #94).

    Word puts content controls at the ROW and CELL levels of a table too,
    not only around runs and paragraphs: a repeating-section control emits
    `<w:tbl><w:sdt><w:sdtContent><w:tr>`, and a table/cell control emits
    `<w:tr><w:sdt><w:sdtContent><w:tc>`. A walk that reads only direct
    `w:tr`/`w:tc` children drops every paragraph inside such a control,
    silently -- the same "a controlled clause never reaches the model"
    failure this issue closed at the inline and block levels, one container
    up. A TRUE placeholder (`sdt_is_placeholder`) is skipped WITHOUT
    recursion here exactly as it is everywhere else, and any other wrapper
    tag is still skipped without recursion, so this stays the explicit
    allowlist `_walk_content`'s docstring describes rather than a generic
    "recurse into everything" walk.

    `w:customXml` is transparent at these levels too (W7-1): ECMA-376 lets a
    custom-XML element wrap a row (`w:tbl`->`w:customXml`->`w:tr`) or a cell
    (`w:tr`->`w:customXml`->`w:tc`), exactly like a content control. Any
    OTHER child carrying text is counted into `unrecognised` (see
    `_is_unrecognised_text_carrier`) rather than skipped in silence."""
    for child in container:
        if child.tag == tag:
            yield child
        elif child.tag == _w("sdt"):
            if sdt_is_placeholder(child):
                continue
            content_el = child.find(_w("sdtContent"))
            if content_el is not None:
                yield from _iter_sdt_transparent_children(content_el, tag, unrecognised)
        elif child.tag == _w("customXml"):
            yield from _iter_sdt_transparent_children(child, tag, unrecognised)
        elif unrecognised is not None and _is_unrecognised_text_carrier(child):
            unrecognised.append(1)


def _iter_table_paragraphs(tbl_el: ET.Element, unrecognised: list[int] | None = None):
    """Yields every `<w:p>` inside table `tbl_el` in document order, row by
    row and cell by cell -- through row- and cell-level content controls
    transparently, see `_iter_sdt_transparent_children`."""
    for tr in _iter_sdt_transparent_children(tbl_el, _w("tr"), unrecognised):
        for tc in _iter_sdt_transparent_children(tr, _w("tc"), unrecognised):
            yield from _iter_body_paragraphs(tc, unrecognised)


def _iter_body_paragraphs(container: ET.Element, unrecognised: list[int] | None = None):
    """Yields `<w:p>` elements in document order, descending into tables
    (and tables nested within tables) -- both explicitly "Allowed" per the
    ARCHITECTURE.md OOXML part-allowlist table -- and into a BLOCK-LEVEL
    `w:sdt` (a content control wrapping whole paragraphs, e.g. a "controlled
    clause"), transparently, unless it is a true placeholder
    (`sdt_is_placeholder`, issue #94 -- see `_walk_content`'s docstring for
    the full rationale, which applies identically here one level up: a
    block-level control the counterparty or a template actually filled in
    is ordinary visible clause text, not a payload container, and dropping
    it removed the controlled paragraph from the review entirely). A
    content control at a table's ROW or CELL level is handled one level
    down, in `_iter_table_paragraphs`/`_iter_sdt_transparent_children`, so
    `w:sdt` is transparent at every level this walker reaches, and so is a
    block-level `w:customXml` (W7-1). Any other container tag
    (`w:drawing`, `mc:AlternateContent`, `w:sectPr`, bookmarks, ...) is
    skipped without recursion -- see `_walk_content`'s docstring for the
    same construction-not-filter allowlist rationale -- and one that
    carries text is counted into `unrecognised` for disclosure."""
    for child in container:
        if child.tag == _w("p"):
            yield child
        elif child.tag == _w("tbl"):
            yield from _iter_table_paragraphs(child, unrecognised)
        elif child.tag == _w("sdt"):
            if not sdt_is_placeholder(child):
                content_el = child.find(_w("sdtContent"))
                if content_el is not None:
                    yield from _iter_body_paragraphs(content_el, unrecognised)
        elif child.tag == _w("customXml"):
            # W7-1: a BLOCK-level custom-XML element wraps whole paragraphs
            # (and tables) directly -- no content child like `w:sdtContent`
            # -- and is as transparent as a filled-in content control. Its
            # `w:customXmlPr` child carries no text and falls through below.
            yield from _iter_body_paragraphs(child, unrecognised)
        elif unrecognised is not None and _is_unrecognised_text_carrier(child):
            # W7-1: counted and disclosed, never skipped in silence.
            unrecognised.append(1)


# ---------------------------------------------------------------------------
# Complex fields (issue #114)
#
# `<w:fldSimple>` -- handled above by `_process_fld_simple` -- is only ONE of
# the two ways OOXML writes a field. The other is the COMPLEX field: a run
# carrying `<w:fldChar w:fldCharType="begin"/>`, then one or more
# `<w:instrText>` runs holding the field CODE, then `separate`, then the
# cached RESULT, then `end`. Unlike `w:fldSimple` the whole construction is
# flat sibling runs, so a complex field routinely spans many `<w:p>`s.
#
# For most field codes (`REF`, `PAGEREF`, `PAGE`, `DATE`, `STYLEREF`, ...)
# the cached result is a word or two inside a sentence, and it is already
# handled correctly by doing nothing special: the result region is ordinary
# `<w:t>` runs, so `_walk_content` folds it into the visible stream inline
# exactly as `_process_fld_simple` resolves a simple field's result, while
# `<w:instrText>` (a different tag from `<w:t>`) never reaches either stream.
#
# A `TOC`/`INDEX` field is the shape that needs a rule. Its cached result is
# not a phrase inside a clause -- it is a BLOCK of body-shaped paragraphs,
# one per heading, each of which is Word's own generated copy of a heading
# the document already contains further down ("1. Definitions<tab>2"). Read
# as body, every one of those lines is a clause boundary by
# `clause_boundaries`' own rules, so each opened an empty logical paragraph
# named like the real clause and consumed a `block_id` ahead of it: the model
# was shown N empty "clauses", the block map's count was wrong for any
# long-form agreement, and `delete_block` on one of those ids would have
# written `[Intentionally omitted.]` into the table of contents.
# ---------------------------------------------------------------------------


#: Complex-field codes whose cached RESULT is a generated block of
#: body-shaped paragraphs rather than clause text, and is therefore omitted
#: from extraction entirely (issue #114). Deliberately a tiny, explicit set,
#: in the same narrow-by-construction spirit as `_walk_content`'s tag
#: allowlist: every OTHER field code keeps its result inline, which is both
#: the pre-existing behavior and the one that cannot silently drop clause
#: text.
OMITTED_FIELD_RESULT_CODES = frozenset({"TOC", "INDEX"})

#: Transparent wrappers `_iter_field_events` descends through to find field
#: characters and visible text -- the set `_walk_content` descends into the
#: ACCEPT-ALL (`resulting_text`) stream through. `w:del` and `w:moveFrom`
#: are deliberately NOT in it: their content never reaches the accept-all
#: stream, and `materialize_accept_all` deletes both subtrees outright, so
#: a field character inside either exists in the raw upload but not in the
#: materialized bytes (see `_partition_field_result_paragraphs`, "Read the
#: ACCEPT-ALL view only"). `w:sdt` is handled separately because its
#: content sits one level down in `<w:sdtContent>`. Keeping the two walks in
#: agreement is what makes "this paragraph's visible text is entirely field
#: result" mean the same thing here as "this paragraph's operative text"
#: means there.
_FIELD_EVENT_TRANSPARENT_TAGS = _TRANSPARENT_INLINE_TAGS | frozenset({_w("ins"), _w("fldSimple")})


def _field_code_name(instr: str) -> str:
    """The field CODE word of an accumulated `<w:instrText>` string, upper-
    cased -- `' TOC \\o "1-3" \\h \\z \\u '` -> `'TOC'`. Empty when the field
    carries no instruction text at all (a field whose code was never
    written, which then matches no entry in `OMITTED_FIELD_RESULT_CODES`
    and so keeps its result inline)."""
    stripped = instr.strip()
    if not stripped:
        return ""
    return stripped.split()[0].upper()


def _field_code_target(instr: str) -> str:
    """The first ARGUMENT of a field code -- `' PAGEREF _Toc1 \\h '` ->
    `'_Toc1'` -- or `""` when there is none. Used only for `PAGEREF`, whose
    argument is the bookmark a generated TOC entry's page number points at."""
    parts = instr.split()
    return parts[1] if len(parts) > 1 else ""


#: A generated listing's page-number tail: a tab (a TOC entry,
#: "1. Definitions<tab>2") or a comma (an INDEX entry, "Confidentiality, 4")
#: followed by page numbers. One of the `_paragraph_is_entry_shaped` signals.
_PAGE_NUMBER_TAIL_RE = re.compile(r"(?:\t|,[ \t]*)[\d \t,\-\u2013]*\d\s*$")

#: Paragraph style ids Word gives a generated listing's own lines (`TOC1`
#: .. `TOC9`, `TOCHeading`, `Index1` .. `Index9`, `IndexHeading`),
#: compared case-insensitively by prefix.
_GENERATED_LISTING_STYLE_PREFIXES = ("toc", "index")


def _paragraph_style_id(p_el: ET.Element) -> str:
    ppr = p_el.find(_w("pPr"))
    if ppr is None:
        return ""
    pstyle = ppr.find(_w("pStyle"))
    if pstyle is None:
        return ""
    return (pstyle.get(_w("val")) or "").strip().lower()


def _paragraph_is_real_heading(p_el: ET.Element) -> bool:
    """A Heading-styled paragraph, or one carrying an assigned outline level
    -- `clause_boundaries`' tier-1 / outline signals, the ones Word's own
    TOC is GENERATED FROM. A generated entry is styled `TOC1`..`TOC9` and
    carries neither, so one of these inside an omitted region proves the
    region ran past the listing into the agreement itself."""
    signals = clause_boundaries.ooxml_paragraph_signals(p_el)
    style = (signals.get("style_name") or "").strip().lower()
    if style.startswith("heading"):
        return True
    outline = signals.get("outline_level")
    return outline is not None and 0 <= outline < 9


def _iter_field_events(elements: list[ET.Element]) -> Iterator[tuple[str, str]]:
    """Yields `(kind, payload)` for one paragraph's run-level content in
    document order, ACCEPT-ALL view only, where `kind` is `"begin"` /
    `"separate"` / `"end"` (a `<w:fldChar>`), `"instr"` (an
    `<w:instrText>`'s text), or `"text"` (a run's VISIBLE text -- `<w:t>`
    or a `<w:tab/>`).

    Descends through exactly the transparent wrappers `_walk_content`
    descends for the accept-all (`resulting_text`) stream
    (`_FIELD_EVENT_TRANSPARENT_TAGS` plus a non-placeholder `<w:sdt>`), and
    skips hidden runs the way `_process_run` strips them, so the
    visible-text events here are the same text `_build_paragraph_record`
    puts in `resulting_text` -- the OPERATIVE text
    `extract_document_paragraphs` groups on.

    `w:del` and `w:moveFrom` are skipped without recursion, and
    `<w:delInstrText>`/`<w:delText>` are ignored wherever they sit: every
    one of them is content `materialize_accept_all` removes, so reading any
    of it here would let the raw upload (Stage 1) and the materialized bytes
    (Stage 5) disagree about where a field begins or ends -- and therefore
    about which paragraphs are field result and which `block_id` names which
    clause. See `_partition_field_result_paragraphs`, "Read the ACCEPT-ALL
    view only".

    `<w:instrText>` deliberately does NOT yield a `"text"` event: a field's
    CODE is markup, never text a reader sees, and `_process_run` (which
    reads `<w:t>`/`<w:delText>` only) has always ignored it.

    Two structural kinds feed `_partition_field_result_paragraphs`' region
    guard rather than the field state machine: `"anchor"` (a
    `<w:hyperlink w:anchor="...">` the walk descends into -- the link a
    generated TOC entry carries to its heading) and `"bookmark"` (a
    `<w:bookmarkStart w:name="...">` -- the target such a link points at,
    which Word places on the REAL heading). Both are read over the same
    accept-all view as everything else here."""
    for el in elements:
        tag = el.tag
        if tag == _w("bookmarkStart"):
            name = el.get(_w("name"))
            if name:
                yield ("bookmark", name)
            continue
        if tag == _w("hyperlink"):
            anchor = el.get(_w("anchor"))
            if anchor:
                yield ("anchor", anchor)
        if tag == _w("r"):
            if _run_is_hidden(el):
                continue
            for child in el:
                child_tag = child.tag
                if child_tag == _w("fldChar"):
                    char_type = child.get(_w("fldCharType"))
                    if char_type in ("begin", "separate", "end"):
                        yield (char_type, "")
                elif child_tag == _w("instrText"):
                    yield ("instr", child.text or "")
                elif child_tag == _w("t"):
                    if child.text:
                        yield ("text", child.text)
                elif child_tag == _w("tab"):
                    yield ("text", "\t")
                # `<w:delInstrText>`/`<w:delText>` fall through: struck
                # field code and struck text are not in the accept-all view.
        elif tag in (_w("del"), _w("moveFrom")):
            # EXPLICIT, not left to the generic skip below: both subtrees
            # are deleted by `materialize_accept_all`, so a field character
            # inside one must not exist for this walk either.
            continue
        elif tag in _FIELD_EVENT_TRANSPARENT_TAGS:
            yield from _iter_field_events(list(el))
        elif tag == _w("sdt"):
            if not sdt_is_placeholder(el):
                content_el = el.find(_w("sdtContent"))
                if content_el is not None:
                    yield from _iter_field_events(list(content_el))
        else:
            continue


def _paragraph_is_entry_shaped(
    p_el: ET.Element, visible_text: str, *, has_anchor: bool, has_pageref: bool
) -> bool:
    """True when a paragraph inside an omitted field's result region looks
    like a line of a GENERATED listing (issue #114 region guard, see
    `_partition_field_result_paragraphs`): a `TOC*`/`Index*` paragraph
    style, a `w:hyperlink` anchor (Word's `\\h` switch), a nested `PAGEREF`
    field, or a tab/comma page-number tail ("Definitions<tab>2",
    "Confidentiality, 4"). Any ONE is enough; a body sentence carries none
    of them, and a region holding one is kept whole."""
    if _paragraph_style_id(p_el).startswith(_GENERATED_LISTING_STYLE_PREFIXES):
        return True
    if has_anchor or has_pageref:
        return True
    return bool(_PAGE_NUMBER_TAIL_RE.search(visible_text))


def _partition_field_result_paragraphs(
    p_elements: Iterable[ET.Element],
) -> tuple[list[ET.Element], list[str]]:
    """Splits a document-order `<w:p>` stream into `(body_paragraphs,
    omitted_codes)` (issue #114), carrying complex-field state ACROSS
    paragraph boundaries -- which is the whole point: a `TOC` field's
    `begin`/`separate` sit in one `<w:p>` and its `end` many paragraphs
    later.

    A paragraph is omitted iff it carries visible text and ALL of that
    visible text lies inside an `OMITTED_FIELD_RESULT_CODES` field's result
    region (between that field's `separate` and its `end`). Stated that way
    rather than as "every paragraph between separate and end" on purpose: a
    paragraph that carries visible text OUTSIDE the region -- the field's
    `end` followed by real clause text in the same `<w:p>` -- is kept whole,
    so this can never drop a sentence of the agreement. A paragraph with no
    visible text at all is likewise kept and falls through to the ordinary
    spacer/struck-paragraph handling in `extract_document_paragraphs`, which
    already knows what to do with it.

    `omitted_codes` is one field-code name per OMITTED paragraph, so the
    caller can disclose both how many paragraphs were dropped and which
    field codes produced them (`_field_result_omission_note`). The omission
    is never silent.

    Field nesting is tracked as a STACK of begin/separate/end frames, never
    a single "inside a TOC" flag: a TOC's own entries contain nested
    `PAGEREF`/`HYPERLINK` fields, and an `end` closes only the INNERMOST
    open frame, so the OUTER `TOC` frame stays open across them (which is
    what `_open_omitted_frame` reads). An unbalanced `end` (no frame open)
    is ignored rather than raising -- this is an extraction walk over a
    counterparty's file, not a validator, and the conservative reading of
    malformed field markup is "not inside an omitted field", which keeps
    text.

    ## An omitted region must actually CLOSE -- and must not swallow body

    A paragraph is only dropped once its field's frame has been closed by an
    `end`: the decision is buffered per frame and committed only after the
    whole stream has been seen. A `TOC` whose frame is never closed
    therefore drops NOTHING, and every one of its paragraphs is extracted
    exactly as it was before this issue.

    Closing is not enough on its own. In the accept-all view a stack cannot
    tell a TOC's own `end` from a LATER field's `end` whose `begin` is not
    in that view: a TOC whose `end` the counterparty struck, followed by the
    agreement and then a second field whose `begin`/code/`separate` were
    struck (or sit in a hidden `w:vanish` run), pops the TOC's frame at that
    second field's `end` -- and every clause in between would be read as
    "TOC field result". So a closed region is committed only when every
    paragraph buffered in it looks like a line of a generated listing, and
    is kept WHOLE (the pre-#114 behavior, bad but bounded) when any one of
    them:

      - is not entry-shaped (`_paragraph_is_entry_shaped`: a `TOC*`/`Index*`
        paragraph style, a `w:hyperlink` anchor, a nested `PAGEREF` field,
        or a tab/comma page-number tail) -- a body sentence is none of
        those;
      - is a real heading (`_paragraph_is_real_heading`: Heading-styled or
        an assigned outline level -- what a TOC is generated FROM, never
        what it is made of); or
      - carries a `w:bookmarkStart` named by one of the region's own
        hyperlink anchors or `PAGEREF` targets -- the region reached the
        very heading one of its entries points at.

    That fails toward KEEPING paragraphs: no region can drop anything past
    the agreement's next real block boundary. The worst case is the
    pre-existing "the TOC lines are extracted as clauses" behavior, never a
    clause silently missing from the model's view.

    ## Read the ACCEPT-ALL view only

    Stage 1 (`review_spine`) extracts the RAW upload and Stage 5
    (`redline_generate`) extracts the `materialize_accept_all`'d bytes, and
    `delete_block` finds its clause by `block_id` alone -- so any paragraph
    one read drops and the other keeps shifts every later id, and a proven
    edit lands silently on the WRONG clause. `materialize_accept_all`
    deletes every `<w:del>` and `<w:moveFrom>` subtree, so a field character
    or `<w:delInstrText>` inside one exists in the raw read only: a struck
    `end` would close the TOC on the raw side and leave it open on the
    materialized one, dropping the TOC lines in Stage 1 and keeping them as
    clauses in Stage 5. `_iter_field_events` therefore reads exactly the
    accept-all view -- the same view the materializer produces -- and both
    reads see the same field structure, the same omitted paragraphs and the
    same block map, whatever the counterparty struck.
    """
    field_stack: list[dict[str, Any]] = []
    # One entry per input paragraph, in document order:
    # `(p_el, omitted_code_or_None, frame_key_or_None)`. Resolved into the
    # two output lists only after the whole stream has been seen -- see "An
    # omitted region must actually CLOSE" above.
    decisions: list[tuple[ET.Element, str | None, int | None]] = []
    closed_frames: set[int] = set()
    # Per omitted frame key: what the region-guard needs to know about the
    # paragraphs buffered in it.
    region_entry_shaped: dict[int, bool] = {}
    region_has_heading: dict[int, bool] = {}
    region_anchors: dict[int, set[str]] = {}
    region_bookmarks: dict[int, set[str]] = {}
    next_frame_key = 0

    def _open_omitted_frame() -> dict[str, Any] | None:
        for frame in reversed(field_stack):
            if frame["in_result"] and frame["code"] in OMITTED_FIELD_RESULT_CODES:
                return frame
        return None

    for p_el in p_elements:
        # Set by the first VISIBLE-text event that lands inside an omitted
        # field's result region -- `field_stack` persists across paragraphs,
        # so a paragraph wholly inside a TOC result is recognized here even
        # though it carries no field character of its own.
        text_inside: dict[str, Any] | None = None
        text_outside = False
        visible_text: list[str] = []
        anchors: set[str] = set()
        bookmarks: set[str] = set()
        # Every frame BEGUN in this paragraph, kept by reference so its code
        # can be read once the paragraph is done, even after it was popped.
        begun_here: list[dict[str, Any]] = []
        with _paragraph_style_scope(p_el):
            events = list(_iter_field_events(list(p_el)))
        for kind, payload in events:
            if kind == "text":
                visible_text.append(payload)
                open_frame = _open_omitted_frame()
                if open_frame is None:
                    text_outside = True
                elif text_inside is None:
                    text_inside = open_frame
            elif kind == "anchor":
                anchors.add(payload)
            elif kind == "bookmark":
                bookmarks.add(payload)
            elif kind == "begin":
                frame = {"key": next_frame_key, "code": "", "instr": "", "in_result": False}
                field_stack.append(frame)
                begun_here.append(frame)
                next_frame_key += 1
            elif kind == "instr":
                if field_stack:
                    field_stack[-1]["instr"] += payload
                    field_stack[-1]["code"] = _field_code_name(field_stack[-1]["instr"])
            elif kind == "separate":
                if field_stack:
                    field_stack[-1]["in_result"] = True
            elif kind == "end":
                # Closes the INNERMOST open frame only.
                if field_stack:
                    closed_frames.add(int(field_stack.pop()["key"]))

        if text_inside is not None and not text_outside:
            key = int(text_inside["key"])
            has_pageref = False
            for frame in begun_here:
                if frame["code"] == "PAGEREF":
                    has_pageref = True
                    target = _field_code_target(str(frame["instr"]))
                    if target:
                        anchors.add(target)
            entry_shaped = _paragraph_is_entry_shaped(
                p_el, "".join(visible_text), has_anchor=bool(anchors), has_pageref=has_pageref
            )
            region_entry_shaped[key] = region_entry_shaped.get(key, True) and entry_shaped
            region_has_heading[key] = region_has_heading.get(
                key, False
            ) or _paragraph_is_real_heading(p_el)
            region_anchors.setdefault(key, set()).update(anchors)
            region_bookmarks.setdefault(key, set()).update(bookmarks)
            decisions.append((p_el, str(text_inside["code"]), key))
        else:
            decisions.append((p_el, None, None))

    committed_frames = {
        key
        for key in closed_frames
        if region_entry_shaped.get(key, False)
        and not region_has_heading.get(key, False)
        and not (region_anchors.get(key, set()) & region_bookmarks.get(key, set()))
    }

    body_paragraphs: list[ET.Element] = []
    omitted_codes: list[str] = []
    for p_el, code, frame_key in decisions:
        if code is not None and frame_key in committed_frames:
            omitted_codes.append(code)
        else:
            body_paragraphs.append(p_el)

    return body_paragraphs, omitted_codes


def _unrecognised_markup_note(count: int) -> str:
    """The ONE disclosure sentence for every text-bearing element the walk
    did not recognise (W7-1). Counts only: the element's tag is
    counterparty-controlled markup and its text is exactly what was not
    read, so neither is interpolated. Like `_field_result_omission_note` it
    does not end in the accept-all tail, so the receipt does not count it as
    an accepted edit."""
    return (
        f"Unrecognised markup not read: {count} element(s) of the document carry text "
        f"in markup this reader does not recognise; that text is not in the operative "
        f"draft the review read, and it cannot be redlined."
    )


def _field_result_omission_note(omitted_codes: list[str]) -> str:
    """The ONE disclosure sentence for every paragraph
    `_partition_field_result_paragraphs` dropped (issue #114) -- one line per
    document, not per entry, because a table of contents in a long-form
    agreement is routinely dozens of lines and the attorney needs the fact,
    not a list.

    Names only the field-code words, which come from the fixed
    `OMITTED_FIELD_RESULT_CODES` set -- never the raw `<w:instrText>`, which
    is counterparty-controlled markup, and never a dropped line's text.
    Deliberately does NOT end in the accept-all tail
    (`frontend/src/toaster/receipt.ts::acceptedChangesSummary` counts those
    to report "N pending edits accepted before review"): nothing was
    accepted here, and this sentence must not be miscounted as an edit."""
    codes = " and ".join(sorted(set(omitted_codes)))
    count = len(omitted_codes)
    return (
        f"Generated field result omitted: {count} paragraph(s) of {codes} field result "
        f"(Word's own generated listing of the document, not clause text) are omitted "
        f"from the operative draft and are assigned no block id."
    )


# ---------------------------------------------------------------------------
# Document-level extraction (heading/body grouping)
# ---------------------------------------------------------------------------


def extract_document_paragraphs(docx_bytes: bytes) -> list[dict[str, Any]]:
    """
    Allowlisted OOXML extraction. Opens the `.docx` ZIP and reads ONLY
    `word/document.xml` -- every other part is never opened (see module
    docstring for the full allowlist rationale).

    Returns raw (pre-normalization) logical paragraphs, grouped by
    `scripts/clause_boundaries.py`'s shared clause-boundary detector
    (issue #277): a Heading-style `w:p` starts a new logical paragraph, the
    same rule the retired standard-form docx loader used for
    the canonical standard form; when no Heading style is present (real
    counterparty drafts routinely lose named heading styles), a
    document-signals fallback (numbered/lettered lead-ins, outline level,
    bold single-line paragraphs, ALL-CAPS short lines) starts one instead --
    this is the DRAFT side, which `clause_boundaries`'s module docstring
    documents as allowed to relax the style-only rule; the canonical
    standard-form loaders keep requiring proper Heading styles, unchanged.
    Subsequent non-boundary `w:p`s are siblings of the most recent boundary
    until the next one.

      [{"heading": "...", "heading_p_index": 3, "heading_source_text": "...",
        "heading_revisions": [...],
        "physical_paragraphs": [{"text": "...", "revisions": [...]}, ...]},
       ...]

    A record may additionally carry `"emits_block": False` (issue #93 fix
    round 2). That marks a NOTES-ONLY group: paragraphs
    `normalize_paragraphs` must still run `_normalize_paragraph` over -- so
    their disposition is disclosed and a genuinely malformed one still fails
    the document closed -- but which must NOT be assigned a `block_id`. It
    holds one shape of PARAGRAPH only (see `"extraction_notes"` below for
    the other reason the record itself can exist): paragraphs whose
    operative (accept-all) text is empty because they were struck in full,
    sitting BEFORE the document's first clause boundary, where there is no
    open group to hold
    them. Those `<w:p>`s are empty spacers in the materialized bytes and are
    skipped there entirely, so letting them open the implicit leading group
    in the RAW read would make the raw block map one block longer than the
    materialized one and shift every later `block_id` -- the Stage-1 /
    Stage-5 desync `docs/task3_block_map_determinism_walkthrough.md`
    records. The key is ADDITIVE and absent everywhere else. A reader that
    COUNTS groups must skip such a record, because it is not a clause:
    `preflight_pass.compute_document_stats` leaves it out of
    `paragraph_count` (issue #114, which is what makes the record appear in
    the materialized read too -- see `"extraction_notes"` below).

    That same notes-only record additionally carries `"extraction_notes"`
    (issue #114) -- disclosure sentences about `<w:p>`s this function
    DROPPED, which therefore belong to no returned record: today exactly one
    sentence, naming how many paragraphs of a `TOC`/`INDEX` field's
    generated result were omitted. See `_partition_field_result_paragraphs`
    for what is dropped and why, and `normalize_paragraphs`, which folds
    these into `normalization_notes` so the omission reaches the attorney.
    The key is additive and the list is empty whenever nothing was dropped;
    the record itself only exists when there is something to say. Unlike a
    `leading_deleted` paragraph -- which `materialize_accept_all` empties,
    so it exists in the raw read only -- a dropped TOC exists in BOTH
    reads, so this notes-only record appears in the materialized read as
    well. It still emits no block (`normalize_paragraphs` skips it), and
    `preflight_pass.compute_document_stats` does not count it as a
    paragraph.

    `heading_p_index` / `heading_source_text` (issue #645) are the boundary
    `<w:p>`'s own IDENTITY -- its position in the part's preorder `w:p`
    numbering, the same numbering `p_index` uses -- and the text that
    paragraph carries before `clean_heading_text` strips its lead-in. They
    exist so a writer can identify the heading ELEMENT: `delete_block`
    (`scripts/redline_block_apply.py`) strikes a clause's body and, when no
    body is left under it, leaves `[Intentionally omitted.]` in its place,
    because the ACCEPTED document must not show a numbered heading with no
    clause under it (issue #645, action set by issue #646). Both are
    None/`""` for the implicit leading group -- text before the document's
    first boundary paragraph -- which has no heading `<w:p>` at all; a writer
    must read that as "there is no heading here to be left empty" rather than
    fall back to guessing an index.

    `heading_revisions` (issue #98) is that same boundary `<w:p>`'s own
    `revisions` list, carried through unchanged -- the pending
    `w:ins`/`w:del` markup ON the heading paragraph itself, as distinct from
    its siblings' revisions under `physical_paragraphs`. Before this, a
    heading's own tracked changes were folded into `heading`/`operative_text`
    above via accept-all and then simply dropped: no disposition note, no
    fail-closed check on a malformed record, because nothing past this
    function ever looked at them. `normalize_paragraphs` is what actually
    runs `_normalize_paragraph` over this list, exactly like any physical
    sibling. Always `[]` for the implicit leading/preamble groups, which have
    no heading `<w:p>` to carry revisions from.

    Each sibling under a heading is kept as its own PHYSICAL paragraph
    record here -- NOT flattened into one combined text/revisions list --
    because `normalize_input._normalize_paragraph()`'s accept-all
    disposition replaces a paragraph's `clean_text` wholesale with that
    paragraph's own `resulting_text`. If multiple physical `<w:p>`s were
    merged into a single logical paragraph before normalization, a lone
    pending tracked change on ONE sibling would accept-all over the
    WHOLE merged text, silently discarding every other sibling's clause
    text (issue #80 fix round 1 / #200's heading-with-multiple-body-
    paragraphs scenario). `normalize_paragraphs()` below normalizes each
    physical paragraph independently and only then joins their clean
    texts into the logical paragraph's final `text`, so accept-all can
    never reach across a sibling boundary.
    """
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        names = set(zf.namelist())
        if ALLOWED_DOCUMENT_PART not in names:
            raise ValueError(
                f"Not a valid WordprocessingML .docx: {ALLOWED_DOCUMENT_PART} "
                f"is missing. (The hostile-file / magic-number gauntlet -- "
                f"backend/src/upload_validation.py -- owns rejecting "
                f"non-OOXML input before this stage ever runs; this is a "
                f"defensive check, not this stage's job.)"
            )
        document_xml = zf.read(ALLOWED_DOCUMENT_PART)
        # Every other part in `names` (docProps/*, header*.xml, footer*.xml,
        # word/comments.xml, word/drawings/*, word/charts/*, ...) is
        # deliberately never read for TEXT -- the allowlist is enforced by
        # never extracting text from anything but ALLOWED_DOCUMENT_PART. The
        # one other part opened is the styles part, for its `w:vanish` flags
        # ONLY (W7-3, `VanishStyles`): no text, name or other property of it
        # is read, so nothing planted there can reach this function's output.
        styles = VanishStyles.from_package(zf)

    root = ET.fromstring(document_xml)  # noqa: S314
    with _styles_scope(styles):
        return _extract_document_paragraphs_from_root(root)


def scan_paragraphs(docx_bytes: bytes) -> list[dict[str, Any]]:
    """The injection scan's view of a `.docx` (W7-3): what the MODEL reads,
    not what a regex sees in the raw XML.

    One entry per `<w:p>` in `word/document.xml`, in preorder (the
    numbering `docx_editor` and `p_index` use, text-box paragraphs
    included), each `{"element": <w:p>, "runs": [(text, hidden), ...]}`.
    `runs` is built by the SAME walk extraction uses (`_walk_content` /
    `_process_run`), so it is decoded (character references resolved),
    namespace-aware (any prefix bound to WordprocessingML), joined across
    run splits by construction, soft-hyphen-free, and limited to the
    accept-all view; each run carries its EFFECTIVE hidden flag
    (`VanishStyles`), with the hidden runs' text kept so the scan can still
    read what was hidden. `element` is handed back for the scan's own
    structural rule over run sizes.

    Raises on an unreadable package, like `extract_document_paragraphs`;
    the scan is the one that degrades to "no findings"."""
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        document_xml = zf.read(ALLOWED_DOCUMENT_PART)
        styles = VanishStyles.from_package(zf)
    root = ET.fromstring(document_xml)  # noqa: S314
    out: list[dict[str, Any]] = []
    with _styles_scope(styles):
        for p_el in root.iter(_w("p")):
            builder = _ParaBuilder()
            with _paragraph_style_scope(p_el):
                _walk_content(
                    list(p_el), builder, mode="plain", author=None, inside_field_code=False
                )
            out.append({"element": p_el, "runs": builder.scan_runs})
    return out


def _extract_document_paragraphs_from_root(root: ET.Element) -> list[dict[str, Any]]:
    """`extract_document_paragraphs` past the zip: the parsed
    `word/document.xml` root in, the logical paragraphs out. Runs inside the
    caller's `_styles_scope`, so every hidden-run decision below resolves
    style-inherited `w:vanish` (W7-3)."""
    body = root.find(_w("body"))
    if body is None:
        return []

    # Physical-paragraph IDENTITY, carried alongside the text (issue #621
    # fix round 1). `docx_editor` numbers paragraphs by minidom's
    # `getElementsByTagName("w:p")` -- preorder over the WHOLE part -- so
    # `p_index` here is that numbering minus one, and a writer holding a
    # normalized paragraph can address the exact `<w:p>` it came from
    # instead of scanning the live document for the first `<w:p>` whose
    # text happens to be equal (which slides onto a LATER duplicate the
    # moment a paragraph fails to match itself).
    p_index_by_element = {id(el): index for index, el in enumerate(root.iter(_w("p")))}

    # Issue #114. A `TOC`/`INDEX` complex field's cached RESULT is a block of
    # generated, body-shaped paragraphs -- Word's own copy of the headings
    # further down -- not clause text, so it is dropped here before grouping
    # rather than allowed to open one empty logical paragraph (and consume
    # one `block_id`) per entry. `p_index` numbering above is preorder over
    # the WHOLE part and is deliberately computed BEFORE this filter, so a
    # dropped paragraph leaves the surviving paragraphs' identities exactly
    # where the writer side (`docx_editor`) numbers them. The omission is
    # disclosed below, never silent.
    # W7-1: block/row/cell-level elements the walk does not recognise but
    # which carry text, counted rather than skipped in silence.
    unrecognised_block_markup: list[int] = []
    body_paragraphs, omitted_field_codes = _partition_field_result_paragraphs(
        _iter_body_paragraphs(body, unrecognised_block_markup)
    )
    unrecognised_markup = len(unrecognised_block_markup)

    logical: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    # Wholly struck `<w:p>`s seen BEFORE any group is open (issue #93 fix
    # round 2). Held here rather than allowed to instantiate the implicit
    # leading group -- see the loop below and this function's docstring.
    leading_deleted: list[dict[str, Any]] = []

    def _flush() -> None:
        if current is not None:
            logical.append(
                {
                    "heading": current["heading"],
                    # IDENTITY of the boundary `<w:p>` the heading was lifted
                    # from, and that paragraph's own text (issue #645). Both
                    # None/"" for the implicit leading group, which has no
                    # heading paragraph at all. See this function's docstring.
                    "heading_p_index": current["heading_p_index"],
                    "heading_source_text": current["heading_source_text"],
                    # The boundary `<w:p>`'s OWN pending revisions (issue
                    # #98), carried through the same way `heading_source_text`
                    # is. Empty for the implicit leading/preamble groups,
                    # which have no heading paragraph to carry revisions
                    # from. See `normalize_paragraphs`, which is what
                    # actually runs `_normalize_paragraph` over this list --
                    # a heading's own tracked changes used to be accepted
                    # into `operative_text` above with no disclosure and no
                    # fail-closed check anywhere, because nothing downstream
                    # of this dict ever saw them.
                    "heading_revisions": current["heading_revisions"],
                    "physical_paragraphs": current["physical_paragraphs"],
                }
            )

    for p_el in body_paragraphs:
        record = _build_paragraph_record(p_el)
        # Counted BEFORE the spacer `continue` below: a paragraph whose only
        # content is an unrecognised text carrier reads as empty.
        unrecognised_markup += record.get("unrecognised_markup", 0)
        # The OPERATIVE text is the accept-all `resulting_text` --
        # `_build_paragraph_record` always sets it, and it equals `text`
        # whenever nothing is pending. NO fallback to the pre-acceptance
        # `text` when it is empty (issue #93): `""` is the determinate
        # operative text of a wholly struck paragraph, not a missing value,
        # and the old `record.get("resulting_text") or record["text"]` read
        # it as missing. That let a struck line's OLD text start a clause
        # (a short struck lettered/numbered line is a tier-2 boundary under
        # `clause_boundaries`) or name one (a struck Heading-style
        # paragraph), with the deletion never normalized and never
        # disclosed -- and it split the raw read from the materialized one,
        # where the same paragraph is an empty spacer (issue #563's one-
        # canonical-document invariant).
        operative_text = record["resulting_text"]
        if not operative_text and not record["revisions"]:
            continue  # empty paragraph (spacer) -- nothing to extract

        # An empty operative text never starts a clause: there is no heading
        # text to start it with. A wholly struck paragraph therefore falls
        # through to the physical-paragraph branch, whatever its style, so
        # `normalize_paragraphs` runs `_normalize_paragraph` over it and
        # reports the deletion in full (never silent). When a group is open
        # it joins that group as a sibling; when none is (the paragraph
        # precedes the document's first boundary) it is HELD rather than
        # allowed to open one -- see the `leading_deleted` branch below for
        # why opening one would split the raw read from the materialized one.
        #
        # The DECISION is made on `boundary_text` (issue #97: the same
        # accept-all text, read run by run as before #97 corrected it), so
        # correcting the text moves no boundary; the heading LABEL is cut
        # from the corrected `operative_text`. See `clause_boundaries`'
        # module docstring.
        if operative_text and clause_boundaries.is_boundary_paragraph_ooxml(
            p_el, record["boundary_text"]
        ):
            _flush()
            heading_text = clause_boundaries.clean_heading_text(operative_text)
            current = {
                "heading": heading_text or "<untitled>",
                "heading_p_index": p_index_by_element[id(p_el)],
                "heading_source_text": record["text"],
                "heading_revisions": record["revisions"],
                "physical_paragraphs": [],
            }
        else:
            if current is None:
                if not operative_text:
                    # A wholly struck `<w:p>` before the document's FIRST
                    # clause boundary (issue #93 fix round 2). It must not
                    # open the implicit leading group: once
                    # `materialize_accept_all` has emptied it, the same
                    # `<w:p>` carries no revisions and is skipped as a spacer
                    # by the `continue` above, so no leading group exists in
                    # the MATERIALIZED read. Opening one here would make the
                    # raw block map one block longer and shift every later
                    # `block_id` -- Stage 1 (review_spine, raw bytes) and
                    # Stage 5 (redline_generate, materialized bytes) would
                    # then disagree about which id names which paragraph.
                    # Held instead, and emitted below as a notes-only group
                    # so the deletion is still normalized and disclosed.
                    leading_deleted.append(
                        {
                            "text": record["text"],
                            "revisions": record["revisions"],
                            "p_index": p_index_by_element[id(p_el)],
                        }
                    )
                    continue
                current = {
                    "heading": "<untitled>",
                    # No boundary paragraph was ever seen: this group is the
                    # document's preamble, and there is no heading `<w:p>` at
                    # all. A writer must treat that as "no heading here can be
                    # left empty", never as an index it may guess at.
                    "heading_p_index": None,
                    "heading_source_text": "",
                    "heading_revisions": [],
                    "physical_paragraphs": [],
                }
            # Kept as its own physical-paragraph record -- see this
            # function's docstring for why siblings must not be merged
            # before normalization.
            current["physical_paragraphs"].append(
                {
                    "text": record["text"],
                    "revisions": record["revisions"],
                    "p_index": p_index_by_element[id(p_el)],
                }
            )

    _flush()
    extraction_notes: list[str] = []
    if omitted_field_codes:
        # Issue #114. ONE line for the whole document, carried on the same
        # notes-only group `leading_deleted` uses so the disclosure needs no
        # second channel out of this function. `normalize_paragraphs` folds
        # `extraction_notes` into `normalization_notes` verbatim.
        extraction_notes.append(_field_result_omission_note(omitted_field_codes))
    if unrecognised_markup:
        extraction_notes.append(_unrecognised_markup_note(unrecognised_markup))
    if leading_deleted or extraction_notes:
        # Document order: these `<w:p>`s precede every boundary, so their
        # disposition notes belong first. `emits_block: False` keeps them out
        # of the block numbering entirely (issue #93 fix round 2), so the ids
        # start at p0001 on the first REAL group exactly as they do in the
        # materialized read -- while `normalize_paragraphs` still runs
        # `_normalize_paragraph` over each of them, so the deletion is
        # disclosed in `normalization_notes` and never silent, and a
        # malformed record among them still fails the document closed.
        logical.insert(
            0,
            {
                "heading": "<untitled>",
                "heading_p_index": None,
                "heading_source_text": "",
                "heading_revisions": [],
                "physical_paragraphs": leading_deleted,
                "emits_block": False,
                # Issue #114. Extraction-level disclosure sentences that
                # belong to no `<w:p>` this function returned, because the
                # `<w:p>`s they are ABOUT were dropped. Empty whenever
                # nothing was dropped. A dropped TOC exists in the
                # MATERIALIZED read too, so unlike `leading_deleted` this
                # record can appear there; `preflight_pass.
                # compute_document_stats` therefore skips `emits_block:
                # False` records when it counts paragraphs.
                "extraction_notes": extraction_notes,
                # W7-1. Present (True) only when some text-bearing markup
                # was not read; `normalize_paragraphs` lifts it to the
                # result's `extraction_status`.
                **({"extraction_degraded": True} if unrecognised_markup else {}),
            },
        )
    return logical


# ---------------------------------------------------------------------------
# Accept-all materialization (issue #563; formatting revisions and tracked
# moves added by issue #685)
#
# `normalize_paragraphs` (below) accepts a paragraph's pending tracked
# changes in TEXT SPACE ONLY -- the `resulting_text` the model reads and a
# block transcript is proven against. The uploaded `.docx` bytes themselves
# still carry the raw `<w:ins>`/`<w:del>` markup at that point.
# `materialize_accept_all`
# closes that gap: it applies the SAME accept-all disposition directly to
# `word/document.xml`, so a caller (`scripts/review_spine.py`) can thread ONE
# canonical, already-accepted document through block-mapping, patch-apply, and
# the delivered redline, rather than text-space and byte-space ever
# disagreeing about what "the document" says.
#
# Issue #685 widened the disposition from `<w:ins>`/`<w:del>` to the
# counterparty's pending FORMATTING revisions and tracked MOVES, which used
# to ride through untouched and surface in the delivered redline as their
# own "Formatted: ..." revisions. Because a document can carry those with
# no pending TEXT revision at all -- and therefore no per-paragraph accept
# note -- the caller now runs this unconditionally and reads the report it
# returns, instead of inferring from text space whether byte space has
# anything to do.
# ---------------------------------------------------------------------------


#: Revision-markup elements that record a FORMATTING / PROPERTY change
#: (issue #685). Each one holds the PREVIOUS properties; the element it
#: sits inside (`w:rPr`, `w:pPr`, `w:tblPr`, `w:sectPr`, `w:tblGrid`, ...)
#: already holds the CURRENT ones. So ACCEPTING such a revision means
#: deleting the change record and keeping what is there -- never touching
#: the surrounding properties. Left in place (the pre-#685 behavior) they
#: survive into the delivered redline, where Word renders them as
#: "Formatted: ..." revisions attributed to the counterparty's author,
#: indistinguishable to a reader from the edits we are actually asking for.
PROPERTY_CHANGE_TAGS = frozenset(
    {
        "rPrChange",
        "pPrChange",
        "sectPrChange",
        "tblPrChange",
        "tblPrExChange",
        "trPrChange",
        "tcPrChange",
        "tblGridChange",
        "numberingChange",
    }
)

#: Tracked-MOVE markup removed with its content (issue #685): `w:moveFrom`
#: is the text at the move's OLD location, which an accepted move deletes
#: (exactly like `w:del`, and its runs even carry `w:delText`), plus the
#: four empty range markers that bracket a move at either end and mean
#: nothing once the move is applied.
MOVE_REMOVE_TAGS = frozenset(
    {
        "moveFrom",
        "moveFromRangeStart",
        "moveFromRangeEnd",
        "moveToRangeStart",
        "moveToRangeEnd",
    }
)

#: Tracked-MOVE markup UNWRAPPED (issue #685): `w:moveTo` is the text at the
#: move's NEW location, which an accepted move keeps -- exactly like
#: `w:ins`, and exactly how the writer side already reads it
#: (`redline_block_apply._accepted_text_runs` skips `w:del`/`w:moveFrom` and
#: descends into everything else), so unwrapping it changes no offset any
#: reader or writer computes; it only drops the revision wrapper.
MOVE_UNWRAP_TAGS = frozenset({"moveTo"})

#: Every child tag `_splice_accept_all` removes OUTRIGHT, content included.
_ACCEPT_BY_REMOVAL = frozenset(
    {_w("del")} | {_w(name) for name in MOVE_REMOVE_TAGS | PROPERTY_CHANGE_TAGS}
)

#: Every child tag `_splice_accept_all` UNWRAPS (children spliced up into
#: the parent, wrapper discarded).
_ACCEPT_BY_UNWRAP = frozenset({_w("ins")} | {_w(name) for name in MOVE_UNWRAP_TAGS})

#: Revision-tracking tags that are neither `*Change` nor `move*` and so are
#: not caught by the shape rule in `_revision_markup_local_name` below.
#: `w:cellIns`/`w:cellDel`/`w:cellMerge` record a tracked table-cell
#: insertion/deletion/merge; accepting one is a STRUCTURAL edit to the table
#: (dropping or merging cells), not a marker removal, so this module does
#: not apply them -- it REPORTS them instead (issue #685: a revision kind
#: the splice does not recognise must be disclosed, never silently passed
#: through).
_OTHER_REVISION_TAGS = frozenset({"ins", "del", "cellIns", "cellDel", "cellMerge"})

_WORD_TAG_PREFIX = f"{{{WORD_NS}}}"

#: Issue #113. The tally key `_count_accepted` uses for an accepted
#: `<w:ins>`/`<w:del>` that sits inside the PARAGRAPH MARK's own
#: `<w:pPr><w:rPr>` rather than around run content. Deliberately NOT
#: WordprocessingML local names (there are no such tags), so these keys can
#: never collide with a name `_unapplied_revision_markup` reports.
_PARAGRAPH_MARK_TALLY_KEYS = {"del": "paragraphMarkDel", "ins": "paragraphMarkIns"}

#: How `accepted_revision_disclosure` names each of those keys in prose,
#: singular. Pluralized by appending `"s"` at the call site.
_PARAGRAPH_MARK_DISCLOSURE_NAMES = {
    "paragraphMarkDel": "deleted paragraph mark",
    "paragraphMarkIns": "inserted paragraph mark",
}


def _revision_markup_local_name(tag: str) -> str | None:
    """The WordprocessingML local name of `tag` when it is revision-tracking
    markup, else None.

    Deliberately a SHAPE rule (`*Change`, `move*`) rather than a closed
    list: a revision kind this module has never heard of -- a newer
    `*PrChange`, a move variant -- still classifies as revision markup and
    is therefore reported by `_unapplied_revision_markup` rather than
    passing through unnoticed. Nothing outside the WordprocessingML
    namespace can match.
    """
    if not tag.startswith(_WORD_TAG_PREFIX):
        return None
    local = tag[len(_WORD_TAG_PREFIX) :]
    if local.endswith("Change") or local.startswith("move") or local in _OTHER_REVISION_TAGS:
        return local
    return None


def _unapplied_revision_markup(root: ET.Element) -> dict[str, int]:
    """Counts, by local tag name, every revision-tracking element STILL
    present under `root`. Run AFTER `_splice_accept_all`, so everything it
    finds is by definition a kind the splice does not apply -- the
    fail-closed disclosure half of issue #685 (`materialize_accept_all`'s
    report carries it; `scripts/review_spine.py` folds it into
    `normalization_notes`, where the attorney sees it, rather than letting
    an unhandled revision kind ride into the delivered redline unmentioned).
    """
    counts: dict[str, int] = {}
    for el in root.iter():
        local = _revision_markup_local_name(el.tag)
        if local is not None:
            counts[local] = counts.get(local, 0) + 1
    return counts


def _splice_accept_all(
    el: ET.Element, tally: dict[str, int] | None = None, *, in_paragraph_mark: bool = False
) -> None:
    """Mutates `el`'s children in place, accepting every pending tracked
    change anywhere under them: each `<w:del>` child is removed ENTIRELY
    (including its own subtree -- a rejected/superseded span never existed
    once accepted), and each `<w:ins>` child is unwrapped -- its own
    children (recursively processed FIRST) are spliced into `el` at the
    `<w:ins>`'s position, and the now-empty wrapper itself is discarded.
    Every other child is recursed into (so a `<w:ins>`/`<w:del>` nested
    arbitrarily deep -- inside a `<w:tbl>`/`<w:tr>`/`<w:tc>`, or doubly
    nested for an inserted-then-deleted span -- is still found and accepted)
    but otherwise left completely untouched: no other tag, no attribute, is
    ever read or modified (same "touches nothing else" discipline
    `_walk_content` documents for extraction).

    Since issue #685 the same two dispositions cover TWO more revision
    families, which is what stops the counterparty's own pending FORMATTING
    revisions from riding into the delivered redline:

      * REMOVED outright, like `<w:del>`: every `PROPERTY_CHANGE_TAGS`
        element (`w:rPrChange`, `w:pPrChange`, `w:sectPrChange`, ...), whose
        subtree holds the PREVIOUS properties and whose removal therefore
        KEEPS the current ones; and every `MOVE_REMOVE_TAGS` element
        (`w:moveFrom` -- the move's old location -- and the four empty
        move range markers).
      * UNWRAPPED, like `<w:ins>`: `w:moveTo`, the move's new location,
        whose text an accepted move keeps.

    Neither disposition moves a single visible character: `w:moveTo`'s runs
    are already in the accepted view on both sides (`_walk_content` here,
    `redline_block_apply._accepted_text_runs` on the writer side), and a
    `*PrChange` subtree carries no `w:t` at all. Accepting them changes the
    MARKUP only, which is exactly what "accept a formatting revision" means.

    `tally` (optional) counts, by local tag name, every revision element
    accepted -- the input to the `normalization_notes` disclosure
    `materialize_accept_all_with_report` returns.

    Nested markup (`<w:ins>` wrapping `<w:del>` -- text inserted, then
    deleted, before ever being accepted) is handled correctly BY
    CONSTRUCTION, with no special case: unwrapping the `<w:ins>` first
    recurses into its own children, where the nested `<w:del>` is removed
    outright (including its content) before anything is spliced back up --
    so an inserted-then-deleted span contributes nothing to the materialized
    document, mirroring `_walk_content`'s own mode-switching semantics for
    the TEXT streams (`add_del` never contributes to `resulting_parts`,
    regardless of what mode enclosed it) at the XML level instead.

    KNOWN LIMITATION (issue #563 follow-up): a `<w:ins>`/`<w:del>` living
    inside `<w:pPr><w:rPr>` does not wrap ordinary run content -- it is
    Word's record of an inserted or deleted PARAGRAPH MARK (the pilcrow),
    proposing to keep or remove the break between this `<w:p>` and the
    next one. This function strips those markers exactly like any other
    `<w:ins>`/`<w:del>` (by construction, since it recurses into `<w:pPr>`/
    `<w:rPr>` like any other element), but does NOT apply their semantics:
    accepting a deleted paragraph mark should MERGE this paragraph with the
    next `<w:p>`, and this function never merges `<w:p>` siblings. The
    materialized bytes therefore still show the paragraph split as two
    `<w:p>` elements (with a vestigial empty `<w:pPr><w:rPr/></w:pPr>` where
    the marker lived) even though `normalize_paragraphs`'s TEXT-space
    reading already folds the two into one logical paragraph -- see
    `materialize_accept_all_with_report`'s own docstring for how this can
    surface as a spurious paragraph split in the delivered redline, and
    `tests/test_accept_all_materializer.py` for the fixture pinning this as
    current behavior.

    Since issue #113 that limitation is DISCLOSED rather than silent: the
    two markers are tallied under their own keys (`_count_accepted`'s
    `in_paragraph_mark`), which `accepted_revision_disclosure` turns into
    its own "accepted as markup only" sentence, and the extractor emits a
    matching per-paragraph `paragraph_mark` revision record
    (`_paragraph_mark_revisions`) so `normalize_input._normalize_paragraph`
    names the proposal the counterparty actually made. Nothing about the
    disposition above changed -- only that it is now reported.
    """
    original_children = list(el)
    for child in original_children:
        el.remove(child)
    for child in original_children:
        if child.tag in _ACCEPT_BY_REMOVAL:
            # Accepted-away entirely, including all descendants: a deleted
            # or moved-from span never existed once accepted, and a
            # `*PrChange`'s subtree is the PREVIOUS properties, which
            # accepting discards.
            _count_accepted(tally, child.tag, in_paragraph_mark=in_paragraph_mark)
            continue
        if child.tag in _ACCEPT_BY_UNWRAP:
            _count_accepted(tally, child.tag, in_paragraph_mark=in_paragraph_mark)
            # A paragraph-mark `<w:ins>` is an EMPTY element, so this
            # recursion finds nothing there; its default `in_paragraph_mark=
            # False` is correct regardless, since anything a `<w:ins>` does
            # wrap is run content, never another paragraph mark.
            _splice_accept_all(child, tally)  # accept nested content FIRST
            for grandchild in list(child):
                el.append(grandchild)
            continue
        _splice_accept_all(
            child,
            tally,
            # The paragraph mark's OWN run properties (issue #113): a
            # `<w:ins>`/`<w:del>` one level down is the pilcrow marker, not
            # a content revision, and must be tallied under its own name so
            # `accepted_revision_disclosure` can report it.
            in_paragraph_mark=(el.tag == _w("pPr") and child.tag == _w("rPr")),
        )
        el.append(child)


def _count_accepted(
    tally: dict[str, int] | None, tag: str, *, in_paragraph_mark: bool = False
) -> None:
    """Records one accepted revision element in `tally`, keyed by local tag
    name (`"rPrChange"`, `"ins"`, ...). A None tally counts nothing -- the
    disposition itself is identical either way.

    `in_paragraph_mark` (issue #113) retags the two revision kinds whose
    meaning changes completely inside `<w:pPr><w:rPr>`: a `<w:del>` there
    is a proposed paragraph MERGE and a `<w:ins>` a proposed SPLIT, not a
    text deletion or insertion. They are counted under their own keys so
    `accepted_revision_disclosure` can report them -- as plain `"del"`/
    `"ins"` they were filtered out of that disclosure as "already covered
    by the per-paragraph accept-all notes", which for a paragraph mark was
    false: `_walk_content` never produces a cluster for one, so no
    per-paragraph note covered it and it was accepted in complete silence.
    Nothing else about the splice's disposition changes."""
    if tally is None:
        return
    local = tag[len(_WORD_TAG_PREFIX) :] if tag.startswith(_WORD_TAG_PREFIX) else tag
    if in_paragraph_mark:
        # Only `ins`/`del` change meaning here. A `w:rPrChange` beside them
        # is an ordinary formatting change to the pilcrow and keeps its own
        # name, so it stays in the formatting sentence where it belongs.
        local = _PARAGRAPH_MARK_TALLY_KEYS.get(local, local)
    tally[local] = tally.get(local, 0) + 1


def materialize_accept_all(docx_bytes: bytes) -> bytes:
    """The bytes half of `materialize_accept_all_with_report` -- see that
    function for the full contract. Kept as the plain-bytes entry point
    every caller that does not need the disclosure report already uses."""
    return materialize_accept_all_with_report(docx_bytes)[0]


def accepted_revision_disclosure(report: dict[str, Any]) -> str | None:
    """The `normalization_notes` sentence(s) for a
    `materialize_accept_all_with_report` report, or None when there is
    nothing to disclose (issue #685).

    Three independent sentences, any of which may be absent:

      * what was accepted in MARKUP space beyond the `w:ins`/`w:del` text
        revisions `normalize_input`'s own per-paragraph notes already
        disclose -- formatting/property changes and tracked moves, named by
        kind and count;
      * what tracked PARAGRAPH-MARK revisions (issue #113) were stripped
        from the bytes WITHOUT their merge/split semantics being applied --
        the documented known limitation, now stated rather than left for
        the attorney to discover by diffing; and
      * what was LEFT IN PLACE because this module has no accept rule for
        it, named the same way. Reported, never silent.

    No sentence ends with the literal `"accepted-all into the operative
    draft."` tail: `frontend/src/toaster/receipt.ts::acceptedChangesSummary`
    COUNTS that exact tail and drops its whole summary line when it parses
    fewer sentences than it counted, so borrowing the tail here would
    silently suppress the per-edit summary the attorney already gets. These
    sentences are additive disclosure alongside it, not part of its count.
    """
    raw_accepted = (report.get("accepted") or {}).items()
    accepted = {
        name: count
        for name, count in raw_accepted
        if name not in ("ins", "del") and name not in _PARAGRAPH_MARK_DISCLOSURE_NAMES
    }
    paragraph_marks = {
        name: count for name, count in raw_accepted if name in _PARAGRAPH_MARK_DISCLOSURE_NAMES
    }
    unapplied = report.get("unapplied") or {}
    sentences: list[str] = []
    if accepted:
        sentences.append(
            "Pending formatting and move revisions ("
            + ", ".join(f"{count} {name}" for name, count in sorted(accepted.items()))
            + ") were accepted into the operative draft before review."
        )
    if paragraph_marks:
        # Markup-only, deliberately: `_splice_accept_all` removes the
        # marker but never merges or splits the `<w:p>` siblings it named
        # (its own KNOWN LIMITATION section). Saying "accepted" without
        # that qualifier would claim a paragraph restructure the delivered
        # redline does not contain.
        named = ", ".join(
            f"{count} {_PARAGRAPH_MARK_DISCLOSURE_NAMES[name]}" + ("" if count == 1 else "s")
            for name, count in sorted(paragraph_marks.items())
        )
        sentences.append(
            f"Pending tracked paragraph-mark revisions ({named}) were accepted "
            f"as markup only: the proposed paragraph merge or split is not "
            f"applied, so the operative draft and the delivered redline keep "
            f"the original paragraph structure."
        )
    if unapplied:
        sentences.append(
            "Revision markup with no accept rule was left in place ("
            + ", ".join(f"{count} {name}" for name, count in sorted(unapplied.items()))
            + ")."
        )
    return " ".join(sentences) if sentences else None


def materialize_accept_all_with_report(docx_bytes: bytes) -> tuple[bytes, dict[str, Any]]:
    """
    Physically accept every pending tracked change in `word/document.xml`,
    returning `(materialized_bytes, report)` where `report` is
    `{"accepted": {<local tag name>: count}, "unapplied": {...}}` --
    what was accepted, and what revision markup this module has no rule for
    and therefore left in place (issue #685; `accepted_revision_disclosure`
    turns it into the `normalization_notes` sentence).

    Every `<w:del>` element is removed INCLUDING its content, and every
    `<w:ins>` element is unwrapped (its children spliced into its parent,
    the wrapper dropped) -- everywhere in the part, at any nesting depth.
    Since issue #685 the same two dispositions also accept the
    counterparty's pending FORMATTING revisions (`PROPERTY_CHANGE_TAGS`,
    removed -- the element records the PREVIOUS properties, so dropping it
    keeps the current ones) and tracked MOVES (`w:moveFrom` and the move
    range markers removed, `w:moveTo` unwrapped). Before that, those rode
    through untouched into the delivered redline, where Word showed them as
    the counterparty's own "Formatted: ..." revisions sitting beside our
    edits.

    When there is NOTHING to accept the input `docx_bytes` are returned
    unchanged, byte for byte -- no re-zip, no re-serialization, and no
    round-trip verification of a document this stage never altered. That is
    what lets a caller run this unconditionally instead of guessing from
    text-space signals whether byte-space has anything to do (a document
    whose only pending revisions are formatting ones produces no
    per-paragraph accept note at all, so the pre-#685 "only materialize when
    `normalization_notes` is present" gate never fired for it).
    Touches nothing else: every other zip entry is copied through
    byte-for-byte, and no other tag or attribute in `word/document.xml` is
    ever modified (`_splice_accept_all`'s own contract).

    This is issue #563's physical half of accept-all: `normalize_paragraphs`
    already accepts a paragraph's pending changes in TEXT SPACE (the
    `resulting_text` the model reads and a block transcript is proven
    against); this
    function applies the identical disposition to the BYTES, so a caller
    threading its output through
    `redline_generate.generate_redline_from_blocks`'s
    `normalized_docx_bytes` gets `redline_block_apply.apply_block_transcript`
    operating on a document that already carries no pending markup of its
    own -- only the toaster's own new redline lands on top of it, matching
    this issue's decided product posture ("the redline is delivered ON the
    accepted document, and that fact is disclosed").

    KNOWN LIMITATION (issue #563 follow-up): "operate on one canonical,
    already-accepted document" is accurate for revisions to run CONTENT, but
    not yet for an accepted deleted PARAGRAPH MARK (`<w:pPr><w:rPr><w:del/>
    </w:rPr></w:pPr>`, Word's record of a proposed paragraph merge) --
    `_splice_accept_all` strips that marker like any other `<w:ins>`/
    `<w:del>` but does not merge the two `<w:p>` siblings it joined, so a
    paragraph carrying both a content revision and a deleted paragraph mark
    still materializes as TWO `<w:p>` elements, one logical paragraph short
    of what `normalize_paragraphs`'s TEXT-space reading (and therefore what
    the model reviewed) already treats as one. The delivered redline is
    otherwise on the accepted document, but the attorney's own diff against
    their original will show this one paragraph as a spurious split rather
    than a clean merge. See `_splice_accept_all`'s own docstring for the
    mechanism and `tests/test_accept_all_materializer.py` for the fixture
    pinning this as current behavior. The limitation is no longer SILENT,
    though (issue #113): the report's `accepted` tally names the paragraph
    marks under their own keys and `accepted_revision_disclosure` states,
    in the same `normalization_notes` the attorney reads, that the merge or
    split was not applied.

    Round-trips through `redline_generate.verify_docx_round_trip` before
    returning -- raises `ValueError` (that function's own exception) rather
    than ever handing a caller bytes that do not open. That check covers
    every document this function REWRITES; the nothing-to-accept case above
    returns the caller's own bytes untouched and is deliberately not put
    through it, so running this unconditionally can never turn a document
    the stage did not alter into a refusal.

    Uses the SAME guarded `ET.register_namespace` discipline
    `scripts/ooxml_util.py` owns (issue #560/#561): a real
    uploaded document can declare a namespace prefix ElementTree's own
    serializer would refuse to register (`ns<digits>`, reserved for its own
    auto-generated bindings) or declare a prefix on a non-root element that
    ElementTree hoists to the root on serialization --
    `ooxml_util.register_declared_namespaces` /
    `merge_hoisted_namespaces` handle both; reused here rather than
    reimplemented so the two directions (block-transcript redline write vs.
    accept-all materialization) can never drift apart on this.
    """
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        infos = zf.infolist()
        originals = {info.filename: zf.read(info.filename) for info in infos}

    if ALLOWED_DOCUMENT_PART not in originals:
        raise ValueError(f"Not a valid WordprocessingML .docx: {ALLOWED_DOCUMENT_PART} is missing.")

    original_document_xml = originals[ALLOWED_DOCUMENT_PART].decode("utf-8")
    original_root_open_tag = ooxml_util.root_open_tag(original_document_xml)
    # The same call `redline_generate.inject_export_marker_and_footnotes`
    # makes: every prefix the document declares ANYWHERE (not just on the root) is
    # registered so ElementTree picks matching prefixes for anything it
    # re-serializes, guarded against the reserved `ns<digits>` pattern.
    ooxml_util.register_declared_namespaces(
        ooxml_util.declared_namespaces_anywhere(original_document_xml)
    )

    root = ET.fromstring(originals[ALLOWED_DOCUMENT_PART])  # noqa: S314
    accepted: dict[str, int] = {}
    _splice_accept_all(root, accepted)
    # Whatever revision markup survives the splice is, by definition, a kind
    # it has no rule for -- reported, never silently passed through.
    report: dict[str, Any] = {
        "accepted": accepted,
        "unapplied": _unapplied_revision_markup(root),
    }
    if not accepted:
        # Nothing was accepted, so the materialized document IS the input.
        # Returning it verbatim keeps this a true no-op (byte-identical, and
        # a document this stage never altered is never put through a
        # round-trip that could fail it) while the report still discloses
        # any unapplied markup found.
        return docx_bytes, report

    # Serialize the (mutated) tree, then splice the ORIGINAL root start tag
    # back in verbatim, merged with any namespace the serializer hoisted --
    # same "Preserve" technique ooxml_util.py documents at length.
    serialized = ET.tostring(root, encoding="unicode")
    auto_root_open_tag = ooxml_util.root_open_tag(serialized)
    body_and_close = serialized[len(auto_root_open_tag) :]
    root_open_tag = ooxml_util.merge_hoisted_namespaces(original_root_open_tag, auto_root_open_tag)
    new_document_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + root_open_tag.encode("utf-8")
        + body_and_close.encode("utf-8")
    )

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as zf_out:
        for info in infos:
            data = (
                new_document_xml
                if info.filename == ALLOWED_DOCUMENT_PART
                else originals[info.filename]
            )
            zf_out.writestr(info, data)

    materialized_bytes = out_buf.getvalue()
    redline_generate.verify_docx_round_trip(materialized_bytes)
    return materialized_bytes, report


# ---------------------------------------------------------------------------
# Normalization (delegates the documented rule to normalize_input.py)
# ---------------------------------------------------------------------------

#: Format of a logical-paragraph block id (issue #619): `p` + the 1-based
#: document-order position, zero-padded to four digits (`p0001`, `p0042`).
#: Four digits is a display width, not a ceiling -- position 10000 simply
#: renders as `p10000` and stays unique and ordered.
BLOCK_ID_FORMAT = "p%04d"

#: `normalize_paragraphs`' `extraction_status` value when some text-bearing
#: markup was met that the extractor does not recognise and so did not read
#: (W7-1). The key is absent when everything was read.
EXTRACTION_STATUS_DEGRADED = "degraded"


def _block_id(position: int) -> str:
    """The block id for a 1-based logical-paragraph position. Single
    definition so the id format can never drift between the stamping site
    and any reader (issue #619)."""
    return BLOCK_ID_FORMAT % position


def build_block_map(
    normalized_paragraphs: list[dict[str, Any]],
) -> "OrderedDict[str, dict[str, Any]]":  # noqa: UP037
    """
    Addressing view over `normalize_paragraphs`' logical-paragraph records
    (issue #619): an ORDERED mapping `block_id -> {"text", "heading",
    "physical_spans", "index"}`, in document order.

    This is the lookup half of the block-addressing foundation for
    model-authored redline transcripts (Candidate E): the model names a
    `block_id` and a reader resolves it here, instead of having to prove a
    document-wide-unique quote.

    `index` is the 0-based position of the record in
    `normalized_paragraphs` -- i.e. `int(block_id[1:]) - 1` for ids this
    module stamped -- so a caller holding only the map can still index back
    into the paragraph list it was built from. `physical_spans` is the
    record's own span list (issue #564), passed through unchanged: this
    function never re-derives spans, and a block's `text`/`heading` are the
    record's own values, so `build_block_map(paras)[bid]["text"]` is always
    exactly that paragraph's `text`.

    Fails closed rather than inventing addressing: a record with no
    `block_id`, or a duplicate id, raises `ValueError`. A block map is only
    trustworthy if it is 1:1 with the paragraphs it addresses.
    """
    block_map: "OrderedDict[str, dict[str, Any]]" = OrderedDict()  # noqa: UP037
    for index, paragraph in enumerate(normalized_paragraphs):
        block_id = paragraph.get("block_id")
        if not block_id:
            raise ValueError(
                f"normalized paragraph at index {index} carries no block_id; "
                "block ids are stamped by normalize_paragraphs() and must not "
                "be stripped downstream."
            )
        if block_id in block_map:
            raise ValueError(
                f"duplicate block_id {block_id!r} at index {index}: block ids "
                "must be 1:1 with logical paragraphs."
            )
        block_map[block_id] = {
            "text": paragraph.get("text", ""),
            "heading": paragraph.get("heading", "<untitled>"),
            "physical_spans": paragraph.get("physical_spans", []),
            "index": index,
        }
    return block_map


def normalize_paragraphs(raw_paragraphs: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Applies `scripts/normalize_input.py`'s documented per-paragraph
    accept/reject rule (`_normalize_paragraph` -- the exact function that
    module's docstring names this stage as the caller of) to each raw
    extracted paragraph.

    Unlike `normalize_input.normalize()`, this does NOT flatten the result
    into one joined `clean_body` string -- it returns a structured
    paragraph list, `[{"heading": ..., "text": ..., "physical_spans": [...],
    "block_id": ...}, ...]`, matching the retired standard-form diff's /
    `backend/src/corpus.py` draft-input contract (see module docstring), so
    each paragraph stays independently anchorable downstream.
    `physical_spans` is ADDITIVE (issue #564) and so are `block_id` (issue
    #619) and `heading_p_index`/`heading_source_text` (issue #645): existing
    readers of `heading`/`text` alone are unaffected.

    `block_id` is an IMMUTABLE, CODE-ASSIGNED address for the logical
    paragraph -- `BLOCK_ID_FORMAT % position`, 1-based over the logical
    paragraphs in document order (`p0001`, `p0002`, ...). It is assigned
    exactly once per review, here, from the materialized bytes, and is
    never reused for a different paragraph and never renumbered downstream:
    everything after this stage treats it as an opaque handle. This is the
    addressing foundation for model-authored redline transcripts, where a
    block is named by id instead of by a quote that must be proven
    document-wide unique. `build_block_map()` (above) is the lookup view.
    Because a document normalizes all-or-nothing (below), the ids are dense
    and gapless whenever any are returned at all.

    A document normalizes iff every paragraph normalizes -- one
    un-normalizable paragraph fails the whole document closed, same
    all-or-nothing rule as `normalize_input.normalize()`.

    A raw record carrying `"emits_block": False` (issue #93 fix round 2) is
    normalized exactly like any other -- every physical paragraph goes
    through `_normalize_paragraph`, its disposition note is collected, and a
    malformed revision among them still fails the whole document closed --
    but it contributes NO entry to `paragraphs` and consumes no `block_id`.
    See `extract_document_paragraphs` for the one shape that produces it (a
    paragraph struck in full before the document's first clause boundary,
    which is an empty spacer in the materialized bytes Stage 5 re-extracts
    from) and why a block there would desync the two reads' ids.

    A raw record's `"extraction_notes"` (issue #114) are disclosure
    sentences about `<w:p>`s `extract_document_paragraphs` DROPPED before
    grouping -- a `TOC`/`INDEX` field's generated result -- so there is no
    physical paragraph left to run `_normalize_paragraph` over and produce
    them. They are folded into `normalization_notes` verbatim, and are
    collected BEFORE the notes-only `continue` below so a group that emits
    no block still discloses them. Additive: absent for every group a caller
    hand-built without them.

    Each heading's PHYSICAL paragraphs (`raw_paragraphs[i]
    ["physical_paragraphs"]`, see `extract_document_paragraphs`'s
    docstring) are normalized INDEPENDENTLY -- `_normalize_paragraph` is
    called once per physical paragraph, never once over a combined
    multi-sibling text/revisions blob. This is what keeps an accept-all
    disposition on one sibling's lone pending tracked change from
    overwriting (and silently dropping) another sibling's plain clause
    text under the same heading; the siblings' clean texts are only
    joined together AFTER each has normalized on its own.

    Sibling clean texts are joined with `"\\n"` (issue #564; was `" "`
    before this issue) -- `scripts/text_fold.py`'s whitespace-collapse
    fold treats a newline exactly like a space, so this changes no
    matching outcome, but it makes the physical-paragraph join visible in
    TEXT space, distinct from the `"\\n\\n"` a caller (`review_spine.py`)
    uses to join separate LOGICAL paragraphs together. `physical_spans` is
    the `[start, end)` character range each physical paragraph's own clean
    text occupies in the joined `text`, in order -- concatenating
    `text[s:e]` for each span with `"\\n"` between reconstructs `text`
    exactly. This is what lets `scripts/redline_block_apply.py` (issue
    #564) tell an edit span that stays within one physical `<w:p>` (it can
    be written as a tracked change) from one that spans a join (proven, but
    nowhere for a PHYSICAL-paragraph writer to put the edit --
    `spans_physical_paragraph`).
    A physical paragraph whose own clean text is empty (e.g. one entirely
    inside a `<w:ins>` still pending, or a hidden-text-only paragraph)
    contributes no entry to `physical_spans` and no `"\\n"` join, same as
    it always contributed nothing to the joined text.

    `physical_p_indexes` is the IDENTITY list parallel to `physical_spans`
    (issue #621 fix round 1): entry i is the `<w:p>` position (0-based, in
    the part's preorder `w:p` numbering -- `docx_editor`'s own numbering
    minus one) that span i's clean text came from. A writer resolving a
    block back onto the live document uses this instead of scanning for the
    first `<w:p>` whose text is equal: the normalizer's clean text is
    `.strip()`ped and drops hidden text, so a paragraph can fail to match
    itself, and a forward text scan then slides onto a LATER paragraph with
    the same text and writes the edit into the wrong clause. An entry is
    None when `raw_paragraphs` was hand-built without `p_index`.

    `heading_p_index` / `heading_source_text` are the same kind of carried
    identity for the block's HEADING element (issue #645), passed through
    from `extract_document_paragraphs` unchanged: the boundary `<w:p>`'s own
    position in that preorder numbering, and the text it carries. They are
    what lets `delete_block` tell that striking a clause would leave its
    heading with nothing under it, and leave `[Intentionally omitted.]` there
    instead (issue #646). A record whose `heading_p_index` is None has no
    heading paragraph at all -- the implicit leading group, or a hand-built
    caller -- and a writer must read that as "no heading can be left empty
    here", never as an index to guess at.

    When `heading_p_index` is not None, this function also runs
    `_normalize_paragraph` over the heading `<w:p>` ITSELF -- its
    `heading_source_text` and `heading_revisions` (issue #98) -- exactly
    like any physical sibling: a pending tracked change on the heading
    paragraph produces the same "accepted-all into the operative draft"
    disposition note physical paragraphs get (added to `normalization_notes`
    below, never silent), and a malformed revision record on the heading
    fails the whole document closed, same as one on any sibling. The
    resulting `clean_text` from that call is discarded -- `heading` was
    already computed from the same accept-all text one level up, in
    `extract_document_paragraphs` -- only the note and the fail-closed check
    matter here.

    Returns:
      {"status": "normalized", "paragraphs": [...],
       "normalization_notes": "..."}   (notes key present only when one or
                                         more pending tracked changes were
                                         accepted-all -- never silent)
      or
      {"status": "unnormalizable_input",
       "analysis_report": <issue #38 artifact, docs/output-contract.md>}
    """
    fail_notes: list[str] = []
    # Structured sub-reason for the fail-closed path (issue #100), same
    # first-wins convention as `normalize_input.normalize`: the FIRST
    # failing paragraph (heading or physical) whose `_normalize_paragraph`
    # result carries a `reason_detail` sets it for the whole document; most
    # fail-closed branches set none, which is read below as "no
    # sub-classification beyond `reason='unnormalizable_input'`".
    fail_reason_detail: str | None = None
    accept_notes: list[str] = []
    clean_paragraphs: list[dict[str, Any]] = []
    extraction_degraded = False

    for paragraph in raw_paragraphs:
        extraction_degraded = extraction_degraded or bool(paragraph.get("extraction_degraded"))
        # Issue #114. Extraction-level disclosure that belongs to no
        # physical `<w:p>` here, because the `<w:p>`s it is about were
        # dropped by `extract_document_paragraphs` before grouping (a
        # `TOC`/`INDEX` field's generated result). Collected FIRST so it is
        # still disclosed for a notes-only group, which `continue`s below
        # before any block is emitted. Absent for every other group and for
        # any caller that hand-built raw paragraphs.
        accept_notes.extend(paragraph.get("extraction_notes", []))

        heading = paragraph.get("heading", "<untitled>")
        heading_p_index = paragraph.get("heading_p_index")
        heading_source_text = paragraph.get("heading_source_text", "")
        heading_revisions = paragraph.get("heading_revisions", [])
        physical_paragraphs = paragraph.get("physical_paragraphs", [])

        clean_texts: list[str] = []
        clean_p_indexes: list[Any] = []
        paragraph_failed = False

        # The boundary `<w:p>` ITSELF, run through the same accept/reject
        # rule as every physical sibling below (issue #98). Before this, a
        # heading's own pending `w:ins`/`w:del` was accepted into `heading`
        # (via `extract_document_paragraphs`'s `operative_text`) with no
        # note anywhere and no fail-closed check on a malformed revision --
        # `heading_p_index is not None` is the guard for "there IS a real
        # heading `<w:p>` to check"; the implicit leading/preamble groups
        # have none (see `extract_document_paragraphs`) and always carry
        # `heading_revisions == []`, so this is a no-op for them. The
        # resulting `clean_text` is deliberately NOT used to override
        # `heading` -- `clause_boundaries.clean_heading_text` already
        # computed the accepted heading label from the same accept-all
        # `resulting_text`; only the disclosure note and the fail-closed
        # check matter here.
        if heading_p_index is not None:
            heading_result = normalize_input._normalize_paragraph(
                {
                    "heading": heading,
                    "text": heading_source_text,
                    "revisions": heading_revisions,
                }
            )
            if not heading_result["normalizable"]:
                fail_notes.append(heading_result["note"])
                if fail_reason_detail is None and heading_result.get("reason_detail"):
                    fail_reason_detail = heading_result["reason_detail"]
                paragraph_failed = True
            elif heading_result.get("note"):
                accept_notes.append(heading_result["note"])

        for physical in physical_paragraphs:
            result = normalize_input._normalize_paragraph(
                {
                    "heading": heading,
                    "text": physical.get("text", ""),
                    "revisions": physical.get("revisions", []),
                }
            )
            if not result["normalizable"]:
                fail_notes.append(result["note"])
                if fail_reason_detail is None and result.get("reason_detail"):
                    fail_reason_detail = result["reason_detail"]
                paragraph_failed = True
                continue
            if result["clean_text"]:
                clean_texts.append(result["clean_text"])
                clean_p_indexes.append(physical.get("p_index"))
            if result.get("note"):
                accept_notes.append(result["note"])

        if paragraph_failed:
            continue

        if not paragraph.get("emits_block", True) and not clean_texts:
            # A NOTES-ONLY group (issue #93 fix round 2): its physical
            # paragraphs have been normalized above -- so their accept-all
            # disposition is in `accept_notes` and a malformed record among
            # them has already failed the document closed -- but the group
            # gets no `block_id`, because the same `<w:p>`s are empty spacers
            # in the materialized bytes Stage 5 re-extracts from and produce
            # no block there either. See `extract_document_paragraphs`.
            #
            # `and not clean_texts` is the safety half of that, deliberately
            # belt-and-braces: the request only ever comes from a paragraph
            # whose operative text is empty, so there is nothing to keep --
            # but if any clean text DID survive normalization here, it would
            # also survive into the materialized bytes, which would then be
            # no spacer and would open the implicit leading group after all.
            # Emitting the block is both the correct grouping in that case
            # and the one that cannot silently drop clause text.
            continue

        text = "\n".join(clean_texts)
        physical_spans: list[list[int]] = []
        pos = 0
        for clean_text in clean_texts:
            physical_spans.append([pos, pos + len(clean_text)])
            pos += len(clean_text) + 1  # +1 for the "\n" join just written

        clean_paragraphs.append(
            {
                "heading": heading,
                # Identity of the boundary `<w:p>` the heading came from, and
                # that paragraph's own pre-clean text, carried through from
                # `extract_document_paragraphs` (issue #645). Additive, like
                # `physical_spans` and `block_id` before it: no existing
                # reader of `heading`/`text` is affected. Both are
                # None/`""` for the implicit leading group and for any caller
                # that hand-built raw paragraphs without them, which a writer
                # must treat as "this block has no heading element" rather
                # than as an index to guess at.
                "heading_p_index": heading_p_index,
                "heading_source_text": heading_source_text,
                "text": text,
                "physical_spans": physical_spans,
                # Identity, parallel to `physical_spans` (issue #621 fix
                # round 1): the `<w:p>`'s own 0-based position in the part's
                # preorder `w:p` numbering, carried through from
                # `extract_document_paragraphs`. An entry is None when the
                # caller hand-built raw paragraphs without `p_index`, which a
                # writer must treat as "no identity" and fail closed on
                # rather than fall back to matching text.
                "physical_p_indexes": clean_p_indexes,
                # Immutable, code-assigned block id (issue #619). 1-based
                # document order over LOGICAL paragraphs, zero-padded to
                # four digits. Assigned exactly once per review, from the
                # materialized bytes; never reused, never renumbered.
                "block_id": _block_id(len(clean_paragraphs) + 1),
            }
        )

    if fail_notes:
        normalize_result: dict[str, Any] = {
            "normalizable": False,
            "normalization_notes": " ".join(fail_notes),
        }
        if fail_reason_detail:
            normalize_result["reason_detail"] = fail_reason_detail
        return {
            "status": "unnormalizable_input",
            "analysis_report": normalize_input.build_unnormalizable_report(normalize_result),
        }

    out: dict[str, Any] = {"status": "normalized", "paragraphs": clean_paragraphs}
    if accept_notes:
        out["normalization_notes"] = " ".join(accept_notes)
    if extraction_degraded:
        # W7-1. Additive, and absent on every document whose text was read
        # in full. `status` stays "normalized" -- every caller branches on
        # it, and the text that WAS read is as trustworthy as ever -- while
        # this key and the `normalization_notes` sentence beside it say that
        # some text-bearing markup was not read at all.
        out["extraction_status"] = EXTRACTION_STATUS_DEGRADED
    return out


def extract_and_normalize(docx_bytes: bytes) -> dict[str, Any]:
    """Full stage: allowlisted OOXML extraction, then the documented
    normalization rule. See `extract_document_paragraphs` and
    `normalize_paragraphs`."""
    raw_paragraphs = extract_document_paragraphs(docx_bytes)
    return normalize_paragraphs(raw_paragraphs)


# ---------------------------------------------------------------------------
# Pointer-only pipeline-stage entry point (issue #19 convention)
# ---------------------------------------------------------------------------


def run_stage(
    event: dict[str, Any],
    *,
    fetch_docx_bytes: Callable[[str], bytes],
    store_json: Callable[[str, dict[str, Any]], None],
) -> dict[str, Any]:
    """
    Step Functions task-shaped entry point. POINTER-ONLY PAYLOAD RULE
    (issue #19, matching infra/lambda/review_stage/handler.py): `event` and
    the returned dict carry `review_id` / `owner_sub` / S3 keys / status /
    reason only -- never document text, so nothing substantive ever passes
    through Step Functions execution history.

    `fetch_docx_bytes(s3_key) -> bytes` and
    `store_json(s3_key, obj) -> None` are injected so this stage runs fully
    offline in tests (moto/fakes) without a hard boto3 dependency here; a
    real S3-backed Lambda handler wiring this in is a follow-up, not part
    of this pure-Python slice.

    Input event shape:
      {"review_id": ..., "owner_sub": ..., "upload_s3_key": "uploads/..."}

    Output (success):
      {"review_id": ..., "status": "EXTRACTED", "normalized_s3_key": "intermediate/..."}

    Output (fail-closed, issue #38):
      {"review_id": ..., "status": "ERROR",
       "reason": "unnormalizable_input", "analysis_report_s3_key": "outputs/<review_id>/analysis-report.json"}
    """
    review_id = event["review_id"]
    owner_sub = event.get("owner_sub", "")
    upload_key = event["upload_s3_key"]

    docx_bytes = fetch_docx_bytes(upload_key)
    result = extract_and_normalize(docx_bytes)

    if result["status"] == "unnormalizable_input":
        # Scoped to exactly ``outputs/<review_id>/`` so the report file is
        # downloadable through backend/src/download.py, whose
        # _validate_s3_key_bound_to_review rejects any output key carrying an
        # owner_sub segment (issue #71 AC2). The normalized-intermediate key
        # below is NOT downloaded through that path, so it keeps its
        # owner-partitioned prefix.
        report_key = f"outputs/{review_id}/analysis-report.json"
        store_json(report_key, result["analysis_report"])
        return {
            "review_id": review_id,
            "status": "ERROR",
            "reason": "unnormalizable_input",
            "analysis_report_s3_key": report_key,
        }

    normalized_key = f"intermediate/{owner_sub}/{review_id}/normalized.json"
    payload: dict[str, Any] = {"paragraphs": result["paragraphs"]}
    if "normalization_notes" in result:
        payload["normalization_notes"] = result["normalization_notes"]
    if "extraction_status" in result:
        payload["extraction_status"] = result["extraction_status"]
    store_json(normalized_key, payload)

    return {
        "review_id": review_id,
        "status": "EXTRACTED",
        "normalized_s3_key": normalized_key,
    }


def main() -> None:  # pragma: no cover - manual/CLI smoke entry point
    """CLI smoke test over the module's own source-tree fixture, if present."""
    fixture = (
        SCRIPTS_DIR.parent
        / "tests"
        / "fixtures"
        / "extraction_normalization_80"
        / "clean-standard-form.SYNTHETIC.docx"
    )
    if not fixture.exists():
        print(f"No smoke fixture at {fixture}; nothing to do.")
        return
    result = extract_and_normalize(fixture.read_bytes())
    print(f"status={result['status']}")
    if result["status"] == "normalized":
        print(f"{len(result['paragraphs'])} paragraph(s) extracted")


if __name__ == "__main__":
    main()
    sys.exit(0)
