#!/usr/bin/env python3
"""Owner decision 2026-12-02 (issue #24): reject unknown topic ids.

A cheap-model smoke run emitted underscored ids (`nda_term_survival` for the
playbook's `nda-term-survival`) and the review accepted them. An issue whose
`playbook_topic_id` is not a topic in the active playbook is now an invalid
model answer: `primary_review_pass.validate_model_response` rejects it as
`schema_invalid`, so it spends the pass's ordinary bounded retry and the pass
fails closed when the retry cites one too (primary:
`structured_output_retry_exhausted`; critic: `critic_schema_invalid`). No id
is ever re-spelled -- underscores are not mapped to hyphens.

Synthetic playbooks and smoke fixtures, scripted model answers; no model call.
Run: python3 tests/test_unknown_topic_id_rejected_24.py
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

import model_client  # noqa: E402
import primary_review_pass as pp  # noqa: E402
import review_spine  # noqa: E402
import test_smoke_manifest_eval_offline as off  # noqa: E402
from critic_final_result import critic_keeps  # noqa: E402
from fake_model_queues import seeded_by_model  # noqa: E402

UNDERSCORED = "nda_term_survival"
OPF_FIXTURE = REPO_ROOT / "tests" / "gold-fixtures-opf" / "acme-university-0.6.opf.json"


def _v1_playbook() -> dict[str, Any]:
    return off.BUNDLE


def _response_citing(topic_id: str) -> str:
    return off._response([{**off._issue(off.TOPIC_TERM), "playbook_topic_id": topic_id}])


class Vocabulary(unittest.TestCase):
    def test_a_v1_playbook_offers_its_topics_and_hard_rejections_only(self):
        known = pp.known_topic_ids(_v1_playbook())
        for topic_id in (off.TOPIC_SCOPE, off.TOPIC_TERM, off.TOPIC_COMPELLED):
            self.assertIn(topic_id, known)
        for rule_id in (off.RULE_UNILATERAL, off.RULE_PERPETUAL):
            self.assertIn(rule_id, known)
        self.assertNotIn(UNDERSCORED, known)

    def test_an_opf_review_offers_digest_taxonomy_and_floor_ids(self):
        doc = json.loads(OPF_FIXTURE.read_text())
        known = pp.known_topic_ids({}, opf_doc=doc)
        for topic_id in ("clause.indemnification", "indemnification", "no-uncapped-liability"):
            self.assertIn(topic_id, known)
        for unknown in ("clause-indemnification", "clause.indemnity", "governing-law"):
            self.assertNotIn(unknown, known)


class Validation(unittest.TestCase):
    def test_an_unknown_id_is_a_schema_rejection_with_its_own_location(self):
        known = pp.known_topic_ids(_v1_playbook())
        locations: list[str] = []
        ok, error = pp.validate_model_response(
            _response_citing(UNDERSCORED),
            known_topic_ids=known,
            schema_location_sink=locations.append,
        )
        self.assertFalse(ok)
        self.assertTrue(error.startswith("schema_invalid: playbook_topic_id 'nda_term_survival'"))
        self.assertEqual(locations, [pp.TOPIC_ID_KNOWN_LOCATION])

    def test_a_known_id_passes_and_no_vocabulary_means_no_check(self):
        known = pp.known_topic_ids(_v1_playbook())
        self.assertTrue(
            pp.validate_model_response(_response_citing(off.TOPIC_TERM), known_topic_ids=known)[0]
        )
        self.assertTrue(pp.validate_model_response(_response_citing(UNDERSCORED))[0])

    def test_a_critic_added_issue_is_held_to_it_too(self):
        body = json.loads(_response_citing(off.TOPIC_TERM))
        body["critic_delta"] = {
            "added_issues": [{**off._issue(off.TOPIC_SCOPE, "I2"), "playbook_topic_id": "x_y"}]
        }
        ok, error = pp.validate_model_response(
            json.dumps(body), known_topic_ids=pp.known_topic_ids(_v1_playbook())
        )
        self.assertFalse(ok, error)
        self.assertIn("'x_y'", error)


def _review(primary: list[str], critic: list[str]) -> dict[str, Any]:
    metadata = off.BUNDLE["playbook"]["metadata"]
    client = model_client.FakeBedrockClient(
        seeded_by_model(
            (metadata["primary_model_id"], primary), (metadata["critic_model_id"], critic)
        )
    )
    return review_spine.run_review(
        off._docx(off.S03), off.BUNDLE, client, review_id="unknown-topic-24"
    )


class ThroughTheReview(unittest.TestCase):
    def test_the_primary_retries_once_then_succeeds(self):
        good = off._response([off._issue(off.TOPIC_TERM)], [off._survival_patch(off.S03)])
        result = _review([_response_citing(UNDERSCORED), good], [critic_keeps(good)])
        self.assertEqual(result["status"], "OK", result.get("reason"))
        self.assertEqual([f["playbook_topic_id"] for f in result["findings"]], [off.TOPIC_TERM])

    def test_the_primary_fails_closed_when_the_retry_cites_one_too(self):
        bad = _response_citing(UNDERSCORED)
        result = _review([bad, bad], [])
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["reason"], pp.REASON_STRUCTURED_OUTPUT_RETRY_EXHAUSTED)

    def test_the_critic_fails_closed_when_the_retry_cites_one_too(self):
        good = off._response([off._issue(off.TOPIC_TERM)], [off._survival_patch(off.S03)])
        bad = critic_keeps(good).replace(f'"{off.TOPIC_TERM}"', f'"{UNDERSCORED}"')
        self.assertIn(UNDERSCORED, bad)
        result = _review([good], [bad, bad])
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["reason"], "critic_schema_invalid")


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    sys.exit(0 if result.wasSuccessful() else 1)
