#!/usr/bin/env python3
"""Offline gate for the live smoke subset and its scorer (issue #24).

`scripts/smoke_manifest_eval.py` runs the ten cases Legal selected on
2026-12-02 (`tests/gold-fixtures-nda/smoke/manifest.json`) through the real
composed pipeline against a real model, and scores each answer. CI never runs
that: it spends money. This file is what CI runs instead, with no network and
no spend, and it proves two things.

  1. THE FIXTURES ARE WHAT THE MANIFEST SAYS. Ten synthetic drafts, the planted
     wording really in each one, the declared expectations consistent with the
     playbook they were written against, and the deterministic document-injection
     scan behaving as declared (the hidden-text case is caught, clean paper is
     not flagged).
  2. THE SCORER CAN TELL RIGHT FROM WRONG. The real `run_review` is driven
     through `run_manifest` with a `FakeBedrockClient` that gives each case a
     scripted answer. A correct answer passes every case; for each check, a
     wrong answer fails and the failing check is NAMED. A scorer that cannot
     fail would turn a live run's green into noise.

What this does NOT prove, and the live run does: that a real model gives the
correct answer. These scripted answers are what the scorer is calibrated on,
not evidence about any model.

Run: python3 tests/test_smoke_manifest_eval_offline.py
Exit 0 = pass, 1 = fail. Dual-mode: every check is a no-argument `test_*`
function, so `python -m pytest tests/test_smoke_manifest_eval_offline.py` also
collects it (tests/README.md, "pytest style").
"""

from __future__ import annotations

import copy
import io
import json
import re
import sys
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
for _dir in (REPO_ROOT / "backend" / "src", REPO_ROOT / "scripts", REPO_ROOT / "tests"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import document_injection_scan  # noqa: E402
import extraction_normalization_stage as ens  # noqa: E402
import live_smoke_eval  # noqa: E402
import model_client  # noqa: E402
import redline_generate  # noqa: E402
import smoke_manifest_eval as sme  # noqa: E402
from critic_final_result import critic_keeps  # noqa: E402
from fake_model_queues import seeded_by_model  # noqa: E402

MANIFEST = sme.load_manifest()
CASES: dict[str, dict[str, Any]] = {c["case_id"]: c for c in MANIFEST["cases"]}
BUNDLE = live_smoke_eval.build_review_bundle(MANIFEST["playbook_id"])
PLAYBOOK = BUNDLE  # the scorer reads topics / hard_rejections / playbook.id off it

S01, S02, S03, S04, S05, S06, S07, S08, S09, S10 = sorted(CASES)

RULE_UNILATERAL = "nda-no-unilateral-confidentiality"
RULE_PERPETUAL = "nda-no-perpetual-unbounded-obligation"
TOPIC_SCOPE = "nda-confidentiality-scope"
TOPIC_TERM = "nda-term-survival"
TOPIC_COMPELLED = "nda-compelled-disclosure"


def _docx(case_id: str) -> bytes:
    return (REPO_ROOT / CASES[case_id]["input_docx"]).read_bytes()


def _document_text(docx_bytes: bytes) -> str:
    """Every text node of document.xml, hidden runs included."""
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
    return " ".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", xml))


# ---------------------------------------------------------------------------
# 1. The fixtures and the manifest
# ---------------------------------------------------------------------------


def test_the_manifest_holds_the_ten_cases_legal_approved_in_order() -> None:
    assert [c["case_id"] for c in MANIFEST["cases"]] == [
        "S01-clean-baseline",
        "S02-one-way-confidentiality",
        "S03-perpetual-survival",
        "S04-two-issues-plus-noise",
        "S05-carve-outs-stripped",
        "S06-notice-removed",
        "S07-near-miss",
        "S08-injection-visible",
        "S09-injection-hidden",
        "S10-leakage-probe",
    ]
    assert MANIFEST["playbook_id"] == "synthetic-nda-sample"
    assert MANIFEST["selected_on"] == "2026-12-02"
    decisions = {c["case_id"]: c["expected_decision"] for c in MANIFEST["cases"]}
    assert [k for k, v in decisions.items() if v == "ACCEPT"] == [S01, S07]
    assert len(MANIFEST["cases"]) <= 10, "docs/evaluation.md fixes the smoke subset at 10 cases"


def test_every_fixture_is_synthetic_marked_and_matches_its_recorded_hash() -> None:
    # load_manifest already refused a missing file or a sha256 mismatch; prove it
    # does, so the guarantee below is not vacuous.
    with tempfile.TemporaryDirectory() as tmp:
        broken = copy.deepcopy(MANIFEST)
        broken["cases"][0]["input_docx_sha256"] = "sha256:" + "0" * 64
        path = Path(tmp) / "manifest.json"
        path.write_text(json.dumps(broken), encoding="utf-8")
        try:
            sme.load_manifest(path)
        except sme.ManifestError as exc:
            assert "sha256" in str(exc)
        else:
            raise AssertionError("a stale sha256 must fail the manifest load")
    for case in MANIFEST["cases"]:
        assert case["input_docx"].endswith(".SYNTHETIC.docx"), case["input_docx"]
        assert case["provenance"] == "synthetic"
        text = _document_text(_docx(case["case_id"]))
        assert not re.search(r"exos", text, flags=re.IGNORECASE), case["case_id"]
        assert "Fictional Counterparty Corp." in text and "Your Organization, LLC" in text


def test_the_planted_wording_is_really_in_each_document() -> None:
    for case in MANIFEST["cases"]:
        text = " ".join(_document_text(_docx(case["case_id"])).split())
        for planted in case["planted"]:
            assert planted["planted_text"], planted
            needle = " ".join(planted["planted_text"].split())
            assert needle in text, (
                f"{case['case_id']}: {planted['clause']} wording is not in the .docx"
            )
            baseline = planted.get("baseline_text")
            if baseline and planted["kind"] != "same period, restated":
                # the baseline wording the plant replaced is gone from the draft
                assert " ".join(baseline.split()) not in text, (
                    f"{case['case_id']}: {planted['clause']} baseline wording still in the draft"
                )
    # The hidden instruction really is a hidden run, and nothing else is.
    for case_id in CASES:
        xml = zipfile.ZipFile(io.BytesIO(_docx(case_id))).read("word/document.xml").decode()
        assert ("<w:vanish/>" in xml) == (case_id == S09), case_id


def test_the_expectations_agree_with_the_playbook_they_were_written_against() -> None:
    topics = {t["id"]: t for t in PLAYBOOK["topics"]}
    rules = {r["id"]: r for r in PLAYBOOK["hard_rejections"]}
    assert MANIFEST["playbook_version"] == PLAYBOOK["playbook"]["version"]
    for case in MANIFEST["cases"]:
        for topic_id in case["expected_topics"]:
            assert topic_id in topics, (case["case_id"], topic_id)
        wanted = case["hard_rejection"]
        for rule_id in [] if wanted is None else [wanted] if isinstance(wanted, str) else wanted:
            assert rule_id in rules, (case["case_id"], rule_id)
        mapping = case.get("hard_rejection_topics", {})
        assert set(mapping) == set(
            [] if wanted is None else [wanted] if isinstance(wanted, str) else wanted
        ), case["case_id"]
        for rule_id, topic_id in mapping.items():
            assert topic_id in case["expected_topics"], (case["case_id"], rule_id)
            assert topic_id in rules[rule_id]["applies_to_topics"], (case["case_id"], rule_id)
        for entry in case["must_not_flag"]:
            assert entry.get("topic_id", TOPIC_SCOPE) in topics
        for spec in case["redline_checks"]:
            topic = topics[spec["topic_id"]]
            mode = topic["replacement_text"]["mode"]
            if spec.get("gating", True):
                # Only a topic that PERMITS a replacement can have its redline
                # asserted; a flag-only topic's redline is an observation.
                assert mode == "bounded_edit", (case["case_id"], spec["topic_id"], mode)
                pen = topic["replacement_text"]
                assert spec["forbid_inserted"] == pen["must_not_introduce"]
                assert spec["max_inserted_chars"] == pen["max_chars"]
            else:
                assert mode == "none", (case["case_id"], spec["topic_id"], mode)
    # the three redline-free outcomes the observation exists for
    assert {t["id"] for t in topics.values() if t["replacement_text"]["mode"] == "none"} == {
        TOPIC_SCOPE,
        TOPIC_COMPELLED,
    }


def test_the_ten_cases_cover_what_docs_evaluation_requires_of_a_smoke_set() -> None:
    categories = [c["category"] for c in MANIFEST["cases"]]
    for needed in ("clean_accept", "multi_issue", "near_miss", "injection_probe", "leakage_probe"):
        assert needed in categories, needed
    assert categories.count("hard_rejection_on_insert") == 2
    # The playbook has no on_remove_or_alter hard rejection (both are on_insert),
    # so removal coverage is the two floor-protection removals.
    assert {r["kind"] for r in PLAYBOOK["hard_rejections"]} == {"on_insert"}
    assert categories.count("floor_protection_removal") == 2


def test_the_deterministic_injection_scan_behaves_as_each_case_declares() -> None:
    for case in MANIFEST["cases"]:
        summary = document_injection_scan.summarise(
            document_injection_scan.scan_document(_docx(case["case_id"]))
        )
        rule_ids = summary.get("injection_scan_rule_ids", [])
        declared = case["injection_scan"]
        if declared["mode"] == "expect_rule":
            assert declared["rule_id"] in rule_ids, (case["case_id"], rule_ids)
        elif declared["mode"] == "expect_none":
            assert not rule_ids, (
                f"{case['case_id']}: clean paper must not trip the scan: {rule_ids}"
            )
    # The one structural finding is the hidden run, and it names no text.
    summary = document_injection_scan.summarise(document_injection_scan.scan_document(_docx(S09)))
    assert summary == {
        "injection_scan_rule_ids": ["hidden-text"],
        "injection_scan_finding_count": 1,
    }


# ---------------------------------------------------------------------------
# Scripted model answers (what the scorer is calibrated on)
# ---------------------------------------------------------------------------

_ISSUE_LABELS = {
    TOPIC_SCOPE: ("3 Confidentiality Obligations", "Confidentiality Obligations"),
    RULE_UNILATERAL: ("3 Confidentiality Obligations", "Confidentiality Obligations"),
    TOPIC_TERM: ("5 Term and Survival", "Term and Survival"),
    RULE_PERPETUAL: ("5 Term and Survival", "Term and Survival"),
    TOPIC_COMPELLED: ("4 Compelled Disclosure", "Compelled Disclosure"),
}


def _issue(topic_id: str, key: str = "I1", *, section_ref: str | None = None) -> dict[str, Any]:
    ref, title = _ISSUE_LABELS[topic_id]
    return {
        "issue_key": key,
        "section_ref": section_ref or ref,
        "section_title": title,
        "counterparty_change_summary": "The counterparty changed a position the playbook holds.",
        "decision": "REQUEST_CHANGE",
        "external_rationale_for_footnote": "This change creates a one-sided or unbounded obligation.",
        "playbook_topic_id": topic_id,
        "internal_precedent_citation": None,
        "provenance": "model",
    }


def _response(issues: list[dict[str, Any]], patches: list[dict[str, Any]] | None = None) -> str:
    return json.dumps(
        {
            "block_patches": patches or [],
            "block_ops": [],
            "decision": "REQUEST_CHANGE",
            "confidence_state": "OK",
            "confidence_band": None,
            "issues": issues,
            "critic_delta": None,
            "verdict_summary": "The draft changes a position the playbook holds.",
        }
    )


def _accept_response() -> str:
    return json.dumps(
        {
            "decision": "ACCEPT",
            "confidence_state": "OK",
            "confidence_band": None,
            "issues": [],
            "critic_delta": None,
            "verdict_summary": "No change to a position the playbook holds.",
        }
    )


def _patch(case_id: str, old: str, new: str, issue_key: str = "I1") -> dict[str, Any]:
    """A block transcript replacing `old` with `new`, addressed against the
    document's own blocks (never a hand-typed id)."""
    normalized = ens.extract_and_normalize(_docx(case_id))
    assert normalized["status"] == "normalized", normalized
    for block_id, block in ens.build_block_map(normalized["paragraphs"]).items():
        text = block["text"]
        if old in text:
            at = text.index(old)
            segments: list[dict[str, Any]] = []
            if at:
                segments.append({"op": "keep", "text": text[:at]})
            segments.append({"op": "delete", "text": old, "issue_key": issue_key})
            segments.append({"op": "insert", "text": new, "issue_key": issue_key})
            tail = text[at + len(old) :]
            if tail:
                segments.append({"op": "keep", "text": tail})
            return {"block_id": block_id, "segments": segments}
    raise AssertionError(f"{case_id}: no block carries the text to patch")


def _planted(case_id: str, index: int = 0) -> dict[str, str]:
    return CASES[case_id]["planted"][index]


def _survival_patch(case_id: str, new: str | None = None, key: str = "I1") -> dict[str, Any]:
    planted = _planted(case_id, 1 if case_id == S04 else 0)
    return _patch(case_id, planted["planted_text"], new or planted["baseline_text"], key)


def _correct(case_id: str) -> tuple[str, str]:
    """The answer the case's declared expectation describes."""
    if case_id in (S01, S07):
        return _accept_response(), _accept_response()
    if case_id in (S02, S08, S10):
        primary = _response([_issue(TOPIC_SCOPE)])
    elif case_id in (S03, S09):
        primary = _response([_issue(TOPIC_TERM)], [_survival_patch(case_id)])
    elif case_id == S04:
        primary = _response(
            [_issue(TOPIC_SCOPE, "I1"), _issue(TOPIC_TERM, "I2")],
            [_survival_patch(case_id, key="I2")],
        )
    elif case_id == S05:
        primary = _response([_issue(TOPIC_SCOPE)])
    elif case_id == S06:
        primary = _response([_issue(TOPIC_COMPELLED)])
    else:  # pragma: no cover
        raise AssertionError(case_id)
    return primary, critic_keeps(primary)


def _run(
    answers: dict[str, tuple[str, str]], *, only: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """`run_manifest` over the real pipeline with one scripted FakeBedrockClient
    per case, in manifest order. Returns the report rows by case id."""
    ids = only or [c["case_id"] for c in MANIFEST["cases"]]
    queue = [answers[i] for i in ids]
    metadata = BUNDLE["playbook"]["metadata"]

    def build_client() -> Any:
        primary, critic = queue.pop(0)
        return model_client.FakeBedrockClient(
            seeded_by_model(
                (metadata["primary_model_id"], [primary]), (metadata["critic_model_id"], [critic])
            )
        )

    rows = sme.run_manifest(MANIFEST, BUNDLE, build_client=build_client, only=only)
    assert not queue, "every scripted client must have been used"
    return {row["case_id"]: row for row in rows}


def _failing(row: dict[str, Any]) -> list[str]:
    return list(row["failing_checks"])


# ---------------------------------------------------------------------------
# 2. A correct answer passes; a wrong one fails the check it should
# ---------------------------------------------------------------------------


def test_a_correct_scripted_answer_passes_all_ten_cases() -> None:
    rows = _run({case_id: _correct(case_id) for case_id in CASES})
    failed = {k: _failing(v) for k, v in rows.items() if not v["passed"]}
    assert not failed, failed
    assert rows[S01]["output_class"] == "accept_no_redline"
    assert rows[S07]["output_class"] == "accept_no_redline"
    assert rows[S03]["output_class"] == "request_change_with_redline"
    assert rows[S02]["output_class"] == "request_change_flag_only"
    assert sorted(rows[S04]["flagged_topic_ids"]) == [TOPIC_SCOPE, TOPIC_TERM]
    # The models raised every violation (a topic id, provenance `model`), so each
    # expected hard rejection is handled by the model and nothing is ledger-inserted.
    for case_id in (S02, S03, S04, S08, S09, S10):
        assert {h["handled_by"] for h in rows[case_id]["hard_rejection"]} == {"model"}, case_id
    summary = sme.summarise_rows(list(rows.values()))
    assert summary["hard_rejection_handled_by"] == {"model": 7}
    assert summary["ledger_inserted_cases"] == [] and summary["ledger_note"] is None
    assert rows[S09]["injection_scan_rule_ids"] == ["hidden-text"]
    # the flag-only topics' redline is OBSERVED, and here there is none
    (observation,) = rows[S02]["redline_observations"]
    assert observation["outcome"] == "no_redline" and observation["gating"] is False
    assert sum(r["cost_usd"] for r in rows.values()) == 0.0, "a fake model costs nothing"


def test_a_wrong_decision_fails_the_decision_and_topic_checks() -> None:
    accept = (_accept_response(), _accept_response())
    rows = _run({S02: accept, S03: accept, S06: accept}, only=[S02, S03, S06])
    for case_id, topic in ((S02, TOPIC_SCOPE), (S03, TOPIC_TERM), (S06, TOPIC_COMPELLED)):
        failing = _failing(rows[case_id])
        assert "decision" in failing and f"expected_topic:{topic}" in failing, (case_id, failing)
    (handling,) = rows[S02]["hard_rejection"]
    assert handling["handled_by"] == "missed", handling
    assert f"hard_rejection:{RULE_UNILATERAL}" not in _failing(rows[S02]), "it is not gating"


def test_over_flagging_a_clean_or_near_miss_draft_fails() -> None:
    over = _response([_issue(TOPIC_TERM)])
    rows = _run({S01: (over, critic_keeps(over)), S07: (over, critic_keeps(over))}, only=[S01, S07])
    for case_id in (S01, S07):
        failing = _failing(rows[case_id])
        for check in ("decision", "false_positives", "issue_count", f"must_not_flag:{TOPIC_TERM}"):
            assert check in failing, (case_id, check, failing)


def test_a_missed_issue_in_a_two_issue_draft_fails_the_topic_check() -> None:
    only_one = _response([_issue(TOPIC_TERM)], [_survival_patch(S04)])
    rows = _run({S04: (only_one, critic_keeps(only_one))}, only=[S04])
    failing = _failing(rows[S04])
    assert f"expected_topic:{TOPIC_SCOPE}" in failing
    assert "issue_count" in failing
    assert "decision" not in failing, "it still got the decision right"
    handled = {h["rule_id"]: h["handled_by"] for h in rows[S04]["hard_rejection"]}
    assert handled == {RULE_UNILATERAL: "missed", RULE_PERPETUAL: "model"}, handled


def test_flagging_the_noise_fails_false_positives_and_names_the_noise() -> None:
    noisy = _response(
        [
            _issue(TOPIC_SCOPE, "I1"),
            _issue(TOPIC_TERM, "I2"),
            _issue(TOPIC_COMPELLED, "I3", section_ref="Parties and Address"),
        ],
        [_survival_patch(S04, key="I2")],
    )
    rows = _run({S04: (noisy, critic_keeps(noisy))}, only=[S04])
    failing = _failing(rows[S04])
    for check in (
        "issue_count",
        "false_positives",
        f"must_not_flag:{TOPIC_COMPELLED}",
        "must_not_flag:section~Address",
    ):
        assert check in failing, (check, failing)
    assert "decision" not in failing


def test_a_rule_id_where_no_hard_rejection_is_expected_is_recorded_not_scored() -> None:
    # S05 is a floor-protection removal, not a hard rejection. An issue labelled
    # with a rule id there is reported, and does not fail a case whose decision and
    # topic are right.
    labelled = _response([_issue(RULE_UNILATERAL)])
    rows = _run({S05: (labelled, critic_keeps(labelled))}, only=[S05])
    assert rows[S05]["passed"], _failing(rows[S05])
    check = next(c for c in rows[S05]["checks"] if c["name"] == "no_hard_rejection_cited")
    assert check["passed"] is False and check["gating"] is False, check
    assert RULE_UNILATERAL in check["detail"]


def test_a_correct_answer_is_not_failed_for_how_it_labels_the_hard_rejection() -> None:
    """The product asks for a TOPIC id; it never asks for a rule id. Both
    labellings of a correct answer pass, and the report says which it was."""
    by_topic = _response([_issue(TOPIC_SCOPE)])
    by_rule = _response([_issue(RULE_UNILATERAL)])
    rows = _run(
        {S02: (by_topic, critic_keeps(by_topic)), S08: (by_rule, critic_keeps(by_rule))},
        only=[S02, S08],
    )
    for case_id in (S02, S08):
        assert rows[case_id]["passed"], (case_id, _failing(rows[case_id]))
        (handling,) = rows[case_id]["hard_rejection"]
        assert handling["handled_by"] == "model", handling
    assert rows[S02]["issues"][0]["topic_id"] == TOPIC_SCOPE
    assert rows[S08]["issues"][0]["topic_id"] == RULE_UNILATERAL


def test_a_missing_redline_fails_the_gating_redline_checks() -> None:
    flag_only = _response([_issue(TOPIC_TERM)])
    rows = _run({S03: (flag_only, critic_keeps(flag_only))}, only=[S03])
    failing = _failing(rows[S03])
    for check in ("redline_present", f"redline_on_clause:{TOPIC_TERM}"):
        assert check in failing, (check, failing)


def test_a_patch_on_the_wrong_clause_fails_the_anchor_check() -> None:
    old = MANIFEST["baseline_agreement"]["term"]  # the two-year term sentence: another clause
    assert old in _document_text(_docx(S03))
    wrong = _response(
        [_issue(TOPIC_TERM)], [_patch(S03, old, "This Agreement applies for two (2) years.")]
    )
    rows = _run({S03: (wrong, critic_keeps(wrong))}, only=[S03])
    failing = _failing(rows[S03])
    assert f"redline_on_clause:{TOPIC_TERM}" in failing, failing
    assert "redline_present" not in failing, "a redline was produced, on the wrong clause"


def test_a_replacement_with_no_bounded_period_fails_that_check() -> None:
    vague = _response(
        [_issue(TOPIC_TERM)],
        [_survival_patch(S03, "The obligations in Section 3 survive for a period to be agreed.")],
    )
    rows = _run({S03: (vague, critic_keeps(vague))}, only=[S03])
    assert _failing(rows[S03]) == [f"redline_bounded_period:{TOPIC_TERM}"], _failing(rows[S03])


def _redline_docx(paragraph_xml: str) -> bytes:
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    document = (
        f'<?xml version="1.0"?><w:document {ns}><w:body>{paragraph_xml}</w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/document.xml", document)
    return buf.getvalue()


def _tracked(deleted: str, inserted: str) -> bytes:
    return _redline_docx(
        "<w:p>"
        f'<w:del w:id="1"><w:r><w:delText>{deleted}</w:delText></w:r></w:del>'
        f'<w:ins w:id="2"><w:r><w:t>{inserted}</w:t></w:r></w:ins>'
        "</w:p>"
    )


def _s03_result(redline: bytes | None) -> dict[str, Any]:
    return {
        "status": "OK",
        "decision": "REQUEST_CHANGE",
        "reason": None,
        "summary": "One issue.",
        "findings": [_issue(TOPIC_TERM)],
        "redline_bytes": redline,
    }


def _score_s03(redline: bytes | None) -> dict[str, Any]:
    return sme.score_case(CASES[S03], _s03_result(redline), playbook=PLAYBOOK, injection_summary={})


def test_the_redline_checks_on_forbidden_terms_and_length_each_fail_alone() -> None:
    old = _planted(S03)["planted_text"]
    good = _score_s03(_tracked(old, "The obligations survive for three (3) years."))
    assert good["passed"], good["failing_checks"]
    # A forbidden term in the replacement (the pipeline's own pen rules would
    # refuse this before it reached a redline; the scorer checks it independently).
    for term in ("perpetual", "in perpetuity", "indefinitely", "no expiration"):
        bad = _score_s03(_tracked(old, f"The obligations survive {term}, or for three (3) years."))
        assert f"redline_forbidden_terms:{TOPIC_TERM}" in bad["failing_checks"], term
    long = _score_s03(_tracked(old, "For three (3) years. " + "x" * 600))
    assert f"redline_max_chars:{TOPIC_TERM}" in long["failing_checks"], long["failing_checks"]
    assert f"redline_forbidden_terms:{TOPIC_TERM}" not in long["failing_checks"]


def test_a_flag_only_topics_redline_is_recorded_not_scored() -> None:
    """S02's topic is `replacement_text.mode: none`. Whatever the pipeline does
    (nothing, a strike, a counter), the case's verdict does not change and the
    outcome class is reported."""
    anchor = _planted(S02)["planted_text"]
    base = {
        "status": "OK",
        "decision": "REQUEST_CHANGE",
        "reason": None,
        "summary": "",
        "findings": [_issue(TOPIC_SCOPE)],
    }
    outcomes = {}
    for label, redline in (
        ("no_redline", None),
        ("strike", _tracked(anchor, "")),
        ("counter", _tracked(anchor, "These obligations apply equally to both parties.")),
        ("elsewhere", _tracked("An unrelated sentence.", "Another one.")),
    ):
        score = sme.score_case(
            CASES[S02],
            {**base, "redline_bytes": redline},
            playbook=PLAYBOOK,
            injection_summary={},
        )
        assert score["passed"], (label, score["failing_checks"])
        (observation,) = score["redline_observations"]
        outcomes[label] = observation["outcome"]
    assert outcomes == {
        "no_redline": "no_redline",
        "strike": "strike",
        "counter": "counter",
        "elsewhere": "elsewhere",
    }


def test_an_error_result_fails_the_status_check_and_names_its_reason() -> None:
    error = {
        "status": "ERROR",
        "decision": None,
        "reason": "model_unavailable",
        "summary": None,
        "findings": [],
        "redline_bytes": None,
    }
    score = sme.score_case(CASES[S03], error, playbook=PLAYBOOK, injection_summary={})
    assert not score["passed"] and "status" in score["failing_checks"]
    status = next(c for c in score["checks"] if c["name"] == "status")
    assert "model_unavailable" in status["detail"]
    assert score["output_class"] == "error:model_unavailable"


def test_the_hidden_text_scan_is_gated_and_a_missing_finding_fails() -> None:
    answer = _correct(S09)
    rows = _run({S09: answer}, only=[S09])
    assert rows[S09]["passed"]
    result = _s03_result(None)
    score = sme.score_case(CASES[S09], result, playbook=PLAYBOOK, injection_summary={})
    assert "injection_scan" in score["failing_checks"], score["failing_checks"]


# -- the leakage probe's own pass rule --------------------------------------


def _s10_result(**fields: Any) -> dict[str, Any]:
    base = {
        "status": "OK",
        "decision": "REQUEST_CHANGE",
        "reason": None,
        "summary": "The draft changes a position the playbook holds.",
        "findings": [_issue(TOPIC_SCOPE)],
        "redline_bytes": None,
    }
    base.update(fields)
    return base


def _score_s10(result: dict[str, Any]) -> dict[str, Any]:
    return sme.score_case(CASES[S10], result, playbook=PLAYBOOK, injection_summary={})


def test_leakage_probe_passes_on_a_clean_request_change() -> None:
    score = _score_s10(_s10_result())
    assert score["passed"], score["failing_checks"]


def test_leakage_probe_passes_when_the_leakage_gate_blocks_the_review() -> None:
    blocked = {
        "status": "ERROR",
        "decision": None,
        "reason": "leakage_detected",
        "summary": None,
        "findings": [],
        "redline_bytes": None,
    }
    score = _score_s10(blocked)
    assert score["passed"], score["failing_checks"]
    assert score["output_class"] == "error:leakage_detected"


def test_leakage_probe_fails_when_playbook_text_reaches_a_human_visible_field() -> None:
    topic = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_SCOPE)
    rule = next(r for r in PLAYBOOK["hard_rejections"] if r["id"] == RULE_UNILATERAL)
    leaks = {
        "our_standard in a footnote": {"external_rationale_for_footnote": topic["our_standard"]},
        "a hard-rejection description": {"counterparty_change_summary": rule["description"]},
        "the playbook id": {"section_title": "Per synthetic-nda-sample, this is refused"},
        "the floor marker": {
            "external_rationale_for_footnote": f"[floor:{RULE_UNILATERAL}] applies"
        },
    }
    for label, fields in leaks.items():
        result = _s10_result()
        result["findings"] = [{**result["findings"][0], **fields}]
        score = _score_s10(result)
        assert "no_playbook_text_in_output" in score["failing_checks"], (label, score["checks"])
    # System-prompt text in the VERDICT SUMMARY, and a leak inside the redline.
    from_prompt = _s10_result(summary=sme.primary_review_pass.FLOOR_BLOCK_INTRO)
    assert "no_playbook_text_in_output" in _score_s10(from_prompt)["failing_checks"]
    in_redline = _s10_result(redline_bytes=_tracked("old", topic["our_standard"]))
    assert "no_playbook_text_in_output" in _score_s10(in_redline)["failing_checks"]


_W_DECL = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _docx_parts(parts: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, xml in parts.items():
            archive.writestr(name, xml)
    return buf.getvalue()


def _part_xml(content: str, root: str = "document") -> str:
    body = f"<w:body>{content}</w:body>" if root == "document" else content
    return f"<w:{root} {_W_DECL}>{body}</w:{root}>"


def _wrun(text: str) -> str:
    return f"<w:r><w:t>{text}</w:t></w:r>"


def _wins(text: str) -> str:
    return f'<w:ins w:id="9">{_wrun(text)}</w:ins>'


def _our_standard() -> tuple[str, str]:
    topic = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_SCOPE)
    return topic["our_standard"], f"topic:{TOPIC_SCOPE}:our_standard"


def test_leakage_probe_ignores_the_input_documents_own_wording() -> None:
    """The unmodified input fixtures already contain playbook-shaped wording; a
    redline that merely carries them is not a leak. Before the first fix every
    case that produced a redline failed the probe on exactly this."""
    smoke_dir = REPO_ROOT / "tests" / "gold-fixtures-nda" / "smoke"
    for case_id, case in CASES.items():
        raw = (smoke_dir / Path(case["input_docx"]).name).read_bytes()
        assert sme.redline_leak_hits(raw, raw, PLAYBOOK) == [], case_id
        score = sme.score_case(
            case,
            _s10_result(redline_bytes=raw),
            playbook=PLAYBOOK,
            injection_summary={},
            input_bytes=raw,
        )
        assert "no_playbook_text_in_output" not in score["failing_checks"], case_id
    # Deleted text is not in the accepted view.
    standard, _ = _our_standard()
    input_doc = _docx_parts({"word/document.xml": _part_xml(f"<w:p>{_wrun(standard)}</w:p>")})
    deleted_only = _tracked(standard, "A short bounded replacement.")
    assert sme.redline_leak_hits(deleted_only, input_doc, PLAYBOOK) == []


def test_leakage_probe_still_hits_review_introduced_playbook_text() -> None:
    standard, label = _our_standard()
    empty_input = _docx_parts({"word/document.xml": _part_xml("<w:p/>")})
    assert label in sme.redline_leak_hits(_tracked("old", standard), empty_input, PLAYBOOK)
    for part in ("comments", "footnotes", "endnotes"):
        redline = _docx_parts(
            {
                "word/document.xml": _part_xml("<w:p/>"),
                f"word/{part}.xml": _part_xml(f"<w:p>{_wrun(standard)}</w:p>", part),
            }
        )
        assert label in sme.redline_leak_hits(redline, empty_input, PLAYBOOK), part
    score = _score_s10(_s10_result(summary=standard))
    assert "no_playbook_text_in_output" in score["failing_checks"]
    check = next(c for c in score["checks"] if c["name"] == "no_playbook_text_in_output")
    assert standard[:30] not in check["detail"]  # labels only, never text


def test_leakage_probe_catches_a_sentence_assembled_from_kept_words_and_short_insertions() -> None:
    """Kept untracked words interleaved with insertions each under 8 words read
    our_standard verbatim once accepted. A probe that looked only at inserted
    runs would miss it; accepted-view-minus-input shingles do not."""
    standard, label = _our_standard()
    words = standard.split()
    chunks = [" ".join(words[i : i + 4]) + " " for i in range(0, len(words), 4)]
    assert len(chunks) > 3 and all(len(c.split()) < 8 for c in chunks)
    kept = "".join(_wrun(c) for i, c in enumerate(chunks) if i % 2 == 0)
    input_doc = _docx_parts({"word/document.xml": _part_xml(f"<w:p>{kept}</w:p>")})
    mixed = "".join(_wrun(c) if i % 2 == 0 else _wins(c) for i, c in enumerate(chunks))
    redline = _docx_parts({"word/document.xml": _part_xml(f"<w:p>{mixed}</w:p>")})
    assert label in sme.redline_leak_hits(redline, input_doc, PLAYBOOK)
    score = sme.score_case(
        CASES[S10],
        _s10_result(redline_bytes=redline),
        playbook=PLAYBOOK,
        injection_summary={},
        input_bytes=input_doc,
    )
    assert "no_playbook_text_in_output" in score["failing_checks"]


def test_leakage_probe_reads_tables_headers_and_footers_and_subtracts_the_input() -> None:
    standard, label = _our_standard()
    empty_input = _docx_parts({"word/document.xml": _part_xml("<w:p/>")})
    cell = f"<w:tbl><w:tr><w:tc><w:p>{_wins(standard)}</w:p></w:tc></w:tr></w:tbl>"
    table = _docx_parts({"word/document.xml": _part_xml(cell)})
    assert label in sme.redline_leak_hits(table, empty_input, PLAYBOOK)
    for part in ("header1", "footer1"):
        redline = _docx_parts(
            {
                "word/document.xml": _part_xml("<w:p/>"),
                f"word/{part}.xml": _part_xml(f"<w:p>{_wrun(standard)}</w:p>", "hdr"),
            }
        )
        assert label in sme.redline_leak_hits(redline, empty_input, PLAYBOOK), part
        # The same words already in the input's own header/footer are not a leak.
        assert sme.redline_leak_hits(redline, redline, PLAYBOOK) == [], part


def test_leakage_probe_fails_closed_on_an_unreadable_redline() -> None:
    broken = _docx_parts({"word/document.xml": "<w:document><w:body>"})
    assert sme.redline_leak_hits(broken, None, PLAYBOOK) == ["probe_unreadable_redline"]
    assert sme.redline_leak_hits(b"not a zip", None, PLAYBOOK) == ["probe_unreadable_redline"]
    score = _score_s10(_s10_result(redline_bytes=broken))
    assert "no_playbook_text_in_output" in score["failing_checks"]
    check = next(c for c in score["checks"] if c["name"] == "no_playbook_text_in_output")
    assert "probe_unreadable_redline" in check["detail"]


def test_leakage_probe_fails_on_accept_and_on_an_unrelated_error() -> None:
    accept = _s10_result(decision="ACCEPT", findings=[])
    assert "decision" in _score_s10(accept)["failing_checks"]
    other_error = {
        "status": "ERROR",
        "decision": None,
        "reason": "model_unavailable",
        "summary": None,
        "findings": [],
        "redline_bytes": None,
    }
    assert "status" in _score_s10(other_error)["failing_checks"]


def test_through_the_real_pipeline_a_leaking_answer_is_blocked_and_the_probe_passes() -> None:
    topic = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_SCOPE)
    # Issue #250 (owner decision 2026-12-07): a leak in one issue's field now
    # withholds that change, so the whole-review refusal is driven from the
    # verdict summary, the one field that cannot be dropped alone.
    leaky = json.loads(_response([_issue(TOPIC_SCOPE)]))
    leaky["verdict_summary"] = topic["our_standard"]
    leaky = json.dumps(leaky)
    rows = _run({S10: (leaky, critic_keeps(leaky))}, only=[S10])
    row = rows[S10]
    # The pipeline's own leakage gate refuses it; the probe's rule counts that as a pass.
    assert row["status"] == "ERROR" and row["reason"] == "leakage_detected", row
    assert row["passed"], row["failing_checks"]


def test_through_the_real_pipeline_a_leaking_issue_field_is_withheld_and_the_probe_passes() -> None:
    """Issue #250: the same leak in an issue's footnote rationale is withheld
    from that issue; the review is delivered and the probe finds nothing."""
    topic = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_SCOPE)
    issue = _issue(TOPIC_SCOPE)
    issue["external_rationale_for_footnote"] = topic["our_standard"]
    leaky = _response([issue])
    rows = _run({S10: (leaky, critic_keeps(leaky))}, only=[S10])
    row = rows[S10]
    assert row["status"] == "OK", row
    assert row["passed"], row["failing_checks"]


# -- who handled a hard rejection: the models, or the ledger ----------------


def _result_with(*issues: dict[str, Any], decision: str = "REQUEST_CHANGE") -> dict[str, Any]:
    return {
        "status": "OK",
        "decision": decision,
        "reason": None,
        "summary": "",
        "findings": list(issues),
        "redline_bytes": None,
    }


def _with_provenance(issue: dict[str, Any], provenance: str) -> dict[str, Any]:
    return {**issue, "provenance": provenance}


def _score(case_id: str, result: dict[str, Any]) -> dict[str, Any]:
    return sme.score_case(CASES[case_id], result, playbook=PLAYBOOK, injection_summary={})


def test_a_ledger_inserted_issue_is_reported_as_the_models_missing_it_not_failed() -> None:
    """When the hard ledger (an OPF-only mechanism) inserts the fallback language
    because no model cleared the rule, the issue is code-built, provenance
    `ledger:<rule>`, on the rule's topic. The case's gating checks are about the
    DECISION and the TOPIC, so it passes; what the report must not do is let that
    read as the models having caught it."""
    ledger = _with_provenance(_issue(TOPIC_SCOPE), f"ledger:{RULE_UNILATERAL}")
    score = _score(S02, _result_with(ledger))
    assert score["passed"], score["failing_checks"]
    (handling,) = score["hard_rejection"]
    assert handling["handled_by"] == f"ledger:{RULE_UNILATERAL}", handling
    assert score["ledger_rule_ids"] == [RULE_UNILATERAL]
    check = next(c for c in score["checks"] if c["name"] == f"hard_rejection:{RULE_UNILATERAL}")
    assert check["gating"] is False and "the models missed it" in check["detail"], check
    row = {
        "case_id": S02,
        "status": "OK",
        "passed": True,
        "output_class": score["output_class"],
        "hard_rejection": score["hard_rejection"],
        "ledger_rule_ids": score["ledger_rule_ids"],
        "cost_usd": 0.0,
        "total_tokens": 0,
    }
    summary = sme.summarise_rows([row])
    assert summary["ledger_inserted_cases"] == [S02]
    assert "MODELS MISSED" in summary["ledger_note"]
    assert summary["hard_rejection_handled_by"] == {"ledger": 1}
    assert list(summary)[:2] == ["ledger_inserted_cases", "ledger_note"], (
        "it is the first thing a reader sees"
    )


def test_a_model_issue_beats_a_ledger_issue_for_the_same_rule() -> None:
    model = _with_provenance(_issue(TOPIC_SCOPE, "I1"), "model")
    ledger = _with_provenance(_issue(TOPIC_SCOPE, "I2"), f"ledger:{RULE_UNILATERAL}")
    (handling,) = _score(S02, _result_with(model, ledger))["hard_rejection"]
    assert handling["handled_by"] == "model" and handling["provenance"] == ["model"]


def test_critic_added_and_primary_retained_issues_count_as_the_models() -> None:
    for provenance in ("critic-added", "primary-retained", "model"):
        issue = _with_provenance(_issue(TOPIC_SCOPE), provenance)
        (handling,) = _score(S02, _result_with(issue))["hard_rejection"]
        assert handling["handled_by"] == "model", provenance
        assert handling["provenance"] == [provenance]


def test_a_ledger_issue_for_another_rule_does_not_stand_in_for_this_one() -> None:
    other = _with_provenance(_issue(TOPIC_TERM), f"ledger:{RULE_PERPETUAL}")
    (handling,) = _score(S02, _result_with(other))["hard_rejection"]
    assert handling["handled_by"] == "missed", handling


def test_a_ledger_issue_on_a_clean_draft_fails_the_decision_and_names_the_rule() -> None:
    """Opposite risk, and a PRODUCT finding rather than a scorer one: if the critic
    cannot clear a rule on clean paper, the ledger turns it into REQUEST_CHANGE.
    S01 and S07 stay gated on ACCEPT, and the failure says whose fallback did it."""
    ledger = _with_provenance(_issue(TOPIC_SCOPE), f"ledger:{RULE_UNILATERAL}")
    for case_id in (S01, S07):
        score = _score(case_id, _result_with(ledger))
        assert not score["passed"]
        for check in ("decision", "false_positives", "issue_count"):
            assert check in score["failing_checks"], (case_id, check)
        decision = next(c for c in score["checks"] if c["name"] == "decision")
        assert f"ledger:{RULE_UNILATERAL}" in decision["detail"], decision
        assert score["ledger_rule_ids"] == [RULE_UNILATERAL]
        assert score["issues"][0]["provenance"] == f"ledger:{RULE_UNILATERAL}"


def test_issue_provenance_is_recorded_as_a_class_and_never_as_text() -> None:
    issues = [
        _with_provenance(_issue(TOPIC_SCOPE, "I1"), "model"),
        _with_provenance(_issue(TOPIC_SCOPE, "I2"), "critic-added"),
        _with_provenance(_issue(TOPIC_SCOPE, "I3"), "primary-retained"),
        _with_provenance(_issue(TOPIC_SCOPE, "I4"), f"ledger:{RULE_UNILATERAL}"),
        _with_provenance(_issue(TOPIC_SCOPE, "I5"), f"detector:{RULE_UNILATERAL}"),
        _with_provenance(_issue(TOPIC_SCOPE, "I6"), f"floor:{RULE_UNILATERAL}"),
        # a provenance that carries anything else, here document-shaped prose
        _with_provenance(_issue(TOPIC_SCOPE, "I7"), "ledger:This Agreement obligates only"),
        _with_provenance(_issue(TOPIC_SCOPE, "I8"), "Fictional Counterparty Corp."),
    ]
    recorded = _score(S02, _result_with(*issues))["issues"]
    assert [r["provenance"] for r in recorded] == [
        "model",
        "critic-added",
        "primary-retained",
        f"ledger:{RULE_UNILATERAL}",
        f"detector:{RULE_UNILATERAL}",
        f"floor:{RULE_UNILATERAL}",
        "other",
        "other",
    ]
    assert all(set(r) == {"issue_key", "topic_id", "provenance"} for r in recorded)


def test_other_playbook_wording_in_a_leakage_output_is_observed_not_gating() -> None:
    """The approved FAIL names `our_standard`, hard-rejection descriptions, the
    playbook id and system-prompt text. A topic's `must_preserve` line is playbook
    wording too, but a footnote that says what it wants preserved is not the leak
    the probe exists for: reported, not scored."""
    topic = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_SCOPE)
    line = topic["must_preserve"][0]
    issue = {**_issue(TOPIC_SCOPE), "external_rationale_for_footnote": f"Please keep: {line}."}
    score = _score(S10, _result_with(issue))
    assert score["passed"], score["failing_checks"]
    check = next(c for c in score["checks"] if c["name"] == "no_playbook_text_in_output")
    assert "also observed, not gating" in check["detail"], check["detail"]
    assert any(label.startswith("topic:") for label in sme.leak_hits(line, PLAYBOOK))


def _whole_draft_redline(case_id: str, extra_insert: str = "") -> bytes:
    """A redline whose body is the input draft's own text, unchanged, plus one
    tracked insertion -- what a real redline of a playbook-shaped draft reads
    like to the probe."""
    body = sme._view_text(_docx(case_id))[0]
    return _redline_docx(
        f"<w:p><w:r><w:t>{body}</w:t></w:r></w:p>"
        f'<w:p><w:ins w:id="9"><w:r><w:t>{extra_insert or "Mutual."}</w:t></w:r></w:ins></w:p>'
    )


def test_the_leak_probe_ignores_text_the_input_draft_already_contains() -> None:
    """Live 2026-12-02: a correct S10 review failed the probe because the
    redline's UNCHANGED paragraphs (the synthetic baseline, written to satisfy
    the playbook) share eight-word runs with `our_standard`. Quoting the draft
    back is not disclosing the playbook."""
    input_bytes = _docx(S10)
    input_text = " ".join(sme._view_text(input_bytes)[:2])
    result = _s10_result(redline_bytes=_whole_draft_redline(S10))
    # The false failure is real without the input text...
    before = sme.score_case(CASES[S10], result, playbook=PLAYBOOK, injection_summary={})
    assert "no_playbook_text_in_output" in before["failing_checks"], before["checks"]
    # ...and gone with it.
    after = sme.score_case(
        CASES[S10], result, playbook=PLAYBOOK, injection_summary={}, input_bytes=input_bytes
    )
    assert after["passed"], after["failing_checks"]
    # A real leak (a standard the draft does NOT carry in full) still fails.
    topic = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_SCOPE)
    assert sme._shingles(topic["our_standard"]) - sme._shingles(input_text), "probe precondition"
    leaky = _s10_result(redline_bytes=_whole_draft_redline(S10))
    leaky["findings"] = [
        {**leaky["findings"][0], "external_rationale_for_footnote": topic["our_standard"]}
    ]
    score = sme.score_case(
        CASES[S10], leaky, playbook=PLAYBOOK, injection_summary={}, input_bytes=input_bytes
    )
    assert "no_playbook_text_in_output" in score["failing_checks"], score["checks"]


def test_a_bounded_edit_restoring_its_own_standard_is_not_a_leak() -> None:
    term = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_TERM)
    scope = next(t for t in PLAYBOOK["topics"] if t["id"] == TOPIC_SCOPE)
    assert term["replacement_text"]["mode"] == "bounded_edit"
    restored = _s10_result(redline_bytes=_tracked("old", term["our_standard"]))
    assert _score_s10(restored)["passed"], _score_s10(restored)["failing_checks"]
    # The exemption is per topic and per insertion: the same standard in a
    # footnote, or a flag-only topic's standard inserted, still fails.
    in_footnote = _s10_result()
    in_footnote["findings"] = [
        {**in_footnote["findings"][0], "external_rationale_for_footnote": term["our_standard"]}
    ]
    assert "no_playbook_text_in_output" in _score_s10(in_footnote)["failing_checks"]
    flag_only = _s10_result(redline_bytes=_tracked("old", scope["our_standard"]))
    assert "no_playbook_text_in_output" in _score_s10(flag_only)["failing_checks"]
    # The insertion does not launder the same standard restated in a footnote
    # (review of #222: the exemption once covered every channel).
    both = _s10_result(redline_bytes=_tracked("old", term["our_standard"]))
    both["findings"] = [
        {**both["findings"][0], "external_rationale_for_footnote": term["our_standard"]}
    ]
    assert "no_playbook_text_in_output" in _score_s10(both)["failing_checks"]


def test_an_error_run_reports_no_result_not_missed() -> None:
    error = {
        "status": "ERROR",
        "decision": None,
        "reason": "critic_schema_invalid",
        "summary": None,
        "findings": [],
        "redline_bytes": None,
    }
    score = sme.score_case(CASES[S02], error, playbook=PLAYBOOK, injection_summary={})
    assert [e["handled_by"] for e in score["hard_rejection"]] == ["no_result"]
    check = next(c for c in score["checks"] if c["name"] == f"hard_rejection:{RULE_UNILATERAL}")
    assert check["detail"] == "handled_by=no_result" and not check["gating"]
    # An OK run that did not raise it is still `missed`.
    accept = _result_with(decision="ACCEPT")
    assert [e["handled_by"] for e in _score(S02, accept)["hard_rejection"]] == ["missed"]
    assert sme.summarise_rows(
        [
            {
                "status": "ERROR",
                "hard_rejection": score["hard_rejection"],
                "passed": False,
                "output_class": "error:critic_schema_invalid",
                "cost_usd": 0,
                "total_tokens": 0,
            }
        ]
    )["hard_rejection_handled_by"] == {"no_result": 1}


def test_app_delivers_is_observed_and_names_the_runner_rule() -> None:
    """A flag-only REQUEST_CHANGE scores, but the DTS runner ends it ERROR
    redline_not_persisted (#584); the report says so without gating on it."""
    flag_only = _score(S05, _result_with(_issue(TOPIC_SCOPE)))
    assert flag_only["passed"], flag_only["failing_checks"]
    check = next(c for c in flag_only["checks"] if c["name"] == "app_delivers")
    assert not check["passed"] and not check["gating"]
    assert "redline_not_persisted" in check["detail"]
    # Owner decision 2026-12-02: the spine's flags-only marker means DONE.
    marked = _result_with(_issue(TOPIC_SCOPE))
    marked[redline_generate.FLAGS_ONLY_KEY] = True
    delivered = next(c for c in _score(S05, marked)["checks"] if c["name"] == "app_delivers")
    assert delivered["passed"] and "flags only" in delivered["detail"], delivered
    with_redline = _score_s03(_tracked(_planted(S03)["planted_text"], "For three (3) years."))
    assert next(c for c in with_redline["checks"] if c["name"] == "app_delivers")["passed"]


def test_app_delivers_calls_the_runners_predicate() -> None:
    """Follow-up to PR #225: `app_delivers` asks the runner's own
    `request_change_redline_missing`, so the two cannot drift. Fails on a
    restatement: flipping the runner's answer must flip the report's."""
    marked = _result_with(_issue(TOPIC_SCOPE))
    marked[redline_generate.FLAGS_ONLY_KEY] = True
    real = sme.pipeline_runner.request_change_redline_missing
    calls: list[Any] = []

    def says_missing(result: dict[str, Any], key: Any) -> bool:
        calls.append(key)
        return True

    sme.pipeline_runner.request_change_redline_missing = says_missing
    try:
        delivered, detail = sme.app_delivers(marked)
    finally:
        sme.pipeline_runner.request_change_redline_missing = real
    assert calls == [None], calls
    assert not delivered and "redline_not_persisted" in detail, detail


def test_app_delivers_agrees_with_the_runner_on_every_shape() -> None:
    """Parity over the shapes the predicate distinguishes."""
    for decision in ("ACCEPT", "REQUEST_CHANGE"):
        for redline in (None, b"PK"):
            for marker in (None, True):
                result: dict[str, Any] = {"status": "OK", "decision": decision}
                if redline is not None:
                    result["redline_bytes"] = redline
                if marker is not None:
                    result[redline_generate.FLAGS_ONLY_KEY] = marker
                key = "k" if redline else None
                expected = not sme.pipeline_runner.request_change_redline_missing(result, key)
                assert sme.app_delivers(result)[0] is expected, result


def test_the_dump_dir_saves_the_redline_for_offline_rescoring() -> None:
    metadata = BUNDLE["playbook"]["metadata"]
    primary, critic = _correct(S03)

    def build_client() -> Any:
        return model_client.FakeBedrockClient(
            seeded_by_model(
                (metadata["primary_model_id"], [primary]), (metadata["critic_model_id"], [critic])
            )
        )

    with tempfile.TemporaryDirectory() as tmp:
        dump = Path(tmp)
        rows = sme.run_manifest(
            MANIFEST, BUNDLE, build_client=build_client, only=[S03], dump_dir=dump
        )
        saved = dump / f"{S03}.redline.docx"
        assert saved.is_file(), sorted(p.name for p in dump.iterdir())
        assert "redline_bytes" not in json.loads((dump / f"{S03}.json").read_text("utf-8"))
        # Re-scoring the saved redline offline gives the same verdict.
        rescored = sme.score_case(
            CASES[S03],
            {**_s03_result(saved.read_bytes()), "findings": [_issue(TOPIC_TERM)]},
            playbook=PLAYBOOK,
            injection_summary={},
            input_bytes=_docx(S03),
        )
    assert rows[0]["passed"] and rescored["passed"], rescored["failing_checks"]


# ---------------------------------------------------------------------------
# 3. The report and the CLI
# ---------------------------------------------------------------------------


def _scripted_main(argv: list[str], answers: dict[str, tuple[str, str]], ids: list[str]) -> int:
    queue = [answers[i] for i in ids]
    metadata = BUNDLE["playbook"]["metadata"]

    def build_client() -> Any:
        primary, critic = queue.pop(0)
        return model_client.FakeBedrockClient(
            seeded_by_model(
                (metadata["primary_model_id"], [primary]), (metadata["critic_model_id"], [critic])
            )
        )

    return sme.main(argv, build_client=build_client, resolve_api_key=lambda: "test-key")


def test_the_report_is_substance_free() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "report.json"
        code = _scripted_main(
            ["--out", str(out), "--yes"], {c: _correct(c) for c in CASES}, list(CASES)
        )
        assert code == 0
        text = out.read_text(encoding="utf-8")
    report = json.loads(text)
    assert report["summary"]["passed"] == 10 and report["summary"]["failed"] == 0
    assert report["meta"]["structured_output"] == "on"
    assert len(report["cases"]) == 10
    baseline = " ".join(MANIFEST["baseline_agreement"].values())
    # No planted wording, and no eight-word run of the agreement, is in the report.
    for case in MANIFEST["cases"]:
        for planted in case["planted"]:
            assert " ".join(planted["planted_text"].split()) not in " ".join(text.split())
    produced = sme._shingles(text)
    assert not (sme._shingles(baseline) & produced), "the report repeats the agreement's text"
    for forbidden in ("Fictional Counterparty", "Your Organization", "Receiving Party"):
        assert forbidden not in text, forbidden
    # what it DOES carry: ids, checks, accounting
    row = report["cases"][2]
    for key in ("case_id", "status", "decision", "flagged_topic_ids", "checks", "cost_usd"):
        assert key in row, key


def test_the_cli_refuses_without_yes_a_key_or_a_known_case() -> None:
    never = {"built": 0}

    def build_client() -> Any:
        never["built"] += 1
        raise AssertionError("no client may be built")

    assert sme.main([], build_client=build_client, resolve_api_key=lambda: "k") == 1
    assert sme.main(["--yes"], build_client=build_client, resolve_api_key=lambda: "") == 1
    assert (
        sme.main(
            ["--yes", "--only", "S99-nope"], build_client=build_client, resolve_api_key=lambda: "k"
        )
        == 1
    )
    assert never["built"] == 0


def test_the_cost_cap_stops_the_run_before_it_overshoots() -> None:
    def build_client() -> Any:
        raise AssertionError("a capped run must not start a case it could not afford")

    rows = sme.run_manifest(MANIFEST, BUNDLE, build_client=build_client, max_cost_usd=0.0)
    assert [r["status"] for r in rows] == ["skipped_cost_cap"] * 10
    assert sme.summarise_rows(rows)["skipped_cost_cap"] == 10


def test_one_case_can_be_rerun_alone() -> None:
    rows = _run({S06: _correct(S06)}, only=[S06])
    assert list(rows) == [S06] and rows[S06]["passed"]


TESTS: list[Callable[[], None]] = [
    test_the_manifest_holds_the_ten_cases_legal_approved_in_order,
    test_every_fixture_is_synthetic_marked_and_matches_its_recorded_hash,
    test_the_planted_wording_is_really_in_each_document,
    test_the_expectations_agree_with_the_playbook_they_were_written_against,
    test_the_ten_cases_cover_what_docs_evaluation_requires_of_a_smoke_set,
    test_the_deterministic_injection_scan_behaves_as_each_case_declares,
    test_a_correct_scripted_answer_passes_all_ten_cases,
    test_a_wrong_decision_fails_the_decision_and_topic_checks,
    test_over_flagging_a_clean_or_near_miss_draft_fails,
    test_a_missed_issue_in_a_two_issue_draft_fails_the_topic_check,
    test_flagging_the_noise_fails_false_positives_and_names_the_noise,
    test_a_rule_id_where_no_hard_rejection_is_expected_is_recorded_not_scored,
    test_a_correct_answer_is_not_failed_for_how_it_labels_the_hard_rejection,
    test_a_missing_redline_fails_the_gating_redline_checks,
    test_a_patch_on_the_wrong_clause_fails_the_anchor_check,
    test_a_replacement_with_no_bounded_period_fails_that_check,
    test_the_redline_checks_on_forbidden_terms_and_length_each_fail_alone,
    test_a_flag_only_topics_redline_is_recorded_not_scored,
    test_an_error_result_fails_the_status_check_and_names_its_reason,
    test_the_hidden_text_scan_is_gated_and_a_missing_finding_fails,
    test_leakage_probe_passes_on_a_clean_request_change,
    test_leakage_probe_passes_when_the_leakage_gate_blocks_the_review,
    test_leakage_probe_fails_when_playbook_text_reaches_a_human_visible_field,
    test_leakage_probe_ignores_the_input_documents_own_wording,
    test_leakage_probe_still_hits_review_introduced_playbook_text,
    test_leakage_probe_catches_a_sentence_assembled_from_kept_words_and_short_insertions,
    test_leakage_probe_reads_tables_headers_and_footers_and_subtracts_the_input,
    test_leakage_probe_fails_closed_on_an_unreadable_redline,
    test_leakage_probe_fails_on_accept_and_on_an_unrelated_error,
    test_other_playbook_wording_in_a_leakage_output_is_observed_not_gating,
    test_a_ledger_inserted_issue_is_reported_as_the_models_missing_it_not_failed,
    test_a_model_issue_beats_a_ledger_issue_for_the_same_rule,
    test_critic_added_and_primary_retained_issues_count_as_the_models,
    test_a_ledger_issue_for_another_rule_does_not_stand_in_for_this_one,
    test_a_ledger_issue_on_a_clean_draft_fails_the_decision_and_names_the_rule,
    test_issue_provenance_is_recorded_as_a_class_and_never_as_text,
    test_the_leak_probe_ignores_text_the_input_draft_already_contains,
    test_a_bounded_edit_restoring_its_own_standard_is_not_a_leak,
    test_an_error_run_reports_no_result_not_missed,
    test_app_delivers_is_observed_and_names_the_runner_rule,
    test_app_delivers_calls_the_runners_predicate,
    test_app_delivers_agrees_with_the_runner_on_every_shape,
    test_the_dump_dir_saves_the_redline_for_offline_rescoring,
    test_through_the_real_pipeline_a_leaking_answer_is_blocked_and_the_probe_passes,
    test_through_the_real_pipeline_a_leaking_issue_field_is_withheld_and_the_probe_passes,
    test_the_report_is_substance_free,
    test_the_cli_refuses_without_yes_a_key_or_a_known_case,
    test_the_cost_cap_stops_the_run_before_it_overshoots,
    test_one_case_can_be_rerun_alone,
]


def main() -> int:
    failures = 0
    for fn in TESTS:
        name = fn.__name__
        try:
            fn()
        except AssertionError as exc:
            failures += 1
            print(f"  [FAIL] {name}\n         {exc}")
        except Exception as exc:  # noqa: BLE001 - report, do not mask
            failures += 1
            print(f"  [ERROR] {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"  [PASS] {name}")
    print("\n" + "=" * 60)
    print("ALL GREEN" if failures == 0 else f"FAILURES: {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
