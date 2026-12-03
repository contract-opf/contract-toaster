#!/usr/bin/env python3
"""
The real review-stage Lambda -- issue #29 (replaces the mock review Lambda on
the AWS Step Functions path).

infra/lambda/review_stage/handler.py runs the SAME tested chain the Docker
Compose target runs in-process (scripts/review_spine.py::run_review) against a
model client, reads the upload from S3, writes the redline and the analysis
artifact to `outputs/<review_id>/`, and returns a POINTER-ONLY result. This
file drives the real handler over moto S3 with a FakeBedrockClient (no network,
no spend, no live AWS) and the real review chain -- nothing in the chain is
stubbed.

What it asserts:

  1. A fixture upload goes through the real chain and yields a REQUEST_CHANGE
     whose redline is a real tracked-changes .docx at outputs/<id>/out.docx
     (key accepted by download.py's binding validator), plus analysis.json.
  2. The returned payload is pointer-only: a fixed key set, S3 keys and tokens
     only -- none of the document text, prompt text, summary, findings or
     rationale the review computed appears anywhere in it (the model-written
     summary lives in analysis.json, not in Step Functions state). The
     concurrency-semaphore flags are carried forward (issue #190).
  3. The ten-case smoke fixture S01 against the production sample playbook
     (loaded from the checked-in registry, not a test-only one) ACCEPTs with no
     output object -- the other terminal shape.
  4. Failures map to ERROR + a reason token and never carry exception text:
     a rate-limited model, an unregistered playbook, and a fail-closed spine
     result all come back as decision null + token with no output key; an
     UNCLASSIFIABLE exception is re-raised as a sanitized ReviewStageError
     (type name only) for the state machine's Catch.
  5. The `handler(event, context)` Lambda entry point wires the real S3 client
     and model-client builder (seams patched here) through the same body.
  6. The container image definition is held to the chain's import closure: the
     review-stage Dockerfile copies exactly the scripts/ modules
     backend/Dockerfile does, plus playbooks/ and model-policy/, installs the
     backend's pinned requirements, and points CMD at handler.handler.

Run: python3 tests/test_real_review_lambda.py
Exit 0 = pass, 1 = fail. Dual-mode: `python -m pytest tests/test_real_review_lambda.py`.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import sys
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = REPO_ROOT / "tests"
HANDLER_PATH = REPO_ROOT / "infra" / "lambda" / "review_stage" / "handler.py"
DOCKERFILE_PATH = REPO_ROOT / "infra" / "lambda" / "review_stage" / "Dockerfile"
BACKEND_DOCKERFILE_PATH = REPO_ROOT / "backend" / "Dockerfile"
SMOKE_DIR = REPO_ROOT / "tests" / "gold-fixtures-nda" / "smoke"
for _dir in (BACKEND_SRC, SCRIPTS_DIR, TESTS_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")

import boto3  # noqa: E402, I001
from moto import mock_aws  # noqa: E402

import download  # noqa: E402
import test_aws_image_runtime_scripts as image_scripts  # noqa: E402
import test_dts_pipeline_runner_real_review as real_review  # noqa: E402
from fake_model_queues import seeded_by_model  # noqa: E402

UPLOADS_BUCKET = "contract-toaster-uploads-real-review-lambda"
OUTPUTS_BUCKET = "contract-toaster-outputs-real-review-lambda"
REVIEW_ID = "00000000-0000-4000-a000-000000000029"
OWNER_SUB = "owner-real-review-lambda"
UPLOAD_KEY = f"uploads/{OWNER_SUB}/{REVIEW_ID}/in.docx"

# The only keys a review-stage payload may carry (pointer-only rule, issue #19).
ALLOWED_RESULT_KEYS = frozenset(
    {
        "review_id",
        "decision",
        "reason",
        "output_s3_key",
        "analysis_s3_key",
        "summary",
        "model_calls_made",
        "failing_stage",
        "semaphore_acquired",
        "semaphore_wait_attempts",
        "semaphore_give_up",
    }
)


def _load_handler() -> Any:
    spec = importlib.util.spec_from_file_location("review_stage_handler_under_test", HANDLER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["review_stage_handler_under_test"] = module
    spec.loader.exec_module(module)
    return module


handler_mod = _load_handler()
# The client module the handler (via pipeline_runner) classifies failures with.
model_client = handler_mod.pipeline_runner.model_client


def _event(playbook_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "review_id": REVIEW_ID,
        "owner_sub": OWNER_SUB,
        "playbook_id": playbook_id,
        "upload_s3_key": UPLOAD_KEY,
        # What the submission recorded: the active registry bundle's raw-bytes hash.
        "release_bundle_hash": handler_mod._registry_bundle_hash(playbook_id),
        "semaphore_acquired": True,
        "semaphore_wait_attempts": 0,
        "semaphore_give_up": False,
        **extra,
    }


def _fake_client(primary: str, critic: str) -> Any:
    """A FakeBedrockClient keyed by the model ids the Bedrock MODEL POLICY pins --
    the ids the Lambda's run_review resolves (it overrides whatever the bundle
    names; see TestModelIdsFollowThePolicy)."""
    return model_client.FakeBedrockClient(
        seeded_by_model(
            (model_client.primary_model_id(), [primary]),
            (model_client.critic_model_id(), [critic]),
        )
    )


class _RaisingClient:
    """A model client whose every call fails with `exc` (a provider failure)."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.calls = 0

    def capabilities(self, model_id: str) -> dict[str, bool]:  # noqa: ARG002
        return {}

    def invoke(self, **_kwargs: Any) -> str:
        self.calls += 1
        raise self._exc


class _Harness:
    """moto S3 with both buckets, the upload staged, env pointed at them."""

    def __init__(self, upload: bytes | None) -> None:
        self.upload = upload

    def __enter__(self) -> _Harness:
        self._env = mock.patch.dict(
            os.environ, {"UPLOADS_BUCKET": UPLOADS_BUCKET, "OUTPUTS_BUCKET": OUTPUTS_BUCKET}
        )
        self._env.start()
        self._aws = mock_aws()
        self._aws.start()
        self.s3 = boto3.client("s3", region_name="us-east-1")
        self.s3.create_bucket(Bucket=UPLOADS_BUCKET)
        self.s3.create_bucket(Bucket=OUTPUTS_BUCKET)
        if self.upload is not None:
            self.s3.put_object(Bucket=UPLOADS_BUCKET, Key=UPLOAD_KEY, Body=self.upload)
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._aws.stop()
        self._env.stop()

    def output_keys(self) -> list[str]:
        listing = self.s3.list_objects_v2(Bucket=OUTPUTS_BUCKET)
        return sorted(obj["Key"] for obj in listing.get("Contents", []))

    def read(self, key: str) -> bytes:
        return self.s3.get_object(Bucket=OUTPUTS_BUCKET, Key=key)["Body"].read()


def _all_strings(node: Any):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _all_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _all_strings(value)


def _assert_pointer_only(test: unittest.TestCase, result: dict[str, Any]) -> None:
    test.assertLessEqual(set(result), ALLOWED_RESULT_KEYS, "unexpected key in the stage payload")
    for value in _all_strings(result):
        test.assertLessEqual(len(value), 120, f"over-length string in the payload: {value[:60]!r}")
    wire = json.dumps(result)
    for probe in (
        real_review._SEC8_DRAFT_TEXT,
        real_review._SEC8_STANDARD_TEXT,
        "liability",
        "One issue identified",  # the model's verdict_summary
        "Counterparty removed",  # a finding's counterparty_change_summary
        "must retain the standard",  # a finding's rationale
    ):
        test.assertNotIn(probe, wire, f"review substance {probe!r} leaked into the payload")


def _tracked_change_counts(docx_bytes: bytes) -> tuple[int, int]:
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
    return xml.count("<w:ins "), xml.count("<w:del ")


class TestRealChainOverFakeModel(unittest.TestCase):
    def test_request_change_writes_real_redline_and_returns_pointers_only(self) -> None:
        docx = real_review._canonical_planted_draft()
        client = _fake_client(
            real_review._primary_request_change_response(docx),
            real_review._critic_no_delta_response(docx),
        )
        with _Harness(docx) as h:
            result = handler_mod.run_review_stage(
                _event("synthetic-generic"), s3_client=h.s3, client=client
            )

            # -- the contract -------------------------------------------------
            self.assertEqual(result["decision"], "REQUEST_CHANGE")
            self.assertIsNone(result["reason"])
            self.assertEqual(result["review_id"], REVIEW_ID)
            self.assertEqual(result["output_s3_key"], f"outputs/{REVIEW_ID}/out.docx")
            self.assertEqual(result["analysis_s3_key"], f"outputs/{REVIEW_ID}/analysis.json")
            self.assertIsNone(result["summary"], "the model-written summary is not state payload")
            _assert_pointer_only(self, result)
            # Issue #190: the semaphore flags survive (the payload is replaced
            # wholesale by every stage), or ReleaseConcurrencySlot leaks a slot.
            self.assertIs(result["semaphore_acquired"], True)
            self.assertEqual(result["semaphore_wait_attempts"], 0)
            self.assertIs(result["semaphore_give_up"], False)
            # Persist records the key only when the REDLINE stage verifies it
            # and sets this flag -- the review stage must not claim it.
            self.assertNotIn("output_object_written", result)

            # -- the real chain ran: both passes hit the fake model -----------
            self.assertEqual(len(client.calls), 2, "primary + critic")

            # -- a real redline, at a downloadable key -------------------------
            download._validate_s3_key_bound_to_review(result["output_s3_key"], REVIEW_ID)
            self.assertEqual(
                h.output_keys(),
                [f"outputs/{REVIEW_ID}/analysis.json", f"outputs/{REVIEW_ID}/out.docx"],
            )
            insertions, deletions = _tracked_change_counts(h.read(result["output_s3_key"]))
            self.assertGreaterEqual(insertions, 1, "the redline carries a tracked insertion")
            self.assertGreaterEqual(deletions, 1, "the redline carries a tracked deletion")

            # -- the substance went to storage, not the payload ----------------
            analysis = json.loads(h.read(result["analysis_s3_key"]))
            self.assertEqual(analysis["decision"], "REQUEST_CHANGE")
            self.assertIn("One issue identified", analysis["summary"])
            # Model provenance: ids only.
            self.assertEqual(
                analysis["model_ids"],
                {
                    "primary_model_id": model_client.primary_model_id(),
                    "critic_model_id": model_client.critic_model_id(),
                },
            )
            # Spend: the stage reports how many model calls it made (a number).
            self.assertEqual(result["model_calls_made"], 2)
            self.assertNotIn("redline_bytes", analysis)

    def test_smoke_fixture_accept_against_the_production_sample_playbook(self) -> None:
        """S01 (clean baseline) against `synthetic-nda-sample`, resolved from the
        checked-in registry: an ACCEPT, so no output object, only the analysis
        artifact."""
        docx = (SMOKE_DIR / "S01-clean-baseline.SYNTHETIC.docx").read_bytes()
        client = _fake_client(
            real_review._primary_accept_response(),
            real_review._critic_accept_response(),
        )
        with _Harness(docx) as h:
            result = handler_mod.run_review_stage(
                _event("synthetic-nda-sample"), s3_client=h.s3, client=client
            )
            self.assertEqual(result["decision"], "ACCEPT", result)
            self.assertIsNone(result["reason"])
            self.assertIsNone(result["output_s3_key"], "an ACCEPT has no redline to download")
            self.assertEqual(h.output_keys(), [f"outputs/{REVIEW_ID}/analysis.json"])
            _assert_pointer_only(self, result)

    def test_handler_entry_point_wires_the_real_seams(self) -> None:
        """`handler(event, context)` builds the S3 client and the Bedrock model
        client itself; with those two seams patched it must run the same body."""
        docx = real_review._canonical_planted_draft()
        client = _fake_client(
            real_review._primary_request_change_response(docx),
            real_review._critic_no_delta_response(docx),
        )
        with _Harness(docx) as h:
            with (
                mock.patch.object(handler_mod, "_s3", return_value=h.s3),
                mock.patch.object(handler_mod, "_build_model_client", return_value=client),
            ):
                result = handler_mod.handler(_event("synthetic-generic"), None)
            self.assertEqual(result["decision"], "REQUEST_CHANGE")
            self.assertEqual(result["output_s3_key"], f"outputs/{REVIEW_ID}/out.docx")

    def test_default_model_client_is_the_live_bedrock_client(self) -> None:
        built = handler_mod._build_model_client()
        self.assertIsInstance(built, model_client.LiveBedrockModelClient)


class TestFailuresMapToErrorReasons(unittest.TestCase):
    def test_rate_limited_model_is_error_with_the_classified_token(self) -> None:
        secret = "SECRET-CLAUSE-TEXT-IN-PROVIDER-ERROR"
        client = _RaisingClient(model_client.ModelInvocationError(secret, status_code=429))
        with _Harness(real_review._canonical_planted_draft()) as h:
            result = handler_mod.run_review_stage(
                _event("synthetic-generic"), s3_client=h.s3, client=client
            )
            self.assertIsNone(result["decision"])
            self.assertEqual(result["reason"], "model_rate_limited")
            self.assertEqual(result["failing_stage"], "run_review")
            self.assertEqual(result["model_calls_made"], 1, "a failed call can still be billed")
            self.assertIsNone(result["output_s3_key"])
            self.assertNotIn(secret, json.dumps(result))
            _assert_pointer_only(self, result)
            self.assertNotIn(f"outputs/{REVIEW_ID}/out.docx", h.output_keys())

    def test_unregistered_playbook_is_error_unknown_playbook_before_any_io(self) -> None:
        client = _RaisingClient(RuntimeError("must not be called"))
        result = handler_mod.run_review_stage(_event("nda"), s3_client=None, client=client)
        self.assertEqual(result["decision"], None)
        self.assertEqual(result["reason"], "unknown_playbook")
        self.assertIsNone(result["output_s3_key"])
        self.assertEqual(client.calls, 0)
        self.assertEqual(result["model_calls_made"], 0)
        self.assertEqual(result["failing_stage"], "run_review")
        self.assertIs(result["semaphore_acquired"], True, "flags carried on the error path too")

    def test_fail_closed_spine_result_is_error_with_the_spines_reason(self) -> None:
        """A model that never produces a parseable review: `run_review` fails
        closed (status ERROR + a reason token) rather than raising; the stage
        returns that token, keeps the analysis artifact as evidence, and
        returns no decision and no output key."""
        # Bounded retries consume more than one response per pass: seed plenty.
        client = model_client.FakeBedrockClient(
            {
                model_client.primary_model_id(): ["not json"] * 8,
                model_client.critic_model_id(): ["not json"] * 8,
            }
        )
        with _Harness(real_review._canonical_planted_draft()) as h:
            result = handler_mod.run_review_stage(
                _event("synthetic-generic"), s3_client=h.s3, client=client
            )
            self.assertIsNone(result["decision"], result)
            self.assertTrue(result["reason"], "a fail-closed result carries its reason token")
            self.assertIsNone(result["output_s3_key"])
            self.assertEqual(result["analysis_s3_key"], f"outputs/{REVIEW_ID}/analysis.json")
            # Evidence, never a redline: the analysis artifact and the attempt
            # diagnostics of the failed attempts, and no out.docx.
            self.assertEqual(
                h.output_keys(),
                [
                    f"outputs/{REVIEW_ID}/analysis.json",
                    f"outputs/{REVIEW_ID}/attempt-diagnostics.json",
                ],
            )
            analysis = json.loads(h.read(result["analysis_s3_key"]))
            self.assertEqual(analysis["status"], "ERROR")
            self.assertEqual(analysis["reason"], result["reason"])
            _assert_pointer_only(self, result)

    def _canned_request_change(self, **extra: Any) -> dict[str, Any]:
        return {
            "status": "OK",
            "decision": "REQUEST_CHANGE",
            "summary": "canned",
            "findings": [],
            "analysis_report": {"changes_not_applied": []},
            **extra,
        }

    def test_flags_only_request_change_completes_with_no_document(self) -> None:
        """Owner decision 2026-12-02 (issue #24), the Lambda side of the
        runner's `request_change_redline_missing`: a REQUEST_CHANGE the spine
        marked flags-only (no redline produced) is delivered with its
        decision and no output key, not ERROR redline_not_persisted."""
        canned = self._canned_request_change(
            **{handler_mod.pipeline_runner.redline_generate.FLAGS_ONLY_KEY: True}
        )
        with _Harness(real_review._canonical_planted_draft()) as h:
            with mock.patch.object(handler_mod.review_spine, "run_review", return_value=canned):
                result = handler_mod.run_review_stage(
                    _event("synthetic-generic"), s3_client=h.s3, client=None
                )
            self.assertEqual(result["decision"], "REQUEST_CHANGE", result)
            self.assertIsNone(result["reason"], result)
            self.assertIsNone(result["output_s3_key"], result)
            self.assertNotIn(f"outputs/{REVIEW_ID}/out.docx", h.output_keys())

    def test_produced_redline_not_persisted_stays_an_error(self) -> None:
        """What #584 still protects: a REQUEST_CHANGE that carries redline
        bytes but leaves no persisted object is ERROR redline_not_persisted,
        even if a flags-only marker were present."""
        canned = self._canned_request_change(
            redline_bytes=b"PK-not-written",
            **{handler_mod.pipeline_runner.redline_generate.FLAGS_ONLY_KEY: True},
        )
        with _Harness(real_review._canonical_planted_draft()) as h:
            with (
                mock.patch.object(handler_mod.review_spine, "run_review", return_value=canned),
                mock.patch.object(
                    handler_mod.pipeline_runner, "_write_real_output", return_value=None
                ),
            ):
                result = handler_mod.run_review_stage(
                    _event("synthetic-generic"), s3_client=h.s3, client=None
                )
            self.assertIsNone(result["decision"], result)
            self.assertEqual(result["reason"], handler_mod.REASON_REDLINE_NOT_PERSISTED)
            self.assertIsNone(result["output_s3_key"], result)

    def test_unclassifiable_exception_is_reraised_sanitized(self) -> None:
        secret = "SECRET-CLAUSE-TEXT-IN-EXCEPTION"
        client = _RaisingClient(ValueError(secret))
        with (
            _Harness(real_review._canonical_planted_draft()) as h,
            self.assertRaises(handler_mod.ReviewStageError) as ctx,
        ):
            handler_mod.run_review_stage(_event("synthetic-generic"), s3_client=h.s3, client=client)
        self.assertEqual(str(ctx.exception), "review_stage_failed: ValueError")
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)

    def test_missing_upload_object_is_a_sanitized_failure(self) -> None:
        with (
            _Harness(None) as h,  # nothing staged at UPLOAD_KEY
            self.assertRaises(handler_mod.ReviewStageError) as ctx,
        ):
            handler_mod.run_review_stage(
                _event("synthetic-generic"), s3_client=h.s3, client=_RaisingClient(Exception())
            )
        self.assertEqual(str(ctx.exception), "review_stage_failed: NoSuchKey")
        self.assertNotIn(UPLOAD_KEY, str(ctx.exception))

    def test_malformed_pointers_are_refused_before_any_io(self) -> None:
        for bad in (
            _event("synthetic-generic", review_id="../../etc/passwd"),
            _event("synthetic-generic", review_id=""),
            _event("synthetic-generic", upload_s3_key="outputs/x/y.docx"),
        ):
            with self.assertRaises(handler_mod.ReviewStageError):
                handler_mod.run_review_stage(bad, s3_client=None, client=None)

    def test_handler_never_logs_exception_text(self) -> None:
        secret = "SECRET-CLAUSE-TEXT-IN-LOG"
        client = _RaisingClient(model_client.ModelInvocationError(secret, status_code=503))
        with (
            _Harness(real_review._canonical_planted_draft()) as h,
            self.assertLogs(handler_mod.logger, level="ERROR") as logs,
        ):
            handler_mod.run_review_stage(_event("synthetic-generic"), s3_client=h.s3, client=client)
        joined = "\n".join(logs.output)
        self.assertIn("model_unavailable", joined)
        self.assertNotIn(secret, joined)


class TestReleaseBundleIsVerified(unittest.TestCase):
    """The review must run the bundle it was submitted against."""

    def _run(self, **extra: Any) -> dict[str, Any]:
        client = _RaisingClient(RuntimeError("must not be called"))
        result = handler_mod.run_review_stage(
            _event("synthetic-generic", **extra), s3_client=None, client=client
        )
        self.assertEqual(client.calls, 0, "no model call, no S3 read before the bundle is verified")
        return result

    def test_matching_hash_is_the_sha256_of_the_registry_file_bytes(self) -> None:
        import hashlib

        entry = handler_mod.playbook_registry.resolve_playbook("synthetic-generic")
        expected = "sha256:" + hashlib.sha256(Path(entry.playbook_path).read_bytes()).hexdigest()
        self.assertEqual(handler_mod._registry_bundle_hash("synthetic-generic"), expected)
        # ... the very format reviews.py requires an active v1 row to carry.
        self.assertIn("_v1_row_matches_registry_bytes", (BACKEND_SRC / "reviews.py").read_text())

    def test_mismatched_hash_fails_closed_with_the_bundle_token(self) -> None:
        result = self._run(release_bundle_hash="sha256:" + "0" * 64)
        self.assertIsNone(result["decision"])
        self.assertEqual(result["reason"], "submission_time_bundle_retired")
        self.assertEqual(result["failing_stage"], "run_review")
        self.assertIsNone(result["output_s3_key"])
        self.assertEqual(result["model_calls_made"], 0)

    def test_missing_hash_fails_closed(self) -> None:
        result = self._run(release_bundle_hash=None)
        self.assertEqual(result["reason"], "submission_time_bundle_retired")


class TestOutputsWritesCarryTheKmsEncryptionContext(unittest.TestCase):
    """The outputs CMK denies GenerateDataKey without the context (moto does
    not enforce it), so assert on the put_object kwargs themselves."""

    KEY_ID = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-4000-8000-000000000001"

    def _run_recording(self, client: Any, docx: bytes) -> list[dict[str, Any]]:
        puts: list[dict[str, Any]] = []
        with _Harness(docx) as h:
            real_put = h.s3.put_object

            class Recorder:
                def __getattr__(self, name: str) -> Any:
                    return getattr(h.s3, name)

                def put_object(self, **kwargs: Any) -> Any:
                    puts.append(dict(kwargs))
                    return real_put(
                        **{
                            k: v
                            for k, v in kwargs.items()
                            if not k.startswith("SSE") and k != "ServerSideEncryption"
                        }
                    )

            with mock.patch.dict(os.environ, {"OUTPUTS_KMS_KEY_ID": self.KEY_ID}):
                handler_mod.run_review_stage(
                    _event("synthetic-generic"), s3_client=Recorder(), client=client
                )
        return puts

    def test_every_outputs_put_carries_context_key_and_aws_kms(self) -> None:
        import base64

        docx = real_review._canonical_planted_draft()
        client = _fake_client(
            real_review._primary_request_change_response(docx),
            real_review._critic_no_delta_response(docx),
        )
        puts = self._run_recording(client, docx)
        keys = sorted(p["Key"] for p in puts)
        self.assertIn(f"outputs/{REVIEW_ID}/out.docx", keys)
        self.assertIn(f"outputs/{REVIEW_ID}/analysis.json", keys)
        for put in puts:
            self.assertEqual(put["ServerSideEncryption"], "aws:kms", put["Key"])
            self.assertEqual(put["SSEKMSKeyId"], self.KEY_ID)
            context = json.loads(base64.b64decode(put["SSEKMSEncryptionContext"]))
            self.assertEqual(
                context,
                {
                    "contract-toaster:data-class": "outputs",
                    "contract-toaster:review-id": REVIEW_ID,
                },
                put["Key"],
            )

    def test_attempt_diagnostics_write_carries_it_too(self) -> None:
        import base64

        bundle_primary = model_client.primary_model_id()
        bundle_critic = model_client.critic_model_id()
        client = model_client.FakeBedrockClient(
            {bundle_primary: ["not json"] * 8, bundle_critic: ["not json"] * 8}
        )
        puts = self._run_recording(client, real_review._canonical_planted_draft())
        diag = [p for p in puts if p["Key"].endswith("attempt-diagnostics.json")]
        self.assertTrue(diag, "the failed attempts write a diagnostics artifact")
        for put in diag:
            self.assertIn("SSEKMSEncryptionContext", put)
            self.assertEqual(
                json.loads(base64.b64decode(put["SSEKMSEncryptionContext"]))[
                    "contract-toaster:review-id"
                ],
                REVIEW_ID,
            )

    def test_no_kms_kwargs_without_a_configured_outputs_key(self) -> None:
        """minimal profile: no outputs CMK, no key policy, no context."""
        docx = real_review._canonical_planted_draft()
        client = _fake_client(
            real_review._primary_request_change_response(docx),
            real_review._critic_no_delta_response(docx),
        )
        puts: list[dict[str, Any]] = []
        with _Harness(docx) as h:

            class Recorder:
                def __getattr__(self, name: str) -> Any:
                    return getattr(h.s3, name)

                def put_object(self, **kwargs: Any) -> Any:
                    puts.append(dict(kwargs))
                    return h.s3.put_object(**kwargs)

            env = {k: v for k, v in os.environ.items() if k != "OUTPUTS_KMS_KEY_ID"}
            with mock.patch.dict(os.environ, env, clear=True):
                handler_mod.run_review_stage(
                    _event("synthetic-generic"), s3_client=Recorder(), client=client
                )
        self.assertTrue(puts)
        for put in puts:
            self.assertNotIn("SSEKMSEncryptionContext", put)

    def test_the_synthesized_template_hands_the_function_the_key_id(self) -> None:
        text = (REPO_ROOT / "infra" / "lib" / "nested" / "pipeline-stack.ts").read_text()
        self.assertIn("OUTPUTS_KMS_KEY_ID: outputsBucket.encryptionKey.keyArn", text)


class TestModelIdsFollowThePolicy(unittest.TestCase):
    """The stage's IAM grant covers exactly the Bedrock policy's model ARNs, so
    the review must call those ids whatever a checked-in bundle names."""

    def test_the_sample_bundle_really_does_name_a_non_policy_model(self) -> None:
        # Guards the premise: if the sample bundle stops disagreeing with the
        # policy, the override below is untested and this must be rethought.
        bundle = json.loads(
            (REPO_ROOT / "playbooks" / "samples" / "synthetic-nda-sample-v1.0.0.json").read_text(
                encoding="utf-8"
            )
        )
        named = {
            bundle["playbook"]["metadata"]["primary_model_id"],
            bundle["playbook"]["metadata"]["critic_model_id"],
        }
        self.assertFalse(named <= {model_client.primary_model_id(), model_client.critic_model_id()})

    def test_bundle_ids_are_overridden_by_the_policy_without_mutating_the_bundle(self) -> None:
        bundle = real_review._load_bundle()
        before = json.dumps(bundle, sort_keys=True)
        patched = handler_mod._bundle_with_policy_model_ids(bundle)
        metadata = patched["playbook"]["metadata"]
        self.assertEqual(metadata["primary_model_id"], model_client.primary_model_id())
        self.assertEqual(metadata["critic_model_id"], model_client.critic_model_id())
        self.assertEqual(json.dumps(bundle, sort_keys=True), before)

    def test_every_model_the_review_invokes_is_one_the_iam_grant_covers(self) -> None:
        docx = (SMOKE_DIR / "S01-clean-baseline.SYNTHETIC.docx").read_bytes()
        client = _fake_client(
            real_review._primary_accept_response(), real_review._critic_accept_response()
        )
        with _Harness(docx) as h:
            handler_mod.run_review_stage(
                _event("synthetic-nda-sample"), s3_client=h.s3, client=client
            )
        granted = re.findall(
            r"const (?:PRIMARY|CRITIC)_MODEL_ID = '([^']+)'",
            (REPO_ROOT / "infra" / "lib" / "nested" / "pipeline-stack.ts").read_text(
                encoding="utf-8"
            ),
        )
        self.assertTrue(granted)
        invoked = {call["model_id"] for call in client.calls}
        self.assertTrue(invoked)
        self.assertLessEqual(invoked, set(granted), "a model the IAM grant does not cover")


class TestImageDefinition(unittest.TestCase):
    """Structural: the image carries the chain's closure and nothing else.
    That the image really builds and imports needs Docker (`docker build -f
    infra/lambda/review_stage/Dockerfile .`) and is not part of this gate."""

    def setUp(self) -> None:
        self.text = DOCKERFILE_PATH.read_text(encoding="utf-8")

    def test_copies_exactly_the_scripts_the_backend_image_does(self) -> None:
        backend = image_scripts.copied_scripts(BACKEND_DOCKERFILE_PATH.read_text(encoding="utf-8"))
        review = image_scripts.copied_scripts(self.text)
        self.assertNotIn("*", review, "no whole-directory scripts/ copy")
        self.assertEqual(sorted(review), sorted(backend))
        self.assertEqual(
            sorted(image_scripts.runtime_scripts_closure() - review),
            [],
            "the import closure must be fully copied",
        )

    def test_carries_runtime_data_requirements_and_handler(self) -> None:
        instructions = image_scripts._instructions(self.text)
        copies = [args for keyword, args in instructions if keyword == "COPY"]
        sources = {src for args in copies for src in args[:-1]}
        for needed in (
            "backend/requirements.txt",
            "backend/src",
            "playbooks",
            "model-policy",
            "infra/lambda/review_stage/handler.py",
        ):
            self.assertIn(needed, sources)
        runs = [" ".join(args) for keyword, args in instructions if keyword == "RUN"]
        self.assertTrue(any("-r backend/requirements.txt" in run for run in runs))
        cmd = [args for keyword, args in instructions if keyword == "CMD"]
        self.assertEqual(cmd, [['["handler.handler"]']])
        for forbidden in ("tests", "standard-forms", "infra/fixtures", "frontend"):
            self.assertNotIn(forbidden, sources)

    def test_image_root_layout_matches_repo_arithmetic(self) -> None:
        """handler.py finds its runtime tree by walking up to scripts/review_spine.py,
        so it works both in /var/task and in a source checkout."""
        self.assertEqual(handler_mod._ROOT, REPO_ROOT)


def _run_tests() -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for case in (
        TestRealChainOverFakeModel,
        TestFailuresMapToErrorReasons,
        TestReleaseBundleIsVerified,
        TestOutputsWritesCarryTheKmsEncryptionContext,
        TestModelIdsFollowThePolicy,
        TestImageDefinition,
    ):
        suite.addTests(loader.loadTestsFromTestCase(case))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(_run_tests())
