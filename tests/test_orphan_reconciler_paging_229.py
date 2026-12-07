#!/usr/bin/env python3
"""
Issue #229: the orphan reconciler's two scans must follow LastEvaluatedKey.

DynamoDB applies a FilterExpression after reading up to 1 MB per page, so a
single scan() sees only the first page and an orphan on a later page is never
reconciled. Offline: a stubbed table returns two pages; the orphan on page 2
must be reconciled, and a cap must stop the scan and log.

Exit codes: 0 = all tests pass, 1 = one or more tests failed.
"""

import importlib.util
import logging
import os
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HANDLER_PATH = REPO_ROOT / "infra" / "lambda" / "orphan_reconciler" / "handler.py"
STACK_PATH = REPO_ROOT / "infra" / "lib" / "nested" / "pipeline-stack.ts"

os.environ.setdefault("REVIEWS_TABLE", "reviews-test")
os.environ.setdefault("REVIEW_SUBMISSIONS_TABLE", "submissions-test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

# Load by path under a unique name: six infra/lambda bundles all ship a
# module called `handler` (see tests/README.md, "The `handler` collision").
_spec = importlib.util.spec_from_file_location("orphan_reconciler_handler_229", HANDLER_PATH)
assert _spec and _spec.loader
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)


class PagedTable:
    """Returns the given pages in order, chaining them with LastEvaluatedKey.
    Records every scan call so a test can see what the handler asked for."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        idx = 0
        if "ExclusiveStartKey" in kwargs:
            idx = kwargs["ExclusiveStartKey"]["page"]
        resp = {"Items": list(self.pages[idx])}
        if idx + 1 < len(self.pages):
            resp["LastEvaluatedKey"] = {"page": idx + 1}
        return resp


class FakeDdb:
    def __init__(self, tables):
        self.tables = tables

    def Table(self, name):
        return self.tables[name]


class FakeBoto3:
    def __init__(self, ddb, sfn=None):
        self._ddb, self._sfn = ddb, sfn

    def resource(self, _name):
        return self._ddb

    def client(self, _name):
        return self._sfn


class FakeSfn:
    def __init__(self, statuses):
        self.statuses = statuses

    def describe_execution(self, executionArn):
        return {"executionArn": executionArn, "status": self.statuses[executionArn]}


class _Base(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: getattr(H, k)
            for k in (
                "boto3",
                "_ensure_execution_started",
                "_find_submission_for_review",
                "_transition_review_to_error",
                "_release_reservation",
                "_release_semaphore_slot",
                "MAX_SCAN_PAGES",
                "SCAN_TIME_BUDGET_SECONDS",
            )
        }
        self.addCleanup(self._restore)

    def _restore(self):
        for k, v in self._saved.items():
            setattr(H, k, v)


class TestArnlessSubmissionPaging(_Base):
    def _submission(self, key):
        return {"idempotency_key": key, "created_at": 0, "execution_input": "{}"}

    def _wire(self, pages):
        table = PagedTable(pages)
        H.boto3 = FakeBoto3(FakeDdb({os.environ["REVIEW_SUBMISSIONS_TABLE"]: table}))
        self.driven = []
        H._ensure_execution_started = lambda s: self.driven.append(s["idempotency_key"])
        return table

    def test_orphan_on_page_two_is_redriven(self):
        # Page 1 holds only a row the handler skips (no stored input), as a
        # filter that matches nothing useful on page 1 would.
        page1 = [{"idempotency_key": "legacy", "created_at": 0}]
        page2 = [self._submission("orphan-on-page-2")]
        table = self._wire([page1, page2])

        redriven = H._reconcile_arnless_submissions()

        self.assertEqual(redriven, ["orphan-on-page-2"])
        self.assertEqual(self.driven, ["orphan-on-page-2"])
        self.assertEqual(len(table.calls), 2)
        self.assertEqual(table.calls[1]["ExclusiveStartKey"], {"page": 1})
        self.assertIn("FilterExpression", table.calls[1])

    def test_page_cap_stops_scan_and_logs(self):
        table = self._wire([[self._submission(f"s{i}")] for i in range(5)])
        H.MAX_SCAN_PAGES = 2

        with self.assertLogs(H.logger, level=logging.WARNING) as cm:
            redriven = H._reconcile_arnless_submissions()

        self.assertEqual(redriven, ["s0", "s1"])
        self.assertEqual(len(table.calls), 2)
        self.assertTrue(any("scan cap reached" in m for m in cm.output))
        self.assertTrue(any("table=review_submissions" in m for m in cm.output))

    def test_time_budget_stops_scan_and_logs(self):
        self._wire([[self._submission("a")], [self._submission("b")]])
        H.SCAN_TIME_BUDGET_SECONDS = 0.0

        with self.assertLogs(H.logger, level=logging.WARNING) as cm:
            redriven = H._reconcile_arnless_submissions()

        self.assertEqual(redriven, ["a"])
        self.assertTrue(any("scan cap reached" in m for m in cm.output))

    def test_no_cap_log_when_scan_completes(self):
        self._wire([[self._submission("a")], [self._submission("b")]])
        with self.assertNoLogs(H.logger, level=logging.WARNING):
            self.assertEqual(H._reconcile_arnless_submissions(), ["a", "b"])


class TestDeadExecutionPaging(_Base):
    def _wire(self, pages, statuses):
        table = PagedTable(pages)
        H.boto3 = FakeBoto3(
            FakeDdb({os.environ["REVIEWS_TABLE"]: table}),
            FakeSfn(statuses),
        )
        self.errored = []
        H._find_submission_for_review = lambda rid: None
        H._transition_review_to_error = lambda rid, **kw: self.errored.append(rid)
        H._release_reservation = lambda rid, sub: None
        H._release_semaphore_slot = lambda rid: None
        return table

    @staticmethod
    def _review(rid):
        return {"review_id": rid, "execution_arn": f"arn:{rid}"}

    def test_dead_execution_on_page_two_is_resolved(self):
        table = self._wire(
            [[self._review("alive")], [self._review("dead-on-page-2")]],
            {"arn:alive": "RUNNING", "arn:dead-on-page-2": "FAILED"},
        )

        resolved = H._reconcile_dead_executions()

        self.assertEqual(resolved, ["dead-on-page-2"])
        self.assertEqual(self.errored, ["dead-on-page-2"])
        self.assertEqual(len(table.calls), 2)
        self.assertEqual(table.calls[1]["ExclusiveStartKey"], {"page": 1})

    def test_page_cap_stops_scan_and_logs(self):
        pages = [[self._review(f"r{i}")] for i in range(4)]
        table = self._wire(pages, {f"arn:r{i}": "FAILED" for i in range(4)})
        H.MAX_SCAN_PAGES = 3

        with self.assertLogs(H.logger, level=logging.WARNING) as cm:
            resolved = H._reconcile_dead_executions()

        self.assertEqual(resolved, ["r0", "r1", "r2"])
        self.assertEqual(len(table.calls), 3)
        self.assertTrue(any("table=reviews" in m and "scan cap reached" in m for m in cm.output))


class TestCapsFitTheLambdaTimeout(unittest.TestCase):
    def test_two_scan_budgets_fit_inside_the_cdk_timeout(self):
        ts = STACK_PATH.read_text(encoding="utf-8")
        block = ts.split("'OrphanReconcilerFunction'", 1)[1].split("environment:", 1)[0]
        match = re.search(r"timeout:\s*cdk\.Duration\.minutes\((\d+)\)", block)
        self.assertIsNotNone(match, "reconciler timeout declaration not found in pipeline-stack.ts")
        minutes = int(match.group(1))
        # Two scans run back to back; leave at least 20 s of headroom.
        self.assertLessEqual(2 * H.SCAN_TIME_BUDGET_SECONDS, minutes * 60 - 20)


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
