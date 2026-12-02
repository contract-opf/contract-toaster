#!/usr/bin/env python3
"""
Unit tests for the redline stage -- issue #188, reworked by issue #29.

Issue #188 had infra/lambda/redline/handler.py copy a pre-baked synthetic
fixture (mock-fixtures/eiaa/...) into the review's outputs/<review_id>/ prefix.
Issue #29 replaced the mock review with a real review stage that writes the
real redline there itself, so this stage became a fail-closed EXISTENCE CHECK
on the object the review stage claims: it HEADs the key and only then stamps
`output_object_written`, which persist requires before recording
`output_s3_key` on the reviews row. (The file keeps its issue-#188 name; it is
still the test of that coupling.)

The handler is driven with an in-memory fake S3 client (no live AWS).

Covered:
  1. REQUEST_CHANGE + output_s3_key + the object exists -> the key is HEADed
     (nothing is copied or written) and the event gains
     output_object_written=True.
  2. No output_s3_key (ACCEPT, or an ERROR carrying only a reason) -> no S3
     call at all, pass-through, no output_object_written flag.
  3. The claimed object is absent -> fail closed (raises) with a fixed token,
     never the S3 error body, so the Catch routes the review to ERROR rather
     than persist advertising a download that would 404.
  4. A key outside outputs/<review_id>/ is refused (it could never be
     downloaded -- backend/src/download.py's binding, issue #71 AC2).
  5. Missing OUTPUTS_BUCKET config -> fail closed.
  6. The retired mock-fixture copy path is gone: no copy_object call exists.

Run: python3 tests/test_redline_copy_stage_188.py
Exit 0 = pass, 1 = fail.
"""

import importlib.util
import os
import sys
import unittest
from pathlib import Path

from botocore.exceptions import ClientError

REPO_ROOT = Path(__file__).resolve().parents[1]
REDLINE_HANDLER_PATH = REPO_ROOT / "infra" / "lambda" / "redline" / "handler.py"

os.environ.setdefault("OUTPUTS_BUCKET", "contract-toaster-outputs-test")


def _load_handler(module_name: str = "_redline_handler_under_test"):
    spec = importlib.util.spec_from_file_location(module_name, REDLINE_HANDLER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_redline = _load_handler()


class FakeS3:
    """Only `head_object` exists: any other call (a copy, a put) is an
    AttributeError, which is the point -- this stage must not write."""

    def __init__(self, present: set[str] | None = None, error_body: str = "AccessDenied"):
        self.present = present or set()
        self.heads: list[dict] = []
        self.error_body = error_body

    def head_object(self, Bucket, Key):
        self.heads.append({"Bucket": Bucket, "Key": Key})
        if Key not in self.present:
            raise ClientError(
                {"Error": {"Code": "404", "Message": self.error_body}},
                "HeadObject",
            )
        return {"ContentLength": 1}


REVIEW_ID = "00000000-0000-4000-a000-000000000001"
OUTPUT_KEY = f"outputs/{REVIEW_ID}/out.docx"


class TestRedlineVerifyStage(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_bucket = _redline.OUTPUTS_BUCKET
        _redline.OUTPUTS_BUCKET = "contract-toaster-outputs-test"

    def tearDown(self) -> None:
        _redline.OUTPUTS_BUCKET = self._orig_bucket

    def _run(self, event: dict, fake_s3: FakeS3) -> dict:
        _redline._s3 = lambda: fake_s3  # type: ignore[assignment]
        return _redline.handler(dict(event))

    def test_existing_object_is_verified_and_flagged_written(self) -> None:
        fake = FakeS3(present={OUTPUT_KEY})
        event = {
            "review_id": REVIEW_ID,
            "decision": "REQUEST_CHANGE",
            "output_s3_key": OUTPUT_KEY,
        }
        result = self._run(event, fake)

        self.assertEqual(
            fake.heads, [{"Bucket": _redline.OUTPUTS_BUCKET, "Key": OUTPUT_KEY}], "one HEAD"
        )
        self.assertTrue(
            result.get("output_object_written"),
            "persist relies on output_object_written to record output_s3_key",
        )
        self.assertEqual(result["output_s3_key"], OUTPUT_KEY)

    def test_no_output_key_is_passthrough_with_no_s3_call(self) -> None:
        fake = FakeS3()
        for event in (
            {"review_id": REVIEW_ID, "decision": "ACCEPT", "output_s3_key": None},
            {
                "review_id": REVIEW_ID,
                "decision": None,
                "reason": "unknown_playbook",
                "output_s3_key": None,
            },
        ):
            result = self._run(event, fake)
            self.assertNotIn(
                "output_object_written",
                result,
                "no object -> flag must be absent so persist records no key",
            )
        self.assertEqual(fake.heads, [], "no S3 call for a review with no output")

    def test_absent_object_fails_closed_with_a_fixed_token(self) -> None:
        fake = FakeS3(present=set(), error_body="SECRET-DOCUMENT-FRAGMENT-IN-ERROR-BODY")
        event = {
            "review_id": REVIEW_ID,
            "decision": "REQUEST_CHANGE",
            "output_s3_key": OUTPUT_KEY,
        }
        with self.assertRaises(_redline.OutputObjectMissingError) as ctx:
            self._run(event, fake)
        self.assertNotIn("SECRET-DOCUMENT-FRAGMENT", str(ctx.exception))
        self.assertEqual(str(ctx.exception), "output_object_not_found")
        self.assertIsNone(ctx.exception.__cause__, "the S3 error must not ride along")

    def test_key_outside_the_review_prefix_is_refused(self) -> None:
        fake = FakeS3(present={"outputs/some-other-review/out.docx"})
        event = {
            "review_id": REVIEW_ID,
            "decision": "REQUEST_CHANGE",
            "output_s3_key": "outputs/some-other-review/out.docx",
        }
        with self.assertRaises(_redline.OutputObjectMissingError):
            self._run(event, fake)
        self.assertEqual(fake.heads, [], "an out-of-scope key is refused before any S3 call")

    def test_missing_bucket_config_fails_closed(self) -> None:
        fake = FakeS3(present={OUTPUT_KEY})
        _redline.OUTPUTS_BUCKET = ""
        event = {
            "review_id": REVIEW_ID,
            "decision": "REQUEST_CHANGE",
            "output_s3_key": OUTPUT_KEY,
        }
        with self.assertRaises(RuntimeError):
            self._run(event, fake)
        self.assertEqual(fake.heads, [])

    def test_the_mock_fixture_copy_path_is_gone(self) -> None:
        source = REDLINE_HANDLER_PATH.read_text(encoding="utf-8")
        self.assertNotIn("copy_object", source)
        self.assertNotIn("pre_baked_source_key", source)


def _run_tests() -> int:
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromTestCase(TestRedlineVerifyStage)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(_run_tests())
