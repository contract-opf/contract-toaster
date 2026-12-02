#!/usr/bin/env python3
"""
Block-transcript compiler (issues #621, #622): a DETERMINISTIC compiler from
a PROVEN block transcript (`scripts/block_transcript.py`, issue #620) to
OOXML tracked changes -- sub-block SPAN edits (#621) and whole-block ops
(#622) alike.

This is the write half of Candidate E. `block_transcript.validate_block_
patches()` proves a model-authored transcript against the document's own
bytes and hands back, per block, an ordered list of `keep`/`delete`/`insert`
ops with TRUE character offsets into that block's real text. This module
turns those offsets into `<w:ins>`/`<w:del>` markup, and does the three
things the retired quote path (issue #379, deleted by issue #628) could
not:

1. **Multiple surgical edits inside one paragraph.** The quote path
   re-located each patch document-wide and refused anything that matched
   twice; two edits landing in one paragraph then produced two `<w:del>`
   siblings that its footnote pass could not tell apart. Here the edits are
   already addressed by offset, so a paragraph carrying three edits is
   ordinary: they are applied in DESCENDING offset order, which is what
   keeps every earlier offset valid as the paragraph mutates underneath.
2. **Pure insertions.** The quote path could only `replace()`, so inserting
   a clause meant deleting a span and re-inserting it with the addition --
   a spurious `<w:del>` a reviewer has to read past. A transcript's `insert`
   with no adjacent `delete` is compiled here as a `<w:ins>` alone (see
   `_apply_pure_insertion`).
3. **Footnotes keyed by issue, not by paragraph position.**
   `redline_generate._find_patched_paragraph` locates a footnote's home with
   `p.find(w:del)` -- the FIRST `<w:del>` in the paragraph -- which
   misattributes every rationale after the first whenever one paragraph
   carries two edits -- the quote patcher's own docstring documented that
   bug. Here each issue's footnote reference is placed inside an
   `<w:ins>` located BY REVISION ID, so attribution cannot drift no matter
   how many issues share a paragraph.

## The four passes, and why they are separate

**Pass 1 -- `docx_editor`.** Every REPLACEMENT (a `delete` span, with or
without an adjacent `insert`) goes through the pinned `docx-editor` package's
own `Document.replace()`/`Document.delete()`, addressed by
`paragraph=`/`occurrence=` exactly as the quote patcher did.
The occurrence index is COMPUTED from the proven offset -- the count of
matches of the source substring strictly before it -- rather than requiring
the substring to be document-unique, which is what makes "the transcript
edits the SECOND of two identical spans" expressible at all.

**Pass 2 -- owned XML.** Pure insertions are ours: `docx-editor` exposes only
anchor-text-addressed `insert_after`/`insert_before`, which would reintroduce
the very quote-uniqueness burden block addressing exists to remove (and
cannot express an insertion at offset 0 at all). `_apply_pure_insertion`
walks the paragraph's run children accumulating accepted-view text length in
the EXTRACTOR's coordinates (`_extractor_view_runs` -- the ones the
transcript was proven in), splits the
run containing the offset, and writes a `<w:ins>` holding a new run that
carries the split run's own `<w:rPr>` so the inserted text keeps the
surrounding formatting. This pass also rewrites `w:date` on exactly pass 1's
new revisions (the quote patcher did the same) --
`docx-editor` always stamps "now" and exposes no way to inject a
caller-supplied timestamp.

Pass 2 runs AFTER pass 1, so a pure insertion's offset must be translated
across whatever pass 1 changed in that paragraph. That translation is exact
and needs no re-matching: each replacement in the paragraph shifts every
later offset by `len(new_text) - len(source_text)` in the accepted view (a
tracked deletion leaves `<w:delText>`, which the accepted view excludes; a
tracked insertion adds `<w:t>`, which it includes). A pure insertion's offset
is always a segment BOUNDARY -- never inside a delete span -- so it can never
land in the middle of something pass 1 rewrote.

**Pass 3 -- whole-block ops (issue #622).** Also ours, and in the SAME
owned-XML tree pass 2 opened, because both write markup `docx-editor` has no
API for. It runs after pass 2 for one structural reason: every earlier pass
addresses paragraphs by their preorder `<w:p>` INDEX, and
`insert_block_after` adds a `<w:p>`, which renumbers every paragraph after
it. Inside the pass that renumbering is harmless, because every op's target
was resolved to an ELEMENT before the first insertion and is held by
reference from then on -- a new sibling `<w:p>` changes no reference. Several
insertions naming one anchor chain off the previous one rather than off the
anchor again, which is what keeps them in transcript order. See "Whole-block
ops" below.

**Pass 4 -- footnotes.** `inject_issue_footnotes` appends each issue's
`<w:footnoteReference>` run inside the first `<w:ins>` IN DOCUMENT ORDER
whose `w:id` this call recorded for that issue. Both runs carrying the
footnote's NUMBER name the `FootnoteReference` character style and the body
paragraph names `FootnoteText`, and `_footnote_styles_part` appends whichever
of those two definitions `word/styles.xml` is missing -- without them the
number renders as ordinary inline text (issue #647), which is what the owner
read in the first production redline.

## Footnote bodies are themselves tracked (issue #615)

Open issue #615 reports that the rationale footnote BODY is written as plain
runs, so reject-all strips the reference and leaves an orphaned note while
accept-all silently promotes machine-authored commentary to permanent
document text. This module does not reproduce that shape: the footnote body's
text run is wrapped in its own `<w:ins>` carrying `w:id`/`w:author`/`w:date`,
matching the reference run that points at it, so accept-all yields a footnote
that is unambiguously attributable and reject-all leaves no text behind.
(The empty `<w:footnote>` shell itself remains -- OOXML has no tracked-change
representation for "this footnote element should not exist" -- but it renders
nothing and holds no content.)

## Fail-closed, per edit

Nothing here guesses. Every condition that would require a guess is a
structured per-edit failure the caller routes into the analysis report, and
it never blocks the other edits in the batch:

- `unknown_block_id` / `block_text_changed`: the proven transcript does not
  describe THIS document's bytes. A transcript is only proof of the document
  it was proven against.
- `spans_physical_paragraph`: a `delete` span crosses a physical `<w:p>`
  boundary inside one logical block (blocks join sibling `<w:p>`s with
  `"\\n"`; `physical_spans` records where). `docx_editor` edits PHYSICAL
  paragraphs, so there is nowhere to write one tracked change across the
  join -- and this module never attempts a cross-paragraph write.
  The one exception is a pure deletion that is exactly one whole physical
  paragraph plus the single join beside it (issue #24: how two live models
  struck a sentence that sits in a paragraph of its own). The join is the
  extractor's separator, not typed text, so it is compiled as the deletion
  of that paragraph's text (`_trim_whole_paragraph_join`) -- unless another
  edit of the block touches that paragraph, which stays refused. The
  paragraph mark stays, so the accepted copy keeps an EMPTY paragraph there,
  and when the paragraph is a numbered or bulleted item (`<w:numPr>`) that
  is an empty numbered item left behind, which can also shift the numbering
  of the items after it; the attorney has to remove it by hand.
- `paragraph_not_resolved`: the block's physical paragraph could not be
  resolved to the `<w:p>` it was extracted from -- either the normalized
  paragraphs carry no identity (`physical_p_indexes`) or that `<w:p>`'s
  accepted-view text is no longer the clean text the transcript was proven
  against. Resolution is by carried-through identity, NEVER by scanning for
  a `<w:p>` whose text happens to match (see
  `_resolve_physical_paragraphs`).
- `edit_not_applied`: `docx-editor` itself refused the edit.
- `insert_anchor_unsplittable`: the run holding a pure insertion's offset is
  not a plain `<w:p>`-level run this module can safely split (e.g. it sits
  inside somebody else's pending `<w:ins>`, or carries markup beyond a single
  `<w:t>`).
- `block_op_unsupported_in_table`: a WHOLE-BLOCK op (`delete_block` /
  `insert_block_after`) whose block lives in a table cell -- v1 writes block
  ops for body and list paragraphs only. Span edits inside the cell are not
  affected.
- `delete_block_signature_ambiguous` / `delete_block_signature_block`: a
  `delete_block` whose block ends in signature-block lines the compiler
  cannot cleanly separate from the clause's own text, or whose every
  paragraph is a signature block. See "A trailing signature block is never
  struck" below. The detail names the block and counts paragraphs; it never
  quotes the document.
- `round_trip_verification_failed`: the assembled package did not re-open
  cleanly, so no bytes are returned at all.
- `projection_verification_failed` (issue #623): the assembled package
  re-opened cleanly but failed one of the three PROJECTION PROOFS
  (`scripts/redline_projections.py`) -- see "The projection gate" below.
  BATCH-level, and the one failure here that does block every edit in the
  batch: the proofs are statements about the whole document.

## Whole-block ops (issue #622)

`proven["block_ops"]` -- the operations that name no sub-block span -- are
compiled here too, as a THIRD writer pass over the same owned XML tree, so
the pipeline can finally propose a new clause or strike an entire one
instead of degrading those issues to flag-only:

- **`delete_block`.** Every run of every physical `<w:p>` of the block is
  wrapped in a `<w:del>`, its `<w:t>` retagged `<w:delText>` (and
  `<w:instrText>` retagged `<w:delInstrText>`) -- `<w:t>` inside a `<w:del>`
  is the common, incorrect shortcut that renders wrong in Word's Reviewing
  pane (`_DELETED_TEXT_TAGS` below carries the rule and its rationale). The
  paragraph MARK is marked deleted too
  (`<w:pPr><w:rPr><w:del/></w:rPr></w:pPr>`), which is what makes the
  deletion a WHOLE-paragraph one rather than "a paragraph emptied of text":
  without it, accepting the change leaves the pilcrow and therefore a blank
  paragraph behind. (`scripts/extraction_normalization_stage.py`'s
  accept-all materializer documents the mirror-image limitation in its
  `_splice_accept_all` KNOWN LIMITATION note: it strips such a marker
  without applying its merge semantics.)
  A clause's HEADING is a separate `<w:p>` from its body, so a delete that
  covers only the block's own paragraphs leaves a numbered heading with no
  clause under it in the ACCEPTED document (issue #645, seen in the first
  live-model redline). The OWNER's ruling on that artifact (issue #646) is
  that the heading STAYS and the emptied clause reads
  `block_transcript.OMITTED_CLAUSE_PLACEHOLDER` -- `[Intentionally
  omitted.]` -- so the clean copy shows a deliberate striking rather than
  what looks like a drafting mistake:

      3. Indemnification
      [Intentionally omitted.]

  `_plan_omitted_clause_placeholders` owns the rule and its guards: the
  placeholder goes in only when the batch leaves NOTHING under that heading
  (issue #646 kept issue #645's condition verbatim and swapped its action),
  and it is written into the block's LAST struck `<w:p>` -- whose paragraph
  MARK is therefore left undeleted, or accept-all would merge that paragraph
  away and the placeholder would have nowhere to live. A block the rule
  declines simply loses its body, which is the pre-#645 behaviour and never
  a wrong edit.
  **A trailing signature block is never struck.** The signature blocks at
  the end of an agreement have no heading of their own, so the extractor
  files them as physical paragraphs of the LAST numbered clause, and a
  delete that struck "every physical `<w:p>` of the block" struck them too:
  the accepted document came back unsigned, while rejecting it restored the
  original exactly, which is why no projection proof noticed.
  `signature_block.find_signature_tail` recognises that tail
  conservatively -- a paragraph is kept only if EVERY line of it is
  signature-shaped -- and the delete strikes only the paragraphs before it.
  The `[Intentionally omitted.]` placeholder goes in the last STRUCK `<w:p>`
  (the clause's own last body paragraph), so the accepted document reads
  heading, placeholder, then the untouched signature blocks. When the
  compiler cannot tell clause text from signature text it refuses the
  delete rather than guess in either direction: a paragraph that mixes prose
  with a signature line, or signature lines behind text the heuristic does
  not recognise, is `delete_block_signature_ambiguous`; a block that is
  nothing but a signature block is `delete_block_signature_block`. Both are
  per-edit failures, so the issue degrades to flag-only and sibling edits
  still land. The edit carries the retained text as `retained_text` for
  projection proof 2, which expects it after the placeholder.
  An `insert_block_after` still anchors on the block's LAST physical `<w:p>`,
  which is below the signature block when the anchor is the last clause --
  a separate behaviour this rule does not change.
  Two readers reconstruct a delete's outcome and both follow: the DERIVED
  `proposed_replacement_text`
  (`redline_generate.derived_replacement_text_by_issue`) is the placeholder
  for a whole-block strike that proposes no language of its own, and proof 2
  of the projection gate (`scripts/redline_projections.py`) expects the
  placeholder as that block's accepted text instead of the empty string.
  Proof 1 is unaffected: rejecting our revisions drops the `<w:ins>` and
  unwraps the `<w:del>`s, so the original clause comes back byte for byte.
- **`insert_block_after`.** A new `<w:p>` holding a single `<w:ins>`-wrapped
  run, placed after the anchor block's LAST physical `<w:p>`
  (`anchor_block_id == "start"` places it BEFORE the document's first
  block's first `<w:p>`). Its paragraph mark is marked INSERTED, the mirror
  of the delete case and for the same reason: a rejected insertion must not
  leave a stray pilcrow. The anchor's own `<w:pPr>` is inherited (minus
  `<w:rPr>`/`<w:sectPr>`/`<w:pPrChange>`) so a clause inserted into a
  numbered list is numbered like its neighbours, and the run carries the
  anchor's first `<w:rPr>` so it is formatted like them.

Both ops feed `revision_ids_by_issue`, so pass 4's per-`issue_key` footnote
anchoring covers them unchanged -- an inserted clause carries its issue's
rationale exactly as an in-place insertion does. (A paragraph-mark
`<w:ins>`/`<w:del>` lives inside `<w:pPr><w:rPr>`, which holds no run
content, so `inject_issue_footnotes` never anchors a reference on one.)

V1 scope is BODY and LIST paragraphs. A block op whose block lives in a
table cell is a structured `block_op_unsupported_in_table` failure naming
the op and the block: deleting a cell's only paragraph, or adding one, is a
table-structure edit (row/column semantics, `<w:cellDel>`/`<w:cellIns>`)
this module does not attempt. Within-cell SPAN edits are unaffected and
remain supported.

## Boundary whitespace (issue #644)

The one place this module touches model-authored text, and it is limited to
the ASCII space: when a kept span and an inserted span BOTH supply the space
at the boundary between them, accept-all reads a doubled space in the text a
lawyer sends out. `block_transcript.collapse_boundary_spaces` drops the
duplicate from the INSERT side only (the kept side is the document's own
bytes), leaving whitespace anywhere else -- interior doubles included --
exactly as authored. See that function for the full rule, what it
deliberately does not cover, and why it lives in `block_transcript` rather
than here: two other readers reconstruct the delivered text from the same
ops and have to apply the same rule to stay in agreement with it.

## The projection gate (issue #623)

`redline_generate.verify_docx_round_trip` proves the assembled package
OPENS. It says nothing about whether the tracked changes say what the
transcript said, so before any bytes are returned they must also pass
`redline_projections.verify_projections`: rejecting this call's revisions
reproduces the input document's block map exactly, accepting them reproduces
the final text of everything that actually applied, and no package part
changed outside the allowlist that module documents. A failure is
`projection_verification_failed` and NO document is delivered.

The proof is built from what ACTUALLY APPLIED, not from the transcript as
written -- this module fails closed per edit and never lets one edit's
failure block its siblings, so a batch that legitimately dropped one span
edit must still be provable.

## Out of scope (this issue)

Table row/column structural ops. Spine wiring, prompts and schema are
separate tickets too, and nothing here reads or writes S3, DynamoDB, or the
reconciled result shape.

Usage:
    from redline_block_apply import apply_block_transcript

    result = apply_block_transcript(
        docx_bytes,
        proven,                       # block_transcript.validate_block_patches(...)
        author="contract-toaster",
        timestamp_iso="2026-01-01T00:00:00Z",
        rationale_by_issue={"TERM-1": "Term shortened per position X."},
    )
    # result["docx_bytes"], result["applied"], result["failures"],
    # result["revision_ids_by_issue"]
    #
    # `proven["block_ops"]` (delete_block / insert_block_after) is compiled
    # by the same call -- each op reports one `applied`/`failures` entry
    # whose `kind` is the op name.
"""

from __future__ import annotations

import io
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import block_transcript  # noqa: E402
import docx_editor  # noqa: E402
import docx_parts  # noqa: E402
import extraction_normalization_stage  # noqa: E402
import ooxml_util  # noqa: E402
import redline_generate  # noqa: E402
import redline_projections  # noqa: E402
import signature_block  # noqa: E402

WORD_NS = ooxml_util.WORD_NS
XML_NS = ooxml_util.XML_NS
DOCUMENT_PART = ooxml_util.DOCUMENT_PART
FOOTNOTES_PART = "word/footnotes.xml"
STYLES_PART = docx_parts.STYLES_PART
RELS_PART = "word/_rels/document.xml.rels"
CONTENT_TYPES_PART = "[Content_Types].xml"

_w = ooxml_util.w
_pkg = redline_generate._pkg
_ct = redline_generate._ct

# `w16du:dateUtc` -- the OOXML "extensible date" `docx-editor` stamps
# alongside `w:date` on every revision it creates. Only rewritten when
# already present, never added: this module never invents markup
# `docx-editor` itself did not write.
_W16DU_DATE_ATTR = "{http://schemas.microsoft.com/office/word/2023/wordml/word16du}dateUtc"

# Per-edit failure reasons. Every one is fail-closed -- none has a
# "best effort" branch (see module docstring, "Fail-closed, per edit").
REASON_UNKNOWN_BLOCK_ID = "unknown_block_id"
REASON_BLOCK_TEXT_CHANGED = "block_text_changed"
REASON_SPANS_PHYSICAL_PARAGRAPH = "spans_physical_paragraph"
REASON_PARAGRAPH_NOT_RESOLVED = "paragraph_not_resolved"
REASON_EDIT_NOT_APPLIED = "edit_not_applied"
REASON_INSERT_ANCHOR_UNSPLITTABLE = "insert_anchor_unsplittable"
REASON_DOCUMENT_NOT_NORMALIZABLE = "document_not_normalizable"
REASON_ROUND_TRIP_FAILED = "round_trip_verification_failed"
# Issue #622: a whole-block op whose block lives in a table cell. Deleting a
# cell's paragraph or adding one is a TABLE-STRUCTURE edit (row/column
# semantics, `<w:cellDel>`/`<w:cellIns>`), not a body-paragraph edit, and v1
# does not attempt it. Within-cell SPAN edits are untouched by this rule.
REASON_BLOCK_OP_UNSUPPORTED_IN_TABLE = "block_op_unsupported_in_table"
# Issue #623: the assembled package failed one of the three PROJECTION
# PROOFS (`scripts/redline_projections.py`) -- rejecting this redline did not
# reproduce the source, accepting it did not reproduce the model-approved
# final text, or a package part changed that no redline may touch. Unlike
# every reason above it is BATCH-level, not per-edit: the proofs are
# statements about the whole document, so a caller cannot be told which one
# edit to drop, only that no document is deliverable.
REASON_PROJECTION_VERIFICATION_FAILED = "projection_verification_failed"
# QA remediation W7-6: the text an edit would INSERT carries a character XML
# 1.0 cannot hold at all (a C0 control other than tab/newline/carriage
# return, a lone surrogate, U+FFFE/U+FFFF). Per edit, like every reason above
# the batch-level one: before this, writing one such character raised an
# uncaught `ExpatError` when the part was re-parsed, and the whole review --
# every other proven edit included -- ended in ERROR. Checked BEFORE anything
# is written, so the bad edit never reaches the document and its siblings
# still land.
REASON_INSERT_TEXT_NOT_XML_SAFE = "insert_text_not_xml_safe"
# A `delete_block` whose block ends in a signature block (`signature_block`)
# the compiler leaves standing. Two ways it refuses instead, both per edit and
# both fail-closed: the block's signature lines cannot be cleanly separated
# from its clause text (a paragraph that mixes prose with a signature line, or
# signature lines behind text the heuristic does not recognise) -- striking
# them would unsign the agreement and keeping everything would leave clause
# text behind a deleted clause -- or the block is NOTHING BUT a signature
# block, which the compiler never strikes.
REASON_DELETE_BLOCK_SIGNATURE_AMBIGUOUS = "delete_block_signature_ambiguous"
REASON_DELETE_BLOCK_SIGNATURE_BLOCK = "delete_block_signature_block"

FAILURE_REASONS = (
    REASON_UNKNOWN_BLOCK_ID,
    REASON_BLOCK_TEXT_CHANGED,
    REASON_SPANS_PHYSICAL_PARAGRAPH,
    REASON_PARAGRAPH_NOT_RESOLVED,
    REASON_EDIT_NOT_APPLIED,
    REASON_INSERT_ANCHOR_UNSPLITTABLE,
    REASON_DOCUMENT_NOT_NORMALIZABLE,
    REASON_ROUND_TRIP_FAILED,
    REASON_BLOCK_OP_UNSUPPORTED_IN_TABLE,
    REASON_PROJECTION_VERIFICATION_FAILED,
    REASON_INSERT_TEXT_NOT_XML_SAFE,
    REASON_DELETE_BLOCK_SIGNATURE_AMBIGUOUS,
    REASON_DELETE_BLOCK_SIGNATURE_BLOCK,
)

#: Every character XML 1.0's `Char` production excludes (section 2.2).
_XML_ILLEGAL_RE = re.compile("[^\t\n\r -\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _xml_illegal_detail(text: str) -> Optional[str]:  # noqa: UP045
    """A counts-only failure detail when `text` holds a character XML 1.0
    cannot represent, else None (W7-6). Names how many and the offset of the
    first, never the characters or the text around them."""
    found = [match.start() for match in _XML_ILLEGAL_RE.finditer(text)]
    if not found:
        return None
    return (
        f"the inserted text carries {len(found)} character(s) XML cannot hold "
        f"(first at offset {found[0]}), so it cannot be written into the document"
    )


# The whole-block ops this module compiles, bound to the single definition
# in `block_transcript` (the module that owns the transcript vocabulary and
# normalizes an incoming op to exactly these names).
OP_DELETE_BLOCK = block_transcript.OP_DELETE_BLOCK
OP_INSERT_BLOCK_AFTER = block_transcript.OP_INSERT_BLOCK_AFTER


# ---------------------------------------------------------------------------
# Accepted-view text, computed the same way `docx_editor` computes it
# ---------------------------------------------------------------------------


def _accepted_text_runs(p: ET.Element) -> list[dict[str, Any]]:
    """Every `<w:t>` a reader SEES in paragraph `p`, in document order.

    Mirrors `docx_editor.xml_editor.build_text_map(view="accepted")` exactly:
    every `<w:t>` except those inside a `<w:del>` (deleted text lives in
    `<w:delText>` and is excluded from the accepted view), including text
    inside a pending `<w:ins>`. Matching that rule character for character is
    what lets an offset computed here be handed to `docx_editor` as an
    `occurrence=`, and what makes the run walk in `_apply_pure_insertion`
    agree with the offsets pass 1 used.

    ## Why issue #94's placeholder carve-out is deliberately NOT repeated here

    Issue #94 taught the EXTRACTOR to treat `w:sdt`/`w:sdtContent` as a
    transparent wrapper except for one shape: a control genuinely showing
    its display-only placeholder copy
    (`extraction_normalization_stage.sdt_is_placeholder`, i.e.
    `w:sdtPr/w:showingPlcHdr`). This walk does not copy that exclusion,
    because it is not free to. `docx_editor` collects EVERY `<w:t>` outside
    a `<w:del>`, a placeholder `w:sdt`'s runs included, and the mirror
    above is the only reason an offset computed here means the same span
    over there. The `w:del`/`w:moveFrom` exclusions are not a precedent for
    adding a third: `docx_editor` excludes `w:del` too, and `w:moveFrom`
    holds `<w:delText>`, not `<w:t>`, so neither one breaks the mirror.

    Skipping a placeholder's runs here would make this walk and the
    extractor agree about a paragraph's TEXT while disagreeing with
    `docx_editor` about its COORDINATES -- the worse of the two failures.
    `_resolve_physical_paragraphs` would then resolve a placeholder-bearing
    paragraph, and the `occurrence=` pass 1 computes from that text would
    be counted over text `docx_editor` does not have. For a placeholder
    whose display copy repeats a word from the operative sentence
    ("The " + [placeholder "Term"] + "Term is 12 months."), occurrence 0 is
    the PLACEHOLDER's "Term": the tracked change is written inside an
    unfilled content control, and the batch's projection check then voids
    every other edit along with it.

    Mirroring `docx_editor` instead leaves the placeholder's display copy
    in this walk's text where the extractor's clean text has nothing, so
    the text guard in `_resolve_physical_paragraphs` -- which exists for
    exactly this, "anything that makes the live accepted view differ from
    the text the transcript was proven against" -- leaves that one
    paragraph unresolved, and only the edits touching it fail closed, one
    at a time, as `paragraph_not_resolved`. Every other edit in the batch
    still lands. The cost is real and is recorded in ARCHITECTURE.md's
    OOXML part allowlist: an edit inside a paragraph that also carries an
    UNFILLED content control cannot be written today. That is the
    fail-closed half of the trade; the alternative is the wrong-span write
    above.

    Each entry is `{"t", "run", "container", "text"}`: the `<w:t>` element,
    its parent `<w:r>`, the run's own parent (the `<w:p>` itself for a plain
    run, or a `<w:ins>`/`<w:moveTo>` wrapper for one inside a pending
    revision), and the text.
    """
    out: list[dict[str, Any]] = []

    def walk(node: ET.Element) -> None:
        for child in list(node):
            if child.tag in (_w("del"), _w("moveFrom")):
                continue
            if child.tag == _w("r"):
                for t_el in child.iter(_w("t")):
                    out.append(
                        {"t": t_el, "run": child, "container": node, "text": t_el.text or ""}
                    )
                continue
            walk(child)

    walk(p)
    return out


def _accepted_text(p: ET.Element) -> str:
    return "".join(entry["text"] for entry in _accepted_text_runs(p))


def _extractor_view_runs(p: ET.Element) -> list[dict[str, Any]]:
    """Paragraph `p`'s accepted-view text the way the EXTRACTOR builds it,
    as one entry per text-bearing run CHILD, in document order.

    This is the second of the two texts this module has to hold at once,
    and issue #97 is what separated them:

      - `_accepted_text_runs` above is `docx_editor`'s text -- every `<w:t>`
        outside a `<w:del>`, and nothing else. It is the coordinate system
        an `occurrence=` is counted in and the run list a pure insertion is
        placed against, so it is not free to diverge (see its docstring).
      - THIS walk is `extraction_normalization_stage._process_run`'s text:
        the same `<w:t>` content, plus the run's own `<w:tab/>` as "\\t",
        `<w:br/>`/`<w:cr/>` as "\\n", `<w:noBreakHyphen/>` as U+2011 and
        `<w:sym/>` as its character (`extraction_normalization_stage.
        sym_char`, shared rather than re-implemented), each IN DOCUMENT
        ORDER -- and `<w:softHyphen/>` dropped, an optional break point
        being no visible character. It is the text the block transcript was
        proven against, and therefore the text the resolution GUARD in
        `_resolve_physical_paragraphs` must compare and the text block
        offsets index.

    Before #97 the two were the same string: a `w:tab` was moved to the end
    of its run and a `w:br` was dropped, so the extractor's text held none
    of these characters either. Keeping BOTH -- rather than letting one
    follow the other -- is what lets `_editor_offsets` translate an offset
    in the proven text into the offset `docx_editor` means by it, so a
    paragraph carrying one of these characters still RESOLVES instead of
    every edit on it failing closed; what then happens to one edit depends
    on its span (`_split_edit_at_separators`). Tabs are in nearly every
    real contract paragraph (manual numbering, signature and notice
    blocks); fail-closed there would silently disable redlining across much
    of the corpus.

    Each entry is `{"el", "t", "run", "container", "text"}`: the child
    element itself, that element again when it is a `<w:t>` and `None` when
    it is one of the structural children above (i.e. "does this text exist
    in `docx_editor`'s coordinates?"), its parent `<w:r>`, the run's own
    parent (the `<w:p>` for a plain run, or a `<w:ins>`/`<w:moveTo>`
    wrapper for one inside a pending revision), and the text.
    """
    out: list[dict[str, Any]] = []

    def walk(node: ET.Element) -> None:
        for child in list(node):
            if child.tag in (_w("del"), _w("moveFrom")):
                continue
            if child.tag == _w("r"):
                for sub in child:
                    tag = sub.tag
                    if tag == _w("t"):
                        text = sub.text or ""
                    elif tag == _w("tab"):
                        text = "\t"
                    elif tag in (_w("br"), _w("cr")):
                        text = "\n"
                    elif tag == _w("noBreakHyphen"):
                        text = "\u2011"
                    elif tag == _w("sym"):
                        text = extraction_normalization_stage.sym_char(sub.get(_w("char")))
                    else:
                        continue
                    out.append(
                        {
                            "el": sub,
                            "t": sub if tag == _w("t") else None,
                            "run": child,
                            "container": node,
                            "text": text,
                        }
                    )
                continue
            walk(child)

    walk(p)
    return out


def _extractor_text(p: ET.Element) -> str:
    return "".join(entry["text"] for entry in _extractor_view_runs(p))


def _editor_offsets(entries: list[dict[str, Any]]) -> list[int]:
    """For every offset into the extractor-view text of `entries` (0 to its
    length INCLUSIVE), the offset `docx_editor` means by it -- i.e. how many
    `<w:t>` characters precede it.

    Monotonic and non-decreasing: the structural characters exist only in
    the extractor's text, so each one maps its own position and the position
    after it onto the SAME editor offset. That is exactly right for the two
    consumers -- a span's start and end are both real `<w:t>` positions
    whenever the span itself is writable, and an insertion point beside a
    tab is placed by `_apply_pure_insertion`, which walks THESE entries and
    never sees an editor offset at all.
    """
    offsets: list[int] = []
    editor = 0
    for entry in entries:
        for _ in entry["text"]:
            offsets.append(editor)
            if entry["t"] is not None:
                editor += 1
    offsets.append(editor)
    return offsets


# Why `_split_edit_at_separators` refused an edit. Each is one short line,
# for the `edit_not_applied` failure detail.
_SPLIT_ONLY_SEPARATORS = (
    "the span is only tabs, line breaks, non-breaking hyphens or symbols, which "
    "docx_editor has no text to address"
)
_SPLIT_SEPARATORS_UNMATCHED = (
    "the span crosses a tab, line break, non-breaking hyphen or symbol that the "
    "replacement does not reproduce exactly once, in the same order, so it cannot "
    "be written without duplicating or misplacing that character"
)
_SPLIT_NOTHING_BESIDE_SEPARATOR = (
    "the replacement adds text beside a tab, line break, non-breaking hyphen or "
    "symbol where the span has no text of its own to replace"
)
_SPLIT_NO_CHANGE = "the replacement leaves every piece of the span unchanged"


def _align_replacement(replacement: str, separators: list[str]) -> Optional[list[str]]:  # noqa: UP045
    """Cut `replacement` around `separators`, in order, into the
    `len(separators) + 1` pieces that stand between them -- or `None` when
    that cut is not determined by the text alone.

    The cut is accepted only when it is UNIQUE: the leftmost placement of
    every separator (each searched for after the previous one) and the
    rightmost (each searched for before the next one) must coincide. Any
    other placement lies between those two, so when they agree there is no
    other; when they disagree -- a replacement carrying two tabs where the
    span crossed one -- which tab is the kept one is a guess, and this
    module does not write guesses (the caller fails the edit closed)."""
    leftmost: list[int] = []
    cursor = 0
    for separator in separators:
        found = replacement.find(separator, cursor)
        if found < 0:
            return None
        leftmost.append(found)
        cursor = found + len(separator)
    rightmost: list[int] = []
    cursor = len(replacement)
    for separator in reversed(separators):
        found = replacement.rfind(separator, 0, cursor)
        if found < 0:  # pragma: no cover - leftmost already found one
            return None
        rightmost.append(found)
        cursor = found
    rightmost.reverse()
    if leftmost != rightmost:
        return None
    pieces: list[str] = []
    cursor = 0
    for found, separator in zip(leftmost, separators, strict=True):
        pieces.append(replacement[cursor:found])
        cursor = found + len(separator)
    pieces.append(replacement[cursor:])
    return pieces


def _split_edit_at_separators(
    edit: dict[str, Any],
) -> tuple[list[dict[str, Any]], Optional[str]]:  # noqa: UP045
    """The writable units of one replace/delete span edit, in document
    order, and -- when there are none it is safe to write -- why not.

    `docx_editor` searches `<w:t>` text only, so a span that CROSSES one of
    the characters the extractor renders from a run child (issue #97) -- a
    tab, a line break (`w:br`/`w:cr`), a non-breaking hyphen (U+2011) or a
    `w:sym` symbol; the model quoting "amounts.\\tSigned" off the text it was
    shown -- is a string it can never find. Rather than refuse the edit, cut
    it at every such character into ordered sub-edits that each lie wholly
    within `<w:t>` text. The source span reads
    `w0 s0 w1 s1 ... wk`, each `s` a run of those characters and each `w`
    the `<w:t>` text between them (`w0`/`wk` empty when the span starts or
    ends on one):

      - the structural character itself is never written over: `docx_editor`
        has no way to address it, so it STAYS in the document, exactly where
        the attorney sees it;
      - a REPLACEMENT must reproduce every crossed `s`, in order, and only
        once each -- `_align_replacement` cuts it into `r0 s0 r1 s1 ... rk`
        and each `wi` is replaced by its own `ri` (a piece left unchanged is
        not written at all, an emptied one is a deletion). The accepted text
        is then the replacement exactly as the model approved it, which is
        what the projection gate is told to check. A replacement that drops,
        doubles or reorders a crossed character cannot be written without
        leaving it beside text that no longer belongs there, so it fails
        closed (`_SPLIT_SEPARATORS_UNMATCHED`) -- as does one that adds text
        beside a character where the span has no `<w:t>` text of its own to
        replace (`_SPLIT_NOTHING_BESIDE_SEPARATOR`);
      - a pure DELETION deletes every `wi` and keeps every `s`, the way the
        pre-#97 writer left a run's tab and line break behind -- a deletion
        cannot duplicate one. The pieces are what the projection gate is
        told landed, so it checks the document as written;
      - every unit keeps the parent's `issue_key`, so the footnote and the
        revision group stay one per original edit.

    A span with no structural character comes back as `([edit], None)`, the
    very same object, so the common case is byte-for-byte what it was. Any
    refusal comes back as `([], reason)` and the caller fails the edit
    closed as `edit_not_applied` with that reason; a span made of NOTHING
    writable (just a tab, or just a U+2011) is one.
    """
    offsets = edit["offsets"]
    start, end = edit["local_start"], edit["local_end"]
    source = edit["source_text"]
    if len(source) != end - start:  # pragma: no cover - defensive
        return [edit], None
    # A structural character is one whose position and the position after it
    # map to the SAME `docx_editor` offset (see `_editor_offsets`).
    pieces: list[tuple[int, int]] = []
    separators: list[str] = []
    piece_start = position = start
    while position < end:
        if offsets[position + 1] != offsets[position]:
            position += 1
            continue
        separator_start = position
        while position < end and offsets[position + 1] == offsets[position]:
            position += 1
        pieces.append((piece_start, separator_start))
        separators.append(source[separator_start - start : position - start])
        piece_start = position
    pieces.append((piece_start, end))

    if not separators:
        return [edit], None
    if all(piece_from == piece_to for piece_from, piece_to in pieces):
        return [], _SPLIT_ONLY_SEPARATORS
    if edit["insert_text"]:
        replacements = _align_replacement(edit["insert_text"], separators)
        if replacements is None:
            return [], _SPLIT_SEPARATORS_UNMATCHED
    else:
        replacements = [""] * len(pieces)

    units: list[dict[str, Any]] = []
    for (piece_from, piece_to), new_text in zip(pieces, replacements, strict=True):
        old_text = source[piece_from - start : piece_to - start]
        if old_text == new_text:
            continue
        if not old_text:
            return [], _SPLIT_NOTHING_BESIDE_SEPARATOR
        units.append(
            dict(
                edit,
                kind="replace" if new_text else "delete",
                start=edit["start"] + (piece_from - start),
                end=edit["start"] + (piece_to - start),
                local_start=piece_from,
                local_end=piece_to,
                source_text=old_text,
                insert_text=new_text,
                _parent=edit,
            )
        )
    if not units:
        return [], _SPLIT_NO_CHANGE
    return units, None


def _run_content_children(run: ET.Element) -> list[ET.Element]:
    """A run's children that carry content -- everything but its `<w:rPr>`."""
    return [child for child in run if child.tag != _w("rPr")]


def _split_run_at_child(p: ET.Element, run: ET.Element, el: ET.Element, *, after: bool) -> int:
    """Make the point just after (or just before) run child `el` a RUN
    boundary in `p`, and return the index in `p` a `<w:ins>` written at that
    point belongs at.

    A `<w:ins>` is a paragraph-level sibling of `<w:r>`, so an insertion
    point that falls between two children of one run has nowhere to go until
    the run is split there. Word writes exactly that shape routinely --
    `<w:r><w:t>(a)</w:t><w:tab/><w:t>Buyer...</w:t></w:r>`, whose children
    the extractor now reads in place (issue #97) -- so without this the
    `<w:ins>` would land at the run's outer edge, past the tab or past the
    rest of the sentence.

    Only the CHILDREN move: the trailing ones are re-parented, in order, into
    a new run carrying a copy of the original's `<w:rPr>`, so the rendered
    text and its formatting are unchanged and no text is re-flowed. A point
    already at the run's own edge splits nothing.
    """
    children = _run_content_children(run)
    boundary = children.index(el) + (1 if after else 0)
    run_index = list(p).index(run)
    if boundary == 0:
        return run_index
    if boundary == len(children):
        return run_index + 1
    tail = ET.Element(_w("r"))
    tail_rpr = _copy_rpr(run)
    if tail_rpr is not None:
        tail.append(tail_rpr)
    for child in children[boundary:]:
        run.remove(child)
        tail.append(child)
    p.insert(run_index + 1, tail)
    return run_index + 1


def _body_paragraph_elements(root: ET.Element) -> list[ET.Element]:
    """Every `<w:p>` in the part, in the SAME document order
    `docx_editor` numbers its `P{n}#{hash}` refs by (minidom's
    `getElementsByTagName("w:p")`, i.e. preorder over the whole tree,
    table-cell and text-box paragraphs included). `ET.iter()` is preorder
    too, so index N here is `docx_editor`'s paragraph N+1."""
    return list(root.iter(_w("p")))


def _occurrence_before(haystack: str, needle: str, offset: int) -> int:
    """0-based occurrence index, WITHIN `haystack`, of the match of `needle`
    that starts at `offset` -- i.e. how many matches begin strictly before it.

    Counts with `docx_editor`'s own OVERLAPPING advance
    (`xml_editor.count_in_text_map` / `find_in_text_map` step the search
    start by ONE character after each hit, not by `len(needle)`), so the
    number returned is exactly the `occurrence=` value that addresses this
    match and not some other one. Counting non-overlapping matches here
    would silently target the wrong span for any self-overlapping source
    text (`"aa"` inside `"aaaa"`).
    """
    return sum(1 for start in range(0, offset) if haystack.startswith(needle, start))


# ---------------------------------------------------------------------------
# Turning proven ops into applicable edits
# ---------------------------------------------------------------------------


def _pair_ops_into_edits(ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group one block's proven ops into the edits this module can write.

    A `delete` with an ADJACENT `insert` carrying the SAME `issue_key` (in
    either order -- a transcript may write the replacement text before or
    after the span it replaces) is ONE replacement: a single
    `<w:del>`/`<w:ins>` pair, which is how Word renders a substitution. A
    lone `delete` is a pure deletion; a lone `insert` is a pure insertion
    (and, unlike the quote path, gets no spurious `<w:del>` to go with it).

    `keep` ops are not edits and carry no author, so they are skipped.

    Insert texts arrive here through
    `block_transcript.collapse_boundary_spaces` (issue #644), so the writers
    and the `applied` report see the trimmed text. The other two readers that
    reconstruct what the document says apply the SAME function rather than
    reading the transcript raw -- the issue #623 accept-all proof
    (`redline_projections._expected_accept_all_texts`, in BOTH its
    `applied_edits` modes) and `redline_generate.
    derived_replacement_text_by_issue` -- so the document cannot disagree
    with the proof, and the field the pen rules judge is the language that
    shipped.
    """
    ops = block_transcript.collapse_boundary_spaces(ops)
    edits: list[dict[str, Any]] = []
    consumed: set[int] = set()

    for index, op in enumerate(ops):
        if index in consumed or op["op"] != "delete":
            continue
        partner_index: Optional[int] = None  # noqa: UP045
        for candidate in (index + 1, index - 1):
            if candidate < 0 or candidate >= len(ops) or candidate in consumed:
                continue
            other = ops[candidate]
            if other["op"] == "insert" and other.get("issue_key") == op["issue_key"]:
                partner_index = candidate
                break
        consumed.add(index)
        insert_text = ""
        if partner_index is not None:
            consumed.add(partner_index)
            insert_text = ops[partner_index]["text"]
        edits.append(
            {
                "kind": "replace" if insert_text else "delete",
                "issue_key": op["issue_key"],
                "start": op["start"],
                "end": op["end"],
                "source_text": op["text"],
                "insert_text": insert_text,
            }
        )

    for index, op in enumerate(ops):
        if index in consumed or op["op"] != "insert":
            continue
        edits.append(
            {
                "kind": "insert",
                "issue_key": op["issue_key"],
                "start": op["at"],
                "end": op["at"],
                "source_text": "",
                "insert_text": op["text"],
            }
        )
    return edits


def _physical_span_for(spans: list, start: int, end: int) -> Optional[int]:  # noqa: UP045
    """Index of the physical `<w:p>` span that wholly contains `[start, end]`,
    or `None` when the range crosses a join (or falls outside every span).

    `physical_spans` (issue #564) are `[start, end)` ranges into the block's
    joined text with a single `"\\n"` between consecutive spans, so a
    zero-width point at `end_k` belongs to span k (the end of that physical
    paragraph) and a point at `end_k + 1` belongs to span k+1 (its start).
    """
    for index, span in enumerate(spans):
        span_start, span_end = span[0], span[1]
        if span_start <= start and end <= span_end:
            return index
    return None


def _trim_whole_paragraph_join(
    spans: list,
    edit: dict[str, Any],
    siblings: list[dict[str, Any]],
) -> Optional[dict[str, Any]]:  # noqa: UP045
    """A pure `delete` that is exactly one whole physical paragraph PLUS the
    single `"\\n"` join beside it, as the same edit confined to the paragraph.

    A model told to remove a sentence that sits in a paragraph of its own
    naturally transcribes the removal as "that paragraph and its line break"
    (issue #24: S02/S10 of the live smoke ended `ERROR` /
    `block_edits_not_applied` for it, on two different models). The join is
    not text anyone typed: it is the extractor's own separator between two
    sibling `<w:p>`s, so nothing a reader could see is struck by trimming it
    off, and the paragraph's own text is struck exactly as the model named
    it. The edit still touches ONE physical paragraph, which is what the
    writer needs.

    The paragraph MARK stays, so accepting the change leaves that paragraph
    EMPTY. That is a visible residue, not a harmless one: a paragraph that is
    a numbered or bulleted item (`<w:numPr>`) leaves an empty item behind and
    can shift the numbering after it. Striking the mark too (as `delete_block`
    does) was considered and not done: the accept-all materializer strips a
    paragraph-mark deletion without applying its merge, so the projection
    proofs would disagree with the document.

    Refused (`None`, so the span stays `spans_physical_paragraph`) when any
    OTHER edit of the block touches the paragraph, `[span_start, span_end]`
    inclusive of both ends: an insertion at the paragraph's edge beside a
    deletion of the same paragraph is a writer shape that fails the projection
    proofs and would cost the whole batch, where the untrimmed refusal costs
    only this delete. Anything wider -- part of a paragraph plus the join, two
    paragraphs, a replacement rather than a pure deletion -- is also still
    `spans_physical_paragraph`. Returns `None` when `edit` is not that shape.
    """
    if edit.get("kind") != "delete" or edit.get("insert_text"):
        return None
    start, end = edit["start"], edit["end"]
    source = edit.get("source_text") or ""
    for index, (span_start, span_end) in enumerate(spans):
        trailing = start == span_start and end == span_end + 1 and index + 1 < len(spans)
        leading = end == span_end and start == span_start - 1 and index > 0
        if not (trailing or leading) or span_end <= span_start:
            continue
        joiner, text = (source[-1:], source[:-1]) if trailing else (source[:1], source[1:])
        if joiner != "\n" or len(text) != span_end - span_start or ("\n" in text):
            return None
        if any(
            other is not edit and other["start"] <= span_end and other["end"] >= span_start
            for other in siblings
        ):
            return None
        return dict(edit, start=span_start, end=span_end, source_text=text)
    return None


# ---------------------------------------------------------------------------
# Resolving a block's physical paragraphs onto the live document's <w:p>s
# ---------------------------------------------------------------------------


def _resolve_physical_paragraphs(
    root: ET.Element, normalized_paragraphs: list[dict[str, Any]]
) -> dict[tuple[str, int], dict[str, Any]]:
    """Map `(block_id, physical_span_index)` -> `{"index", "text", "lead"}`
    for the live `<w:p>` that span was extracted from.

    Resolution is by IDENTITY, never by text search: the extractor records
    each physical paragraph's own position in the part's preorder `w:p`
    numbering (`extraction_normalization_stage`, `physical_p_indexes`,
    parallel to `physical_spans`), and this function simply indexes the live
    `<w:p>` list with it. `index` is that position + 1, because `docx_editor`
    paragraph refs are 1-based.

    Why identity and not "the first `<w:p>` whose text matches" (issue #621
    fix round 1): the normalizer's clean text is `.strip()`ped and drops
    hidden text, so an ordinary paragraph carrying leading/trailing
    whitespace does not match itself -- and a forward scan then does not
    stop, it SLIDES onto a later, unrelated paragraph with the same text and
    writes the tracked change into the wrong clause while reporting success.
    Cross-clause contamination reported as `applied` is the worst outcome
    this module can produce, so nothing here is resolved by equal text.

    The text equality that remains is a GUARD, not a search: the identified
    `<w:p>`'s accepted-view text, compared on the SAME derivation the
    normalizer used (`.strip()`ed), must equal the span's clean text. If it
    does not -- hidden text, a field-code result, an UNFILLED content
    control's display-only placeholder copy (which `_accepted_text_runs`
    mirrors `docx_editor` in keeping and the extractor drops, issue #94),
    anything that makes the live accepted view differ from the text the
    transcript was proven against -- the offsets could not be trusted
    anyway, so the span is left OUT of the mapping and the caller turns
    that into a `paragraph_not_resolved` failure for whichever edits needed
    it, and only those.

    Issue #97 deliberately does NOT widen that set. The extractor now
    renders a run's own `<w:tab>`/`<w:br>`/`<w:cr>`/`<w:noBreakHyphen>`/
    `<w:sym>` as text in document order, which `docx_editor` -- whose
    `build_text_map` collects `<w:t>` node data and nothing else -- has no
    character for; comparing the proven text against
    `_accepted_text` would therefore refuse an edit on nearly every real
    contract paragraph (manual numbering, signature and notice blocks all
    carry tabs). So the two texts are held side by side instead:
    `_extractor_view_runs` rebuilds the text the transcript was proven
    against, and `offsets` translates a position in it into the position
    `docx_editor` means -- see `_extractor_view_runs` and `_editor_offsets`.
    The mirror stays exact, and nothing is written at a coordinate the
    writer cannot mean.

    `text` is the live paragraph's `docx_editor`-view text UNSTRIPPED (what
    an `occurrence=` is counted over), `offsets` translates extractor-view
    offsets into it, and `lead` is how many characters `.strip()` would
    remove from the front of the EXTRACTOR view -- block offsets are
    relative to the stripped text and `lead` is the translation back to the
    unstripped one.
    """
    paragraphs = _body_paragraph_elements(root)

    resolved: dict[tuple[str, int], dict[str, Any]] = {}
    for record in normalized_paragraphs:
        block_id = record.get("block_id")
        if not block_id:
            continue
        block_text = record.get("text", "") or ""
        spans = record.get("physical_spans") or []
        p_indexes = record.get("physical_p_indexes") or []
        if len(p_indexes) != len(spans):
            # No carried-through identity (a caller hand-built the
            # paragraphs). Fail closed for the whole block rather than fall
            # back to a text scan.
            continue
        for span_index, (span, p_index) in enumerate(zip(spans, p_indexes)):  # noqa: B905
            if not isinstance(p_index, int) or isinstance(p_index, bool):
                continue
            if not 0 <= p_index < len(paragraphs):
                continue
            entries = _extractor_view_runs(paragraphs[p_index])
            editor_text = "".join(e["text"] for e in entries if e["t"] is not None)
            if editor_text != _accepted_text(paragraphs[p_index]):
                # The two walks disagree about which `<w:t>`s exist at all:
                # this one reads a run's DIRECT children, `_accepted_text_runs`
                # mirrors `docx_editor` and collects every `<w:t>` DESCENDANT
                # of a run (a drawing's or text box's own text nested inside
                # one). Neither side can be trusted to mean the same span as
                # the other there, so fail closed rather than translate an
                # offset across a disagreement.
                continue
            live_text = "".join(e["text"] for e in entries)
            if live_text.strip() != block_text[span[0] : span[1]]:
                continue
            resolved[(block_id, span_index)] = {
                "index": p_index + 1,  # docx_editor refs are 1-based
                "text": editor_text,
                "offsets": _editor_offsets(entries),
                "lead": len(live_text) - len(live_text.lstrip()),
            }
    return resolved


def _plan_omitted_clause_placeholders(
    root: ET.Element,
    normalized_paragraphs: list[dict[str, Any]],
    deleted_block_ids: set,
    anchored_block_ids: set,
) -> set:
    """The `block_id`s whose `delete_block` must leave
    `block_transcript.OMITTED_CLAUSE_PLACEHOLDER` behind, because this batch
    empties the clause under a heading completely (issues #645, #646).

    ## The rule, and why it is structural rather than a judgment call

    A clause's heading is a SEPARATE `<w:p>` from its body
    (`extraction_normalization_stage.extract_document_paragraphs` lifts the
    boundary paragraph into `heading` and appends only the rest to
    `physical_paragraphs`), so a `delete_block` -- which strikes the block's
    own physical paragraphs -- leaves the heading standing. In the REDLINE
    view that reads fine; in the ACCEPTED document it leaves a numbered
    heading with no clause under it, which is not a document an attorney
    would send.

    Issue #645 answered that by deleting the heading too. The OWNER reversed
    it (issue #646) after reading the first production redline: the heading
    stays, and the emptied clause reads `[Intentionally omitted.]`, so the
    clean copy says the striking was deliberate. The CONDITION is unchanged
    -- it was already exactly right -- and only the action moved, which is
    why this function still asks the #645 question.

    A placeholder goes in only when the batch leaves NOTHING under that
    heading: every block it heads is being deleted (`deleted_block_ids`) and
    none of them is the anchor of an `insert_block_after`
    (`anchored_block_ids`), whose new `<w:p>` lands under that same heading.
    That is a fact about the document's structure, not a reading of what the
    model meant: a heading with a surviving body needs no placeholder,
    always.

    The anchored half is not hypothetical -- it is how a clause is REPLACED
    in place: `delete_block` + `insert_block_after` on the same block for
    one `issue_key`, and the governed replacement text belongs under the struck
    clause's own heading; a placeholder there would announce an omission
    directly above the replacement clause.

    Today `extract_document_paragraphs` starts exactly one logical block at
    each boundary paragraph, so the set of blocks under one heading has a
    single member -- but the gate is written over the set the paragraph list
    actually describes, so a grouping change can never silently turn this
    into "placeholder whenever any block under a heading goes". For the same
    reason a heading is claimed by AT MOST ONE block: two `delete_block`s
    under one heading yield ONE placeholder, not two.

    Nothing is guessed and nothing is searched for. The heading is read by
    the SAME carried identity a body paragraph is (`heading_p_index`, the
    boundary `<w:p>`'s own position in the part's preorder `w:p` numbering),
    and the same text-equality GUARD applies: the live paragraph's
    accepted-view text must still be the text that heading was extracted
    from. A block with no heading paragraph at all (`heading_p_index is
    None` -- the document's preamble, or a hand-built caller), an index that
    no longer exists, or a paragraph whose text has moved is simply left OUT
    of the returned set: the body deletion still lands whole, with no
    placeholder, which is the pre-#645 behaviour and never a wrong edit.
    """
    paragraphs = _body_paragraph_elements(root)

    blocks_by_heading: dict[int, list[str]] = {}
    heading_of_block: dict[str, tuple[int, str]] = {}
    for record in normalized_paragraphs:
        block_id = record.get("block_id")
        heading_p_index = record.get("heading_p_index")
        if not block_id:
            continue
        if not isinstance(heading_p_index, int) or isinstance(heading_p_index, bool):
            continue
        blocks_by_heading.setdefault(heading_p_index, []).append(block_id)
        heading_of_block[block_id] = (
            heading_p_index,
            record.get("heading_source_text", "") or "",
        )

    placeholders: set = set()
    claimed: set = set()
    for record in normalized_paragraphs:
        block_id = record.get("block_id")
        if block_id not in deleted_block_ids or block_id not in heading_of_block:
            continue
        heading_p_index, source_text = heading_of_block[block_id]
        if heading_p_index in claimed:
            continue
        siblings = blocks_by_heading.get(heading_p_index, [])
        if any(
            sibling not in deleted_block_ids or sibling in anchored_block_ids
            for sibling in siblings
        ):
            # A body under this heading survives the batch -- either it was
            # never struck, or a replacement clause is being inserted under
            # it. The heading is still doing its job, so nothing is omitted.
            continue
        if not 0 <= heading_p_index < len(paragraphs):  # pragma: no cover - defensive
            continue
        if _extractor_text(paragraphs[heading_p_index]).strip() != source_text.strip():
            # The live paragraph is not the heading this record was extracted
            # from any more, so this record is not evidence about what the
            # accepted document will show under it. Leave the clause to be
            # struck the plain way rather than announce an omission on a
            # guess.
            continue
        claimed.add(heading_p_index)
        placeholders.add(block_id)
    return placeholders


# ---------------------------------------------------------------------------
# Pass 2: owned pure-insertion writer
# ---------------------------------------------------------------------------


def _copy_rpr(run: Optional[ET.Element]) -> Optional[ET.Element]:  # noqa: UP045
    """A deep copy of `run`'s `<w:rPr>`, or None when it has none -- so the
    inserted run continues the surrounding formatting instead of resetting
    to the paragraph default."""
    if run is None:
        return None
    rpr = run.find(_w("rPr"))
    if rpr is None:
        return None
    return _deep_copy(rpr)


def _deep_copy(el: ET.Element) -> ET.Element:
    clone = ET.Element(el.tag, dict(el.attrib))
    clone.text = el.text
    clone.tail = el.tail
    for child in el:
        clone.append(_deep_copy(child))
    return clone


def _make_text_run(rpr: Optional[ET.Element], text: str) -> ET.Element:  # noqa: UP045
    run = ET.Element(_w("r"))
    if rpr is not None:
        run.append(_deep_copy(rpr))
    t_el = ET.SubElement(run, _w("t"))
    t_el.set(f"{{{XML_NS}}}space", "preserve")
    t_el.text = text
    return run


def _clone_run_with_text(run: ET.Element, text: str) -> ET.Element:
    """A copy of `run` -- its `<w:rPr>` AND its own attributes (`w:rsidR`
    and friends) intact -- carrying `text` instead of its original.

    Splitting a run must not quietly strip the revision-save ids Word keeps
    on it; the two halves are the SAME authored run, so everything about
    them except the text stays byte-identical."""
    clone = _deep_copy(run)
    clone_t = clone.find(_w("t"))
    if clone_t is None:  # pragma: no cover - guarded by _is_simple_text_run
        raise ValueError("redline_block_apply: cannot clone a run with no <w:t>")
    clone_t.set(f"{{{XML_NS}}}space", "preserve")
    clone_t.text = text
    return clone


def _is_simple_text_run(run: ET.Element) -> bool:
    """True when `run` is a plain `<w:r>` carrying at most an `<w:rPr>` and
    exactly one `<w:t>` -- the only shape this module will SPLIT. A run
    holding breaks, tabs, drawings or several `<w:t>` children is left
    alone (fail closed) rather than reassembled by guesswork."""
    children = list(run)
    text_children = [c for c in children if c.tag == _w("t")]
    other = [c for c in children if c.tag not in (_w("t"), _w("rPr"))]
    return len(text_children) == 1 and not other


def _apply_pure_insertion(
    p: ET.Element, offset: int, text: str, revision_id: int, author: str, timestamp_iso: str
) -> Optional[str]:  # noqa: UP045
    """Write `text` into paragraph `p` at EXTRACTOR-view character `offset`
    as a `<w:ins>` -- no `<w:del>`, no anchor text, no re-matching.

    Walks the paragraph's run children (`_extractor_view_runs`, i.e. the
    same coordinates the block transcript was proven in, tabs and soft line
    breaks included -- NOT `docx_editor`'s `<w:t>`-only coordinates, which
    cannot express "after the tab") accumulating text length to find the
    child that owns the offset. When the offset falls strictly INSIDE a run,
    that run is split and the `<w:ins>` goes between the halves, with the
    run's own `<w:rPr>` copied onto both halves and onto the inserted run so
    formatting continues across the insertion. When it falls on a CHILD
    boundary nothing needs splitting: the `<w:ins>` is placed after the run
    on its left (whose formatting the inserted text then continues), or
    before the run on its right if the left neighbour is not a plain
    paragraph-level run.

    Returns `None` on success, or a failure reason string. Fails closed
    rather than writing into a shape it cannot reason about: an offset owned
    only by a run inside somebody else's pending revision, or by a run
    carrying markup beyond a single `<w:t>`, is refused
    (`insert_anchor_unsplittable`) instead of being rebuilt by guesswork.

    A CHILD boundary inside one run (issue #97: `(a)<w:tab/>Buyer` is a
    single run whose children the extractor now reads in place) is not
    guesswork and is not refused: `_split_run_at_child` re-parents the
    trailing children into a second run so the `<w:ins>` can sit between
    them, because a `<w:ins>` is a paragraph-level sibling of `<w:r>` and
    writing one beside the run would silently move the inserted text to that
    run's outer edge -- past the tab, or past the rest of the sentence.
    """
    entries = [entry for entry in _extractor_view_runs(p) if entry["text"]]

    if not entries:
        if offset != 0:
            return REASON_INSERT_ANCHOR_UNSPLITTABLE
        p.append(_build_ins(revision_id, author, timestamp_iso, None, text))
        return None

    inside: Optional[tuple] = None  # noqa: UP045
    left: Optional[dict[str, Any]] = None  # noqa: UP045
    right: Optional[dict[str, Any]] = None  # noqa: UP045
    cumulative = 0
    for entry in entries:
        length = len(entry["text"])
        if cumulative < offset < cumulative + length:
            inside = (entry, offset - cumulative)
            break
        if offset == cumulative and right is None:
            right = entry
        if offset == cumulative + length:
            left = entry
        cumulative += length

    if inside is not None:
        entry, offset_in_run = inside
        run = entry["run"]
        if entry["t"] is None:  # pragma: no cover - defensive
            # Every structural child this walk emits is exactly ONE
            # character, so no offset can fall strictly inside one.
            return REASON_INSERT_ANCHOR_UNSPLITTABLE
        if entry["container"] is not p:
            # The offset lands inside a pending revision somebody else
            # authored. Splicing our own insertion into it would merge two
            # authors' work into one revision.
            return REASON_INSERT_ANCHOR_UNSPLITTABLE
        if not _is_simple_text_run(run):
            return REASON_INSERT_ANCHOR_UNSPLITTABLE
        rpr = _copy_rpr(run)
        run_index = list(p).index(run)
        p.remove(run)
        p.insert(run_index, _clone_run_with_text(run, entry["text"][:offset_in_run]))
        p.insert(run_index + 1, _build_ins(revision_id, author, timestamp_iso, rpr, text))
        p.insert(run_index + 2, _clone_run_with_text(run, entry["text"][offset_in_run:]))
        return None

    for entry, after in ((left, True), (right, False)):
        if entry is None or entry["container"] is not p:
            continue
        run = entry["run"]
        rpr = _copy_rpr(run)
        # The point may fall BETWEEN two children of this run -- after the
        # `<w:tab/>` in `<w:r><w:t>(a)</w:t><w:tab/><w:t>Buyer...</w:t></w:r>`
        # -- in which case the run is split there first, so the `<w:ins>`
        # lands where the offset actually points instead of at the run's
        # outer edge (issue #97).
        insert_index = _split_run_at_child(p, run, entry["el"], after=after)
        ins = _build_ins(revision_id, author, timestamp_iso, rpr, text)
        p.insert(insert_index, ins)
        return None

    return REASON_INSERT_ANCHOR_UNSPLITTABLE


def _stamp_revision(el: ET.Element, revision_id: int, author: str, timestamp_iso: str) -> None:
    """`w:id`/`w:author`/`w:date` on one `<w:ins>`/`<w:del>`, per the OOXML
    tracked-changes schema -- the three attributes every revision this
    module creates carries."""
    el.set(_w("id"), str(revision_id))
    el.set(_w("author"), author)
    el.set(_w("date"), timestamp_iso)


def _build_ins(
    revision_id: int,
    author: str,
    timestamp_iso: str,
    rpr: Optional[ET.Element],  # noqa: UP045
    text: str,
) -> ET.Element:
    ins = ET.Element(_w("ins"))
    _stamp_revision(ins, revision_id, author, timestamp_iso)
    run = _make_text_run(rpr, text)
    _write_tabs_and_breaks_as_elements(run)
    ins.append(run)
    return ins


# What an inserted "\t" / "\n" is written as (issue #97). OOXML's tab and
# line break are run CHILDREN, not characters: a literal TAB or LF inside a
# `<w:t>` is not one, so Word does not lay it out as one. python-docx's own
# `_RunContentAppender` makes the same translation. The extractor reads both
# elements back as exactly these characters (`_process_run`), so the accepted
# text the projection gate checks is unchanged by it. "\r" is deliberately
# NOT translated: the extractor reads a `<w:br/>` as "\n", so a "\r" written
# as one would no longer be the text the model approved.
_INSERTED_CONTROL_ELEMENTS = {"\t": _w("tab"), "\n": _w("br")}


def _write_tabs_and_breaks_as_elements(run: ET.Element) -> None:
    """Rewrite every `<w:t>` child of `run` that carries a literal "\\t" or
    "\\n" into the equivalent sequence of `<w:t>`, `<w:tab/>` and `<w:br/>`
    children, in place and in order, so no `<w:t>` this module writes holds
    either character (issue #97).

    Called on runs THIS call inserted only -- the owned `<w:ins>` writer
    (`_build_ins`) and, in pass 2, the runs inside `docx_editor`'s own
    `<w:ins>` revisions from pass 1, which write the replacement text into a
    single `<w:t>` verbatim. Never on a counterparty's run."""
    for t_el in [child for child in run if child.tag == _w("t")]:
        text = t_el.text or ""
        if "\t" not in text and "\n" not in text:
            continue
        replacement: list[ET.Element] = []
        chunk = ""
        for char in text:
            element_tag = _INSERTED_CONTROL_ELEMENTS.get(char)
            if element_tag is None:
                chunk += char
                continue
            if chunk:
                replacement.append(_text_element(chunk))
                chunk = ""
            replacement.append(ET.Element(element_tag))
        if chunk:
            replacement.append(_text_element(chunk))
        replacement[-1].tail = t_el.tail
        position = list(run).index(t_el)
        run.remove(t_el)
        for offset, element in enumerate(replacement):
            run.insert(position + offset, element)


def _text_element(text: str) -> ET.Element:
    t_el = ET.Element(_w("t"))
    t_el.set(f"{{{XML_NS}}}space", "preserve")
    t_el.text = text
    return t_el


# ---------------------------------------------------------------------------
# Pass 3: whole-block ops (issue #622)
# ---------------------------------------------------------------------------

# `<w:pPr>` (CT_PPr) ends with `<w:rPr>`, then `<w:sectPr>`, then
# `<w:pPrChange>`. A paragraph-mark revision lives in that `<w:rPr>`, so a
# newly created one is inserted BEFORE these two and appended otherwise --
# element order in `<w:pPr>` is a schema sequence, not a set.
_PPR_TAIL_TAGS = (_w("sectPr"), _w("pPrChange"))

# The only children a whole-paragraph deletion does NOT descend into:
# `<w:del>`/`<w:moveFrom>` already hold deleted text (re-wrapping would nest
# one author's deletion inside another's) and `<w:pPr>` holds properties, not
# run content. Everything ELSE is recursed into -- deliberately a skip list
# and not an allowlist of container tags, because it has to agree with
# `_accepted_text_runs`, whose walk skips exactly these three. An allowlist
# that missed one container (`<w:fldSimple>`, `<w:hyperlink>`,
# `<w:sdtContent>`, a pending `<w:ins>`) would leave that run's text
# undeleted in a paragraph whose MARK had been deleted, and report the op
# applied -- text surviving a "deleted" clause is the worst outcome here.
_UNDELETED_CONTAINERS = (_w("del"), _w("moveFrom"), _w("pPr"))

# `<w:t>` inside a `<w:del>` is the common, incorrect shortcut that renders
# wrong in Word's Reviewing pane; deleted text is `<w:delText>` and a deleted
# field instruction is `<w:delInstrText>`. Word silently renders a `<w:t>`
# inside a `<w:del>` as ordinary body text, so the reviewer sees the deleted
# words as if they were still part of the clause.
_DELETED_TEXT_TAGS = {_w("t"): _w("delText"), _w("instrText"): _w("delInstrText")}


def _parent_map(root: ET.Element) -> dict[int, ET.Element]:
    """`id(child) -> parent` over the whole tree. ElementTree elements carry
    no parent pointer, and a new `<w:p>` has to be inserted into the SAME
    parent its anchor lives in (a `<w:body>`, or somebody's `<w:txbxContent>`)
    rather than assumed to be a body-level sibling."""
    parents: dict[int, ET.Element] = {}
    for element in root.iter():
        for child in element:
            parents[id(child)] = element
    return parents


def _table_cell_paragraph_indexes(root: ET.Element) -> set[int]:
    """The 0-based preorder `<w:p>` positions that live inside a `<w:tc>`.

    Indexed the same way `_body_paragraph_elements` numbers paragraphs, so a
    resolved location's `index - 1` looks up directly. Ancestry is walked
    explicitly (`_parent_map`) rather than inferred from the extractor's
    grouping: a logical block can mix body and table-cell physical
    paragraphs, and only the ANCESTRY of the actual `<w:p>` says which is
    which.
    """
    parents = _parent_map(root)
    in_table: set[int] = set()
    for index, paragraph in enumerate(_body_paragraph_elements(root)):
        node = parents.get(id(paragraph))
        while node is not None:
            if node.tag == _w("tc"):
                in_table.add(index)
                break
            node = parents.get(id(node))
    return in_table


def _paragraph_properties(p: ET.Element) -> ET.Element:
    """`p`'s `<w:pPr>`, created as its FIRST child when absent (the schema
    requires it there)."""
    pPr = p.find(_w("pPr"))
    if pPr is None:
        pPr = ET.Element(_w("pPr"))
        p.insert(0, pPr)
    return pPr


def _mark_paragraph_mark(
    p: ET.Element, tag: str, revision_id: int, author: str, timestamp_iso: str
) -> None:
    """Record `p`'s paragraph MARK (the pilcrow) as inserted or deleted.

    `tag` is `"ins"` or `"del"`. This is the difference between a whole
    paragraph op and "a paragraph emptied of text": with no marker, accepting
    a `delete_block` leaves the break -- and therefore a blank paragraph --
    behind, and rejecting an `insert_block_after` leaves a stray one.

    `<w:rPr>` sits at the END of `<w:pPr>`'s schema sequence and the revision
    marker at the START of `<w:rPr>`'s (CT_ParaRPr orders `ins`, `del`,
    `moveFrom`, `moveTo` before every formatting child), so both are placed,
    not appended blindly. An existing marker is re-stamped rather than
    duplicated.
    """
    pPr = _paragraph_properties(p)
    rpr = pPr.find(_w("rPr"))
    if rpr is None:
        rpr = ET.Element(_w("rPr"))
        position = len(list(pPr))
        for index, child in enumerate(list(pPr)):
            if child.tag in _PPR_TAIL_TAGS:
                position = index
                break
        pPr.insert(position, rpr)
    marker = rpr.find(_w(tag))
    if marker is None:
        marker = ET.Element(_w(tag))
        # `<w:del>` follows `<w:ins>` when a mark is both (inserted by one
        # author, then deleted by another); otherwise it leads.
        rpr.insert(1 if tag == "del" and rpr.find(_w("ins")) is not None else 0, marker)
    _stamp_revision(marker, revision_id, author, timestamp_iso)


def _retag_run_as_deleted(run: ET.Element) -> None:
    """Retag `run`'s text nodes for life inside a `<w:del>`."""
    for element in run.iter():
        replacement = _DELETED_TEXT_TAGS.get(element.tag)
        if replacement is not None:
            element.tag = replacement


def _delete_runs_in(container: ET.Element, allocate, author: str, timestamp_iso: str) -> list[int]:
    """Wrap every run under `container` in a `<w:del>`, deepest wrappers
    included, and return the revision ids created.

    Adjacent runs share ONE `<w:del>` -- that is how Word writes a deleted
    span, and it keeps the revision count proportional to the deletion rather
    than to the paragraph's run splits. A run already inside a `<w:del>` or a
    `<w:moveFrom>` is left alone: it is deleted text already, and re-wrapping
    it would nest one author's deletion inside another's. A run inside a
    pending `<w:ins>` IS deleted, nested as `<w:ins><w:del>` -- Word's own
    representation of "inserted, then deleted before either was accepted".

    The recursion is over everything except `_UNDELETED_CONTAINERS`, which
    is what makes "every run the accepted view SHOWS is deleted" true by
    construction rather than by an allowlist that can fall behind.
    """
    revision_ids: list[int] = []
    index = 0
    while index < len(container):
        child = container[index]
        if child.tag == _w("r"):
            group_end = index
            while group_end < len(container) and container[group_end].tag == _w("r"):
                group_end += 1
            runs = list(container)[index:group_end]
            del_el = ET.Element(_w("del"))
            revision_id = allocate()
            _stamp_revision(del_el, revision_id, author, timestamp_iso)
            revision_ids.append(revision_id)
            for run in runs:
                container.remove(run)
                _retag_run_as_deleted(run)
                del_el.append(run)
            container.insert(index, del_el)
            index += 1
            continue
        if child.tag not in _UNDELETED_CONTAINERS:
            revision_ids.extend(_delete_runs_in(child, allocate, author, timestamp_iso))
        index += 1
    return revision_ids


def _delete_paragraph(
    p: ET.Element,
    allocate,
    author: str,
    timestamp_iso: str,
    placeholder: Optional[str] = None,  # noqa: UP045
) -> list[int]:
    """One physical `<w:p>` of a `delete_block`: every run tracked-deleted,
    then the paragraph mark itself.

    `placeholder` (issue #646) makes this the paragraph that CARRIES
    `block_transcript.OMITTED_CLAUSE_PLACEHOLDER` -- the last struck `<w:p>`
    of a clause whose heading would otherwise be left with nothing under it.
    Two things change, and they stand or fall together:

    - The paragraph MARK is left alone. Deleting it is what makes an ordinary
      whole-paragraph deletion whole (see `_mark_paragraph_mark`), but
      accept-all would then merge this paragraph into its successor and the
      placeholder would have nowhere to live -- it would land inside the NEXT
      clause. A paragraph that survives on purpose keeps its pilcrow.
    - An `<w:ins>` run carrying `placeholder` is appended AFTER the
      `<w:del>`s, so the redline reads "struck text, then the replacement"
      exactly as an in-place substitution does, and rejecting the change
      drops the `<w:ins>` and unwraps the `<w:del>`s back to the original
      paragraph.

    The run inherits the `<w:rPr>` of the paragraph's first run as it was
    BEFORE the deletion, so the placeholder is formatted like the clause it
    replaces rather than like the document's defaults.
    """
    rpr = None
    if placeholder is not None:
        accepted_runs = _accepted_text_runs(p)
        rpr = _copy_rpr(accepted_runs[0]["run"]) if accepted_runs else None

    revision_ids = _delete_runs_in(p, allocate, author, timestamp_iso)
    if placeholder is None:
        mark_id = allocate()
        _mark_paragraph_mark(p, "del", mark_id, author, timestamp_iso)
        revision_ids.append(mark_id)
        return revision_ids

    insert_id = allocate()
    p.append(_build_ins(insert_id, author, timestamp_iso, rpr, placeholder))
    revision_ids.append(insert_id)
    return revision_ids


def _inherited_paragraph_properties(anchor: ET.Element) -> ET.Element:
    """A `<w:pPr>` for a NEW paragraph, copied from `anchor`'s.

    Style and numbering are inherited so a clause inserted into a numbered
    list is numbered like its neighbours (v1 scope is body AND list
    paragraphs). Three children are deliberately dropped: `<w:rPr>` (the
    anchor's own paragraph-mark properties, replaced by this paragraph's own
    insertion marker), `<w:sectPr>` (a section break belongs to exactly one
    paragraph -- copying it would duplicate the break) and `<w:pPrChange>`
    (somebody else's pending formatting revision, which this new paragraph
    never had).
    """
    source = anchor.find(_w("pPr"))
    if source is None:
        return ET.Element(_w("pPr"))
    pPr = _deep_copy(source)
    for child in list(pPr):
        if child.tag in (_w("rPr"),) + _PPR_TAIL_TAGS:  # noqa: RUF005
            pPr.remove(child)
    return pPr


def _build_inserted_paragraph(
    anchor: ET.Element,
    text: str,
    body_revision_id: int,
    mark_revision_id: int,
    author: str,
    timestamp_iso: str,
) -> ET.Element:
    """A new `<w:p>` holding `text` as a single tracked insertion, formatted
    like `anchor` and with its own paragraph mark marked inserted."""
    new_p = ET.Element(_w("p"))
    new_p.append(_inherited_paragraph_properties(anchor))
    _mark_paragraph_mark(new_p, "ins", mark_revision_id, author, timestamp_iso)
    anchor_runs = _accepted_text_runs(anchor)
    rpr = _copy_rpr(anchor_runs[0]["run"]) if anchor_runs else None
    new_p.append(_build_ins(body_revision_id, author, timestamp_iso, rpr, text))
    return new_p


# ---------------------------------------------------------------------------
# Package rewriting
# ---------------------------------------------------------------------------


def _read_package(docx_bytes: bytes) -> tuple[list, dict[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        infos = zf.infolist()
        originals = {info.filename: zf.read(info.filename) for info in infos}
    return infos, originals


def _write_package(infos: list, originals: dict[str, bytes], new_parts: dict[str, bytes]) -> bytes:
    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as zf_out:
        written = set()
        for info in infos:
            zf_out.writestr(info, new_parts.get(info.filename, originals[info.filename]))
            written.add(info.filename)
        for name, data in new_parts.items():
            if name not in written:
                zf_out.writestr(name, data)
    return out_buf.getvalue()


def _serialize_document(root: ET.Element, original_root_open_tag: str) -> bytes:
    """Serialize a mutated `word/document.xml` tree, splicing the ORIGINAL
    root start tag back in verbatim and merging any namespace the serializer
    hoisted -- the shared `scripts/ooxml_util.py` dance (issue #621), not a
    fourth copy of it.

    Nothing here is specific to `word/document.xml`; issue #647's
    `_footnote_styles_part` reuses it for an existing `word/styles.xml`,
    whose root start tag carries just as many namespace declarations that
    ElementTree would otherwise drop.
    """
    serialized = ET.tostring(root, encoding="unicode")
    auto_root_open_tag = ooxml_util.root_open_tag(serialized)
    body_and_close = serialized[len(auto_root_open_tag) :]
    root_open_tag = ooxml_util.merge_hoisted_namespaces(original_root_open_tag, auto_root_open_tag)
    return (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + root_open_tag.encode("utf-8")
        + body_and_close.encode("utf-8")
    )


# ---------------------------------------------------------------------------
# Pass 3: footnotes keyed by issue
# ---------------------------------------------------------------------------


def _footnote_style_rpr() -> ET.Element:
    """`<w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>` -- the run
    properties Word puts on BOTH runs that carry a footnote's number (the
    in-body `<w:footnoteReference>` and the `<w:footnoteRef/>` that opens the
    note itself). Without it the number renders as ordinary inline text
    (issue #647)."""
    rpr = ET.Element(_w("rPr"))
    rstyle = ET.SubElement(rpr, _w("rStyle"))
    rstyle.set(_w("val"), docx_parts.FOOTNOTE_REFERENCE_STYLE_ID)
    return rpr


def _footnote_styles_part(styles_xml: Optional[bytes]) -> tuple[Optional[bytes], bool]:  # noqa: UP045
    """`(new "word/styles.xml" bytes, part_was_created)` for a package whose
    footnotes must be able to RESOLVE `FootnoteReference` / `FootnoteText`,
    or `(None, False)` when the package's own part already defines both.

    A style the document ALREADY defines is left completely alone (issue
    #647 scope item 3): a counterparty may style footnotes their own way,
    and rewriting their definition would be an unrequested formatting edit
    to a part a redline otherwise never touches. Only a MISSING definition
    is appended, and only the two ids `docx_parts.FOOTNOTE_STYLE_XML`
    names -- which is also exactly what `redline_projections`' proof 3
    permits this part to gain, checked against that same mapping rather than
    against a second copy of it here.

    `styles_xml is None` means the uploaded package carries no styles part at
    all. That is reachable: a `.docx` from a non-Word producer can omit it,
    and pass 1's `docx-editor` save neither adds one nor fails on its
    absence. The part is then created carrying only these two styles, and the
    caller adds the relationship and content-type override for it.
    """
    created = styles_xml is None
    original_open_tag: Optional[str] = None  # noqa: UP045
    if created:
        root = ET.Element(_w("styles"))
    else:
        styles_text = styles_xml.decode("utf-8")
        original_open_tag = ooxml_util.root_open_tag(styles_text)
        ooxml_util.register_declared_namespaces(
            ooxml_util.declared_namespaces_anywhere(styles_text)
        )
        root = ET.fromstring(styles_xml)  # noqa: S314

    already_defined = {style.get(_w("styleId")) for style in root.findall(_w("style"))}
    missing = [
        style
        for style in docx_parts.footnote_style_elements()
        if style.get(_w("styleId")) not in already_defined
    ]
    if not missing:
        return None, False
    root.extend(missing)

    if original_open_tag is not None:
        return _serialize_document(root, original_open_tag), created
    return (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + ET.tostring(root, encoding="unicode").encode("utf-8")
    ), created


def inject_issue_footnotes(
    docx_bytes: bytes,
    footnote_specs: list[dict[str, Any]],
    *,
    author: str,
    timestamp_iso: str,
) -> bytes:
    """Attach one footnoted rationale per ISSUE, anchored BY REVISION ID.

    `footnote_specs` is an ordered list of `{"issue_key", "revision_ids",
    "text"}`. For each spec the `<w:footnoteReference>` run is appended
    inside the FIRST `<w:ins>` IN DOCUMENT ORDER whose `w:id` appears in
    that issue's `revision_ids` -- document order, not the order
    `revision_ids` records them in, which for several edits in one paragraph
    is descending-offset order. That is the whole point of this function:
    `redline_generate._find_patched_paragraph` anchors on the first
    `<w:del>` in a paragraph, so two issues editing one paragraph both
    footnote the first one's deletion -- the failure the retired quote
    patcher's own docstring recorded. A revision id is unique document-wide,
    so it cannot
    misattribute.

    The footnote BODY is written inside its own `<w:ins>` (issue #615): the
    reference is tracked, so the body must be too, or reject-all leaves an
    orphaned note and accept-all promotes machine-authored commentary to
    permanent document text with nothing marking it as tool-generated.

    Both runs that carry the footnote's NUMBER (the in-body
    `<w:footnoteReference>` and the `<w:footnoteRef/>` opening the note) get
    `<w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>`, and the footnote
    body paragraph gets `<w:pStyle w:val="FootnoteText"/>` -- Word's own
    markup, superscript carried by the STYLE rather than by direct run
    formatting. `_footnote_styles_part` then makes sure `word/styles.xml`
    actually DEFINES those two ids, because a document that has never
    carried a footnote does not, and an unresolvable `<w:rStyle>` renders as
    plain inline text (issue #647). A definition the document already
    carries is left exactly as it is.

    `[Content_Types].xml` and `word/_rels/document.xml.rels` are only ever
    APPENDED to, never replaced, and new footnote ids are offset past
    whatever an already-footnoted upload carries -- the same id-offset
    machinery `redline_generate.inject_export_marker_and_footnotes` uses
    (`_max_rel_id` / `_max_footnote_id`, reused here rather than copied).
    """
    specs = [spec for spec in footnote_specs if spec.get("text") and spec.get("revision_ids")]
    if not specs:
        return docx_bytes

    infos, originals = _read_package(docx_bytes)
    names = set(originals)

    doc_xml_text = originals[DOCUMENT_PART].decode("utf-8")
    original_root_open_tag = ooxml_util.root_open_tag(doc_xml_text)
    ooxml_util.register_declared_namespaces(ooxml_util.declared_namespaces_anywhere(doc_xml_text))
    doc_root = ET.fromstring(originals[DOCUMENT_PART])  # noqa: S314

    have_footnotes = FOOTNOTES_PART in names
    if have_footnotes:
        footnotes_root = ET.fromstring(originals[FOOTNOTES_PART])  # noqa: S314
        next_footnote_id = redline_generate._max_footnote_id(footnotes_root) + 1
    else:
        footnotes_root = None
        next_footnote_id = 1

    # One sweep for every <w:ins> in the document, keyed by revision id, so
    # N issues cost one walk rather than N. `position` records DOCUMENT
    # ORDER, because that -- not the order the caller happened to record the
    # ids in -- is what picks an issue's anchor below.
    # Paragraph-MARK insertions (issue #622) are excluded: a
    # `<w:pPr><w:rPr><w:ins/></w:rPr></w:pPr>` records that a pilcrow was
    # inserted and holds no run content, so appending a
    # `<w:footnoteReference>` run to it would write a run into `<w:rPr>`.
    # They ARE recorded in `revision_ids_by_issue` (a caller accepting one
    # issue's whole contribution needs them), which is exactly why the
    # exclusion belongs here and not in the caller's id bookkeeping.
    paragraph_mark_revisions = {
        id(el) for rpr in doc_root.iter(_w("rPr")) for el in rpr.iter(_w("ins"))
    }

    ins_by_id: dict[int, ET.Element] = {}
    ins_position: dict[int, int] = {}
    for position, el in enumerate(doc_root.iter(_w("ins"))):
        if id(el) in paragraph_mark_revisions:
            continue
        raw_id = el.get(_w("id"))
        if raw_id is None:
            continue
        try:
            numeric_id = int(raw_id)
        except ValueError:
            continue
        if numeric_id in ins_by_id:
            continue
        ins_by_id[numeric_id] = el
        ins_position[numeric_id] = position

    next_revision_id = ooxml_util.max_existing_id(doc_root) + 1

    entries: list[dict[str, Any]] = []
    for spec in specs:
        # The FIRST candidate in DOCUMENT ORDER, not the first the caller
        # recorded: an issue with several edits in one paragraph records its
        # revision ids in descending-offset order (the order pass 1 must
        # apply them in), so picking `revision_ids[0]` would hang the
        # reference on the LAST insertion a reader reaches.
        owned = [
            int(revision_id)
            for revision_id in spec["revision_ids"]
            if int(revision_id) in ins_by_id
        ]
        target = ins_by_id[min(owned, key=lambda rid: ins_position[rid])] if owned else None
        if target is None:
            # No insertion of this issue's survived into the document (a
            # delete-only edit). Nothing to hang a reference on; skip rather
            # than attach it to somebody else's revision.
            continue
        footnote_id = next_footnote_id
        next_footnote_id += 1
        ref_run = ET.SubElement(target, _w("r"))
        # `<w:rPr>` FIRST: OOXML fixes the order of a run's children, and
        # run properties are the only thing allowed before the content.
        ref_run.append(_footnote_style_rpr())
        ref = ET.SubElement(ref_run, _w("footnoteReference"))
        ref.set(_w("id"), str(footnote_id))
        entries.append(
            {
                "id": footnote_id,
                "issue_key": spec["issue_key"],
                "text": spec["text"],
                "revision_id": next_revision_id,
            }
        )
        next_revision_id += 1

    if not entries:
        return docx_bytes

    new_parts: dict[str, bytes] = {
        DOCUMENT_PART: _serialize_document(doc_root, original_root_open_tag)
    }

    if footnotes_root is None:
        footnotes_root = ET.Element(_w("footnotes"))
        for special_id, kind in ((-1, "separator"), (0, "continuationSeparator")):
            fn = ET.SubElement(footnotes_root, _w("footnote"))
            fn.set(_w("type"), kind)
            fn.set(_w("id"), str(special_id))
            p = ET.SubElement(fn, _w("p"))
            r = ET.SubElement(p, _w("r"))
            ET.SubElement(r, _w(kind))

    for entry in entries:
        fn = ET.SubElement(footnotes_root, _w("footnote"))
        fn.set(_w("id"), str(entry["id"]))
        p = ET.SubElement(fn, _w("p"))
        # `<w:pPr>` FIRST (OOXML child order), carrying the paragraph style
        # Word gives a footnote body (issue #647).
        ppr = ET.SubElement(p, _w("pPr"))
        pstyle = ET.SubElement(ppr, _w("pStyle"))
        pstyle.set(_w("val"), docx_parts.FOOTNOTE_TEXT_STYLE_ID)
        ref_run = ET.SubElement(p, _w("r"))
        ref_run.append(_footnote_style_rpr())
        ET.SubElement(ref_run, _w("footnoteRef"))
        # Issue #615: the BODY is tracked too, matching the tracked
        # reference that points at it.
        ins = ET.SubElement(p, _w("ins"))
        ins.set(_w("id"), str(entry["revision_id"]))
        ins.set(_w("author"), author)
        ins.set(_w("date"), timestamp_iso)
        ins.append(_make_text_run(None, " " + entry["text"]))

    new_parts[FOOTNOTES_PART] = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + ET.tostring(footnotes_root, encoding="unicode").encode("utf-8")
    )

    # Issue #647: the two runs above now carry `<w:rStyle
    # w:val="FootnoteReference"/>` and the body paragraph `<w:pStyle
    # w:val="FootnoteText"/>`. A style reference resolves to nothing unless
    # the package DEFINES the style, and a document that has never carried a
    # footnote does not -- which is why the number rendered as plain inline
    # text. Definitions the document already has are never touched.
    styles_bytes, styles_created = _footnote_styles_part(originals.get(STYLES_PART))
    if styles_bytes is not None:
        new_parts[STYLES_PART] = styles_bytes

    # Parts this call ADDED to the package, each needing a relationship and a
    # content-type override: `(part name, target, rel type, content type)`.
    added_parts: list[tuple[str, str, str, str]] = []
    if not have_footnotes:
        added_parts.append(
            (
                FOOTNOTES_PART,
                "footnotes.xml",
                docx_parts.FOOTNOTES_REL_TYPE,
                docx_parts.FOOTNOTES_CONTENT_TYPE,
            )
        )
    if styles_created:
        added_parts.append(
            (
                STYLES_PART,
                "styles.xml",
                docx_parts.STYLES_REL_TYPE,
                docx_parts.STYLES_CONTENT_TYPE,
            )
        )

    if added_parts:
        rels_root = (
            ET.fromstring(originals[RELS_PART])  # noqa: S314
            if RELS_PART in names
            else ET.Element(_pkg("Relationships"))
        )
        ct_root = ET.fromstring(originals[CONTENT_TYPES_PART])  # noqa: S314
        next_rel_id = redline_generate._max_rel_id(rels_root) + 1
        for part_name, target, rel_type, content_type in added_parts:
            rel = ET.SubElement(rels_root, _pkg("Relationship"))
            rel.set("Id", f"rId{next_rel_id}")
            next_rel_id += 1
            rel.set("Type", rel_type)
            rel.set("Target", target)

            override = ET.SubElement(ct_root, _ct("Override"))
            override.set("PartName", "/" + part_name)
            override.set("ContentType", content_type)

        new_parts[RELS_PART] = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            + ET.tostring(rels_root, encoding="unicode").encode("utf-8")
        )
        new_parts[CONTENT_TYPES_PART] = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            + ET.tostring(ct_root, encoding="unicode").encode("utf-8")
        )

    return _write_package(infos, originals, new_parts)


# ---------------------------------------------------------------------------
# The compiler
# ---------------------------------------------------------------------------


def _failure(edit: dict[str, Any], block_id: str, reason: str, detail: str) -> dict[str, Any]:
    return {
        "block_id": block_id,
        "issue_key": edit.get("issue_key"),
        "kind": edit.get("kind"),
        "reason": reason,
        "detail": detail,
    }


def _block_op_block_id(block_op: dict[str, Any]) -> str:
    """The block a whole-block op is ADDRESSED to -- the block it deletes, or
    the block a new paragraph is anchored to. Reported as the `block_id` of
    every `applied`/`failures` entry the op produces, so an op is as
    locatable in a report as a span edit is."""
    if block_op["op"] == OP_DELETE_BLOCK:
        return block_op["block_id"]
    return block_op["anchor_block_id"]


def _block_op_edit(block_op: dict[str, Any]) -> dict[str, Any]:
    """A whole-block op in the same shape `_pair_ops_into_edits` produces, so
    `_failure` and `record` treat it exactly like a span edit. `kind` is the
    OP NAME (`delete_block`/`insert_block_after`), which is what tells the two
    apart in a report."""
    if block_op["op"] == OP_DELETE_BLOCK:
        source_text, insert_text = block_op.get("text", ""), ""
    else:
        source_text, insert_text = "", block_op["new_text"]
    return {
        "kind": block_op["op"],
        "issue_key": block_op["issue_key"],
        "block_id": _block_op_block_id(block_op),
        "source_text": source_text,
        "insert_text": insert_text,
    }


def apply_block_transcript(
    docx_bytes: bytes,
    proven: dict[str, Any],
    *,
    author: str,
    timestamp_iso: str,
    rationale_by_issue: Optional[dict[str, str]] = None,  # noqa: UP045
) -> dict[str, Any]:
    """Compile a PROVEN block transcript into OOXML tracked changes.

    `proven` is `block_transcript.validate_block_patches()`'s success shape.
    A rejected transcript is a caller-contract violation (`ValueError`) --
    the validator's whole job is to make sure nothing unproven reaches a
    writer, so this module never sees `status="rejected"` in a correct
    pipeline and must not quietly write half of one.

    Returns `{"docx_bytes", "applied", "failures",
    "revision_ids_by_issue"}`. `docx_bytes` is `None` unless at least one edit
    applied AND the assembled package passed BOTH
    `redline_generate.verify_docx_round_trip` and the issue #623 projection
    proofs (`redline_projections.verify_projections`) -- never
    partially-corrupt, unverified, or unproven bytes. `applied` and
    `failures` carry one entry per EDIT (not per block), so a paragraph with
    three edits reports three outcomes, and one edit's failure never blocks
    its siblings.
    `revision_ids_by_issue` maps each `issue_key` to the `w:id`s of the
    revisions this call created for it -- the keys the footnote anchors were
    resolved by, and the handle a caller needs to accept/reject one issue's
    whole contribution.
    """
    if proven.get("status") != "proven":
        raise ValueError(
            "apply_block_transcript requires a PROVEN transcript "
            f"(block_transcript.validate_block_patches status='proven'); got "
            f"{proven.get('status')!r}. A rejected transcript must never reach a writer."
        )

    rationales = dict(rationale_by_issue or {})
    blocks = proven.get("blocks") or []
    block_ops = list(proven.get("block_ops") or [])
    empty: dict[str, Any] = {
        "docx_bytes": None,
        "applied": [],
        "failures": [],
        "revision_ids_by_issue": {},
    }
    if not blocks and not block_ops:
        return empty

    norm = extraction_normalization_stage.extract_and_normalize(docx_bytes)
    if norm.get("status") != "normalized":
        failures = [
            _failure(
                edit,
                block["block_id"],
                REASON_DOCUMENT_NOT_NORMALIZABLE,
                "the document does not normalize, so no block addresses resolve",
            )
            for block in blocks
            for edit in _pair_ops_into_edits(block["ops"])
        ]
        failures.extend(
            _failure(
                _block_op_edit(block_op),
                _block_op_block_id(block_op),
                REASON_DOCUMENT_NOT_NORMALIZABLE,
                "the document does not normalize, so no block addresses resolve",
            )
            for block_op in block_ops
        )
        return dict(empty, failures=failures)

    block_map = extraction_normalization_stage.build_block_map(norm["paragraphs"])
    doc_root = ET.fromstring(_read_package(docx_bytes)[1][DOCUMENT_PART])  # noqa: S314
    resolved = _resolve_physical_paragraphs(doc_root, norm["paragraphs"])

    # ---- Plan every edit against the LIVE document before touching bytes.
    failures: list[dict[str, Any]] = []
    planned: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        block_id = block["block_id"]
        edits = _pair_ops_into_edits(block["ops"])
        live = block_map.get(block_id)
        if live is None:
            for edit in edits:
                failures.append(
                    _failure(
                        edit,
                        block_id,
                        REASON_UNKNOWN_BLOCK_ID,
                        f"block_id {block_id!r} is not in this document's block map",
                    )
                )
            continue
        if live.get("text", "") != block.get("source_text", ""):
            for edit in edits:
                failures.append(
                    _failure(
                        edit,
                        block_id,
                        REASON_BLOCK_TEXT_CHANGED,
                        (
                            f"block {block_id!r} no longer holds the text the transcript "
                            "was proven against"
                        ),
                    )
                )
            continue

        spans = live.get("physical_spans") or []
        for edit in edits:
            unsafe = _xml_illegal_detail(edit.get("insert_text") or "")
            if unsafe is not None:
                failures.append(_failure(edit, block_id, REASON_INSERT_TEXT_NOT_XML_SAFE, unsafe))
                continue
            span_index = _physical_span_for(spans, edit["start"], edit["end"])
            if span_index is None:
                trimmed = _trim_whole_paragraph_join(spans, edit, edits)
                if trimmed is not None:
                    edit = trimmed
                    span_index = _physical_span_for(spans, edit["start"], edit["end"])
            if span_index is None:
                failures.append(
                    _failure(
                        edit,
                        block_id,
                        REASON_SPANS_PHYSICAL_PARAGRAPH,
                        (
                            f"offsets [{edit['start']}, {edit['end']}) cross a physical "
                            "<w:p> boundary inside this block; docx_editor edits physical "
                            "paragraphs, so there is nowhere to write one tracked change"
                        ),
                    )
                )
                continue
            location = resolved.get((block_id, span_index))
            if location is None:
                failures.append(
                    _failure(
                        edit,
                        block_id,
                        REASON_PARAGRAPH_NOT_RESOLVED,
                        (
                            f"physical paragraph {span_index} of block {block_id!r} could "
                            "not be resolved to the <w:p> it was extracted from"
                        ),
                    )
                )
                continue
            paragraph_index = location["index"]
            # Block offsets are relative to the STRIPPED clean text; both
            # writers work on the live paragraph's own UNSTRIPPED text.
            # `lead` is the whole difference between the two (see
            # `_resolve_physical_paragraphs`). `local_*` stay in the
            # EXTRACTOR's coordinates -- the ones the transcript was proven
            # in -- and `offsets` translates them into `docx_editor`'s
            # wherever one is actually handed over (issue #97).
            span_start = spans[span_index][0] - location["lead"]
            local_start = edit["start"] - span_start
            local_end = edit["end"] - span_start
            offsets = location["offsets"]
            if not 0 <= local_start <= local_end < len(offsets):  # pragma: no cover - defensive
                failures.append(
                    _failure(
                        edit,
                        block_id,
                        REASON_PARAGRAPH_NOT_RESOLVED,
                        (
                            f"offsets [{local_start}, {local_end}) fall outside physical "
                            f"paragraph {span_index} of block {block_id!r}"
                        ),
                    )
                )
                continue
            planned.setdefault(paragraph_index, []).append(
                dict(
                    edit,
                    block_id=block_id,
                    paragraph_index=paragraph_index,
                    local_start=local_start,
                    local_end=local_end,
                    offsets=offsets,
                    paragraph_text=location["text"],
                )
            )

    # ---- Plan the whole-block ops (issue #622), same guards, same
    # fail-closed-per-op discipline: a transcript is only proof of the
    # document it was proven against, and an op this module cannot write
    # safely never blocks the ops that it can.
    table_paragraph_indexes = _table_cell_paragraph_indexes(doc_root)
    planned_block_ops: list[dict[str, Any]] = []
    for block_op in block_ops:
        edit = _block_op_edit(block_op)
        target_block_id = _block_op_block_id(block_op)
        unsafe = _xml_illegal_detail(edit.get("insert_text") or "")
        if unsafe is not None:
            failures.append(
                _failure(edit, target_block_id, REASON_INSERT_TEXT_NOT_XML_SAFE, unsafe)
            )
            continue
        from_start = (
            block_op["op"] == OP_INSERT_BLOCK_AFTER
            and block_op["anchor_block_id"] == block_transcript.ANCHOR_START
        )
        if from_start:
            # "start" names no block: the new paragraph goes BEFORE the
            # document's first block's first physical `<w:p>`.
            first = norm["paragraphs"][0] if norm["paragraphs"] else None
            if first is None:
                failures.append(
                    _failure(
                        edit,
                        target_block_id,
                        REASON_UNKNOWN_BLOCK_ID,
                        (
                            f"{block_op['op']} anchors at "
                            f"{block_transcript.ANCHOR_START!r} but this document "
                            "normalizes to no blocks at all"
                        ),
                    )
                )
                continue
            live_block_id = first["block_id"]
            wanted_spans = [0]
        else:
            live = block_map.get(target_block_id)
            if live is None:
                failures.append(
                    _failure(
                        edit,
                        target_block_id,
                        REASON_UNKNOWN_BLOCK_ID,
                        (
                            f"{block_op['op']} names block_id {target_block_id!r}, which "
                            "is not in this document's block map"
                        ),
                    )
                )
                continue
            if block_op["op"] == OP_DELETE_BLOCK and live.get("text", "") != block_op.get(
                "text", ""
            ):
                failures.append(
                    _failure(
                        edit,
                        target_block_id,
                        REASON_BLOCK_TEXT_CHANGED,
                        (
                            f"block {target_block_id!r} no longer holds the text the "
                            f"{block_op['op']} was proven against"
                        ),
                    )
                )
                continue
            span_count = len(live.get("physical_spans") or [])
            if span_count == 0:
                failures.append(
                    _failure(
                        edit,
                        target_block_id,
                        REASON_PARAGRAPH_NOT_RESOLVED,
                        (
                            f"block {target_block_id!r} has no physical paragraphs to "
                            f"{block_op['op']} against"
                        ),
                    )
                )
                continue
            live_block_id = target_block_id
            # A deletion touches every physical `<w:p>` of the block EXCEPT a
            # trailing signature block, which the extractor files as the body
            # of the last clause because it has no heading of its own; an
            # insertion anchors on the block's LAST one.
            struck_span_count = span_count
            if block_op["op"] == OP_DELETE_BLOCK:
                span_texts = [
                    live.get("text", "")[start:end] for start, end in live["physical_spans"]
                ]
                tail = signature_block.find_signature_tail(span_texts)
                if tail.ambiguous:
                    failures.append(
                        _failure(
                            edit,
                            target_block_id,
                            REASON_DELETE_BLOCK_SIGNATURE_AMBIGUOUS,
                            (
                                f"{block_op['op']} on block {target_block_id!r}: physical "
                                f"paragraph {tail.ambiguous_at} of {span_count} carries "
                                "signature-block lines that cannot be cleanly separated "
                                f"from the clause's own text ({tail.ambiguity}); striking "
                                "the block would risk striking the signature block, and "
                                "leaving it would risk leaving clause text, so neither is "
                                "done"
                            ),
                        )
                    )
                    continue
                if tail.is_whole_block:
                    failures.append(
                        _failure(
                            edit,
                            target_block_id,
                            REASON_DELETE_BLOCK_SIGNATURE_BLOCK,
                            (
                                f"{block_op['op']} on block {target_block_id!r}: every one of "
                                f"its {span_count} physical paragraph(s) is a signature "
                                "block, which this compiler never strikes"
                            ),
                        )
                    )
                    continue
                struck_span_count = tail.start
                if tail.present:
                    edit["retained_text"] = "\n".join(span_texts[tail.start :])
            wanted_spans = (
                list(range(struck_span_count))
                if block_op["op"] == OP_DELETE_BLOCK
                else [span_count - 1]
            )

        locations = [resolved.get((live_block_id, span)) for span in wanted_spans]
        if any(location is None for location in locations):
            # Fail closed for the WHOLE op: half a deleted clause, or a new
            # clause anchored to a paragraph that is not the one the
            # transcript meant, is worse than no edit at all.
            failures.append(
                _failure(
                    edit,
                    target_block_id,
                    REASON_PARAGRAPH_NOT_RESOLVED,
                    (
                        f"{block_op['op']} on block {live_block_id!r}: a physical "
                        "paragraph could not be resolved to the <w:p> it was extracted "
                        "from"
                    ),
                )
            )
            continue

        paragraph_indexes = [location["index"] for location in locations]
        if any(index - 1 in table_paragraph_indexes for index in paragraph_indexes):
            failures.append(
                _failure(
                    edit,
                    target_block_id,
                    REASON_BLOCK_OP_UNSUPPORTED_IN_TABLE,
                    (
                        f"{block_op['op']} targets block {target_block_id!r}, whose "
                        "paragraph lives in a table cell; whole-block ops in tables are "
                        "table-structure edits (row/column semantics) this compiler does "
                        "not attempt. Span edits inside the cell remain supported."
                    ),
                )
            )
            continue

        planned_block_ops.append(
            {
                "op": block_op["op"],
                "edit": edit,
                "anchor_key": target_block_id,
                "insert_before": from_start,
                "paragraph_indexes": paragraph_indexes,
                "new_text": block_op.get("new_text", ""),
            }
        )

    # ---- Leave `[Intentionally omitted.]` under a heading this batch empties
    # (issue #646, reversing issue #645's heading removal). Decided over the
    # WHOLE batch, after every op is planned, because "is any body under this
    # heading surviving?" is a question about the batch and not about one op
    # -- a `delete_block` paired with an `insert_block_after` on the same
    # block is a clause REPLACED in place, and the replacement, not a
    # placeholder, is what goes under its heading. See
    # `_plan_omitted_clause_placeholders` for the rule and its guards.
    anchored_block_ids: set = set()
    for op in planned_block_ops:
        if op["op"] != OP_INSERT_BLOCK_AFTER:
            continue
        if op["insert_before"]:
            # `"start"` names no block: the new paragraph goes before the
            # FIRST block's first `<w:p>`, i.e. under that block's heading.
            if norm["paragraphs"]:
                anchored_block_ids.add(norm["paragraphs"][0]["block_id"])
        else:
            anchored_block_ids.add(op["anchor_key"])
    placeholder_block_ids = _plan_omitted_clause_placeholders(
        doc_root,
        norm["paragraphs"],
        {op["anchor_key"] for op in planned_block_ops if op["op"] == OP_DELETE_BLOCK},
        anchored_block_ids,
    )
    for op in planned_block_ops:
        if op["op"] != OP_DELETE_BLOCK:
            continue
        if op["anchor_key"] not in placeholder_block_ids:
            continue
        op["placeholder"] = block_transcript.OMITTED_CLAUSE_PLACEHOLDER
        # The placeholder IS this edit's insertion, so the `applied` record
        # -- which is what proof 2 rebuilds the expected accepted text from
        # (`redline_projections._expected_accept_all_texts`) and what the
        # caller reports -- has to say so. `_block_op_edit` leaves
        # `insert_text` empty for a delete because most deletes insert
        # nothing; this one does.
        op["edit"]["insert_text"] = block_transcript.OMITTED_CLAUSE_PLACEHOLDER

    applied: list[dict[str, Any]] = []
    # The EDIT dicts behind `applied`, kept whole (offsets included) for the
    # issue #623 projection gate below: proving "accept-all == the final
    # text" against the transcript as WRITTEN would fail-closed on a batch
    # where one edit legitimately failed closed and its siblings landed, so
    # the proof is built from what actually applied. `applied` itself is the
    # caller-facing report shape and deliberately carries no offsets.
    applied_edit_specs: list[dict[str, Any]] = []
    revision_ids_by_issue: dict[str, list[int]] = {}
    phase_one_ids: set[int] = set()

    def record(
        edit: dict[str, Any],
        revision_ids,
        specs: Optional[list[dict[str, Any]]] = None,  # noqa: UP045
    ) -> None:
        # `specs` is what actually LANDED in the document, for the projection
        # gate. It is the edit itself unless issue #97 cut the edit at a tab,
        # line break, non-breaking hyphen or symbol, when it is the sub-edits.
        applied_edit_specs.extend(dict(spec) for spec in (specs or [edit]))
        bucket = revision_ids_by_issue.setdefault(edit["issue_key"], [])
        for revision_id in revision_ids:
            if revision_id not in bucket:
                bucket.append(int(revision_id))
        applied.append(
            {
                "block_id": edit["block_id"],
                "issue_key": edit["issue_key"],
                "kind": edit["kind"],
                "source_text": edit["source_text"],
                "insert_text": edit["insert_text"],
                "revision_ids": [int(rid) for rid in revision_ids],
            }
        )

    # ---- Pass 1: replacements and pure deletions, via docx_editor.
    #
    # A span that crosses a rendered tab, line break, non-breaking hyphen or
    # symbol (issue #97) is cut into writable units here
    # (`_split_edit_at_separators`); `units_of` maps such an edit's id to its
    # units, and `replacement_work` holds the UNITS, which is what the loop
    # below and pass 2's offset shift both read.
    replacement_work: dict[int, list[dict[str, Any]]] = {}
    units_of: dict[int, list[dict[str, Any]]] = {}
    for index, edits in planned.items():
        for e in edits:
            if e["kind"] not in ("replace", "delete"):
                continue
            units, refusal = _split_edit_at_separators(e)
            if refusal is not None:
                failures.append(_failure(e, e["block_id"], REASON_EDIT_NOT_APPLIED, refusal))
                continue
            if units[0] is not e:
                units_of[id(e)] = units
            replacement_work.setdefault(index, []).extend(units)
    split_state: dict[int, dict[str, Any]] = {
        parent_id: {"total": len(units), "landed": [], "revision_ids": [], "failed": False}
        for parent_id, units in units_of.items()
    }

    working_bytes = docx_bytes
    if replacement_work:
        with tempfile.TemporaryDirectory(prefix="redline-block-apply-") as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / "input.docx"
            input_path.write_bytes(docx_bytes)
            doc = docx_editor.Document.open(
                input_path, author=author, workspace_dir=str(tmp_path / "workspace")
            )
            try:
                for paragraph_index in sorted(replacement_work):
                    ref = doc.get_paragraph(paragraph_index).ref
                    # DESCENDING offset order: an edit never shifts the text
                    # before it, so every remaining (lower) offset in this
                    # paragraph stays valid as the paragraph mutates.
                    for edit in sorted(
                        replacement_work[paragraph_index],
                        key=lambda e: e["local_start"],
                        reverse=True,
                    ):
                        # `paragraph_text` is `docx_editor`'s own view, so
                        # the offset counted into it has to be too (issue
                        # #97: `local_start` is an extractor-view offset,
                        # which includes characters -- a tab, a soft line
                        # break -- that `docx_editor` has no position for).
                        # An edit cut at a tab (issue #97) is all-or-nothing as
                        # far as it can be: once one of its units has been
                        # refused, its remaining units are not written.
                        group = split_state.get(id(edit.get("_parent")))
                        if group is not None and group["failed"]:
                            continue
                        occurrence = _occurrence_before(
                            edit["paragraph_text"],
                            edit["source_text"],
                            edit["offsets"][edit["local_start"]],
                        )
                        try:
                            if edit["kind"] == "replace":
                                result = doc.replace(
                                    edit["source_text"],
                                    edit["insert_text"],
                                    paragraph=ref,
                                    occurrence=occurrence,
                                )
                            else:
                                result = doc.delete(
                                    edit["source_text"], paragraph=ref, occurrence=occurrence
                                )
                        except (
                            docx_editor.TextNotFoundError,
                            docx_editor.AmbiguousTextError,
                            docx_editor.HashMismatchError,
                        ) as exc:
                            detail = f"docx_editor refused the edit: {type(exc).__name__}"
                            if group is not None:
                                group["failed"] = True
                                if group["landed"]:  # pragma: no cover - defensive
                                    detail += (
                                        f"; {len(group['landed'])} of {group['total']} "
                                        "pieces of it, cut at a tab, line break, non-breaking "
                                        "hyphen or symbol, were already written and are "
                                        "reported as applied"
                                    )
                                    for landed in group["landed"]:
                                        record(landed, landed["_revision_ids"])
                                failure_edit = edit["_parent"]
                            else:
                                failure_edit = edit
                            failures.append(
                                _failure(
                                    failure_edit,
                                    failure_edit["block_id"],
                                    REASON_EDIT_NOT_APPLIED,
                                    detail,
                                )
                            )
                            continue
                        ref = str(result)
                        edit["_applied"] = True
                        phase_one_ids.update(int(rid) for rid in result.revision_ids)
                        if group is None:
                            record(edit, result.revision_ids)
                            continue
                        edit["_revision_ids"] = [int(rid) for rid in result.revision_ids]
                        group["landed"].append(edit)
                        group["revision_ids"].extend(edit["_revision_ids"])
                        if len(group["landed"]) == group["total"]:
                            # One `applied` entry per ORIGINAL edit. The gate
                            # is told what was written: for a replacement, the
                            # original edit itself -- its pieces were aligned
                            # to reproduce exactly the approved text, and the
                            # gate checks that they did -- and for a deletion,
                            # the pieces, the crossed characters left standing.
                            parent = edit["_parent"]
                            record(
                                parent,
                                group["revision_ids"],
                                specs=[parent] if parent["insert_text"] else group["landed"],
                            )
                doc.save()
            finally:
                doc.close()
            working_bytes = input_path.read_bytes()

    # ---- Pass 2: pure insertions (owned) + this call's revision dates.
    insertion_work = {
        index: [e for e in edits if e["kind"] == "insert"] for index, edits in planned.items()
    }
    insertion_work = {index: edits for index, edits in insertion_work.items() if edits}

    if insertion_work or phase_one_ids or planned_block_ops:
        infos, originals = _read_package(working_bytes)
        doc_xml_text = originals[DOCUMENT_PART].decode("utf-8")
        original_root_open_tag = ooxml_util.root_open_tag(doc_xml_text)
        ooxml_util.register_declared_namespaces(
            ooxml_util.declared_namespaces_anywhere(doc_xml_text)
        )
        root = ET.fromstring(originals[DOCUMENT_PART])  # noqa: S314

        # Document-wide `w:id` uniqueness, the same sweep
        # `ooxml_util.max_existing_id` documents: never collide with an
        # id a human-edited upload (or pass 1) already carries.
        next_revision_id = ooxml_util.max_existing_id(root) + 1
        paragraphs = _body_paragraph_elements(root)

        # `docx_editor` writes a replacement's text into one `<w:t>`
        # verbatim, so a "\t" or "\n" in it -- which issue #97 now teaches
        # the model means a tab or a soft line break -- would sit in the
        # document as a literal control character. Rewrite exactly the runs
        # pass 1's own insertions created as `<w:tab/>`/`<w:br/>`, the same
        # translation `_build_ins` makes for this module's own insertions.
        if phase_one_ids:
            for ins_el in root.iter(_w("ins")):
                raw_id = ins_el.get(_w("id"))
                if raw_id is None or not raw_id.isdigit() or int(raw_id) not in phase_one_ids:
                    continue
                for run in ins_el.iter(_w("r")):
                    _write_tabs_and_breaks_as_elements(run)

        for paragraph_index in sorted(insertion_work):
            if paragraph_index > len(paragraphs):  # pragma: no cover - defensive
                for edit in insertion_work[paragraph_index]:
                    failures.append(
                        _failure(
                            edit,
                            edit["block_id"],
                            REASON_PARAGRAPH_NOT_RESOLVED,
                            "the paragraph index no longer exists after pass 1",
                        )
                    )
                continue
            p = paragraphs[paragraph_index - 1]
            # Only the replacements that ACTUALLY applied moved anything;
            # one that failed closed left the paragraph exactly as it was.
            done = [
                edit for edit in replacement_work.get(paragraph_index, []) if edit.get("_applied")
            ]
            for edit in sorted(
                insertion_work[paragraph_index], key=lambda e: e["local_start"], reverse=True
            ):
                # Translate the offset across whatever pass 1 already wrote
                # into this paragraph: each APPLIED replacement entirely
                # before this point moved the accepted view by
                # len(new) - len(old). See the module docstring, "The three
                # passes".
                shift = sum(
                    len(other["insert_text"]) - len(other["source_text"])
                    for other in done
                    if other["local_end"] <= edit["local_start"]
                )
                reason = _apply_pure_insertion(
                    p,
                    edit["local_start"] + shift,
                    edit["insert_text"],
                    next_revision_id,
                    author,
                    timestamp_iso,
                )
                if reason is not None:
                    failures.append(
                        _failure(
                            edit,
                            edit["block_id"],
                            reason,
                            (
                                "the run holding this insertion point is not a plain "
                                "paragraph-level <w:t> run this module can split"
                            ),
                        )
                    )
                    continue
                record(edit, [next_revision_id])
                next_revision_id += 1

        # ---- Pass 3: whole-block ops (issue #622), in the same tree.
        #
        # After pass 2 on purpose: `insert_block_after` adds a `<w:p>`, which
        # renumbers every paragraph after it, and every earlier pass
        # addresses paragraphs BY that number. Inside this pass nothing is
        # addressed by number any more: `paragraphs` is a snapshot taken
        # before the first insertion, so each op holds its target ELEMENT and
        # a new sibling cannot move it out from under a later op.
        def allocate() -> int:
            nonlocal next_revision_id
            revision_id = next_revision_id
            next_revision_id += 1
            return revision_id

        for op in planned_block_ops:
            if op["op"] != OP_DELETE_BLOCK:
                continue
            revision_ids: list[int] = []
            target_indexes = op["paragraph_indexes"]
            # `[Intentionally omitted.]` (issue #646) goes in the LAST struck
            # `<w:p>` of the block, which therefore keeps its paragraph mark
            # -- see `_delete_paragraph`. Every earlier paragraph of a
            # multi-paragraph clause is deleted whole, mark included, so
            # accept-all collapses them into the one that survives.
            for position, paragraph_index in enumerate(target_indexes):
                is_last = position == len(target_indexes) - 1
                revision_ids.extend(
                    _delete_paragraph(
                        paragraphs[paragraph_index - 1],
                        allocate,
                        author,
                        timestamp_iso,
                        placeholder=op.get("placeholder") if is_last else None,
                    )
                )
            record(op["edit"], revision_ids)

        parents = _parent_map(root)
        # Where the NEXT insertion for a given anchor goes: several
        # `insert_block_after`s naming one anchor must land in transcript
        # order, so each one anchors on the paragraph the previous one
        # created rather than on the original anchor again (which would
        # reverse them).
        anchor_cursor: dict[str, tuple[ET.Element, ET.Element]] = {}
        for op in planned_block_ops:
            if op["op"] != OP_INSERT_BLOCK_AFTER:
                continue
            anchor_paragraph = paragraphs[op["paragraph_indexes"][-1] - 1]
            cursor = anchor_cursor.get(op["anchor_key"])
            if cursor is None:
                parent = parents.get(id(anchor_paragraph))
                if parent is None:  # pragma: no cover - defensive
                    failures.append(
                        _failure(
                            op["edit"],
                            op["edit"]["block_id"],
                            REASON_PARAGRAPH_NOT_RESOLVED,
                            "the anchor paragraph has no parent element to insert into",
                        )
                    )
                    continue
                # `"start"` inserts BEFORE the first block's first `<w:p>`;
                # every other anchor inserts after its LAST one.
                position = list(parent).index(anchor_paragraph) + (0 if op["insert_before"] else 1)
            else:
                parent, previous = cursor
                position = list(parent).index(previous) + 1
            body_id, mark_id = allocate(), allocate()
            new_paragraph = _build_inserted_paragraph(
                anchor_paragraph, op["new_text"], body_id, mark_id, author, timestamp_iso
            )
            parent.insert(position, new_paragraph)
            anchor_cursor[op["anchor_key"]] = (parent, new_paragraph)
            record(op["edit"], [body_id, mark_id])

        # `docx-editor`
        # always stamps `datetime.now()` and exposes no way to inject a
        # caller-supplied timestamp, so rewrite the date on EXACTLY the
        # revisions pass 1 created -- never a document-wide sweep that could
        # restamp a human editor's own pending tracked changes.
        if phase_one_ids:
            for el in root.iter():
                if el.tag not in (_w("ins"), _w("del")):
                    continue
                raw_id = el.get(_w("id"))
                if raw_id is None:
                    continue
                try:
                    numeric_id = int(raw_id)
                except ValueError:
                    continue
                if numeric_id not in phase_one_ids:
                    continue
                el.set(_w("date"), timestamp_iso)
                if el.get(_W16DU_DATE_ATTR) is not None:
                    el.set(_W16DU_DATE_ATTR, timestamp_iso)

        working_bytes = _write_package(
            infos, originals, {DOCUMENT_PART: _serialize_document(root, original_root_open_tag)}
        )

    if not applied:
        return dict(empty, failures=failures)

    # ---- Pass 4: one footnoted rationale per issue, anchored by revision id.
    footnote_specs = [
        {
            "issue_key": issue_key,
            "revision_ids": revision_ids,
            "text": rationales.get(issue_key),
        }
        for issue_key, revision_ids in revision_ids_by_issue.items()
    ]
    working_bytes = inject_issue_footnotes(
        working_bytes, footnote_specs, author=author, timestamp_iso=timestamp_iso
    )

    try:
        redline_generate.verify_docx_round_trip(working_bytes)
    except ValueError as exc:
        # Fail closed exactly like `generate_redline`'s own round-trip gate
        # (issue #263): a writer bug, not a counterparty-document condition,
        # but still never delivered as corrupt bytes.
        return {
            "docx_bytes": None,
            "applied": [],
            "failures": failures
            + [
                _failure(entry, entry["block_id"], REASON_ROUND_TRIP_FAILED, str(exc))
                for entry in applied
            ],
            "revision_ids_by_issue": {},
        }

    # ---- The projection gate (issue #623). MANDATORY and fail-closed: the
    # round-trip check above only proves the package opens. These three
    # proofs are what say the redline is SURGICAL -- rejecting it reproduces
    # the document we were handed, accepting it reproduces the text the model
    # approved, and no package part changed that a redline may not touch.
    # Scoped to the revisions THIS call created, so a counterparty's own
    # pending tracked changes are not rejected out from under the source they
    # are part of (see `redline_projections`' module docstring).
    projection_report = redline_projections.verify_projections(
        docx_bytes,
        working_bytes,
        proven,
        revision_ids={revision_id for ids in revision_ids_by_issue.values() for revision_id in ids},
        applied_edits=applied_edit_specs,
    )
    if projection_report["status"] != "verified":
        batch_failure = _failure(
            {},
            None,
            REASON_PROJECTION_VERIFICATION_FAILED,
            "; ".join(
                f"[{entry['proof']}] {entry['detail']}" for entry in projection_report["failures"]
            ),
        )
        # Say WHICH proof rejected the document, structurally, not only in
        # the prose detail -- a gate that can only report "something failed"
        # costs an operator the whole diagnosis.
        batch_failure["proof_failures"] = projection_report["failures"]
        return {
            "docx_bytes": None,
            "applied": [],
            "failures": failures + [batch_failure],  # noqa: RUF005
            "revision_ids_by_issue": {},
        }

    return {
        "docx_bytes": working_bytes,
        "applied": applied,
        "failures": failures,
        "revision_ids_by_issue": revision_ids_by_issue,
    }


def main() -> None:  # pragma: no cover - manual/CLI smoke entry point
    """CLI smoke note. The gate test (tests/test_redline_block_apply.py) is
    the authoritative check."""
    print(
        "redline_block_apply: run tests/test_redline_block_apply.py for the "
        "authoritative check (synthetic fixtures only)."
    )


if __name__ == "__main__":
    main()
    sys.exit(0)
