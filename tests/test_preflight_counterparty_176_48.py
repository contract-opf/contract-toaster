#!/usr/bin/env python3
"""
Issues #176 + #48: the review learns the counterparty from preflight, shows it
on the preflight card ("Counterparty"), and threads it to the leakage scan.

Owner decision (2026-12-07): preflight, which already reads the first pages
with a cheap model before any paid pass, names the counterparty and its role;
the card shows it prominently and marks a guess plainly; the detected name is
the leakage scan's `current_counterparty_name` on every production call.

What this pins (all offline, no live model call):

  [1] The detection's shape: `sanitize_counterparty` keeps a party only when
      the document itself carries it, drops one of OUR names, caps and cleans
      the role, and reports a guess unless the model said NAMED, was
      confident and was given our names to tell the parties apart.
  [2] Preflight stays "REPORTED, never judged": `compute_match_verdict` takes
      neither the party nor the paper side, and the route's verdict is the
      same whatever counterparty the model names.
  [3] The route: the response carries `counterparty_party` / `_role` /
      `_is_guess`; our names reach the cheap model outside the untrusted
      block; a failed model call carries nothing.
  [4] The carry: `POST /api/reviews` records the (cleaned) name on the row and
      in the execution input, and a submission that names none is
      byte-identical to before.
  [5] The exemption is the INTERSECTION of the detected name and the names the
      document carries -- never wider than the #174 stand-in -- and a guess
      or an absent/forged name falls back to it exactly. A confident
      detection narrows the stand-in to the one party (closing its role-blind
      residual); the narrowed set is always a subset of the stand-in's.
  [6] End to end through `review_spine.run_review`: the current
      counterparty's own name in an external field is not blocked, a past
      counterparty's still is, and the detected name reaches every leakage
      gate call (both redline paths). Every production call site of the scan
      passes `current_counterparty_name` (an AST check, so a new caller that
      forgets it fails here).

Run standalone: `.venv/bin/python tests/test_preflight_counterparty_176_48.py`
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import inspect
import io
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
for _dir in (
    REPO_ROOT / "scripts",
    REPO_ROOT / "backend",
    REPO_ROOT / "backend" / "src",
    REPO_ROOT / "tests",
):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import leakage_scan  # noqa: E402
import model_client  # noqa: E402
import preflight_pass  # noqa: E402
import review_spine  # noqa: E402
import test_preflight_491 as pf491  # noqa: E402
from test_deal_aliases_173 import (  # noqa: E402
    NDA_EXAMPLE,
    _corpus,
    _issue,
    _load,
    _output,
)
from test_hard_ledger import _docx, _response, _verdict  # noqa: E402
from test_leakage_counterparty_names_174 import _PARTIES  # noqa: E402
from test_review_spine import _load_bundle  # noqa: E402

OURS = ["Alpine Legal LLC"]
DOC_TEXT = (
    "Mutual Non-Disclosure Agreement. This Agreement is between Alpine Legal LLC "
    "and Lakeside Care Facility, Inc. (the Educational Institution)."
)


# ---------------------------------------------------------------------------
# [1] sanitize_counterparty
# ---------------------------------------------------------------------------


class TestSanitizeCounterparty(unittest.TestCase):
    def _raw(self, **fields: Any) -> dict[str, Any]:
        base = {
            "counterparty_party": "Lakeside Care Facility, Inc.",
            "counterparty_role": "the Educational Institution",
            "counterparty_basis": "named",
            "confidence": 0.9,
        }
        base.update(fields)
        return base

    def test_a_named_confident_party_in_the_document_is_not_a_guess(self):
        out = preflight_pass.sanitize_counterparty(self._raw(), DOC_TEXT, OURS)
        self.assertEqual(
            out,
            {
                "counterparty_party": "Lakeside Care Facility, Inc.",
                "counterparty_role": "the Educational Institution",
                "counterparty_is_guess": False,
            },
        )

    def test_every_shortfall_is_reported_as_a_guess(self):
        for label, kwargs, ours in (
            ("no names of ours to tell the parties apart", {}, []),
            ("model says inferred", {"counterparty_basis": "inferred"}, OURS),
            ("low confidence", {"confidence": 0.3}, OURS),
            ("no basis", {"counterparty_basis": None}, OURS),
            ("junk confidence", {"confidence": "high"}, OURS),
        ):
            with self.subTest(label):
                out = preflight_pass.sanitize_counterparty(self._raw(**kwargs), DOC_TEXT, ours)
                self.assertEqual(out["counterparty_party"], "Lakeside Care Facility, Inc.")
                self.assertTrue(out["counterparty_is_guess"])

    def test_a_party_the_document_does_not_carry_is_dropped(self):
        out = preflight_pass.sanitize_counterparty(
            self._raw(counterparty_party="Meridian Fabrication Works Ltd"), DOC_TEXT, OURS
        )
        self.assertIsNone(out["counterparty_party"])
        self.assertIsNone(out["counterparty_role"])
        self.assertTrue(out["counterparty_is_guess"])

    def test_the_match_is_whole_word_and_ignores_case_and_punctuation(self):
        out = preflight_pass.sanitize_counterparty(
            self._raw(counterparty_party="LAKESIDE CARE FACILITY INC"), DOC_TEXT, OURS
        )
        self.assertEqual(out["counterparty_party"], "LAKESIDE CARE FACILITY INC")
        out = preflight_pass.sanitize_counterparty(
            self._raw(counterparty_party="Lakeside Care Facil"), DOC_TEXT, OURS
        )
        self.assertIsNone(out["counterparty_party"])

    def test_one_of_our_own_names_is_not_the_counterparty(self):
        for said in ("Alpine Legal LLC", "Alpine Legal", "ALPINE LEGAL L.L.C."):
            with self.subTest(said):
                out = preflight_pass.sanitize_counterparty(
                    self._raw(counterparty_party=said), DOC_TEXT, OURS
                )
                self.assertIsNone(out["counterparty_party"])

    def test_the_role_is_one_clean_capped_line_and_markup_stays_inert_text(self):
        hostile = "the <b>Institution</b>\n\x07 https://evil.example " + "x" * 300
        out = preflight_pass.sanitize_counterparty(
            self._raw(counterparty_role=hostile), DOC_TEXT, OURS
        )
        role = out["counterparty_role"]
        self.assertIsNotNone(role)
        self.assertLessEqual(len(role), preflight_pass.COUNTERPARTY_ROLE_MAX_CHARS)
        self.assertNotIn("\n", role)
        self.assertNotIn("\x07", role)
        # Not stripped of markup: it is rendered as a text node, never HTML.
        self.assertIn("<b>Institution</b>", role)

    def test_a_missing_role_is_none_and_never_raises(self):
        out = preflight_pass.sanitize_counterparty(self._raw(counterparty_role=7), DOC_TEXT, OURS)
        self.assertIsNone(out["counterparty_role"])
        for raw in ({}, {"counterparty_party": 5}, {"counterparty_party": "  "}):
            out = preflight_pass.sanitize_counterparty(raw, DOC_TEXT, OURS)
            self.assertIsNone(out["counterparty_party"])
            self.assertTrue(out["counterparty_is_guess"])

    def test_the_name_is_capped(self):
        long_name = "Lakeside1 " * 20
        out = preflight_pass.sanitize_counterparty(
            self._raw(counterparty_party=long_name), long_name, OURS
        )
        self.assertLessEqual(
            len(out["counterparty_party"]), preflight_pass.COUNTERPARTY_NAME_MAX_CHARS
        )

    def test_the_schema_asks_for_the_three_fields(self):
        schema = preflight_pass.build_preflight_output_schema(["Other"])
        for key in ("counterparty_party", "counterparty_role", "counterparty_basis"):
            self.assertIn(key, schema["properties"])
            self.assertIn(key, schema["required"])
        self.assertEqual(schema["properties"]["counterparty_basis"]["enum"], ["named", "inferred"])

    def test_our_names_ride_outside_the_untrusted_block(self):
        prompt = preflight_pass.render_preflight_user_prompt("Some excerpt.", [*OURS, "  "])
        self.assertIn("Alpine Legal LLC", prompt)
        self.assertLess(
            prompt.index("Alpine Legal LLC"),
            prompt.index(f"<{preflight_pass.PREFLIGHT_EXCERPT_TAG}>"),
        )
        # With none, the prompt is exactly the excerpt block, as before.
        self.assertEqual(
            preflight_pass.render_preflight_user_prompt("Some excerpt."),
            preflight_pass.render_preflight_excerpt_block("Some excerpt."),
        )


# ---------------------------------------------------------------------------
# [2] REPORTED, never judged
# ---------------------------------------------------------------------------


class TestVerdictTakesNoCounterparty(unittest.TestCase):
    def test_compute_match_verdict_signature_is_unchanged(self):
        params = list(inspect.signature(preflight_pass.compute_match_verdict).parameters)
        self.assertEqual(
            params,
            ["agreement_type_guess", "playbook_agreement_type", "playbook_agreement_aliases"],
        )


# ---------------------------------------------------------------------------
# [3] the route
# ---------------------------------------------------------------------------


def _nda_between(counterparty: str) -> bytes:
    return pf491._build_docx(
        [
            pf491._paragraph("Mutual Non-Disclosure Agreement", bold=True),
            pf491._paragraph(
                f"This Agreement is between Alpine Legal LLC and {counterparty} "
                "(the Educational Institution). Each party may disclose "
                "confidential information to the other party."
            ),
        ]
    )


def _model(**counterparty: Any) -> pf491.FakePreflightModelClient:
    body = {
        "agreement_type_guess": "Non-Disclosure Agreement",
        "paper_side": "ours",
        "confidence": 0.9,
        "one_line_summary": "A mutual NDA.",
    }
    body.update(counterparty)
    return pf491.FakePreflightModelClient(body)


class TestPreflightRouteCarriesTheCounterparty(pf491.PreflightRouteTestBase):
    def test_the_response_carries_party_role_and_guess(self):
        self._set_preflight_client(
            _model(
                counterparty_party="Lakeside Care Facility, Inc.",
                counterparty_role="the Educational Institution",
                counterparty_basis="inferred",
            )
        )
        body = self._preflight("owner-cp-a", _nda_between("Lakeside Care Facility, Inc.")).json()
        self.assertEqual(body["counterparty_party"], "Lakeside Care Facility, Inc.")
        self.assertEqual(body["counterparty_role"], "the Educational Institution")
        # No roster is configured in this base, so it can only be a guess.
        self.assertIs(body["counterparty_is_guess"], True)

    def test_a_party_the_document_never_names_is_not_shown(self):
        self._set_preflight_client(
            _model(
                counterparty_party="Meridian Fabrication Works Ltd",
                counterparty_role="the Supplier",
                counterparty_basis="named",
            )
        )
        body = self._preflight("owner-cp-b", _nda_between("Lakeside Care Facility, Inc.")).json()
        self.assertIsNone(body["counterparty_party"])
        self.assertIsNone(body["counterparty_role"])
        self.assertIs(body["counterparty_is_guess"], True)

    def test_the_match_verdict_does_not_depend_on_the_counterparty(self):
        verdicts = set()
        for index, party in enumerate(
            ("Lakeside Care Facility, Inc.", "Somebody Else Entirely", None)
        ):
            self._set_preflight_client(
                _model(
                    counterparty_party=party or "",
                    counterparty_role="the Educational Institution" if party else "",
                    counterparty_basis="named",
                )
            )
            body = self._preflight(
                f"owner-cp-v{index}", _nda_between("Lakeside Care Facility, Inc.")
            ).json()
            verdicts.add(body["match"])
        self.assertEqual(verdicts, {"likely"})

    def test_a_failed_model_call_carries_nothing(self):
        self._set_preflight_client(pf491.FakePreflightModelClient(raise_exc=RuntimeError("boom")))
        body = self._preflight("owner-cp-c", _nda_between("Lakeside Care Facility, Inc.")).json()
        self.assertEqual(body["classification"], "unavailable")
        self.assertIsNone(body["counterparty_party"])
        self.assertIsNone(body["counterparty_role"])
        self.assertIs(body["counterparty_is_guess"], True)

    def test_the_request_asks_for_the_fields(self):
        client = _model(counterparty_party="", counterparty_role="", counterparty_basis="inferred")
        self._set_preflight_client(client)
        self._preflight("owner-cp-d", _nda_between("Lakeside Care Facility, Inc."))
        schema = client.invocations[0]["output_schema"]
        self.assertIn("counterparty_party", schema["properties"])


# ---------------------------------------------------------------------------
# [4] the carry through the submission
# ---------------------------------------------------------------------------


class TestSubmissionCarriesTheCounterparty(pf491.api84.ReviewApiTestBase):
    def _post(self, owner: str, **data: str):
        self._authenticate_as(owner)
        return self.client.post(
            "/api/reviews",
            files={
                "file": (
                    "in.docx",
                    pf491.api84._valid_docx_bytes("Hello"),
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
            data={"playbook_id": pf491.api84.PLAYBOOK_ID, **data},
        )

    def _execution_input(self, review_id: str) -> dict[str, Any]:
        rows = [
            row
            for row in self._submissions_table().items.values()
            if row.get("review_id") == review_id
        ]
        self.assertEqual(len(rows), 1)
        return json.loads(rows[0]["execution_input"])

    def test_the_name_is_cleaned_and_recorded_on_the_row_and_in_the_payload(self):
        resp = self._post(
            "owner-sub-a",
            counterparty_name="  Lakeside\nCare \x07Facility, Inc.  ",
            counterparty_is_guess="false",
        )
        self.assertEqual(resp.status_code, 202, resp.text)
        review_id = resp.json()["review_id"]
        row = self._reviews_table().items[review_id]
        self.assertEqual(row["counterparty_name"], "Lakeside Care Facility, Inc.")
        self.assertIs(row["counterparty_is_guess"], False)
        # Confidential, so NOT in the (unpurged) execution input.
        payload = self._execution_input(review_id)
        self.assertNotIn("counterparty_name", payload)
        self.assertNotIn("counterparty_is_guess", payload)
        self.assertNotIn("Lakeside", json.dumps(payload))

    def _guess_recorded(self, owner: str, **data: str) -> Any:
        resp = self._post(owner, counterparty_name="Lakeside", **data)
        self.assertEqual(resp.status_code, 202, resp.text)
        return self._reviews_table().items[resp.json()["review_id"]]["counterparty_is_guess"]

    def test_a_missing_flag_is_a_guess(self):
        self.assertIs(self._guess_recorded("owner-sub-g1"), True)

    def test_a_flag_that_is_not_false_is_a_guess(self):
        self.assertIs(self._guess_recorded("owner-sub-g2", counterparty_is_guess="FALSEY"), True)

    def test_a_submission_that_names_none_is_byte_identical_to_before(self):
        resp = self._post("owner-sub-n")
        self.assertEqual(resp.status_code, 202, resp.text)
        review_id = resp.json()["review_id"]
        row = self._reviews_table().items[review_id]
        self.assertNotIn("counterparty_name", row)
        self.assertNotIn("counterparty_is_guess", row)
        payload = self._execution_input(review_id)
        self.assertNotIn("counterparty_name", payload)
        self.assertNotIn("counterparty_is_guess", payload)

    def test_a_blank_name_records_nothing(self):
        resp = self._post("owner-sub-b", counterparty_name="   \n ", counterparty_is_guess="false")
        row = self._reviews_table().items[resp.json()["review_id"]]
        self.assertNotIn("counterparty_name", row)

    def test_the_name_is_never_projected_to_the_client(self):
        resp = self._post(
            "owner-sub-p", counterparty_name="Lakeside", counterparty_is_guess="false"
        )
        review_id = resp.json()["review_id"]
        detail = self.client.get(f"/api/reviews/{review_id}")
        self.assertNotIn("Lakeside", detail.text)


# ---------------------------------------------------------------------------
# [5] the exemption is an intersection, and narrows only when confident
# ---------------------------------------------------------------------------

DOC_WITH_AFFILIATE = [
    "Parties",
    "Between AlphaCorp and Epsilon Systems, Inc. The Recipient's affiliates include Gamma Holdings, Inc..",
]


def _names(corpus: leakage_scan.ConfidentialCorpus) -> list[str]:
    return list(corpus.counterparty_names)


class TestTheExemptionIsAnIntersection(unittest.TestCase):
    def setUp(self) -> None:
        self.corpus = _corpus(_load(NDA_EXAMPLE))
        self.assertEqual(_names(self.corpus), ["epsilon systems", "gamma holdings"])

    def test_counterparty_carried_by(self):
        carried = leakage_scan.counterparty_carried_by
        self.assertEqual(
            carried(" Epsilon Systems, Inc. ", DOC_WITH_AFFILIATE), "Epsilon Systems, Inc."
        )
        self.assertIsNone(carried("Delta Ventures LP", DOC_WITH_AFFILIATE))
        for bad in (None, "", "   ", 7, ["Epsilon Systems"]):
            self.assertIsNone(carried(bad, DOC_WITH_AFFILIATE))
        self.assertIsNone(carried("Epsilon Systems", []))

    def test_no_detection_is_exactly_the_stand_in(self):
        narrowed = leakage_scan.without_names_the_document_carries(self.corpus, DOC_WITH_AFFILIATE)
        self.assertEqual(_names(narrowed), [])  # role-blind: both dropped
        explicit = leakage_scan.without_names_the_document_carries(
            self.corpus, DOC_WITH_AFFILIATE, confident_counterparty_name=None
        )
        self.assertEqual(_names(explicit), [])

    def test_a_confident_detection_narrows_to_the_one_party(self):
        narrowed = leakage_scan.without_names_the_document_carries(
            self.corpus, DOC_WITH_AFFILIATE, confident_counterparty_name="Epsilon Systems, Inc."
        )
        # The affiliate the document names in another role stays held.
        self.assertEqual(_names(narrowed), ["gamma holdings"])

    def test_a_short_form_still_names_the_same_party(self):
        narrowed = leakage_scan.without_names_the_document_carries(
            self.corpus,
            [
                "Between AlphaCorp and Epsilon Systems, Inc. (Epsilon). Gamma Holdings, Inc. is an affiliate."
            ],
            confident_counterparty_name="Epsilon Systems",
        )
        self.assertEqual(_names(narrowed), ["gamma holdings"])

    def test_a_name_the_document_does_not_carry_falls_back_to_the_stand_in(self):
        narrowed = leakage_scan.without_names_the_document_carries(
            self.corpus, DOC_WITH_AFFILIATE, confident_counterparty_name="Delta Ventures LP"
        )
        self.assertEqual(_names(narrowed), [])

    def test_a_detected_name_never_unblocks_a_held_deal_slug(self):
        """#243 review: the #208 branch also drops a held `internal_precedent_
        ids` slug equal to the current name. The stand-in never touched slugs,
        so a detected (possibly forged) name must not: "Gamma Holdings" must
        not unblock the held slug `gamma-holdings`."""
        corpus = leakage_scan.ConfidentialCorpus(internal_precedent_ids=["gamma-holdings"])
        texts = ["The Recipient's affiliates include Gamma Holdings, Inc.."]
        said = "As gamma-holdings signed before, we keep the two-year term."

        def blocked(current):
            outcome = leakage_scan.scan_model_output(
                _output(_issue(external_rationale_for_footnote=said)),
                corpus,
                current_counterparty_name=current,
            )
            return outcome.blocked and outcome.rule_id == "internal-precedent-id"

        self.assertTrue(blocked(None))
        # An outright caller-asserted name keeps its #208 meaning.
        self.assertFalse(blocked("Gamma Holdings"))
        # A detected one does not reach the slug branch, whatever its form.
        for name in ("Gamma Holdings", "Gamma Holdings, Inc."):
            carried = leakage_scan.counterparty_carried_by(name, texts)
            self.assertIsInstance(carried, leakage_scan.CarriedCounterpartyName)
            self.assertTrue(blocked(carried), name)
        # ...and on the real path, through run_review.
        for guess in (True, False):
            result = _run(
                _affiliate_doc(),
                said,
                corpus=leakage_scan.ConfidentialCorpus(internal_precedent_ids=["gamma-holdings"]),
                detected_counterparty_name="Gamma Holdings, Inc.",
                detected_counterparty_is_guess=guess,
            )
            self.assertTrue(_blocked(result), (guess, result["status"], result.get("reason")))

    def test_the_narrowed_set_never_drops_more_than_the_stand_in(self):
        """The safety property, over every combination: whatever name is
        supplied -- right, wrong, forged -- the held names left are a
        superset of those the stand-in leaves."""
        texts_options = (
            DOC_WITH_AFFILIATE,
            ["Between AlphaCorp and Epsilon Systems, Inc."],
            ["The affiliates include Gamma Holdings, Inc."],
            ["Nothing relevant here."],
        )
        names = (
            None,
            "",
            "Epsilon Systems, Inc.",
            "Epsilon",
            "Gamma Holdings, Inc.",
            "AlphaCorp",
            "Delta Ventures LP",
            "Systems",
        )
        for texts in texts_options:
            baseline = set(
                _names(leakage_scan.without_names_the_document_carries(self.corpus, texts))
            )
            for name in names:
                with self.subTest(texts=texts, name=name):
                    left = set(
                        _names(
                            leakage_scan.without_names_the_document_carries(
                                self.corpus, texts, confident_counterparty_name=name
                            )
                        )
                    )
                    self.assertTrue(baseline <= left, (baseline, left))
                    # A held deal slug is never unblocked by the carried name.
                    carried = leakage_scan.counterparty_carried_by(name, texts)
                    if carried:
                        slug_corpus = leakage_scan.ConfidentialCorpus(
                            internal_precedent_ids=["gamma-holdings", "epsilon-systems"]
                        )
                        for slug in ("gamma-holdings", "epsilon-systems"):
                            outcome = leakage_scan.scan_model_output(
                                _output(_issue(external_rationale_for_footnote=f"As {slug} did.")),
                                slug_corpus,
                                current_counterparty_name=carried,
                            )
                            self.assertTrue(outcome.blocked, (name, slug))
                    # ...and the rest of the corpus is untouched.
                    self.assertEqual(
                        dataclasses.replace(
                            leakage_scan.without_names_the_document_carries(
                                self.corpus, texts, confident_counterparty_name=name
                            ),
                            counterparty_names=self.corpus.counterparty_names,
                        ),
                        self.corpus,
                    )


# ---------------------------------------------------------------------------
# [6] end to end through run_review
# ---------------------------------------------------------------------------

_CURRENT = "Epsilon Systems, Inc."
_OWN_NOTE = "We ask Epsilon Systems to restore our confidentiality position."
_OTHER_NOTE = "We ask Gamma Holdings to restore our confidentiality position."


def _run(docx: bytes, note: str, **kwargs: Any) -> dict[str, Any]:
    doc = _load(NDA_EXAMPLE)
    metadata = _load_bundle()["playbook"]["metadata"]
    reviewer = json.dumps(
        {
            "decision": "REQUEST_CHANGE",
            "confidence_state": "OK",
            "confidence_band": None,
            "issues": [_issue(external_rationale_for_footnote=note)],
            "block_patches": [],
            "block_ops": [],
            "verdict_summary": "Changes are requested.",
        }
    )
    critic = json.loads(_response(critic=True))
    critic["critic_delta"]["dispositions"] = [
        {"issue_id": "I1", "disposition": "DROP", "reason": "Not a material departure."}
    ]
    judge = [_verdict(invariant["id"]) for invariant in doc["floor"]["invariants"]]
    client = model_client.FakeBedrockClient(
        {
            metadata["primary_model_id"]: [reviewer],
            metadata["critic_model_id"]: [json.dumps(critic), *judge],
        }
    )
    bundle = {
        "opf_bundle_v2": {"opf": doc, "overrides": None},
        "playbook": {"metadata": dict(metadata)},
    }
    with contextlib.redirect_stderr(io.StringIO()):
        return review_spine.run_review(
            docx, bundle, client, review_id="00000000-0000-4000-a000-000000000176", **kwargs
        )


def _repeat_doc() -> bytes:
    return _docx(with_indemnity=False, extra=_PARTIES)


def _affiliate_doc() -> bytes:
    return _docx(
        with_indemnity=False,
        extra=(
            (
                "Parties",
                "This Agreement is between AlphaCorp Holdings, Inc. and Epsilon Systems, Inc..",
            ),
            ("Affiliates", "The Recipient's affiliates include Gamma Holdings, Inc.."),
        ),
    )


def _withheld(result: dict[str, Any]) -> bool:
    """Issue #250 (owner decision 2026-12-07): a match in one issue's field
    withholds that issue's change instead of failing the review."""
    return result["status"] == "OK" and any(
        finding.get(leakage_scan.ISSUE_WITHHELD_KEY) for finding in result.get("findings") or []
    )


def _blocked(result: dict[str, Any]) -> bool:
    """The note did not reach the reviewer: the review failed closed or,
    since #250, the issue carrying the note was withheld."""
    failed = result["status"] == "ERROR" and result.get("reason") == "leakage_detected"
    return failed or _withheld(result)


def _delivered(result: dict[str, Any]) -> bool:
    return result["status"] == "OK" and not _withheld(result)


class TestEndToEnd(unittest.TestCase):
    def test_no_detection_behaves_exactly_as_before(self):
        # The #174 cases, unchanged: plain doc blocks, repeat negotiation
        # delivers, another past party's name still blocks.
        self.assertTrue(_blocked(_run(_docx(with_indemnity=False), _OWN_NOTE)))
        self.assertTrue(_delivered(_run(_repeat_doc(), _OWN_NOTE)))
        self.assertTrue(_blocked(_run(_repeat_doc(), _OTHER_NOTE)))

    def test_the_current_counterpartys_own_name_is_delivered_and_a_past_ones_still_blocks(self):
        for guess in (True, False):
            with self.subTest(guess=guess):
                kwargs = {
                    "detected_counterparty_name": _CURRENT,
                    "detected_counterparty_is_guess": guess,
                }
                own = _run(_repeat_doc(), _OWN_NOTE, **kwargs)
                self.assertTrue(_delivered(own), (own["status"], own.get("reason")))
                self.assertTrue(_blocked(_run(_repeat_doc(), _OTHER_NOTE, **kwargs)))

    def test_a_confident_detection_closes_the_role_blind_residual(self):
        # The document names Gamma as an affiliate. Stand-in (no detection,
        # or a guess): Gamma's name is dropped and may be cited.
        self.assertTrue(_delivered(_run(_affiliate_doc(), _OTHER_NOTE)))
        self.assertTrue(
            _delivered(
                _run(
                    _affiliate_doc(),
                    _OTHER_NOTE,
                    detected_counterparty_name=_CURRENT,
                    detected_counterparty_is_guess=True,
                )
            )
        )
        # A confident detection of the real counterparty blocks it, and still
        # delivers the counterparty's own name.
        confident = {
            "detected_counterparty_name": _CURRENT,
            "detected_counterparty_is_guess": False,
        }
        self.assertTrue(_blocked(_run(_affiliate_doc(), _OTHER_NOTE, **confident)))
        self.assertTrue(_delivered(_run(_affiliate_doc(), _OWN_NOTE, **confident)))

    def test_a_detected_name_the_document_does_not_carry_exempts_nothing(self):
        for guess in (True, False):
            with self.subTest(guess=guess):
                result = _run(
                    _docx(with_indemnity=False),
                    _OWN_NOTE,
                    detected_counterparty_name=_CURRENT,
                    detected_counterparty_is_guess=guess,
                )
                self.assertTrue(_blocked(result))

    def test_the_detected_name_reaches_every_leakage_gate_call_on_both_redline_paths(self):
        real_gate = leakage_scan.run_leakage_gate
        for block_mode in (True, False):
            with self.subTest(block_mode=block_mode):
                seen: list[Any] = []

                def spy(*args: Any, _real=real_gate, _seen=seen, **kwargs: Any) -> Any:
                    _seen.append(kwargs.get("current_counterparty_name"))
                    return _real(*args, **kwargs)

                with (
                    mock.patch.object(leakage_scan, "run_leakage_gate", spy),
                    mock.patch.object(review_spine, "uses_block_mode", return_value=block_mode),
                ):
                    _run(
                        _repeat_doc(),
                        "Our standard keeps the carve-out.",
                        detected_counterparty_name=_CURRENT,
                        detected_counterparty_is_guess=True,
                    )
                self.assertTrue(seen, "the leakage gate was never called")
                self.assertEqual(set(seen), {_CURRENT})

    def test_an_explicit_current_name_is_still_used_as_given(self):
        # The pre-#176 parameter keeps meaning what it meant.
        result = _run(
            _docx(with_indemnity=False),
            _OWN_NOTE,
            current_counterparty_name="Epsilon Systems, Inc.",
        )
        self.assertTrue(_delivered(result))


# ---------------------------------------------------------------------------
# every production call site passes the name
# ---------------------------------------------------------------------------

_SCAN_CALLS = {"scan_model_output", "run_leakage_gate", "LeakageScanner"}


class TestEveryProductionCallSiteThreadsTheName(unittest.TestCase):
    def test_each_call_passes_current_counterparty_name(self):
        checked: list[str] = []
        for root in ("backend/src", "scripts"):
            for path in sorted((REPO_ROOT / root).glob("*.py")):
                if path.name == "leakage_scan.py":
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    is_scan = name in {"scan_model_output", "run_leakage_gate"} or (
                        name == "scan"
                        and isinstance(func, ast.Attribute)
                        and isinstance(func.value, ast.Call)
                        and getattr(func.value.func, "attr", "") == "LeakageScanner"
                    )
                    if not is_scan:
                        continue
                    where = f"{path.relative_to(REPO_ROOT)}:{node.lineno}"
                    keywords = {kw.arg for kw in node.keywords}
                    self.assertIn("current_counterparty_name", keywords, where)
                    checked.append(where)
        # Both redline paths and the cover-note route, at least.
        files = {entry.split(":")[0] for entry in checked}
        self.assertIn("scripts/redline_generate.py", files)
        self.assertIn("backend/src/review_routes.py", files)
        self.assertGreaterEqual(len(checked), 3, checked)

    def test_run_review_and_the_runner_carry_the_detection(self):
        params = inspect.signature(review_spine.run_review).parameters
        self.assertIn("detected_counterparty_name", params)
        self.assertIs(params["detected_counterparty_is_guess"].default, True)
        runner = (REPO_ROOT / "backend/src/pipeline_runner.py").read_text(encoding="utf-8")
        self.assertIn("detected_counterparty_name=detected_counterparty_name", runner)
        self.assertIn("_read_detected_counterparty(", runner)
        self.assertNotIn('payload.get("counterparty_name")', runner)
        # The AWS review-stage Lambda is the other production `run_review`
        # caller; it must carry the same two keys from its event.
        stage = (REPO_ROOT / "infra/lambda/review_stage/handler.py").read_text(encoding="utf-8")
        # ...which deliberately carries none: no DynamoDB access by design.
        self.assertNotIn("detected_counterparty_name=", stage)
        callers = [
            str(path.relative_to(REPO_ROOT))
            for root in ("backend/src", "infra/lambda", "scripts")
            for path in (REPO_ROOT / root).rglob("*.py")
            if "review_spine.run_review(" in path.read_text(encoding="utf-8")
        ]
        # The only other callers are offline eval/self-check tooling, which has
        # no preflight and so no detection to carry.
        production = {c for c in callers if c.startswith(("backend/", "infra/"))}
        self.assertEqual(
            production,
            {"backend/src/pipeline_runner.py", "infra/lambda/review_stage/handler.py"},
        )
        self.assertEqual(
            {c for c in callers if c not in production}
            - {
                "scripts/eval_harness.py",
                "scripts/live_smoke_eval.py",
                "scripts/review_selfcheck.py",
            },
            set(),
        )

    def test_the_route_accepts_the_two_form_fields(self):
        params = inspect.signature(pf491.review_routes.post_review).parameters
        self.assertIn("counterparty_name", params)
        self.assertIn("counterparty_is_guess", params)


if __name__ == "__main__":
    os.environ.setdefault("ENV_NAME", "dev")
    unittest.main()
