#!/usr/bin/env python3
"""
Issue #44: only category 4 enforced a minimum gram length, so a short Floor
statement ("net 30") became a forbidden phrase that failed nearly every review
as `leakage_detected`.

## The owner's decision (2026-12-07, recorded on the issue)

A playbook rule whose whole guarded text is shorter than the category-4
minimum (40 characters) LOADS normally and the model uses it as usual, but it
is NOT added to the leakage corpus as a forbidden phrase. The admin sees a
note listing which short rules are unguarded. Longer confidential wording stays
fully guarded.

## What this file pins

  (a) a playbook carrying a short Floor statement loads through the real OPF
      loader and the upload route;
  (b) a model output containing the short phrase is NOT `leakage_detected`
      (RED before the change: the gram blocked it as `playbook-ngram`);
  (c) a confidential rule of 40 characters or more in the SAME playbook is
      still blocked -- the positive control that proves the gate was not
      switched off;
  (d) the upload response lists the short rule by id/path, never its text.

Run standalone: `python3 tests/test_leakage_short_grams_44.py`
Exit codes: 0 = pass, 1 = fail
"""

from __future__ import annotations

import copy
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = REPO_ROOT / "tests"
OPF_FIXTURE_PATH = TESTS_DIR / "gold-fixtures-opf" / "acme-university-0.6.opf.json"

for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import leakage_scan  # noqa: E402
import opf_canonicalize  # noqa: E402
import opf_integrity  # noqa: E402
import opf_load  # noqa: E402
from test_playbook_upload_478 import (  # noqa: E402
    PLAYBOOK_ID,
    PlaybookUploadTestBase,
)

SHORT_INVARIANT_ID = "payment-terms"
SHORT_STATEMENT = "net 30"
# Rationales long enough to stay guarded, so only the statement is short.
SHORT_RATIONALE = "This is the ordinary commercial payment term for suppliers."
LONG_RATIONALE = "Silent renewals trap the university in terms it never re-approved."
LONG_INVARIANT_ID = "no-evergreen-renewal"
LONG_STATEMENT = "Never accept automatic evergreen renewal without a termination right."

OUTPUT_WITH_SHORT_PHRASE = "Payment is due net 30 from invoice, which is acceptable."


def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
    doc = copy.deepcopy(doc)
    doc["identity"]["section_digests"] = opf_canonicalize.compute_section_digests(doc)
    doc["identity"]["content_hash"] = opf_canonicalize.content_hash(doc)
    return doc


def _short_rule_doc() -> dict[str, Any]:
    """The gold fixture plus a Floor invariant whose statement is `net 30`
    (6 characters) and a second, long confidential invariant."""
    doc = json.loads(OPF_FIXTURE_PATH.read_text(encoding="utf-8"))
    doc["floor"]["invariants"].append(
        {"id": SHORT_INVARIANT_ID, "statement": SHORT_STATEMENT, "rationale": SHORT_RATIONALE}
    )
    doc["floor"]["invariants"].append(
        {"id": LONG_INVARIANT_ID, "statement": LONG_STATEMENT, "rationale": LONG_RATIONALE}
    )
    # The manifest is derived from the Floor, one rule per invariant.
    doc["manifest"]["hard_rules"] = opf_integrity._expected_hard_rules(doc)
    return _reseal(doc)


def _scan(corpus: leakage_scan.ConfidentialCorpus, summary: str) -> Any:
    return leakage_scan.scan_model_output({"verdict_summary": summary, "issues": []}, corpus)


class TestShortRuleLoads(unittest.TestCase):
    def test_the_document_passes_the_real_opf_loader(self):
        doc = _short_rule_doc()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "short-rule.opf.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            loaded = opf_load.load_opf_document(path, require_identity=True)
        statements = [inv["statement"] for inv in loaded["floor"]["invariants"]]
        self.assertIn(SHORT_STATEMENT, statements)


class TestShortRuleIsNotAForbiddenPhrase(unittest.TestCase):
    def setUp(self):
        self.doc = _short_rule_doc()
        self.corpus = leakage_scan.ConfidentialCorpus.from_opf_document(self.doc)

    def test_the_short_phrase_is_not_a_corpus_gram(self):
        for ngrams in (self.corpus.playbook_ngrams, self.corpus.standard_clause_ngrams):
            self.assertNotIn(SHORT_STATEMENT, ngrams)
        self.assertTrue(
            all(len(g.strip()) >= 40 for g in self.corpus.playbook_ngrams),
            "no sub-minimum gram may remain in check 2",
        )
        self.assertTrue(all(len(g.strip()) >= 40 for g in self.corpus.standard_clause_ngrams))

    def test_output_containing_the_short_phrase_is_not_leakage(self):
        outcome = _scan(self.corpus, OUTPUT_WITH_SHORT_PHRASE)
        self.assertFalse(outcome.blocked, f"{outcome.category} / {outcome.rule_id}")

    def test_before_the_change_it_did_block(self):
        """The mutation: put the short gram back the way the old builder did
        and the same output is blocked -- the test above is not vacuous."""
        mutated = leakage_scan.ConfidentialCorpus.from_opf_document(self.doc)
        mutated.playbook_ngrams.append(SHORT_STATEMENT)
        outcome = _scan(mutated, OUTPUT_WITH_SHORT_PHRASE)
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.rule_id, "playbook-ngram")

    def test_a_short_rule_in_the_check_2b_list_is_dropped_too(self):
        doc = _short_rule_doc()
        part = doc["digest"]["clauses"][0]["our_standard"]["parts"][0]
        part["text"] = "net 30 days"
        # the dossier / evidence copies of our standard are derived from it;
        # the corpus builder reads the digest directly, so no reseal needed here.
        corpus = leakage_scan.ConfidentialCorpus.from_opf_document(doc)
        self.assertNotIn("net 30 days", corpus.standard_clause_ngrams)
        self.assertIn("standard_clause", {rule.check for rule in corpus.unguarded_short_rules})


class TestTheGateStillFires(unittest.TestCase):
    """Positive control: the same playbook still blocks long confidential
    wording. Passes before and after the change; goes red if the minimum
    ever swallows a guarded rule."""

    def setUp(self):
        self.corpus = leakage_scan.ConfidentialCorpus.from_opf_document(_short_rule_doc())

    def test_a_long_floor_statement_in_the_same_playbook_still_blocks(self):
        outcome = _scan(self.corpus, f"Context: {LONG_STATEMENT}")
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.category, leakage_scan.CATEGORY_PLAYBOOK)
        self.assertEqual(outcome.rule_id, "playbook-ngram")

    def test_the_gold_fixtures_own_long_statement_still_blocks(self):
        doc = _short_rule_doc()
        statement = doc["floor"]["invariants"][0]["statement"]
        outcome = _scan(self.corpus, f"Context: {statement}")
        self.assertTrue(outcome.blocked)

    def test_a_forty_character_gram_is_the_boundary(self):
        at_minimum = "x" * 5 + " " + "y" * 34  # exactly 40
        under = at_minimum[:-1]
        self.assertFalse(leakage_scan._is_short_gram(at_minimum))
        self.assertTrue(leakage_scan._is_short_gram(under))


class TestTheReport(unittest.TestCase):
    def setUp(self):
        self.doc = _short_rule_doc()
        self.corpus = leakage_scan.ConfidentialCorpus.from_opf_document(self.doc)

    def test_the_short_rule_is_listed_by_id_and_the_long_one_is_not(self):
        rules = {rule.locator for rule in self.corpus.unguarded_short_rules}
        self.assertIn(f"floor.invariants[{SHORT_INVARIANT_ID}].statement", rules)
        self.assertFalse(any(LONG_INVARIANT_ID in rule for rule in rules))

    def test_the_report_never_carries_rule_text(self):
        payload = json.dumps(leakage_scan.unguarded_short_rules(self.doc))
        self.assertNotIn(SHORT_STATEMENT, payload)
        self.assertNotIn(LONG_STATEMENT, payload)

    def test_the_log_line_carries_ids_and_counts_never_text(self):
        with self.assertLogs(leakage_scan.logger, level=logging.INFO) as logs:
            leakage_scan.ConfidentialCorpus.from_opf_document(self.doc)
        joined = "\n".join(logs.output)
        self.assertIn(SHORT_INVARIANT_ID, joined)
        self.assertNotIn(SHORT_STATEMENT + " ", joined.replace(SHORT_INVARIANT_ID, ""))
        self.assertNotIn(LONG_STATEMENT, joined)

    def test_a_public_clause_label_is_not_reported_as_an_unguarded_rule(self):
        """The #616 vocabulary rule already handles a bare clause name; it is
        a label, not a rule, so the admin is not told it is unguarded."""
        gold = json.loads(OPF_FIXTURE_PATH.read_text(encoding="utf-8"))
        before = leakage_scan.unguarded_short_rules(gold)
        self.assertEqual(before, [])


class TestEveryDroppedTextHasItsOwnLocator(unittest.TestCase):
    """The report is one entry per dropped text at its own location, never
    one entry per label: twelve dropped texts are twelve entries."""

    def _doc_with_short_precedent_texts(self) -> tuple[dict[str, Any], int]:
        doc = json.loads(OPF_FIXTURE_PATH.read_text(encoding="utf-8"))
        count = 0
        for clause in doc["digest"]["clauses"]:
            for key in ("signed_variants", "refused_asks", "changed_openings"):
                for entry in clause[key]:
                    if "text" in entry:
                        count += 1
                        entry["text"] = f"short text {count}"
        return doc, count

    def test_each_short_precedent_text_is_its_own_entry_with_a_clause_pointer(self):
        doc, count = self._doc_with_short_precedent_texts()
        self.assertGreaterEqual(count, 6, "the fixture must give several digest texts")
        corpus = leakage_scan.ConfidentialCorpus.from_opf_document(doc)
        digest = [
            r.locator
            for r in corpus.unguarded_short_rules
            if r.locator.startswith("digest.clauses[")
        ]
        self.assertEqual(len(digest), count)
        self.assertEqual(len(set(digest)), count, "no two dropped texts share an entry")
        self.assertIn("digest.clauses[clause.indemnification].refused_asks[0].text", digest)
        self.assertNotIn("opf.document-text", {r.locator for r in corpus.unguarded_short_rules})

    def test_the_same_short_text_in_two_places_is_two_entries(self):
        doc = json.loads(OPF_FIXTURE_PATH.read_text(encoding="utf-8"))
        first, second = doc["digest"]["clauses"][0], doc["digest"]["clauses"][2]
        first["refused_asks"][0]["text"] = "same short ask"
        second["changed_openings"][0]["text"] = "same short ask"
        corpus = leakage_scan.ConfidentialCorpus.from_opf_document(doc)
        locators = [r.locator for r in corpus.unguarded_short_rules]
        self.assertIn(f"digest.clauses[{first['id']}].refused_asks[0].text", locators)
        self.assertIn(f"digest.clauses[{second['id']}].changed_openings[0].text", locators)

    def test_an_evidence_precedent_text_is_pointed_at_by_precedent_id(self):
        doc = json.loads(OPF_FIXTURE_PATH.read_text(encoding="utf-8"))
        record = doc["evidence"]["precedent"][0]
        record["signed_text"]["text"] = "short signed"
        record["standard"] = False
        corpus = leakage_scan.ConfidentialCorpus.from_opf_document(doc)
        self.assertIn(
            f"evidence.precedent[{record['id']}].signed_text.text",
            [r.locator for r in corpus.unguarded_short_rules],
        )


class TestUploadRouteWarnsTheAdmin(PlaybookUploadTestBase):
    def test_upload_response_lists_the_short_rule_and_still_loads_it(self):
        content = json.dumps(_short_rule_doc()).encode("utf-8")
        resp = self._upload(PLAYBOOK_ID, "1.0.0", content, "short-rule.opf.json")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        rules = body["unguarded_short_rules"]
        self.assertEqual(
            [r["rule"] for r in rules],
            [
                f"floor.invariants[{SHORT_INVARIANT_ID}].statement",
                f"manifest.hard_rules[{SHORT_INVARIANT_ID}].statement",
            ],
        )
        self.assertNotIn(SHORT_STATEMENT, json.dumps(rules))
        self.assertIsNotNone(self._row(PLAYBOOK_ID, "1.0.0"), "the playbook must load")

    def test_a_playbook_with_no_short_rule_reports_an_empty_list(self):
        content = OPF_FIXTURE_PATH.read_bytes()
        resp = self._upload(PLAYBOOK_ID, "1.0.0", content, "acme-university-0.6.opf.json")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["unguarded_short_rules"], [])

    def test_the_create_route_carries_the_same_field(self):
        content = json.dumps(_short_rule_doc()).encode("utf-8")
        resp = self.client.post(
            "/api/admin/playbooks",
            files={"file": ("short-rule.opf.json", content, "application/octet-stream")},
            data={"version": "1.0.0"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(resp.json()["unguarded_short_rules"]), 2)


if __name__ == "__main__":
    unittest.main()
