#!/usr/bin/env python3
"""
Issue #229: the orphan reconciler's two scans must follow LastEvaluatedKey,
bound their work per run, and RESUME across runs.

DynamoDB applies a FilterExpression after reading up to 1 MB per page, so a
single scan() sees only the first page. A cap alone is not enough: terminal
rows never leave these tables, so a scan that restarted at the front every run
would re-read the same first pages forever and never reach a row past the cap.
The handler therefore saves a resume cursor in a checkpoint item in the
semaphore table and wraps to the start when a scan completes.

Offline: a stubbed table models a real Scan (ordered items, a page size,
ExclusiveStartKey / LastEvaluatedKey) and a stubbed checkpoint table stands in
for the semaphore table. A fake clock drives the time budget.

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

os.environ["REVIEWS_TABLE"] = "reviews-test"
os.environ["REVIEW_SUBMISSIONS_TABLE"] = "submissions-test"
os.environ["SEMAPHORE_TABLE"] = "semaphore-test"
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

# Load by path under a unique name: six infra/lambda bundles all ship a
# module called `handler` (see tests/README.md, "The `handler` collision").
_spec = importlib.util.spec_from_file_location("orphan_reconciler_handler_229", HANDLER_PATH)
assert _spec and _spec.loader
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)


class ScanTable:
    """A real-Scan model: items in key order, `page_size` per page,
    ExclusiveStartKey = the key of the last item already returned,
    LastEvaluatedKey present while more items remain."""

    def __init__(self, items, key_attr, page_size=1):
        self.items = items
        self.key_attr = key_attr
        self.page_size = page_size
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        start = 0
        if "ExclusiveStartKey" in kwargs:
            wanted = kwargs["ExclusiveStartKey"][self.key_attr]
            start = next(i for i, it in enumerate(self.items) if it[self.key_attr] == wanted) + 1
        page = self.items[start : start + self.page_size]
        resp = {"Items": [dict(i) for i in page]}
        if start + self.page_size < len(self.items):
            resp["LastEvaluatedKey"] = {self.key_attr: page[-1][self.key_attr]}
        return resp


class CheckpointTable:
    """The semaphore table, as far as the cursor is concerned."""

    def __init__(self):
        self.items = {}

    def get_item(self, Key):
        item = self.items.get(Key["lock_name"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item):
        self.items[Item["lock_name"]] = dict(Item)

    def delete_item(self, Key):
        self.items.pop(Key["lock_name"], None)

    def cursor(self, label):
        item = self.items.get(H._CURSOR_KEY_PREFIX + label)
        return item["cursor"] if item else None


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


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeSfn:
    """describe_execution costs `cost_s` of fake time (a slow page)."""

    def __init__(self, statuses, clock, cost_s=0.0):
        self.statuses, self.clock, self.cost_s = statuses, clock, cost_s
        self.described = []

    def describe_execution(self, executionArn):
        self.described.append(executionArn)
        self.clock.t += self.cost_s
        return {"executionArn": executionArn, "status": self.statuses.get(executionArn, "RUNNING")}


class _Base(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: getattr(H, k)
            for k in (
                "boto3",
                "_now",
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
        self.clock = FakeClock()
        H._now = self.clock
        self.checkpoint = CheckpointTable()

    def _restore(self):
        for k, v in self._saved.items():
            setattr(H, k, v)

    def _tables(self, **named):
        named[os.environ["SEMAPHORE_TABLE"]] = self.checkpoint
        return FakeDdb(named)


class TestArnlessSubmissionPaging(_Base):
    @staticmethod
    def _orphan(key):
        return {"idempotency_key": key, "created_at": 0, "execution_input": "{}"}

    @staticmethod
    def _skipped(key):
        # A row the handler never redrives (no stored input) and which never
        # leaves the table, like a terminal row.
        return {"idempotency_key": key, "created_at": 0}

    def _wire(self, items, page_size=1):
        table = ScanTable(items, "idempotency_key", page_size)
        H.boto3 = FakeBoto3(self._tables(**{os.environ["REVIEW_SUBMISSIONS_TABLE"]: table}))
        self.driven = []
        H._ensure_execution_started = lambda s: self.driven.append(s["idempotency_key"])
        return table

    def test_orphan_on_page_two_is_redriven(self):
        table = self._wire([self._skipped("legacy"), self._orphan("orphan-on-page-2")])

        redriven = H._reconcile_arnless_submissions()

        self.assertEqual(redriven, ["orphan-on-page-2"])
        self.assertEqual(len(table.calls), 2)
        self.assertEqual(table.calls[1]["ExclusiveStartKey"], {"idempotency_key": "legacy"})
        self.assertIn("FilterExpression", table.calls[1])

    def test_orphan_past_the_page_cap_is_reached_by_a_later_run(self):
        # Pages 1..5 hold nothing to redrive and stay in the table forever; the
        # orphan is on page 6 and the cap is 2 pages per run.
        items = [self._skipped(f"s{i}") for i in range(5)] + [self._orphan("orphan-p6")]
        table = self._wire(items)
        H.MAX_SCAN_PAGES = 2

        with self.assertLogs(H.logger, level=logging.WARNING) as cm:
            run1 = H._reconcile_arnless_submissions()
        self.assertEqual(run1, [])
        self.assertTrue(
            any("cap=pages" in m and "table=review_submissions" in m for m in cm.output)
        )
        self.assertIsNotNone(self.checkpoint.cursor("review_submissions"))

        with self.assertLogs(H.logger, level=logging.WARNING):
            run2 = H._reconcile_arnless_submissions()
        self.assertEqual(run2, [])

        run3 = H._reconcile_arnless_submissions()  # pages 5-6: reaches the orphan, scan ends
        self.assertEqual(run3, ["orphan-p6"])
        self.assertEqual(self.driven, ["orphan-p6"])
        # Each run resumed after the previous run's last page, not from the front.
        starts = [c.get("ExclusiveStartKey") for c in table.calls]
        self.assertEqual(starts[0], None)
        self.assertEqual(starts[2], {"idempotency_key": "s1"})
        self.assertEqual(starts[4], {"idempotency_key": "s3"})
        # Completing the scan cleared the cursor, so the next run wraps to the start.
        self.assertIsNone(self.checkpoint.cursor("review_submissions"))
        calls_before = len(table.calls)
        H._reconcile_arnless_submissions()
        self.assertNotIn("ExclusiveStartKey", table.calls[calls_before])

    def test_time_budget_stops_per_item_and_logs_time(self):
        table = self._wire([self._orphan(k) for k in ("a", "b", "c")], page_size=3)
        H.SCAN_TIME_BUDGET_SECONDS = 5.0
        redrive = H._ensure_execution_started

        def slow(submission):
            redrive(submission)
            self.clock.t += 3.0

        H._ensure_execution_started = slow

        with self.assertLogs(H.logger, level=logging.WARNING) as cm:
            run1 = H._reconcile_arnless_submissions()

        # t=0 -> a (3s), t=3 -> b (6s), t=6 >= 5 -> stop before c, mid-page.
        self.assertEqual(run1, ["a", "b"])
        self.assertTrue(any("cap=time" in m for m in cm.output))
        self.assertEqual(self.checkpoint.cursor("review_submissions"), '{"idempotency_key": "b"}')
        self.clock.t = 0.0
        run2 = H._reconcile_arnless_submissions()
        self.assertEqual(run2, ["c"])
        self.assertEqual(table.calls[1]["ExclusiveStartKey"], {"idempotency_key": "b"})

    def test_no_cap_log_and_no_cursor_when_scan_completes(self):
        self._wire([self._orphan("a"), self._orphan("b")])
        with self.assertNoLogs(H.logger, level=logging.WARNING):
            self.assertEqual(H._reconcile_arnless_submissions(), ["a", "b"])
        self.assertIsNone(self.checkpoint.cursor("review_submissions"))


class TestDeadExecutionPaging(_Base):
    def _wire(self, items, statuses, page_size=1, cost_s=0.0):
        table = ScanTable(items, "review_id", page_size)
        self.sfn = FakeSfn(statuses, self.clock, cost_s)
        H.boto3 = FakeBoto3(self._tables(**{os.environ["REVIEWS_TABLE"]: table}), self.sfn)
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
            [self._review("alive"), self._review("dead-on-page-2")],
            {"arn:alive": "RUNNING", "arn:dead-on-page-2": "FAILED"},
        )

        resolved = H._reconcile_dead_executions()

        self.assertEqual(resolved, ["dead-on-page-2"])
        self.assertEqual(self.errored, ["dead-on-page-2"])
        self.assertEqual(table.calls[1]["ExclusiveStartKey"], {"review_id": "alive"})

    def test_dead_execution_past_the_page_cap_is_reached_by_a_later_run(self):
        # Live (RUNNING) reviews stay in the table and match the filter every
        # run; the dead one sits past the cap.
        items = [self._review(f"live{i}") for i in range(5)] + [self._review("dead")]
        self._wire(items, {"arn:dead": "FAILED"})
        H.MAX_SCAN_PAGES = 2

        with self.assertLogs(H.logger, level=logging.WARNING) as cm:
            self.assertEqual(H._reconcile_dead_executions(), [])
        self.assertTrue(any("cap=pages" in m and "table=reviews" in m for m in cm.output))
        with self.assertLogs(H.logger, level=logging.WARNING):
            self.assertEqual(H._reconcile_dead_executions(), [])
        self.assertEqual(H._reconcile_dead_executions(), ["dead"])
        self.assertIsNone(self.checkpoint.cursor("reviews"))

    def test_one_slow_page_stops_in_time_and_resumes_mid_page(self):
        # One page of ten live reviews, each describe_execution costing 10 s of
        # fake time, budget 25 s: the check is per item, so the run stops after
        # three describes (30 s), not after the whole page (100 s).
        items = [self._review(f"r{i}") for i in range(10)]
        self._wire(items, {}, page_size=10, cost_s=10.0)
        H.SCAN_TIME_BUDGET_SECONDS = 25.0

        with self.assertLogs(H.logger, level=logging.WARNING) as cm:
            self.assertEqual(H._reconcile_dead_executions(), [])

        self.assertEqual(len(self.sfn.described), 3)
        self.assertLessEqual(self.clock.t, 25.0 + 10.0)  # budget + one in-flight item
        self.assertTrue(any("cap=time" in m for m in cm.output))
        self.assertEqual(self.checkpoint.cursor("reviews"), '{"review_id": "r2"}')

        # The next run picks up after r2 instead of re-describing r0..r2.
        self.clock.t = 0.0
        self.sfn.described.clear()
        with self.assertLogs(H.logger, level=logging.WARNING):
            H._reconcile_dead_executions()
        self.assertEqual(self.sfn.described[0], "arn:r3")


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
