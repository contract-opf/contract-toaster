#!/usr/bin/env python3
"""A model that strikes a whole paragraph names it WITH its line break (issue #24).

In the live smoke run (S02 and S10) two different models proposed removing the
one-way sentence by deleting that sentence's paragraph together with the `"\\n"`
the extractor puts between the clause's sibling `<w:p>`s. The compiler refused
every such span as `spans_physical_paragraph`, the issue was the review's only
edit, and a sound `REQUEST_CHANGE` ended `ERROR` / `block_edits_not_applied`.

The join is the extractor's separator, not typed text, so a pure deletion that
is exactly one whole physical paragraph plus one adjacent join is compiled as
the deletion of that paragraph's text (`redline_block_apply.
_trim_whole_paragraph_join`). Anything wider stays refused. The wide shapes are
pinned here so the narrow rule is not quietly widened.

Run: python3 tests/test_whole_paragraph_delete_join_24.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
for _dir in (REPO_ROOT / "backend" / "src", REPO_ROOT / "scripts", REPO_ROOT / "tests"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import block_transcript as bt  # noqa: E402
import extraction_normalization_stage as ens  # noqa: E402
import redline_block_apply as rba  # noqa: E402
import test_smoke_manifest_eval_offline as off  # noqa: E402

AUTHOR = "JoinTest"
STAMP = "2026-12-02T00:00:00Z"


def _doc_and_block(case_id: str) -> tuple[bytes, dict[str, Any], str, dict[str, Any]]:
    docx = off._docx(case_id)
    normalized = ens.extract_and_normalize(docx)
    assert normalized["status"] == "normalized"
    block_map = ens.build_block_map(normalized["paragraphs"])
    block_id, block = next((k, v) for k, v in block_map.items() if "obligates only" in v["text"])
    assert len(block["physical_spans"]) >= 3, "the clause must be several sibling <w:p>s"
    return docx, block_map, block_id, block


def _delete_range(block: dict[str, Any], start: int, end: int, key: str = "I1") -> list:
    text = block["text"]
    segments: list[dict[str, Any]] = []
    if start:
        segments.append({"op": "keep", "text": text[:start]})
    segments.append({"op": "delete", "text": text[start:end], "issue_key": key})
    if end < len(text):
        segments.append({"op": "keep", "text": text[end:]})
    return segments


def _compile(case_id: str, start: int, end: int) -> dict[str, Any]:
    docx, block_map, block_id, block = _doc_and_block(case_id)
    proven = bt.validate_block_patches(
        [{"block_id": block_id, "segments": _delete_range(block, start, end)}], [], block_map
    )
    assert proven["status"] == "proven", proven
    return rba.apply_block_transcript(docx, proven, author=AUTHOR, timestamp_iso=STAMP)


def _reasons(result: dict[str, Any]) -> list[str]:
    return [f["reason"] for f in result.get("failures", [])]


def _mutuality_span() -> tuple[int, int]:
    _, _, _, block = _doc_and_block(off.S02)
    return tuple(block["physical_spans"][1])  # the one-way sentence's own paragraph


def test_a_paragraph_and_its_trailing_join_compiles() -> None:
    start, end = _mutuality_span()
    result = _compile(off.S02, start, end + 1)
    assert not _reasons(result), _reasons(result)
    assert len(result["applied"]) == 1
    assert result["applied"][0]["source_text"] == _doc_and_block(off.S02)[3]["text"][start:end]


def test_a_paragraph_and_its_leading_join_compiles() -> None:
    start, end = _mutuality_span()
    result = _compile(off.S02, start - 1, end)
    assert not _reasons(result), _reasons(result)
    assert len(result["applied"]) == 1


def test_the_paragraph_alone_still_compiles() -> None:
    start, end = _mutuality_span()
    assert not _reasons(_compile(off.S02, start, end))


def test_part_of_a_paragraph_plus_the_join_is_still_refused() -> None:
    start, end = _mutuality_span()
    result = _compile(off.S02, start + 5, end + 1)
    assert _reasons(result) == ["spans_physical_paragraph"], _reasons(result)


def test_two_whole_paragraphs_are_still_refused() -> None:
    _, _, _, block = _doc_and_block(off.S02)
    first, second = block["physical_spans"][1], block["physical_spans"][2]
    result = _compile(off.S02, first[0], second[1])
    assert _reasons(result) == ["spans_physical_paragraph"], _reasons(result)


def test_a_paragraph_plus_the_join_and_one_more_character_is_still_refused() -> None:
    start, end = _mutuality_span()
    result = _compile(off.S02, start, end + 2)
    assert _reasons(result) == ["spans_physical_paragraph"], _reasons(result)


def test_a_replacement_across_the_join_is_still_refused() -> None:
    docx, block_map, block_id, block = _doc_and_block(off.S02)
    start, end = _mutuality_span()
    text = block["text"]
    segments = [
        {"op": "keep", "text": text[:start]},
        {"op": "delete", "text": text[start : end + 1], "issue_key": "I1"},
        {"op": "insert", "text": "Replacement.", "issue_key": "I1"},
        {"op": "keep", "text": text[end + 1 :]},
    ]
    proven = bt.validate_block_patches(
        [{"block_id": block_id, "segments": segments}], [], block_map
    )
    assert proven["status"] == "proven", proven
    result = rba.apply_block_transcript(docx, proven, author=AUTHOR, timestamp_iso=STAMP)
    assert _reasons(result) == ["spans_physical_paragraph"], _reasons(result)


def _compile_with_insert(delete_start: int, delete_end: int, insert_at: int) -> dict[str, Any]:
    """Delete under I1 over [delete_start, delete_end) and an insertion under
    a DIFFERENT issue I2 at `insert_at`, in the S02 block."""
    docx, block_map, block_id, block = _doc_and_block(off.S02)
    text = block["text"]
    marks = sorted({delete_start, delete_end, insert_at})
    segments: list[dict[str, Any]] = []
    cursor = 0
    for point in marks:
        if point > cursor and not (delete_start <= cursor < delete_end):
            segments.append({"op": "keep", "text": text[cursor:point]})
        if point == insert_at:
            segments.append({"op": "insert", "text": "Mutual wording.", "issue_key": "I2"})
        if point == delete_start:
            segments.append(
                {"op": "delete", "text": text[delete_start:delete_end], "issue_key": "I1"}
            )
        cursor = max(cursor, point)
        if point == delete_start:
            cursor = delete_end
    if cursor < len(text):
        segments.append({"op": "keep", "text": text[cursor:]})
    proven = bt.validate_block_patches(
        [{"block_id": block_id, "segments": segments}], [], block_map
    )
    assert proven["status"] == "proven", proven
    return rba.apply_block_transcript(docx, proven, author=AUTHOR, timestamp_iso=STAMP)


def _assert_insert_lands_and_strike_stays_refused(result: dict[str, Any]) -> None:
    assert _reasons(result) == ["spans_physical_paragraph"], _reasons(result)
    assert [a["issue_key"] for a in result["applied"]] == ["I2"], result["applied"]
    assert result.get("docx_bytes"), "the insertion must still be delivered in a document"


def test_an_insertion_at_the_paragraph_start_keeps_the_trailing_strike_refused() -> None:
    start, end = _mutuality_span()
    _assert_insert_lands_and_strike_stays_refused(_compile_with_insert(start, end + 1, start))


def test_an_insertion_at_the_paragraph_end_keeps_the_leading_strike_refused() -> None:
    start, end = _mutuality_span()
    _assert_insert_lands_and_strike_stays_refused(_compile_with_insert(start - 1, end, end))


def test_an_insertion_in_another_paragraph_does_not_block_the_trim() -> None:
    start, end = _mutuality_span()
    result = _compile_with_insert(start, end + 1, 0)
    assert not _reasons(result), _reasons(result)
    assert sorted(a["issue_key"] for a in result["applied"]) == ["I1", "I2"]


def test_through_the_real_review_a_whole_paragraph_strike_is_delivered_not_error() -> None:
    """The smoke's S02 as the live models answered it: the right issue and a
    patch that strikes the one-way paragraph with its line break. Before the fix
    the only edit failed to compile and the review ended ERROR; now it delivers."""
    _, _, block_id, block = _doc_and_block(off.S02)
    start, end = _mutuality_span()
    patch = {
        "block_id": block_id,
        "segments": _delete_range(block, start, end + 1),
    }
    primary = off._response([off._issue(off.TOPIC_SCOPE)], [patch])
    row = off._run({off.S02: (primary, off.critic_keeps(primary))}, only=[off.S02])[off.S02]
    assert row["output_class"] == "request_change_with_redline", row["output_class"]
    assert "status" not in off._failing(row), off._failing(row)


TESTS = [
    test_a_paragraph_and_its_trailing_join_compiles,
    test_a_paragraph_and_its_leading_join_compiles,
    test_the_paragraph_alone_still_compiles,
    test_part_of_a_paragraph_plus_the_join_is_still_refused,
    test_two_whole_paragraphs_are_still_refused,
    test_a_paragraph_plus_the_join_and_one_more_character_is_still_refused,
    test_a_replacement_across_the_join_is_still_refused,
    test_an_insertion_at_the_paragraph_start_keeps_the_trailing_strike_refused,
    test_an_insertion_at_the_paragraph_end_keeps_the_leading_strike_refused,
    test_an_insertion_in_another_paragraph_does_not_block_the_trim,
    test_through_the_real_review_a_whole_paragraph_strike_is_delivered_not_error,
]


def main() -> int:
    failures = 0
    for fn in TESTS:
        try:
            fn()
        except AssertionError as exc:
            failures += 1
            print(f"  [FAIL] {fn.__name__}\n         {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"  [ERROR] {fn.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"  [PASS] {fn.__name__}")
    print("\n" + "=" * 60)
    print("ALL GREEN" if failures == 0 else f"FAILURES: {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
