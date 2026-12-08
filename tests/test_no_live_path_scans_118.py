#!/usr/bin/env python3
"""
Gate for issue #118: no NEW DynamoDB `Scan` lands on a live path unnoticed.

`tests/test_reviews_no_scan.py` proves the `reviews` table is never scanned,
by spying named functions under moto. It says nothing about any other table,
and ARCHITECTURE.md's "no live path scans this table" reads as a posture it
does not enforce. This gate is the source-level complement: it parses every
module under the GATED_ROOTS (`backend/src` and `scripts/`, the latter because
the backend imports `scripts/leakage_scan.py` at runtime; `infra/lambda` is
NOT gated) and finds every:

  * `.scan` attribute reference (a call, or an alias such as `fn = t.scan`),
  * PartiQL entry point (`execute_statement`, `batch_execute_statement`,
    `execute_transaction`): a PartiQL SELECT without a key condition is a scan,
  * `getattr(x, "scan")` and `get_paginator("scan")`, positional or as
    `get_paginator(operation_name="scan")`.

A site passes only if it is in `SCAN_ALLOWLIST`, keyed by (repo-relative file,
innermost enclosing function) with an exact expected count, a kind and a
reason. Consequences:

  * A new scan anywhere in a gated root fails by default.
  * A second scan inside an allowlisted function fails (count is exact).
  * An allowlist entry whose scan has gone away fails, so the list cannot rot
    into permission for a scan that no longer exists.
  * A BOUNDED entry additionally requires every scan CALL in that function to
    pass a `Limit=` keyword, so deleting the bound turns the gate red.

Kinds: BOUNDED scans are fine as written (and must keep their `Limit`).
NOT_DYNAMODB are unrelated `.scan` methods (antivirus, leakage corpus). DEBT
scans are unbounded live-path reads recorded so they are visible and cannot
multiply; removing one is a production change that belongs in its own ticket,
and the entry must then be deleted (the stale-entry check enforces that).
MAINTENANCE scans are offline one-shot backfills (the playbook catalog
rebuild): an unbounded scan that is allowed BECAUSE no request can reach it,
which `test_maintenance_scans_are_unreachable_from_backend_src` enforces by
failing if any other module under `backend/src` mentions the function.

Issue #118's two live-path DEBT entries (the daily-spend scan and the
playbook-catalog scan) are gone: the spend ledger reads `BatchGetItem` over
the N requested days and the catalog is one `GetItem` of a maintained record.

The detector and the comparison are watched red below: each runs over
synthetic input and must flag every shape, then must pass clean input.

Run standalone: `python3 tests/test_no_live_path_scans_118.py`
Exit codes: 0 = all tests pass, 1 = one or more tests failed.
"""

from __future__ import annotations

import ast
import sys
import unittest
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar

REPO_ROOT = Path(__file__).resolve().parents[1]
GATED_ROOTS = (REPO_ROOT / "backend" / "src", REPO_ROOT / "scripts")

BOUNDED = "bounded"
DEBT = "debt"
NOT_DYNAMODB = "not-dynamodb"
MAINTENANCE = "maintenance"

PARTIQL_NAMES = frozenset({"execute_statement", "batch_execute_statement", "execute_transaction"})

Key = tuple[str, str]
Entry = tuple[int, str, str]

_LEAKAGE = "LeakageScanner.scan over in-memory text, not a DynamoDB table"

# (repo-relative path, innermost enclosing function) -> (count, kind, reason)
SCAN_ALLOWLIST: dict[Key, Entry] = {
    ("backend/src/admin_dashboard.py", "_pass_usage_by_review"): (
        2,
        BOUNDED,
        "model_invocations cost-outlier read; every page carries Limit and the loop "
        "stops at max_rows, so it reads at most a fixed row cap",
    ),
    ("backend/src/demo_auth.py", "seed_demo_users_once"): (
        1,
        BOUNDED,
        "existence probe: Limit=1 with a one-attribute projection, one tiny read",
    ),
    ("backend/src/upload_validation.py", "_run_av_scan"): (
        1,
        NOT_DYNAMODB,
        "antivirus client .scan(bytes), not a DynamoDB table",
    ),
    ("backend/src/review_routes.py", "post_review_cover_note"): (1, NOT_DYNAMODB, _LEAKAGE),
    ("scripts/leakage_scan.py", "main"): (2, NOT_DYNAMODB, _LEAKAGE),
    ("scripts/leakage_scan.py", "scan_model_output"): (1, NOT_DYNAMODB, _LEAKAGE),
    ("scripts/leakage_scan.py", "_scan_critic_delta_fields"): (3, NOT_DYNAMODB, _LEAKAGE),
    ("scripts/leakage_scan.py", "_scan_block_edit_fields"): (2, NOT_DYNAMODB, _LEAKAGE),
    ("scripts/leakage_scan.py", "_scan_issue_fields"): (1, NOT_DYNAMODB, _LEAKAGE),
    ("scripts/leakage_scan.py", "_scan_text_field"): (1, NOT_DYNAMODB, _LEAKAGE),
    ("backend/src/users.py", "_scan_all_users"): (
        2,
        DEBT,
        "users table, paginated full scan (#107); reached by GET /api/users and "
        "PATCH /api/users/{sub}; no index, small per tenant, still unbounded in principle",
    ),
    ("backend/src/playbook_versions.py", "rebuild_playbook_catalog"): (
        1,
        MAINTENANCE,
        "offline one-time backfill of the playbook catalog record (#118): one projected "
        "paginated scan of playbook_versions, run from deploy/dts/bootstrap.py and "
        "scripts/rebuild_playbook_catalog.py, unreachable from any request path",
    ),
}


class _Finder(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: list[str] = []
        # (scope, line, is_call, has_limit)
        self.hits: list[tuple[str, int, bool, bool]] = []
        self._handled: set[int] = set()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def _hit(self, node: ast.expr, *, is_call: bool = False, has_limit: bool = False) -> None:
        scope = self.stack[-1] if self.stack else "<module>"
        self.hits.append((scope, node.lineno, is_call, has_limit))

    def visit_Attribute(self, node: ast.Attribute) -> None:  # noqa: N802
        if id(node) not in self._handled and (node.attr == "scan" or node.attr in PARTIQL_NAMES):
            self._hit(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        func = node.func
        if isinstance(func, ast.Attribute) and (func.attr == "scan" or func.attr in PARTIQL_NAMES):
            self._handled.add(id(func))
            self._hit(
                node,
                is_call=True,
                has_limit=any(kw.arg == "Limit" for kw in node.keywords),
            )
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        candidates: list[ast.expr] = []
        if name == "get_paginator":
            candidates = node.args[:1] + [
                kw.value for kw in node.keywords if kw.arg == "operation_name"
            ]
        elif name == "getattr":
            candidates = node.args[1:2]
        for arg in candidates:
            if isinstance(arg, ast.Constant) and str(arg.value).lower() == "scan":
                self._hit(node)
        self.generic_visit(node)


def find_scan_sites(source: str) -> list[tuple[str, int, bool, bool]]:
    """(scope, line, is_call, has_limit_keyword) for every scan reference."""
    finder = _Finder()
    finder.visit(ast.parse(source))
    return finder.hits


def find_scans(source: str) -> list[tuple[str, int]]:
    """(innermost enclosing function or <module>, line) for every scan reference."""
    return [(scope, line) for scope, line, _c, _l in find_scan_sites(source)]


def _gated_files() -> list[tuple[str, Path]]:
    files = [p for root in GATED_ROOTS for p in sorted(root.rglob("*.py"))]
    return [(p.relative_to(REPO_ROOT).as_posix(), p) for p in files]


def _observed() -> tuple[Counter[Key], dict[Key, bool]]:
    """Counts per (file, function), and whether EVERY scan call there has Limit."""
    seen: Counter[Key] = Counter()
    all_limited: dict[Key, bool] = {}
    for rel, path in _gated_files():
        for scope, _line, is_call, has_limit in find_scan_sites(path.read_text(encoding="utf-8")):
            key = (rel, scope)
            seen[key] += 1
            # A bare reference (alias, getattr) cannot be shown bounded.
            all_limited[key] = all_limited.get(key, True) and is_call and has_limit
    return seen, all_limited


def compare(
    observed: Mapping[Key, int],
    allowlist: Mapping[Key, Entry],
    limited: Mapping[Key, bool] | None = None,
) -> list[str]:
    """Every way `observed` disagrees with `allowlist`; empty means the gate passes."""
    problems: list[str] = []
    for key, count in sorted(observed.items()):
        if key not in allowlist:
            problems.append(f"unreviewed scan: {key[0]}::{key[1]} x{count}")
        elif allowlist[key][0] != count:
            problems.append(
                f"{key[0]}::{key[1]} has {count} scan reference(s), allowlist says "
                f"{allowlist[key][0]}"
            )
    for key in sorted(allowlist):
        if key not in observed:
            problems.append(f"stale allowlist entry, delete it: {key[0]}::{key[1]}")
        elif allowlist[key][1] == BOUNDED and limited is not None and not limited.get(key, False):
            problems.append(f"bounded scan lost its Limit= keyword: {key[0]}::{key[1]}")
    return problems


class NoUnreviewedScanTests(unittest.TestCase):
    def test_the_real_tree_matches_the_allowlist(self) -> None:
        observed, limited = _observed()
        problems = compare(observed, SCAN_ALLOWLIST, limited)
        self.assertFalse(
            problems,
            "\n".join(problems)
            + "\nA new Scan on a live path needs an index or BatchGetItem instead; if it "
            "is genuinely bounded, add it to SCAN_ALLOWLIST with a reason.",
        )

    def test_every_entry_has_a_real_reason_and_a_known_kind(self) -> None:
        for key, (count, kind, reason) in SCAN_ALLOWLIST.items():
            self.assertGreater(count, 0, key)
            self.assertIn(kind, {BOUNDED, DEBT, NOT_DYNAMODB, MAINTENANCE}, key)
            self.assertGreaterEqual(len(reason.split()), 5, f"{key}: reason too thin")

    def test_the_sites_named_by_the_issue_are_recorded(self) -> None:
        for key in (
            ("backend/src/users.py", "_scan_all_users"),
            ("backend/src/admin_dashboard.py", "_pass_usage_by_review"),
        ):
            self.assertIn(key, SCAN_ALLOWLIST)

    def test_the_two_118_live_path_scans_are_gone(self) -> None:
        # Resolved by #118: BatchGetItem over the requested days, and one
        # maintained catalog record. Neither may come back as an allowlist entry.
        for key in (
            ("backend/src/admin_dashboard.py", "get_spend_ledger"),
            ("backend/src/playbook_versions.py", "list_all_version_playbook_ids"),
        ):
            self.assertNotIn(key, SCAN_ALLOWLIST)

    def test_maintenance_scans_are_unreachable_from_backend_src(self) -> None:
        # A MAINTENANCE scan is allowed because no request can reach it, so no
        # module under backend/src may mention the function, whatever its file.
        for (_rel, func), (_count, kind, _reason) in SCAN_ALLOWLIST.items():
            if kind != MAINTENANCE:
                continue
            for path in sorted((REPO_ROOT / "backend" / "src").rglob("*.py")):
                relpath = path.relative_to(REPO_ROOT).as_posix()
                self.assertFalse(
                    mentions_name(path.read_text(encoding="utf-8"), func),
                    f"{relpath}: references maintenance scan {func}()",
                )


def mentions_name(source: str, func: str) -> bool:
    """True if `source` refers to `func` as a name, attribute, or import
    (`from m import func`, with or without `as x`)."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr == func:
            return True
        if isinstance(node, ast.Name) and node.id == func:
            return True
        if isinstance(node, ast.alias) and node.name == func:
            return True
    return False


class MentionDetectorHonestyTests(unittest.TestCase):
    """WATCHED RED: every way of reaching a maintenance function is caught."""

    def test_flags_each_spelling(self) -> None:
        for src in (
            "x = pv.rebuild_playbook_catalog(d)\n",
            "from src.pv import rebuild_playbook_catalog\n",
            "from src.pv import rebuild_playbook_catalog as go\n",
            "def f():\n    return rebuild_playbook_catalog(d)\n",
        ):
            self.assertTrue(mentions_name(src, "rebuild_playbook_catalog"), src)

    def test_passes_unrelated_code(self) -> None:
        self.assertFalse(
            mentions_name("from src.pv import refresh_catalog_entry\n", "rebuild_playbook_catalog")
        )


class ComparisonHonestyTests(unittest.TestCase):
    """WATCHED RED: `compare` fed synthetic counts must flag each disagreement."""

    ALLOW: ClassVar[dict[Key, Entry]] = {
        ("a.py", "f"): (1, DEBT, "a recorded debt scan for the test"),
        ("b.py", "g"): (1, BOUNDED, "a recorded bounded scan for the test"),
    }

    def test_exact_match_passes(self) -> None:
        self.assertEqual(
            compare({("a.py", "f"): 1, ("b.py", "g"): 1}, self.ALLOW, {("b.py", "g"): True}), []
        )

    def test_an_unreviewed_site_fails(self) -> None:
        got = compare({("a.py", "f"): 1, ("b.py", "g"): 1, ("c.py", "h"): 1}, self.ALLOW)
        self.assertEqual(got, ["unreviewed scan: c.py::h x1"])

    def test_a_changed_count_fails(self) -> None:
        got = compare({("a.py", "f"): 2, ("b.py", "g"): 1}, self.ALLOW)
        self.assertEqual(len(got), 1)
        self.assertIn("a.py::f has 2", got[0])

    def test_a_stale_entry_fails(self) -> None:
        got = compare({("a.py", "f"): 1}, self.ALLOW)
        self.assertEqual(got, ["stale allowlist entry, delete it: b.py::g"])

    def test_a_bounded_entry_that_lost_its_limit_fails(self) -> None:
        got = compare({("a.py", "f"): 1, ("b.py", "g"): 1}, self.ALLOW, {("b.py", "g"): False})
        self.assertEqual(got, ["bounded scan lost its Limit= keyword: b.py::g"])

    def test_a_debt_entry_needs_no_limit(self) -> None:
        got = compare({("a.py", "f"): 1, ("b.py", "g"): 1}, self.ALLOW, {("b.py", "g"): True})
        self.assertEqual(got, [])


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

    def test_flags_the_keyword_paginator(self) -> None:
        src = "def f(c):\n    return c.get_paginator(operation_name='scan')\n"
        self.assertEqual(find_scans(src), [("f", 2)])

    def test_flags_every_partiql_entry_point(self) -> None:
        for name in sorted(PARTIQL_NAMES):
            src = "def f(c):\n    return c." + name + '(Statement="q")\n'
            self.assertEqual(find_scans(src), [("f", 2)], name)

    def test_module_level_scan_is_attributed_to_module(self) -> None:
        self.assertEqual(find_scans("T.scan()\n"), [("<module>", 1)])

    def test_a_call_is_counted_once_and_limit_is_read_from_keywords(self) -> None:
        self.assertEqual(
            find_scan_sites("def f(t):\n    t.scan(Limit=1)\n"), [("f", 2, True, True)]
        )
        self.assertEqual(find_scan_sites("def f(t):\n    t.scan()\n"), [("f", 2, True, False)])

    def test_passes_query_and_get_item(self) -> None:
        clean = (
            "def f(t, c):\n    t.query()\n    t.get_item()\n    return c.get_paginator('query')\n"
        )
        self.assertEqual(find_scans(clean), [])


def _run_tests() -> int:
    suite = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(_run_tests())
