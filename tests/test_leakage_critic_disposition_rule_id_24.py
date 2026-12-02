#!/usr/bin/env python3
"""
Issue #24 (go-live gate): offline reproduction of the live-smoke
`ERROR leakage_detected` on `critic_delta.dispositions.reason`.

Finding, pinned here: the scan fired on a v1 `playbook_ngrams` gram -- a
hard-rejection rule id or full description -- NOT on contract text echoing
`our_standard` (that is `standard_clause_ngrams`, a different rule id). The
smoke fixtures carry none of those grams, so quoting the counterparty's
document cannot trip check 2; a critic naming the rule it applied can.

`critic_delta.dispositions.reason` is scanned on the EXTERNAL ruleset on
purpose (docs/threat-model.md, "critic_delta audit record"; `_FIELD_CHANNELS`):
it reaches the review's owner through the analysis artifact. This test does
not change that. It proves the ERROR path with a scripted critic result, and
the controls prove what does not trip it. Synthetic playbook and fixtures
only; no model call.

Run standalone: `python3 tests/test_leakage_critic_disposition_rule_id_24.py`
Exit codes: 0 = pass, 1 = fail
"""

from __future__ import annotations

import json
import re
import sys
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
for _dir in (REPO_ROOT / "scripts", REPO_ROOT / "backend" / "src"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import leakage_scan  # noqa: E402
import primary_review_pass as pp  # noqa: E402

PLAYBOOK = REPO_ROOT / "playbooks" / "samples" / "synthetic-nda-sample-v1.0.0.json"
SMOKE = REPO_ROOT / "tests" / "gold-fixtures-nda" / "smoke"
FIELD = "critic_delta.dispositions.reason"


def _corpus() -> leakage_scan.ConfidentialCorpus:
    return leakage_scan.ConfidentialCorpus.from_playbook(json.loads(PLAYBOOK.read_text()))


def _critic_result(reason: str) -> dict:
    """A scripted critic result: one KEEP disposition carrying `reason`."""
    return {
        "verdict_summary": "",
        "issues": [],
        "critic_delta": {
            "dispositions": [{"issue_id": "I1", "disposition": "KEEP", "reason": reason}]
        },
    }


def _document_text(name: str) -> str:
    xml = zipfile.ZipFile(SMOKE / name).read("word/document.xml").decode()
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", xml))


class CriticDispositionRuleIdReproduction(unittest.TestCase):
    def test_critic_naming_the_rule_id_ends_the_review_in_leakage_error(self):
        rule_id = json.loads(PLAYBOOK.read_text())["hard_rejections"][0]["id"]
        reason = f"Keep: this is a clear case of {rule_id}, so the issue stands."
        with self.assertRaises(leakage_scan.LeakageDetectedError) as caught:
            leakage_scan.run_leakage_gate(_critic_result(reason), _corpus())
        self.assertEqual(caught.exception.field_name, FIELD)
        self.assertEqual(caught.exception.category, leakage_scan.CATEGORY_PLAYBOOK)
        self.assertEqual(caught.exception.rule_id, "playbook-ngram")

    def test_a_neutral_description_of_the_same_finding_passes(self):
        reason = "Keep: the clause binds only one party, which the standard does not allow."
        out = leakage_scan.scan_model_output(_critic_result(reason), _corpus())
        self.assertFalse(out.blocked)

    def test_smoke_documents_carry_no_playbook_gram(self):
        """Hypothesis check: neither quoting a smoke document nor its
        `our_standard`-echoing text can trip check 2 -- no playbook gram is in them."""
        corpus = _corpus()
        scanner = leakage_scan.LeakageScanner(corpus)
        for path in sorted(SMOKE.glob("S*.SYNTHETIC.docx")):
            text = _document_text(path.name)
            matched = scanner._find_ngram_match(
                text, leakage_scan._normalize(text), corpus.playbook_ngrams
            )
            self.assertIsNone(matched, path.name)
            out = leakage_scan.scan_model_output(_critic_result(text), corpus)
            self.assertFalse(out.blocked, path.name)


class CriticTaskingForbidsNamingPlaybookRules(unittest.TestCase):
    """The owner's fix (2026-12-02): the critic is told, in critic-only text,
    to write dispositions/overrides reasons in the clause's own terms."""

    RULE = (
        'Every "reason", in "dispositions" and in "overrides", describes the '
        "finding in the clause's own terms"
    )
    NEVER = "never names a playbook rule id"
    NEVER_QUOTES = "never quotes or paraphrases a playbook rule or its description"

    @staticmethod
    def _flat(text: str) -> str:
        return " ".join(text.split())

    def test_both_critic_tasking_variants_carry_the_rule(self):
        for with_document, block in (
            (True, pp.CRITIC_TASKING_BLOCK),
            (False, pp.CRITIC_TASKING_BLOCK_NO_DOCUMENT),
        ):
            flat = self._flat(block)
            for needle in (self.RULE, self.NEVER, self.NEVER_QUOTES, '"issue_id" or "section_ref"'):
                self.assertIn(needle, flat, f"with_document={with_document}")

    def test_primary_pass_and_shared_blocks_are_unchanged_by_it(self):
        """Critic-only: the shared output contract and own-words rule must not
        gain critic_delta vocabulary, or the primary pass would be invited to emit it."""
        for text in (pp.OWN_WORDS_SUMMARY_RULE, pp.BINARY_DECISION_OVERLAY_BLOCK):
            flat = self._flat(text)
            self.assertNotIn("playbook rule id", flat)
            self.assertNotIn("dispositions", flat)
            self.assertNotIn("critic_delta", flat)


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    sys.exit(0 if result.wasSuccessful() else 1)
