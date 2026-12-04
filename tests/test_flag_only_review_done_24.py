#!/usr/bin/env python3
"""Owner decision 2026-12-02 (issue #24): deliver a correct flag-only review
as complete.

A REQUEST_CHANGE review with no redline because every issue is flag-only
(`replacement_text.mode` `none`, nothing proposed) or because its edit could
not be applied (a delete that crosses a physical paragraph, a pen-rule
refusal) is a complete review: the spine returns `status="OK"` with
`redline_generate.FLAGS_ONLY_KEY`, each unapplied edit listed in
`analysis_report.changes_not_applied`, and the runner delivers it `DONE` with
no document. Before the decision the first shape ended `ERROR` /
`redline_not_persisted` (#584's runner rule) and the second `ERROR` /
`block_edits_not_applied`.

What stays an error: a redline that WAS produced and is not persisted (#584,
`tests/test_dts_pipeline_runner_real_review.py`), a compiled redline that
failed its round trip (`tests/redline/test_roundtrip_failure_fails_closed.py`),
and a compiled document a gate withheld (the issue #165 ledger guard,
`tests/test_hard_ledger.py`).

Synthetic smoke fixtures and scripted model answers only; no model call.
Run: python3 tests/test_flag_only_review_done_24.py
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
for _dir in (REPO_ROOT / "backend" / "src", REPO_ROOT / "scripts", REPO_ROOT / "tests"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import extraction_normalization_stage as ens  # noqa: E402
import model_client  # noqa: E402
import pipeline_runner  # noqa: E402
import redline_block_apply  # noqa: E402
import redline_generate  # noqa: E402
import review_spine  # noqa: E402
import reviews  # noqa: E402
import test_smoke_manifest_eval_offline as off  # noqa: E402
from critic_final_result import critic_keeps  # noqa: E402
from fake_model_queues import seeded_by_model  # noqa: E402


def _review(case_id: str, primary: str) -> dict[str, Any]:
    """The real spine over a smoke document, the critic keeping the answer."""
    metadata = off.BUNDLE["playbook"]["metadata"]
    client = model_client.FakeBedrockClient(
        seeded_by_model(
            (metadata["primary_model_id"], [primary]),
            (metadata["critic_model_id"], [critic_keeps(primary)]),
        )
    )
    return review_spine.run_review(
        off._docx(case_id), off.BUNDLE, client, review_id=f"flags-only-24-{case_id}"
    )


def _two_paragraph_strike(case_id: str) -> dict[str, Any]:
    """A pure deletion of two whole physical paragraphs of the clause --
    still refused as `spans_physical_paragraph` after #221."""
    normalized = ens.extract_and_normalize(off._docx(case_id))
    block_map = ens.build_block_map(normalized["paragraphs"])
    block_id, block = next((k, v) for k, v in block_map.items() if "obligates only" in v["text"])
    text = block["text"]
    start, end = block["physical_spans"][1][0], block["physical_spans"][2][1]
    segments = [{"op": "keep", "text": text[:start]}] if start else []
    segments.append({"op": "delete", "text": text[start:end], "issue_key": "I1"})
    if end < len(text):
        segments.append({"op": "keep", "text": text[end:]})
    return {"block_id": block_id, "segments": segments}


class FlagOnlyReviewIsComplete(unittest.TestCase):
    def assert_complete_flag_only(self, result: dict[str, Any]) -> dict[str, Any]:
        self.assertEqual(result["status"], "OK", (result.get("status"), result.get("reason")))
        self.assertEqual(result["decision"], "REQUEST_CHANGE")
        self.assertIsNone(result.get("reason"))
        self.assertIsNone(result.get("redline_bytes"))
        self.assertIs(result.get(redline_generate.FLAGS_ONLY_KEY), True)
        self.assertTrue(result["findings"])
        # The runner delivers it DONE with no document.
        self.assertFalse(pipeline_runner.request_change_redline_missing(result, None))
        return result["analysis_report"]

    def test_an_unappliable_edit_is_listed_and_the_review_completes(self):
        """The smoke's S02 shape: the only edit is a strike the compiler
        refuses. It used to end ERROR / block_edits_not_applied."""
        primary = off._response([off._issue(off.TOPIC_SCOPE)], [_two_paragraph_strike(off.S02)])
        with self.assertLogs("redline_generate", level="WARNING") as logs:
            report = self.assert_complete_flag_only(_review(off.S02, primary))
        # Operator signal (review of #225): reason tokens only, never substance.
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn(redline_block_apply.REASON_SPANS_PHYSICAL_PARAGRAPH, logs.output[0])
        # Follow-up to #225: the operator can find the review the line is about.
        self.assertIn(f"review_id=flags-only-24-{off.S02}", logs.output[0])
        self.assertEqual(report["report_type"], "analysis_report")
        self.assertEqual(
            [row["reason"] for row in report["changes_not_applied"]],
            [redline_block_apply.REASON_SPANS_PHYSICAL_PARAGRAPH],
        )
        # Follow-up to #225: the detail route tells the attorney one proposed
        # change was refused -- a count and a reason token, nothing else.
        self.assertEqual(
            reviews.changes_not_applied_summary({"analysis_report": report}),
            {
                "refused_count": 1,
                "reasons": [redline_block_apply.REASON_SPANS_PHYSICAL_PARAGRAPH],
            },
        )

    def test_a_flag_only_topic_with_no_edit_completes(self):
        """Nothing proposed at all: used to reach the runner as OK and be
        failed there as `redline_not_persisted`."""
        primary = off._response([off._issue(off.TOPIC_SCOPE)])
        report = self.assert_complete_flag_only(_review(off.S02, primary))
        self.assertEqual(report["report_type"], "flag_only_report")
        self.assertEqual(len(report["changes_not_applied"]), 1)
        # A deliberate flag proposed no edit, so none was refused.
        self.assertEqual(
            reviews.changes_not_applied_summary({"analysis_report": report}),
            {"refused_count": 0, "reasons": []},
        )

    def test_an_edit_that_lands_still_delivers_a_redline(self):
        """Control: an appliable edit is delivered as a document, not flagged."""
        primary = off._response([off._issue(off.TOPIC_TERM)], [off._survival_patch(off.S03)])
        result = _review(off.S03, primary)
        self.assertEqual(result["status"], "OK", result.get("reason"))
        self.assertTrue(result["redline_bytes"])
        self.assertNotIn(redline_generate.FLAGS_ONLY_KEY, result)


class RefusedEditSummary(unittest.TestCase):
    """`reviews.changes_not_applied_summary` projects counts and reason
    tokens only -- never the row's section, clause or proposed text."""

    def test_it_carries_no_substance(self):
        secret = "Supplier shall indemnify Customer without limit"
        summary = reviews.changes_not_applied_summary(
            {
                "analysis_report": {
                    "changes_not_applied": [
                        {
                            "section_ref": "8",
                            "section_title": secret,
                            "counterparty_change_summary": secret,
                            "proposed_replacement_text": secret,
                            "external_rationale_for_footnote": secret,
                            "reason": "issue_changeset_failed",
                            "patch_reasons": [{"reason": "x", "detail": secret}],
                        },
                        # A reason that is not a token is dropped, not echoed.
                        {"reason": secret, "patch_reasons": []},
                        # A deliberate flag (no patch_reasons) is not counted.
                        {"reason": "flag_only_mode_none", "section_title": secret},
                    ]
                }
            }
        )
        self.assertEqual(summary, {"refused_count": 2, "reasons": ["issue_changeset_failed"]})
        self.assertNotIn(secret, json.dumps(summary))

    def test_absent_without_a_report(self):
        self.assertIsNone(reviews.changes_not_applied_summary(None))
        self.assertIsNone(reviews.changes_not_applied_summary({"analysis_report": None}))
        self.assertIsNone(reviews.changes_not_applied_summary({"analysis_report": {}}))


class GeneratorShapes(unittest.TestCase):
    def test_produced_redline_failure_reasons_match_the_compiler(self):
        self.assertEqual(
            redline_generate._PRODUCED_REDLINE_FAILURE_REASONS,
            {
                redline_block_apply.REASON_ROUND_TRIP_FAILED,
                redline_block_apply.REASON_DOCUMENT_NOT_NORMALIZABLE,
            },
        )

    def test_no_issues_is_never_flags_only(self):
        """A REQUEST_CHANGE with nothing to flag delivers nothing, so the
        runner still refuses it."""
        result = redline_generate.generate_redline(
            reconciled_result={"decision": "REQUEST_CHANGE", "issues": []},
            corpus=redline_generate.leakage_scan.ConfidentialCorpus(),
            normalized_docx_bytes=b"",
        )
        self.assertFalse(redline_generate.flags_only(result))
        self.assertTrue(
            pipeline_runner.request_change_redline_missing(
                {"decision": "REQUEST_CHANGE", "redline_bytes": None}, None
            )
        )

    def test_the_key_is_never_persisted(self):
        self.assertNotIn(redline_generate.FLAGS_ONLY_KEY, pipeline_runner._ANALYSIS_FIELDS)
        self.assertEqual(json.dumps(redline_generate.FLAGS_ONLY_KEY), '"flags_only_review"')


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    sys.exit(0 if result.wasSuccessful() else 1)
