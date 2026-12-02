# Document-spine smoke harness

Issue #565. Companion tools: [`tools/document_spine_smoke.py`](../tools/document_spine_smoke.py) (the harness), [`tools/churn_docx.py`](../tools/churn_docx.py) (the synthetic churn generator), [`tests/test_document_shapes.py`](../tests/test_document_shapes.py) (the public regression gate).

## What this is

`tools/document_spine_smoke.py` runs any corpus of `.docx` files through the model-free document spine — `scripts/extraction_normalization_stage.py` → `scripts/block_transcript.py` → `scripts/redline_block_apply.py` — with **no playbook, no model, no network, no API key**, and prints only per-document and aggregate counts, ratios, and reason codes.

**Repointed 2026-08-31 (issue #628).** The harness used to drive the quote locator and quote patcher; those modules are deleted, and the spine it probes is now the block-transcript path a real review actually takes. The harness itself, its two roles, and its privacy invariant are unchanged — only the middle two stages and the vocabulary of the counts they print.

It has two roles:

1. **A discovery instrument for a private corpus.** Point `CORPUS_DIR` at real counterparty paper (yours, never committed, never read by this repo's own tests) and read the printed ratios and reason codes to find structural failure classes the spine does not yet handle. This is exactly how issues #560/#561 (a reserved `ns0` namespace prefix crashing the redline) and #564 (an edit spanning a multi-`<w:p>` paragraph join) were found in the first place — by running the real pipeline against a real, private, 26–31 document corpus and measuring what broke.
2. **The public regression gate for the synthetic corpus this issue adds.** `tools/churn_docx.py` reproduces each known failure class as a named, independently-toggleable transform applied to a generated (never vendored) base contract. `tests/test_document_shapes.py` builds one shape per transform under `tests/fixtures/document-shapes/` and asserts each one still survives the full spine. Running the harness itself against that directory (see Usage below) is a second, informal confirmation of the same property, in the same shape a human operator would use against their own corpus.

**Honest limitation:** the synthetic corpus only regression-tests failure classes someone has already found and turned into a `churn_docx.py` transform. It cannot discover a *new* failure class the private corpus has not yet surfaced — only role 1, run by a human against real (never-committed) documents, can do that. Treat a clean run against the synthetic corpus as "no known regression," never as "the spine handles every real document."

## Usage

```bash
# Point at your own private corpus (any directory of .docx files):
CORPUS_DIR=/path/to/your/corpus .venv/bin/python tools/document_spine_smoke.py

# Or at the generated public regression corpus (built on first run of the test):
.venv/bin/python tests/test_document_shapes.py
CORPUS_DIR=tests/fixtures/document-shapes .venv/bin/python tools/document_spine_smoke.py
```

Nothing is written back to the corpus directory and nothing is uploaded anywhere — every edit the harness compiles is discarded after being counted; only the printed numbers survive.

## What the numbers mean

For each document, in order:

1. **Extract + normalize** (`extraction_normalization_stage.extract_and_normalize`). A document either `normalized` (every paragraph normalized, per `normalize_input.py`'s documented accept/reject rule) or was `refused` (one or more paragraphs failed closed — see docs/output-contract.md → "Fail-closed internal analysis report").
2. **Derive transcripts.** For a normalized document, `extraction_normalization_stage.build_block_map()` gives the addressing view, and the harness derives one **whole-block replace** transcript per non-empty block: a `delete` of that block's entire own `text` followed by an `insert` of the same text plus a fixed, content-free literal suffix. No model call stands in for what a real model would actually write; because the `delete` transcribes the block character-for-character by construction, any rejection below is the *spine's*, never transcription noise a real model would have introduced.
3. **Prove** (`block_transcript.validate_block_patches`), once per block: `proven`, or one of that module's own rejection reasons (`unknown_block_id`, `source_mismatch`, `alignment_ambiguous`, `no_edit_segments`, `malformed_segments`, `duplicate_block_id`, `malformed_block_op`, `conflicting_block_op`). One call per block deliberately — the validator is all-or-nothing over the transcript it is given, so batching a whole document into one call would collapse it to a single reason and hide which blocks actually failed.
4. **Compile** (`redline_block_apply.apply_block_transcript`), once per document, batching every proven block as one transcript: `applied` count, plus a `failures` reason histogram (`spans_physical_paragraph` — issue #564's join, where the edit is genuinely addressed but crosses a physical-paragraph boundary the writer cannot write across; `block_text_changed`; `paragraph_not_resolved`; `edit_not_applied`; `round_trip_verification_failed`; and the rest of `redline_block_apply.FAILURE_REASONS`).

The aggregate section rolls all of the above up across the whole corpus, plus two more buckets that only fire on a genuinely broken document:

- **`refused` reason codes** — `classify_unnormalizable_reason()` maps a normalization failure's notes to one of a small, fixed set of symbolic codes (`accepted_change_missing_resulting_text`, `malformed_pending_revision`, `unknown_tracked_change_status`, `unrecognized_revision_type`, `suspicious_control_characters`, or `unclassified_unnormalizable` for anything that matches none of the above). `pending_change_inside_field_code` was retired by issue #530: a pending change inside a field code no longer fails closed, so that code can no longer occur. `malformed_pending_revision` and `accepted_change_missing_resulting_text` survive but are unreachable from a real `.docx` since issue #93: they now require the revision record's `resulting_text` KEY to be ABSENT, and `extraction_normalization_stage._build_paragraph_record` always sets it — a whole-paragraph deletion (`resulting_text == ""`) normalizes as a deletion instead of classifying here. A nonzero count for either against real documents means a caller other than the extractor produced the record. `suspicious_control_characters` was added by issue #632: extracted text carrying zero-width or bidirectional control characters fails closed rather than being stripped (see `scripts/normalize_input.py` → “Control-character screen”). The note it classifies is itself counts-only, so nothing about it widens what this tool prints.
- **`spine_crash` exception classes** — a document that raised anywhere in the four stages above is caught, counted, and reported as `spine_crash:<ExceptionClassName>` (e.g. `spine_crash:ValueError`), and the scan moves on to the next document. This is what "discovery" actually looks like in practice: before issue #561 landed, running this harness (or its equivalent, by hand) against the real corpus would have printed `spine_crash:ValueError` for 17 of 26 documents.

## The privacy invariant

This tool is explicitly designed to be pointed at a real, private, sensitive corpus. Its output — every line it prints, in both the per-document and aggregate sections — **never contains document text, headings, party names, quotes, or a raw exception message.** Only counts, ratios, and the small fixed vocabularies above.

This is enforced in two places, both load-bearing:

- **Refusal reasons** are produced by matching a normalization failure's notes against a fixed set of *known* substrings (`document_spine_smoke._KNOWN_UNNORMALIZABLE_PATTERNS`) and returning only the matched symbolic code. The notes themselves — which embed the paragraph's *heading text*, see `normalize_input._normalize_paragraph` — are never printed, matched or not.
- **Crashes** are reported as `spine_crash:<ExceptionClassName>` — the exception's class name only. `str(exc)` is never read, let alone printed: an exception message can interpolate arbitrary document content (a filename, a party name pulled into a `ValueError`), and the class name alone is exactly as actionable for triage ("something raised a `KeyError` while extracting" is enough to go look at the code; the document's own text is not needed and must not appear in a terminal transcript, a CI log, or a bug report pasted into chat).

`tests/test_document_shapes.py::test_the_smoke_tool_never_echoes_a_sentinel_party_name` is the encoded grep-level check for this invariant: it builds a document carrying a fabricated "sentinel" party name that appears nowhere else in the test file, runs it through `document_spine_smoke.scan_document()`, and asserts the sentinel string does not appear anywhere in the result.

## When a number drops

- **A `spine_crash` count went from 0 to nonzero, or a new exception class appeared.** This is the important one. Something in the spine broke on a document shape it used to handle. Do not add a new fixed reason-code entry to paper over it — find the exception (locally, against the actual document, never in a shared log), fix the underlying crash, and add a `churn_docx.py` transform reproducing the *minimal structural trigger* (never the private document's content — see #560/#561's own fixture for the pattern: one `xmlns:ns0` attribute, nothing else) so the fix has a permanent regression shape under `tests/fixtures/document-shapes/`.
- **`proven` ratio dropped / a rejection reason went up.** Either real documents got structurally weirder (a new revision-history pattern, a new punctuation encoding) or a change to `extraction_normalization_stage.py` / `scripts/text_fold.py` / `scripts/block_transcript.py` regressed the proof. This is a strong signal precisely *because* the derived transcript is the document's own text: a `source_mismatch` here means the block map and the block's real characters disagree, which no model behaviour can explain away. Compare against the previous run's numbers on the *same* corpus before concluding anything.
- **`refused` count went up.** Check the reason-code histogram first. `unclassified_unnormalizable` appearing at all means `normalize_input.py` grew a new failure branch this harness's classifier does not know about yet — add the new branch's stable message substring to `_KNOWN_UNNORMALIZABLE_PATTERNS` in `tools/document_spine_smoke.py` (never widen what gets printed; only widen what gets *classified*).
- **`spans_physical_paragraph` is nonzero and expected.** This is not automatically a bug: a logical paragraph made of several physical `<w:p>` siblings (very common — a table's cells routinely get pulled into the preceding heading's body by `clause_boundaries.py`'s fallback detector, and a genuinely multi-sentence clause typed as several short paragraphs does the same) will report `spans_physical_paragraph` for the harness's own whole-block `delete`, by design (issue #564). The harness deliberately derives the *widest possible* edit, so this count is an upper bound on the hazard, not a measurement of it: a real model edits a span inside one sentence far more often than a whole multi-paragraph block. The aggregate ratio is a prompt to go look, not a verdict on its own. A single whole physical paragraph plus the one `\n` join beside it, struck on its own, is the one exception: it compiles as the deletion of that paragraph's text (issue #24; refused again when another edit of the block touches that paragraph; the paragraph mark stays, so the accepted copy keeps an empty paragraph, which for a numbered or bulleted item is an empty item the attorney must remove by hand), so a model that removes a sentence sitting in a paragraph of its own no longer loses the whole edit.

## `tools/churn_docx.py`: the known failure classes

Every transform below is deterministic (same input bytes + same seed → byte-identical output) and independently toggleable. See the module docstring for full detail; summarized here:

| Transform | Reproduces | Guards |
|---|---|---|
| `tracked_changes_multi_author` | Two different authors' `<w:ins>`/`<w:del>` clusters, back-to-back, on one paragraph | Issue #563 — more than one pending cluster/author no longer fails closed |
| `curly_punctuation` | Word's typographic auto-correct (`'`/`"`/`-` → `'`/`"`/`–`) throughout the document | `scripts/text_fold.py`'s `TYPOGRAPHIC_FOLD` table — 15 of 16 documents in the real EIAA corpus carried curly punctuation |
| `split_paragraphs` | One clause's sentences split across 3+ sibling `<w:p>` elements | Issue #564 — `physical_spans` paragraph-join accounting |
| `strip_heading_styles` | Every `Heading*`-style `<w:pStyle>` removed | `clause_boundaries.py`'s document-signals fallback (numbered/lettered lead-ins, ALL-CAPS, bold) |
| `reserved_ns_prefix` | `xmlns:ns0="..."` declared on the document root | Issues #560/#561 — `ET.register_namespace` refuses any `ns<digits>` prefix; measured at 65% of a real 31-document corpus before the fix |
| `nested_ins_del` | An insertion (`<w:ins>`) later itself deleted (`<w:del>` nested inside it) | A net-zero edit real negotiation history routinely contains; proves nesting depth does not confuse extraction |
| `pending_change_inside_field_code` | A `<w:fldSimple>` cross-reference field whose cached-result region carries a pending `<w:del>`/`<w:ins>` | Issue #530 follow-up — a pending change `inside_field_code` no longer fails closed on its own |
| `first_page_header_footer` | A "different first page" header/footer pair, the first-page header carrying an image with a multi-line auto-alt-text description | Issue #145 — the pinned `docx-editor`'s save folds the alt text's escaped line breaks to spaces, a canonical change to a header/footer part outside `redline_projections.DECLARED_REDLINE_PARTS` |
| `content_control_wrapped_text` | A filled-in content control (`<w:sdt>`) wrapping text inline and a whole clause paragraph, plus a `<w:smartTag>` inline | Issue #94 — a filled-in `w:sdt`/`w:smartTag` is a transparent wrapper, same as `w:hyperlink`; only a GENUINE placeholder (`w:sdtPr/w:showingPlcHdr`) stays excluded |
| `mixed_run_children` | ONE run whose children interleave `<w:tab>`, `<w:noBreakHyphen>`, `<w:softHyphen>`, `<w:br>` and `<w:sym>` with its `<w:t>` text, followed by three short `(a)<w:tab/>…` sub-clause paragraphs with no heading style | Issue #97 — a run's children are read in DOCUMENT ORDER; every `w:tab` used to be moved to the run's end and the rest dropped, fusing the words on either side of a tab or a line break and losing a defined term's non-breaking hyphen. The sub-clauses pin the segmentation that walk feeds: a `(a)<tab>` body paragraph must not become a heading boundary now that its tab is in place |
| `table_of_contents` | A real Word `TOC` complex field (`<w:fldChar>`/`<w:instrText>` run sequence spanning several `<w:p>`s), its cached result one hyperlinked, tabbed, `PAGEREF`-numbered entry paragraph per clause heading | Issue #114 — a `TOC`/`INDEX` field's generated result is dropped before clause grouping, so it consumes no `block_id` and reaches neither the block map nor the model, and the omission is disclosed in `normalization_notes` |
| `bidi_and_custom_xml_wrappers` | Part of the Confidentiality clause wrapped in `<w:dir>`, `<w:bdo>` and an inline `<w:customXml>`, the whole Indemnification clause in a block-level `<w:customXml>`, and a table row in a row-level `<w:customXml>` | QA remediation W7-1 — all three wrappers were skipped without recursion, so "shall not disclose" reached the model as "shall  disclose" and the wrapped clause vanished; they are transparent now, and an edit inside each compiles |
| `tab_led_sub_clause_run_splits` | Three `(x)<w:tab/>sentence` sub-clauses under one clause, each split into runs a different way (one run; marker and tab, then the sentence; marker, then tab and sentence) | QA remediation W7-4 — the boundary decision used to put every tab at the end of its run, so the same visible sub-clause classified differently by run split, and a writer-split run voided the whole redline; all three now stay body text of one block |

`tools/churn_docx.py --list-bases` / `--list-transforms` enumerate what is available; `--base <name> --transform <name> [--transform <name> ...] --seed N --out <path>` writes one churned `.docx`.

## Manual, human-run extra: the LibreOffice round trip

A document that has been opened and re-saved by a *different* OOXML writer (LibreOffice, Google Docs' export, an older Word version) is a real, common source of structural surprises this synthetic corpus does not cover, because `soffice` is not a repo dependency and this harness must stay network-free and dependency-light for CI. If you have LibreOffice installed locally, round-tripping the generated base documents (or your own corpus) through it before running the smoke harness is a useful manual extra:

```bash
soffice --headless --convert-to docx --outdir /tmp/roundtripped /path/to/corpus/*.docx
CORPUS_DIR=/tmp/roundtripped .venv/bin/python tools/document_spine_smoke.py
```

This is not run in CI and not required for this issue's gate — it is a manual step for a human operator who wants a wider discovery net, per the module docstring's "no LibreOffice dependency" scope boundary.
