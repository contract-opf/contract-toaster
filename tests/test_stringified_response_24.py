#!/usr/bin/env python3
"""A response, or its `critic_delta`, double-encoded as a JSON string is decoded, narrowly
(issue #24, live smoke 2026-12-02).

A test-tier critic returned `critic_delta` as a STRING holding the JSON of the
object, a transport-shape slip, not a judgement. The full-schema check failed
it at `critic_delta/oneOf` and the slip spent the whole retry budget on S06,
ending a review `ERROR` / `critic_schema_invalid` whose content was fine.

`primary_review_pass._decode_stringified_critic_delta` decodes it before the
schema check, and only it: the top-level `critic_delta` key, a `str` value,
that parses to a JSON OBJECT. Everything else is left for the schema to reject
(fail closed). These tests pin both halves, and drive one real review through
`run_review` with a `FakeBedrockClient` holding exactly ONE critic answer, so
a retry would find the queue empty and the review would fail.

Run: python3 tests/test_stringified_response_24.py (pytest also collects it).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
for _dir in (REPO_ROOT / "backend" / "src", REPO_ROOT / "scripts", REPO_ROOT / "tests"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import live_smoke_eval  # noqa: E402
import model_client  # noqa: E402
import primary_review_pass as prp  # noqa: E402
import smoke_manifest_eval as sme  # noqa: E402
from critic_final_result import critic_keeps  # noqa: E402
from fake_model_queues import seeded_by_model  # noqa: E402

MANIFEST = sme.load_manifest()
CASE = next(c for c in MANIFEST["cases"] if c["case_id"].startswith("S06"))
BUNDLE = live_smoke_eval.build_review_bundle(MANIFEST["playbook_id"])
TOPIC = "nda-compelled-disclosure"


def _primary() -> str:
    return json.dumps(
        {
            "block_patches": [],
            "block_ops": [],
            "decision": "REQUEST_CHANGE",
            "confidence_state": "OK",
            "confidence_band": None,
            "issues": [
                {
                    "issue_key": "I1",
                    "section_ref": "Section 4",
                    "section_title": "Compelled Disclosure",
                    "counterparty_change_summary": "The notice duty was removed.",
                    "decision": "REQUEST_CHANGE",
                    "external_rationale_for_footnote": "Notice lets the owner seek protection.",
                    "playbook_topic_id": TOPIC,
                    "internal_precedent_citation": None,
                    "provenance": "model",
                }
            ],
            "critic_delta": None,
            "verdict_summary": "The draft removes a protection.",
        }
    )


def _critic_with_string_delta(value: Any = None) -> str:
    """The critic's KEEP answer with `critic_delta` replaced by `value`, or by
    the JSON string of its own object when `value` is None."""
    body = json.loads(critic_keeps(_primary()))
    body["critic_delta"] = json.dumps(body["critic_delta"]) if value is None else value
    return json.dumps(body)


def test_a_string_holding_the_object_validates_as_the_object() -> None:
    as_object = json.loads(critic_keeps(_primary()))
    ok, parsed = prp.validate_model_response(
        _critic_with_string_delta(), issue_provenance="critic-added"
    )
    assert ok, parsed
    assert isinstance(parsed["critic_delta"], dict)
    assert parsed["critic_delta"]["dispositions"] == as_object["critic_delta"]["dispositions"]


def test_anything_else_in_the_field_still_fails_closed() -> None:
    for label, value in (
        ("prose", "The critic keeps every issue."),
        ("a JSON array", json.dumps([{"issue_id": "I1"}])),
        ("a JSON number", "3"),
        ("truncated JSON", json.dumps({"dispositions": []})[:-1]),
        # Decoded, but the OBJECT is still wrong: the schema, not the decoder, decides.
        ("an object breaking the schema", json.dumps({"dispositions": "all KEEP"})),
    ):
        ok, error = prp.validate_model_response(
            _critic_with_string_delta(value), issue_provenance="critic-added"
        )
        assert not ok, label
        assert str(error).startswith("schema_invalid"), (label, error)


def test_the_decoder_touches_only_critic_delta() -> None:
    parsed: dict[str, Any] = {"issues": "[]", "verdict_summary": '{"a": 1}', "critic_delta": "{}"}
    prp._decode_stringified_critic_delta(parsed)
    assert parsed == {"issues": "[]", "verdict_summary": '{"a": 1}', "critic_delta": {}}
    prp._decode_stringified_critic_delta(["not", "a", "dict"])  # no error, no change


def test_a_review_whose_critic_stringifies_the_delta_completes_on_one_attempt() -> None:
    metadata = BUNDLE["playbook"]["metadata"]
    primary = _primary()

    def build_client() -> Any:
        return model_client.FakeBedrockClient(
            seeded_by_model(
                (metadata["primary_model_id"], [primary]),
                (metadata["critic_model_id"], [_critic_with_string_delta()]),
            )
        )

    (row,) = sme.run_manifest(MANIFEST, BUNDLE, build_client=build_client, only=[CASE["case_id"]])
    assert row["status"] == "OK", row
    assert row["decision"] == "REQUEST_CHANGE" and row["flagged_topic_ids"] == [TOPIC]
    assert row["critic_attempts"] == 1, row["critic_attempts"]


# -- the whole response as a string under one invented key (Sonnet 5) ------


def test_a_whole_response_wrapped_as_a_string_validates_as_the_response() -> None:
    wrapped = json.dumps({"review": _primary()})
    ok, parsed = prp.validate_model_response(wrapped)
    assert ok, parsed
    assert parsed["decision"] == "REQUEST_CHANGE" and parsed["issues"][0]["issue_key"] == "I1"
    # The critic's answer, wrapped, with its delta ALSO stringified inside.
    ok, parsed = prp.validate_model_response(
        json.dumps({"review": _critic_with_string_delta()}), issue_provenance="critic-added"
    )
    assert ok, parsed
    assert isinstance(parsed["critic_delta"], dict)


def test_a_wrapper_that_is_not_exactly_that_still_fails_closed() -> None:
    primary = _primary()
    for label, body in (
        ("two keys", {"review": primary, "note": "x"}),
        ("a contract key", {"verdict_summary": primary}),
        ("not JSON", {"review": "REQUEST_CHANGE, one issue."}),
        ("JSON without a decision", {"review": json.dumps({"issues": []})}),
        ("a JSON array", {"review": json.dumps([json.loads(primary)])}),
        ("an object, not a string", {"review": json.loads(primary)}),
    ):
        ok, error = prp.validate_model_response(json.dumps(body))
        assert not ok, label
        assert str(error).startswith("schema_invalid"), (label, error)
    # An unwrapped response that is itself wrong is judged by the schema, not rescued.
    broken = json.loads(primary)
    broken["decision"] = "MAYBE"
    ok, _error = prp.validate_model_response(json.dumps({"review": json.dumps(broken)}))
    assert not ok


def test_a_review_whose_passes_wrap_their_responses_completes_on_one_attempt_each() -> None:
    metadata = BUNDLE["playbook"]["metadata"]
    primary = _primary()

    def build_client() -> Any:
        return model_client.FakeBedrockClient(
            seeded_by_model(
                (metadata["primary_model_id"], [json.dumps({"review": primary})]),
                (metadata["critic_model_id"], [json.dumps({"review": critic_keeps(primary)})]),
            )
        )

    (row,) = sme.run_manifest(MANIFEST, BUNDLE, build_client=build_client, only=[CASE["case_id"]])
    assert row["status"] == "OK", row
    assert row["primary_attempts"] == 1 and row["critic_attempts"] == 1, row


TESTS: list[Callable[[], None]] = [
    test_a_string_holding_the_object_validates_as_the_object,
    test_anything_else_in_the_field_still_fails_closed,
    test_the_decoder_touches_only_critic_delta,
    test_a_review_whose_critic_stringifies_the_delta_completes_on_one_attempt,
    test_a_whole_response_wrapped_as_a_string_validates_as_the_response,
    test_a_wrapper_that_is_not_exactly_that_still_fails_closed,
    test_a_review_whose_passes_wrap_their_responses_completes_on_one_attempt_each,
]


def main() -> int:
    failures = 0
    for fn in TESTS:
        try:
            fn()
        except AssertionError as exc:
            failures += 1
            print(f"  [FAIL] {fn.__name__}\n         {exc}")
        else:
            print(f"  [PASS] {fn.__name__}")
    print("ALL GREEN" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
