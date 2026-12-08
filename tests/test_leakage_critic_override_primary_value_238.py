#!/usr/bin/env python3
"""
Issue #238: offline reproduction of the #49 re-measure's
`ERROR leakage_detected` on `critic_delta.overrides.primary_value`
(rule `playbook-ngram`), and the fix.

`overrides[].primary_value` holds the FIRST reviewer's version of something
the critic replaced. On a critic-stated entry it is the critic's restatement
of that version ("read off its output"). On a computed entry it is the
reconciler's rendered record of the primary pass's own edits. The review
does not deliver it: the critic's issues and transcript are what is
forwarded (#138). Its only rendered copy is the internal `.docx` footnote
(#140), which is why it stays on the EXTERNAL ruleset (`_FIELD_CHANNELS`,
unchanged here).

Before #238, a hit there failed the whole review, although every delivered
field had passed. Now `leakage_scan.withhold_leaking_superseded_values`
withholds that entry's superseded values: the text reaches no one, and the
internal note says it was withheld. The review is delivered. Positive
controls pin that the gate is not weakened:

  - the same confidential text in `critic_value`, in an override `reason` or
    in a delivered issue still ends the whole review `leakage_detected`;
  - a faithful restoration of our standard in `primary_value` passes
    untouched (the #208 replacement-text exemption) and is NOT withheld;
  - the withheld text appears nowhere in the result, the persisted
    `critic_delta` included.

Synthetic playbook, smoke fixtures and scripted model answers only; no model
call. The real spine runs end to end
(`review_spine.run_review` -> `reconciliation.reconcile` -> leakage gate ->
redline).

Run standalone: `python3 tests/test_leakage_critic_override_primary_value_238.py`
Exit codes: 0 = pass, 1 = fail
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
for _dir in (REPO_ROOT / "backend" / "src", REPO_ROOT / "scripts", REPO_ROOT / "tests"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import leakage_scan  # noqa: E402
import model_client  # noqa: E402
import redline_generate  # noqa: E402
import review_spine  # noqa: E402
import test_smoke_manifest_eval_offline as off  # noqa: E402
from critic_final_result import critic_keeps  # noqa: E402
from fake_model_queues import seeded_by_model  # noqa: E402

FIELD = "critic_delta.overrides.primary_value"


def _rule(rule_id: str) -> dict[str, Any]:
    return next(rule for rule in off.BUNDLE["hard_rejections"] if rule["id"] == rule_id)


def _topic(topic_id: str) -> dict[str, Any]:
    return next(topic for topic in off.BUNDLE["topics"] if topic["id"] == topic_id)


#: Confidential: a hard-rejection rule's description is a v1 `playbook_ngrams`
#: entry (check 2, `playbook-ngram`), the same rule as the live ERROR. It
#: stands in for a fallback, a walk-away position or a precedent text, which
#: an OPF corpus holds in the same list.
CONFIDENTIAL = _rule(off.RULE_PERPETUAL)["description"]

#: Our standard: check 2b's list, exempt in replacement text (#208).
STANDARD = _topic(off.TOPIC_TERM)["our_standard"]

NEUTRAL = "The survival period should be bounded, as the clause itself allows."


def _primary(new_text: str | None = None) -> str:
    return off._response([off._issue(off.TOPIC_TERM)], [off._survival_patch(off.S03, new_text)])


def _critic(primary: str, *overrides: dict[str, Any]) -> str:
    """The critic keeps the primary's issue and edit (so every delivered
    field is the clean primary's), and states `overrides`."""
    body = json.loads(critic_keeps(primary))
    body["critic_delta"]["overrides"] = list(overrides)
    if overrides:
        body["critic_delta"]["dispositions"][0].update(disposition="REVISE", reason=NEUTRAL)
    return json.dumps(body)


def _override(**values: str) -> dict[str, Any]:
    entry = {
        "issue_id": "I1",
        "field": "rationale",
        "primary_value": "The obligation is perpetual.",
        "critic_value": NEUTRAL,
        "reason": NEUTRAL,
    }
    entry.update(values)
    return entry


def _review(primary: str, critic: str) -> dict[str, Any]:
    metadata = off.BUNDLE["playbook"]["metadata"]
    client = model_client.FakeBedrockClient(
        seeded_by_model(
            (metadata["primary_model_id"], [primary]),
            (metadata["critic_model_id"], [critic]),
        )
    )
    return review_spine.run_review(
        off._docx(off.S03), off.BUNDLE, client, review_id="override-primary-value-238"
    )


def _corpus() -> leakage_scan.ConfidentialCorpus:
    return leakage_scan.ConfidentialCorpus.from_playbook(off.BUNDLE)


class TheLiveShapeIsReproduced(unittest.TestCase):
    def test_the_gate_alone_still_blocks_the_field_as_the_live_error_did(self):
        """`run_leakage_gate` is unchanged: on its own it reports the same
        field, category and rule as the #49 R3 ERROR."""
        result = {"critic_delta": {"overrides": [_override(primary_value=CONFIDENTIAL)]}}
        self.assertEqual(leakage_scan.channel_for_field(FIELD), leakage_scan.CHANNEL_EXTERNAL)
        with self.assertRaises(leakage_scan.LeakageDetectedError) as caught:
            leakage_scan.run_leakage_gate(result, _corpus())
        self.assertEqual(caught.exception.field_name, FIELD)
        self.assertEqual(caught.exception.category, leakage_scan.CATEGORY_PLAYBOOK)
        self.assertEqual(caught.exception.rule_id, "playbook-ngram")


class SupersededPrimaryValueIsWithheldNotFatal(unittest.TestCase):
    def assert_delivered_with_withheld(self, result: dict[str, Any]) -> dict[str, Any]:
        self.assertEqual(
            result["status"], "OK", (result.get("reason"), result.get("leakage_field_name"))
        )
        self.assertEqual(result["decision"], "REQUEST_CHANGE")
        self.assertTrue(result["redline_bytes"])
        self.assertTrue(result["findings"])
        self.assertNotIn("leakage_rule_id", result)
        withheld = [
            entry
            for entry in result["critic_delta"]["overrides"]
            if entry.get(leakage_scan.OVERRIDE_WITHHELD_KEY)
        ]
        self.assertEqual(len(withheld), 1, result["critic_delta"]["overrides"])
        # The withheld text is nowhere in what the review persists.
        self.assertNotIn(CONFIDENTIAL, json.dumps(result["critic_delta"]))
        self.assertNotIn(CONFIDENTIAL, json.dumps(result["findings"]))
        self.assertNotIn(CONFIDENTIAL, str(result.get("summary")))
        return withheld[0]

    def test_a_critic_stated_primary_value_echoing_confidential_text(self):
        """The live shape: the critic restates the first reviewer's version and
        that restatement matches check 2."""
        primary = _primary()
        result = _review(primary, _critic(primary, _override(primary_value=CONFIDENTIAL)))
        entry = self.assert_delivered_with_withheld(result)
        self.assertEqual(entry["primary_value"], "")
        self.assertEqual(
            entry[leakage_scan.OVERRIDE_WITHHELD_KEY],
            {
                "field_name": FIELD,
                "category": leakage_scan.CATEGORY_PLAYBOOK,
                "rule_id": "playbook-ngram",
            },
        )
        # The critic's own side of the record is intact.
        self.assertEqual(entry["critic_value"], NEUTRAL)
        self.assertEqual(entry["reason"], NEUTRAL)

    def test_a_computed_record_of_a_primary_edit_the_critic_replaced(self):
        """The primary's edit inserts confidential text; the critic replaces
        it with a clean edit. The primary's text survives only in the
        reconciler's computed `replaced` record, and it is withheld there."""
        primary = _primary(f"{off._planted(off.S03)['baseline_text']} {CONFIDENTIAL}")
        critic = json.loads(critic_keeps(_primary()))
        critic["critic_delta"]["dispositions"][0].update(disposition="REVISE", reason=NEUTRAL)
        critic["critic_delta"]["overrides"] = [
            _override(
                field="replacement_text",
                primary_value="",
                critic_value=off._planted(off.S03)["baseline_text"],
            )
        ]
        result = _review(primary, json.dumps(critic))
        entry = self.assert_delivered_with_withheld(result)
        self.assertEqual(entry["source"], leakage_scan.OVERRIDE_SOURCE_COMPUTED)
        self.assertEqual(entry["change"], "replaced")
        self.assertEqual(entry["primary_value"], "")

    def test_the_internal_note_says_the_reviewer_version_was_withheld(self):
        entry = _override(primary_value="")
        entry["source"] = "critic"
        entry["section_ref"] = "5 Term and Survival"
        entry[leakage_scan.OVERRIDE_WITHHELD_KEY] = {
            "field_name": FIELD,
            "category": leakage_scan.CATEGORY_PLAYBOOK,
            "rule_id": "playbook-ngram",
        }
        notes = redline_generate._critic_delta_internal_notes({"overrides": [entry]})
        self.assertEqual(len(notes), 1)
        self.assertIn(
            f"Reviewer proposed: {redline_generate.WITHHELD_REVIEWER_VERSION_NOTE}",
            notes[0]["text"],
        )
        # Non-substantive: the note names no category or rule.
        self.assertNotIn("playbook", notes[0]["text"])

    def test_the_withholding_writes_a_non_substantive_audit_row(self):
        rows: list[dict[str, Any]] = []
        result = {"critic_delta": {"overrides": [_override(primary_value=CONFIDENTIAL)]}}
        before = copy.deepcopy(result)
        out = leakage_scan.withhold_leaking_superseded_values(
            result, _corpus(), review_id="r-238", audit_write=lambda **row: rows.append(row)
        )
        self.assertEqual(result, before, "the input is never mutated")
        self.assertEqual(out["critic_delta"]["overrides"][0]["primary_value"], "")
        self.assertEqual(
            rows,
            [
                {
                    "action": "leakage_scan_withheld",
                    "review_id": "r-238",
                    "field_name": FIELD,
                    "category": leakage_scan.CATEGORY_PLAYBOOK,
                    "rule_id": "playbook-ngram",
                }
            ],
        )
        leakage_scan.run_leakage_gate(out, _corpus())


class RestoringOurStandardIsNotWithheld(unittest.TestCase):
    def test_a_replacement_text_primary_value_restoring_the_standard_passes_untouched(self):
        """#208's exemption, reused: check 2b does not judge replacement
        text, so a faithful restoration of our standard neither blocks nor is
        withheld."""
        primary = _primary()
        override = _override(field="replacement_text", primary_value=STANDARD)
        result = _review(primary, _critic(primary, override))
        self.assertEqual(result["status"], "OK", result.get("reason"))
        stated = [
            entry
            for entry in result["critic_delta"]["overrides"]
            if entry.get("source") == "critic"
        ]
        self.assertEqual(stated[0]["primary_value"], STANDARD)
        self.assertNotIn(leakage_scan.OVERRIDE_WITHHELD_KEY, stated[0])

    def test_the_standard_outside_replacement_text_is_still_check_2b(self):
        """Unchanged: the same text in a `rationale` value is judged as a
        rationale is. It is superseded text, so it is withheld, not delivered."""
        out = leakage_scan.withhold_leaking_superseded_values(
            {"critic_delta": {"overrides": [_override(primary_value=STANDARD)]}}, _corpus()
        )
        marker = out["critic_delta"]["overrides"][0][leakage_scan.OVERRIDE_WITHHELD_KEY]
        self.assertEqual(marker["rule_id"], "standard-clause-ngram")


class TheGateIsNotWeakened(unittest.TestCase):
    """Positive controls: confidential text anywhere the review delivers, or
    on the critic's side of the record, still ends the whole review."""

    def assert_leakage_error(self, result: dict[str, Any], field: str) -> None:
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["reason"], "leakage_detected")
        self.assertEqual(result["leakage_field_name"], field)
        self.assertEqual(result["leakage_rule_id"], "playbook-ngram")
        self.assertIsNone(result["critic_delta"])
        self.assertEqual(result["findings"], [])
        self.assertIsNone(result["redline_bytes"])

    def test_confidential_text_in_critic_value_still_fails_the_review(self):
        primary = _primary()
        result = _review(primary, _critic(primary, _override(critic_value=CONFIDENTIAL)))
        self.assert_leakage_error(result, "critic_delta.overrides.critic_value")

    def test_confidential_text_in_an_override_reason_still_fails_the_review(self):
        primary = _primary()
        result = _review(primary, _critic(primary, _override(reason=CONFIDENTIAL)))
        self.assert_leakage_error(result, "critic_delta.overrides.reason")

    def test_confidential_text_in_the_delivered_edit_is_never_delivered(self):
        """The critic KEEPS the primary's leaking edit. Before issue #250 the
        whole review failed; under the owner decision of 2026-12-07 that edit
        alone is withheld (`leakage_scan.drop_leaking_changes`) and the issue
        stays as a flag. The text is still delivered nowhere."""
        primary = _primary(f"{off._planted(off.S03)['baseline_text']} {CONFIDENTIAL}")
        result = _review(primary, critic_keeps(primary))
        self.assertEqual(result["status"], "OK", result.get("reason"))
        marks = result["findings"][0][leakage_scan.ISSUE_WITHHELD_KEY]
        self.assertEqual(marks[0]["rule_id"], "playbook-ngram")
        self.assertIsNone(result["redline_bytes"])
        self.assertNotIn(CONFIDENTIAL, json.dumps(result["findings"]))
        self.assertNotIn(CONFIDENTIAL, json.dumps(result["critic_delta"]))

    def test_confidential_text_in_the_summary_still_fails_the_review(self):
        """The summary cannot be dropped alone (issue #250), so it still ends
        the whole review."""
        primary = _primary()
        critic = critic_keeps(primary, verdict_summary=f"Changes needed. {CONFIDENTIAL}")
        result = _review(primary, critic)
        self.assert_leakage_error(result, "verdict_summary")

    def test_a_withheld_entry_does_not_shield_its_own_critic_side(self):
        """Both sides leak: the superseded side is withheld, then the gate
        still fails the review on the critic's side."""
        primary = _primary()
        override = _override(primary_value=CONFIDENTIAL, critic_value=CONFIDENTIAL)
        result = _review(primary, _critic(primary, override))
        self.assert_leakage_error(result, "critic_delta.overrides.critic_value")


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    sys.exit(0 if result.wasSuccessful() else 1)
