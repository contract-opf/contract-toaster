#!/usr/bin/env python3
"""
Gate for issue #118: no NEW DynamoDB `Scan` lands on a live path unnoticed.

`tests/test_reviews_no_scan.py` proves the `reviews` table is never scanned,
by spying named functions under moto. It says nothing about any other table,
and ARCHITECTURE.md's "no live path scans this table" reads as a posture it
does not enforce. This gate is the source-level complement: it parses every
module under `backend/src` and finds every reference to a `.scan` attribute
(a call, or an alias such as `fn = table.scan`), plus `getattr(x, "scan")` and
`get_paginator("scan")`. A site passes only if it is in `SCAN_ALLOWLIST`
below, keyed by (file, innermost enclosing function) with an exact expected
count and a one-line reason. Consequences:

  * A new `.scan(` anywhere under `backend/src` fails by default.
  * A second `.scan(` inside an allowlisted function fails (count is exact).
  * An allowlist entry whose scan has gone away fails, so the list cannot rot
    into permission for a scan that no longer exists.

Entries are of three kinds. BOUNDED scans are fine as written. NOT_DYNAMODB
are unrelated `.scan` methods (antivirus, leakage corpus). DEBT scans are
unbounded live-path reads recorded so they are visible and cannot multiply;
removing one is a production change that belongs in its own ticket, and the
entry must then be deleted (the stale-entry check enforces that).

The detector is watched red below: the same scanner runs over synthetic
sources and must flag each shape, then must pass clean source.

Run standalone: `python3 tests/test_no_live_path_scans_118.py`
Exit codes: 0 = all tests pass, 1 = one or more tests failed.
"""

from __future__ import annotations

import ast
import sys
import unittest
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "backend" / "src"

BOUNDED = "bounded"
DEBT = "debt"
NOT_DYNAMODB = "not-dynamodb"

# (path relative to backend/src, innermost enclosing function) -> (count, kind, reason)
SCAN_ALLOWLIST: dict[tuple[str, str], tuple[int, str, str]] = {
    ("admin_dashboard.py", "_pass_usage_by_review"): (
        2,
        BOUNDED,
        "model_invocations cost-outlier read; every page carries Limit and the loop "
        "stops at max_rows, so it reads at most a fixed row cap",
    ),
    ("demo_auth.py", "seed_demo_users_once"): (
        1,
        BOUNDED,
        "existence probe: Limit=1 with a one-attribute projection, one tiny read",
    ),
    ("upload_validation.py", "_run_av_scan"): (
        1,
        NOT_DYNAMODB,
        "antivirus client .scan(bytes), not a DynamoDB table",
    ),
    ("review_routes.py", "post_review_cover_note"): (
        1,
        NOT_DYNAMODB,
        "LeakageScanner.scan over in-memory text, not a DynamoDB table",
    ),
    ("users.py", "_scan_all_users"): (
        2,
        DEBT,
        "users table, paginated full scan (#107); reached by GET /api/users and "
        "PATCH /api/users/{sub}; no index, small per tenant, still unbounded in principle",
    ),
    ("admin_dashboard.py", "get_spend_ledger"): (
        2,
        DEBT,
        "daily-spend table, paginated full scan of every day ever written to return "
        "at most N days, on every AdminSettings mount; PK is spend_date so "
        "BatchGetItem over N keys is the right shape (#118)",
    ),
    ("playbook_versions.py", "list_all_version_playbook_ids"): (
        1,
        DEBT,
        "playbook_versions, projected paginated scan per GET /api/playbooks catalog "
        "load; cost grows with versions ever uploaded across all playbooks (#118, "
        "needs an owner decision: memoise vs a maintained id list)",
    ),
}


class _Finder(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: list[str] = []
        self.hits: list[tuple[str, int]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def _hit(self, node: ast.expr) -> None:
        self.hits.append((self.stack[-1] if self.stack else "<module>", node.lineno))

    def visit_Attribute(self, node: ast.Attribute) -> None:  # noqa: N802
        if node.attr == "scan":
            self._hit(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name == "get_paginator":
            candidates = node.args[:1]
        elif name == "getattr":
            candidates = node.args[1:2]
        else:
            candidates = []
        for arg in candidates:
            if isinstance(arg, ast.Constant) and str(arg.value).lower() == "scan":
                self._hit(node)
        self.generic_visit(node)


def find_scans(source: str) -> list[tuple[str, int]]:
    """(innermost enclosing function or <module>, line) for every scan reference."""
    finder = _Finder()
    finder.visit(ast.parse(source))
    return finder.hits


def _observed() -> Counter[tuple[str, str]]:
    seen: Counter[tuple[str, str]] = Counter()
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        for scope, _line in find_scans(path.read_text(encoding="utf-8")):
            seen[(rel, scope)] += 1
    return seen


class NoUnreviewedScanTests(unittest.TestCase):
    def test_every_scan_under_backend_src_is_allowlisted_with_its_exact_count(self) -> None:
        problems = []
        for key, count in sorted(_observed().items()):
            if key not in SCAN_ALLOWLIST:
                problems.append(f"unreviewed scan: {key[0]}::{key[1]} x{count}")
            elif SCAN_ALLOWLIST[key][0] != count:
                problems.append(
                    f"{key[0]}::{key[1]} has {count} scan reference(s), allowlist says "
                    f"{SCAN_ALLOWLIST[key][0]}"
                )
        self.assertFalse(
            problems,
            "\n".join(problems)
            + "\nA new Scan on a live path needs an index or BatchGetItem instead; if it "
            "is genuinely bounded, add it to SCAN_ALLOWLIST with a reason.",
        )

    def test_no_allowlist_entry_outlives_its_scan(self) -> None:
        observed = _observed()
        stale = sorted(f"{f}::{fn}" for (f, fn) in SCAN_ALLOWLIST if (f, fn) not in observed)
        self.assertFalse(stale, f"allowlisted scan no longer exists, delete the entry: {stale}")

    def test_every_entry_has_a_real_reason_and_a_known_kind(self) -> None:
        for key, (count, kind, reason) in SCAN_ALLOWLIST.items():
            self.assertGreater(count, 0, key)
            self.assertIn(kind, {BOUNDED, DEBT, NOT_DYNAMODB}, key)
            self.assertGreaterEqual(len(reason.split()), 5, f"{key}: reason too thin")

    def test_the_sites_named_by_the_issue_are_recorded(self) -> None:
        recorded = set(SCAN_ALLOWLIST)
        for key in (
            ("users.py", "_scan_all_users"),
            ("admin_dashboard.py", "get_spend_ledger"),
            ("playbook_versions.py", "list_all_version_playbook_ids"),
            ("admin_dashboard.py", "_pass_usage_by_review"),
        ):
            self.assertIn(key, recorded)


class DetectorHonestyTests(unittest.TestCase):
    """WATCHED RED: the scanner must flag every shape, and pass clean code."""

    def test_flags_a_direct_call(self) -> None:
        self.assertEqual(find_scans("def f(t):\n    return t.scan()\n"), [("f", 2)])

    def test_flags_a_chained_call_and_a_method_alias(self) -> None:
        self.assertEqual(len(find_scans("def f(t):\n    return t.Table('x').scan(Limit=1)\n")), 1)
        self.assertEqual(len(find_scans("def f(t):\n    fn = t.scan\n    return fn()\n")), 1)

    def test_flags_paginator_and_getattr_spellings(self) -> None:
        self.assertEqual(len(find_scans("def f(c):\n    return c.get_paginator('scan')\n")), 1)
        self.assertEqual(len(find_scans("def f(t):\n    return getattr(t, 'scan')()\n")), 1)

    def test_module_level_scan_is_attributed_to_module(self) -> None:
        self.assertEqual(find_scans("T.scan()\n"), [("<module>", 1)])

    def test_passes_query_and_get_item(self) -> None:
        clean = (
            "def f(t, c):\n    t.query()\n    t.get_item()\n    return c.get_paginator('query')\n"
        )
        self.assertEqual(find_scans(clean), [])

    def test_a_scan_in_a_new_function_of_an_allowlisted_file_is_not_covered(self) -> None:
        hits = find_scans("def brand_new_reader(t):\n    return t.scan()\n")
        self.assertNotIn(("users.py", hits[0][0]), SCAN_ALLOWLIST)


def _run_tests() -> int:
    suite = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(_run_tests())
