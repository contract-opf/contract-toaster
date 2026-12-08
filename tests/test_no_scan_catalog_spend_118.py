#!/usr/bin/env python3
"""
Issue #118: the playbook catalog and the daily-spend ledger no longer scan.

Two live-path reads used to scan a whole table:

  * `GET /api/playbooks` scanned `playbook_versions` (every version ever
    uploaded, across every playbook) and then read three more things per
    playbook. It is now ONE `GetItem` of a catalog record the writers maintain
    (`playbook_versions.read_catalog_record` / `refresh_catalog_entry`), seeded
    for existing deployments by the offline `rebuild_playbook_catalog`.
  * `GET /api/admin/spend?days=N` scanned `daily_spend` (every day ever
    written) to return at most N. Its PK is `spend_date`, so it is now
    `BatchGetItem` over the N date keys.

What this proves, under moto:

  1. The catalog stays correct across upload -> activate -> new version ->
     rollback -> a second playbook -> notes -> rename -> remove, with each step
     read back through the real `_load_playbook_catalog`.
  2. The backfill reproduces what the old scan-based read would have returned,
     computed here INDEPENDENTLY from a scan + the per-playbook reads.
  3. The read path issues exactly one GetItem and no Scan/Query/batch (spy).
  4. Spend: N days returns exactly the rows that exist, including missing days
     as absent; a window over 100 days is split into batches of at most 100;
     UnprocessedKeys are retried and, past the bound, fail loudly (503).
  5. A writer that fails to refresh the catalog does not fail the admin action.

Run standalone: `python3 tests/test_no_scan_catalog_spend_118.py`.
Exit codes: 0 = all tests pass, 1 = one or more tests failed.
"""

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = REPO_ROOT / "backend"
SCRIPTS_DIR = REPO_ROOT / "scripts"

for _p in (BACKEND_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("REVIEWS_TABLE", "contract-toaster-reviews-test")
os.environ.setdefault("PLAYBOOKS_TABLE", "contract-toaster-playbooks-test")
os.environ.setdefault("PLAYBOOK_VERSIONS_TABLE", "contract-toaster-playbook-versions-test")
os.environ.setdefault("AUDIT_TABLE", "contract-toaster-audit-test")
os.environ.setdefault("DAILY_SPEND_TABLE", "contract-toaster-daily-spend-test")
os.environ.setdefault("MODEL_SETTINGS_TABLE", "contract-toaster-model-settings-test")
os.environ.setdefault("UPLOADS_BUCKET", "contract-toaster-uploads-test")
os.environ.setdefault("OUTPUTS_BUCKET", "contract-toaster-outputs-test")
os.environ.setdefault("ENV_NAME", "dev")

import boto3  # noqa: E402, I001
from fastapi import HTTPException  # noqa: E402
from moto import mock_aws  # noqa: E402

import seed_active_bundle  # noqa: E402
import src.admin_dashboard as admin_dashboard  # noqa: E402
import src.playbook_versions as playbook_versions  # noqa: E402
import src.review_routes as review_routes  # noqa: E402
import src.reviews as reviews  # noqa: E402

ADMIN = {"cognito_sub": "admin-1", "email": "admin-1@example.com", "is_admin": True}
NOW = 1_800_000_000.0  # a fixed instant: 2027-01-15 08:00 UTC


class SpyTable:
    """Delegates to a real moto table and records every operation name (and
    its keyword arguments, in `kwargs_log`)."""

    def __init__(
        self,
        real: Any,
        calls: list[tuple[str, str]],
        name: str,
        kwargs_log: list[tuple[str, dict[str, Any]]] | None = None,
    ) -> None:
        self._real = real
        self._calls = calls
        self._name = name
        self._kwargs_log = kwargs_log if kwargs_log is not None else []

    def __getattr__(self, attr: str) -> Any:
        target = getattr(self._real, attr)
        if callable(target):

            def wrapper(*args: Any, **kwargs: Any) -> Any:
                self._calls.append((self._name, attr))
                self._kwargs_log.append((attr, dict(kwargs)))
                return target(*args, **kwargs)

            return wrapper
        return target


class SpyResource:
    """Delegates to a real moto resource; records table ops and batch_get_item."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.calls: list[tuple[str, str]] = []
        self.kwargs_log: list[tuple[str, dict[str, Any]]] = []
        self.batch_get_calls: list[dict[str, Any]] = []

    def Table(self, name: str) -> SpyTable:  # noqa: N802 - boto3 API name
        return SpyTable(self._real.Table(name), self.calls, name, self.kwargs_log)

    def batch_get_item(self, **kwargs: Any) -> Any:
        self.calls.append(("<resource>", "batch_get_item"))
        self.batch_get_calls.append(kwargs)
        return self._real.batch_get_item(**kwargs)

    def ops(self, *names: str) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[1] in names]

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._real, attr)


def _create_tables(ddb: Any) -> None:
    ddb.create_table(
        TableName=os.environ["PLAYBOOKS_TABLE"],
        KeySchema=[{"AttributeName": "playbook_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "playbook_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=os.environ["PLAYBOOK_VERSIONS_TABLE"],
        KeySchema=[
            {"AttributeName": "playbook_id", "KeyType": "HASH"},
            {"AttributeName": "version", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "playbook_id", "AttributeType": "S"},
            {"AttributeName": "version", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=os.environ["AUDIT_TABLE"],
        KeySchema=[
            {"AttributeName": "partition", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "partition", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=os.environ["DAILY_SPEND_TABLE"],
        KeySchema=[{"AttributeName": "spend_date", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "spend_date", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=os.environ["MODEL_SETTINGS_TABLE"],
        KeySchema=[{"AttributeName": "setting_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "setting_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


class CatalogTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._mock_aws = mock_aws()
        self._mock_aws.start()
        self.ddb = boto3.resource("dynamodb", region_name="us-east-1")
        _create_tables(self.ddb)
        self._tmp = tempfile.TemporaryDirectory()
        self.registry_path = Path(self._tmp.name) / "registry.json"
        # "reg-one" is a registry playbook with NO version rows and no DB trace.
        self.registry_path.write_text(
            json.dumps(
                {
                    "playbooks": {
                        "reg-one": {"playbook_id": "reg-one", "display_name": "Registry One"},
                        "reg-test": {"playbook_id": "reg-test", "test_only": True},
                    }
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()
        self._mock_aws.stop()

    # -- helpers ------------------------------------------------------------

    def upload(self, playbook_id: str, version: str) -> str:
        content_hash = f"sha256:{playbook_id}-{version}"
        playbook_versions.record_playbook_version_upload(
            playbook_id,
            version,
            "uploader",
            self.ddb,
            content_hash=content_hash,
            artifact_kind="opf-0.6",
            storage_key=f"playbooks/{playbook_id}/{version}.json",
        )
        return content_hash

    def approve_and_activate(self, playbook_id: str, version: str) -> None:
        content_hash = f"sha256:{playbook_id}-{version}"
        playbook_versions.record_legal_approval(
            playbook_id, version, content_hash, "approver", self.ddb
        )
        playbook_versions.activate_release_bundle(playbook_id, version, "activator", self.ddb)

    def catalog(self, ddb: Any = None) -> dict[str, dict[str, Any]]:
        rows = review_routes._load_playbook_catalog(self.registry_path, ddb or self.ddb)
        return {r["playbook_id"]: r for r in rows}


class CatalogLifecycleTests(CatalogTestBase):
    def test_registry_playbook_with_no_db_trace_is_coming_soon(self) -> None:
        cat = self.catalog()
        self.assertEqual(list(cat), ["reg-one"])  # test_only is filtered
        self.assertEqual(
            cat["reg-one"],
            {
                "playbook_id": "reg-one",
                "display_name": "Registry One",
                "status": "coming_soon",
                "notes": "",
            },
        )

    def test_upload_activate_rollback_and_a_second_playbook(self) -> None:
        # upload: a DB-only playbook appears, not active yet.
        self.upload("alpha", "1.0.0")
        cat = self.catalog()
        self.assertEqual(sorted(cat), ["alpha", "reg-one"])
        self.assertEqual(cat["alpha"]["status"], "coming_soon")
        self.assertEqual(cat["alpha"]["display_name"], "ALPHA")

        # activate v1 with a note.
        self.approve_and_activate("alpha", "1.0.0")
        playbook_versions.update_playbook_version_notes(
            "alpha", "1.0.0", "first note", "admin", self.ddb
        )
        cat = self.catalog()
        self.assertEqual(cat["alpha"]["status"], "active")
        self.assertEqual(cat["alpha"]["notes"], "first note")

        # a new version uploaded: still v1's note, still active.
        self.upload("alpha", "2.0.0")
        self.assertEqual(self.catalog()["alpha"]["notes"], "first note")

        # activate v2 (its notes are empty): the catalog follows the active row.
        self.approve_and_activate("alpha", "2.0.0")
        playbook_versions.update_playbook_version_notes(
            "alpha", "2.0.0", "second note", "admin", self.ddb
        )
        self.assertEqual(self.catalog()["alpha"]["notes"], "second note")

        # rollback to v1: the active note is v1's again.
        playbook_versions.rollback_release_bundle("alpha", "1.0.0", "admin", self.ddb)
        cat = self.catalog()
        self.assertEqual(cat["alpha"]["status"], "active")
        self.assertEqual(cat["alpha"]["notes"], "first note")

        # a second playbook is independent of the first.
        self.upload("beta", "1.0.0")
        cat = self.catalog()
        self.assertEqual(sorted(cat), ["alpha", "beta", "reg-one"])
        self.assertEqual(cat["beta"]["status"], "coming_soon")
        self.assertEqual(cat["alpha"]["notes"], "first note")
        self.approve_and_activate("beta", "1.0.0")
        cat = self.catalog()
        self.assertEqual(cat["beta"]["status"], "active")
        self.assertEqual(cat["beta"]["notes"], "")
        self.assertEqual(cat["alpha"]["notes"], "first note")

    def test_rename_and_remove(self) -> None:
        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        playbook_versions.rename_playbook("alpha", "Alpha Agreement", "admin", self.ddb)
        playbook_versions.rename_playbook("reg-one", "Renamed Registry", "admin", self.ddb)
        cat = self.catalog()
        self.assertEqual(cat["alpha"]["display_name"], "Alpha Agreement")
        self.assertEqual(cat["reg-one"]["display_name"], "Renamed Registry")

        # clearing the rename restores the shipped name.
        playbook_versions.rename_playbook("reg-one", "", "admin", self.ddb)
        self.assertEqual(self.catalog()["reg-one"]["display_name"], "Registry One")

        # remove: a DB-only playbook and a registry playbook both disappear,
        # and stay gone (the tombstone is load-bearing).
        playbook_versions.remove_playbook("alpha", "admin", self.ddb)
        playbook_versions.remove_playbook("reg-one", "admin", self.ddb)
        self.assertEqual(self.catalog(), {})

    def test_seed_active_bundle_is_a_catalog_writer(self) -> None:
        """scripts/seed_active_bundle.py writes the hash the catalog reports."""
        real_hash = seed_active_bundle.seed_active_bundle("synthetic-generic", self.ddb)
        self.assertTrue(real_hash)
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        registry["playbooks"]["synthetic-generic"] = {"playbook_id": "synthetic-generic"}
        self.registry_path.write_text(json.dumps(registry), encoding="utf-8")
        self.assertEqual(self.catalog()["synthetic-generic"]["status"], "active")

    def test_a_failed_refresh_never_fails_the_admin_action_and_rebuild_repairs_it(self) -> None:
        from botocore.exceptions import ClientError

        boom = ClientError({"Error": {"Code": "ThrottlingException", "Message": "x"}}, "UpdateItem")
        with (
            patch.object(playbook_versions, "_compute_catalog_entry", side_effect=boom),
            self.assertLogs(playbook_versions.logger, level="ERROR"),
        ):
            self.upload("alpha", "1.0.0")  # the version row still lands
        self.assertEqual(list(self.catalog()), ["reg-one"])  # catalog is stale...
        playbook_versions.rebuild_playbook_catalog(self.ddb, ["reg-one"])
        self.assertEqual(sorted(self.catalog()), ["alpha", "reg-one"])  # ...and repaired

    def test_the_record_is_a_row_of_the_existing_playbooks_table(self) -> None:
        self.upload("alpha", "1.0.0")
        item = self.ddb.Table(os.environ["PLAYBOOKS_TABLE"]).get_item(
            Key={"playbook_id": playbook_versions.CATALOG_RECORD_ID}
        )["Item"]
        self.assertIn("pb#alpha", item)
        self.assertTrue(item["pb#alpha"]["has_versions"])


class CatalogBackfillTests(CatalogTestBase):
    def _scan_based_expectation(self) -> dict[str, dict[str, Any]]:
        """What the OLD read returned, computed independently of the catalog
        record: a full scan of playbook_versions for ids, unioned with the
        registry, then the per-playbook overrides, resolver and active note."""
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))["playbooks"]
        ids = set(registry)
        versions = self.ddb.Table(os.environ["PLAYBOOK_VERSIONS_TABLE"])
        resp = versions.scan(ProjectionExpression="playbook_id")
        ids |= {i["playbook_id"] for i in resp["Items"]}
        out: dict[str, dict[str, Any]] = {}
        for pid in sorted(ids):
            raw = registry.get(pid) or {}
            if raw.get("test_only"):
                continue
            overrides = playbook_versions.get_playbook_overrides(pid, self.ddb)
            if overrides["removed"]:
                continue
            active_hash = reviews._read_active_release_bundle_hash(pid, self.ddb)
            out[pid] = {
                "playbook_id": pid,
                "display_name": overrides["display_name"] or raw.get("display_name") or pid.upper(),
                "status": "active" if active_hash else "coming_soon",
                "notes": playbook_versions.get_active_version_notes(pid, self.ddb),
            }
        return out

    def _wipe_record(self) -> None:
        self.ddb.Table(os.environ["PLAYBOOKS_TABLE"]).delete_item(
            Key={"playbook_id": playbook_versions.CATALOG_RECORD_ID}
        )

    def test_rebuild_reproduces_the_scan_result_for_a_pre_existing_deployment(self) -> None:
        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        playbook_versions.update_playbook_version_notes(
            "alpha", "1.0.0", "a note", "admin", self.ddb
        )
        self.upload("alpha", "2.0.0")
        self.upload("beta", "1.0.0")
        self.upload("gone", "1.0.0")
        playbook_versions.rename_playbook("reg-one", "Renamed", "admin", self.ddb)
        playbook_versions.remove_playbook("gone", "admin", self.ddb)

        self._wipe_record()  # the deployment as it was before this change
        self.assertEqual(self.catalog(), {"reg-one": self.catalog()["reg-one"]})
        self.assertNotIn("alpha", self.catalog())  # unseeded: DB-only playbooks missing

        result = playbook_versions.rebuild_playbook_catalog(self.ddb, ["reg-one", "reg-test"])
        self.assertEqual(result["playbooks"], 3)  # alpha, beta, reg-one
        self.assertEqual(self.catalog(), self._scan_based_expectation())
        self.assertEqual(sorted(self.catalog()), ["alpha", "beta", "reg-one"])

    def test_rebuild_is_idempotent_and_drops_stale_entries(self) -> None:
        self.upload("alpha", "1.0.0")
        playbook_versions.rebuild_playbook_catalog(self.ddb, ["reg-one"])
        first = self.catalog()
        # a stale entry for a playbook with no rows anywhere
        self.ddb.Table(os.environ["PLAYBOOKS_TABLE"]).update_item(
            Key={"playbook_id": playbook_versions.CATALOG_RECORD_ID},
            UpdateExpression="SET #e = :v",
            ExpressionAttributeNames={"#e": "pb#ghost"},
            ExpressionAttributeValues={":v": {"has_versions": True}},
        )
        self.assertIn("ghost", self.catalog())
        playbook_versions.rebuild_playbook_catalog(self.ddb, ["reg-one"])
        self.assertEqual(self.catalog(), first)


class CatalogReadPathTests(CatalogTestBase):
    def test_the_read_path_is_one_get_item_and_nothing_else(self) -> None:
        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        self.upload("beta", "1.0.0")
        playbook_versions.rename_playbook("reg-one", "R", "admin", self.ddb)
        spy = SpyResource(self.ddb)
        cat = self.catalog(spy)
        self.assertEqual(sorted(cat), ["alpha", "beta", "reg-one"])
        self.assertEqual(spy.ops("scan"), [], "the catalog read must not Scan")
        self.assertEqual(spy.ops("query", "batch_get_item"), [])
        self.assertEqual(
            spy.calls,
            [(os.environ["PLAYBOOKS_TABLE"], "get_item")],
            "GET /api/playbooks is a single read of the catalog record",
        )

    def test_the_catalog_entries_helper_makes_no_scan_either(self) -> None:
        self.upload("alpha", "1.0.0")
        spy = SpyResource(self.ddb)
        review_routes._catalog_playbook_entries(self.registry_path, spy)
        self.assertEqual(spy.ops("scan"), [])

    def test_a_deployment_with_no_record_reads_the_registry_alone(self) -> None:
        self.assertEqual(list(self.catalog()), ["reg-one"])
        with patch.dict(os.environ, {"PLAYBOOKS_TABLE": ""}):
            self.assertEqual(playbook_versions.read_catalog_record(self.ddb), {})


class CatalogBoundedAndSafeTests(CatalogTestBase):
    def _catalog_item(self) -> dict[str, Any]:
        return self.ddb.Table(os.environ["PLAYBOOKS_TABLE"]).get_item(
            Key={"playbook_id": playbook_versions.CATALOG_RECORD_ID}, ConsistentRead=True
        )["Item"]

    def _item_bytes(self, item: dict[str, Any]) -> int:
        return len(json.dumps(item, default=str).encode("utf-8"))

    def test_a_note_at_the_cap_is_shown_in_full_but_stored_as_a_preview(self) -> None:
        note = "n" * playbook_versions.MAX_NOTES_CHARS
        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        playbook_versions.update_playbook_version_notes("alpha", "1.0.0", note, "admin", self.ddb)
        self.assertEqual(self.catalog()["alpha"]["notes"], note)  # response unchanged
        entry = self._catalog_item()["pb#alpha"]
        self.assertEqual(len(entry["notes"]), playbook_versions.CATALOG_NOTES_PREVIEW_CHARS)
        self.assertTrue(entry["notes_truncated"])
        self.assertLess(self._item_bytes(self._catalog_item()), 2000)

    def test_a_short_note_is_stored_whole_and_costs_no_extra_read(self) -> None:
        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        playbook_versions.update_playbook_version_notes(
            "alpha", "1.0.0", "short", "admin", self.ddb
        )
        spy = SpyResource(self.ddb)
        self.assertEqual(self.catalog(spy)["alpha"]["notes"], "short")
        self.assertEqual(len(spy.calls), 1)

    def test_a_pre_cap_huge_note_cannot_break_the_rebuild_or_the_catalog(self) -> None:
        """A note written before the cap existed (here 350 KB, straight into
        the row) must not make the one catalog item exceed DynamoDB's 400 KB
        limit: the rebuild still succeeds and the list still shows the note."""
        huge = "h" * 350_000
        for pid in ("alpha", "beta", "gamma"):
            self.upload(pid, "1.0.0")
            self.approve_and_activate(pid, "1.0.0")
            self.ddb.Table(os.environ["PLAYBOOK_VERSIONS_TABLE"]).update_item(
                Key={"playbook_id": pid, "version": "1.0.0"},
                UpdateExpression="SET notes = :n",
                ExpressionAttributeValues={":n": huge},
            )
        result = playbook_versions.rebuild_playbook_catalog(self.ddb, ["reg-one"])
        self.assertEqual(result["playbooks"], 3)  # reg-one is untouched: no entry
        self.assertLess(self._item_bytes(self._catalog_item()), 5000)
        self.assertEqual(self.catalog()["beta"]["notes"], huge)

    def test_the_function_refuses_a_note_over_the_cap(self) -> None:
        self.upload("alpha", "1.0.0")
        with self.assertRaises(playbook_versions.PlaybookVersionNotesTooLongError):
            playbook_versions.update_playbook_version_notes(
                "alpha", "1.0.0", "x" * (playbook_versions.MAX_NOTES_CHARS + 1), "admin", self.ddb
            )

    def test_every_read_in_the_refresh_is_strongly_consistent(self) -> None:
        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        spy = SpyResource(self.ddb)
        playbook_versions.refresh_catalog_entry("alpha", spy)
        reads = [(op, kw) for op, kw in spy.kwargs_log if op in ("get_item", "query")]
        self.assertGreaterEqual(len(reads), 3)  # playbooks row, versions query, resolver reads
        for op, kw in reads:
            self.assertIs(kw.get("ConsistentRead"), True, f"{op} {kw} is eventually consistent")

    def test_a_throttled_read_leaves_the_previous_entry_and_logs(self) -> None:
        from botocore.exceptions import ClientError

        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        self.assertEqual(self.catalog()["alpha"]["status"], "active")
        before = self._catalog_item()["pb#alpha"]
        throttle = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query"
        )
        with (
            patch.object(playbook_versions, "get_active_version_record", side_effect=throttle),
            self.assertLogs(playbook_versions.logger, level="ERROR") as logs,
        ):
            playbook_versions.refresh_catalog_entry("alpha", self.ddb)
        self.assertIn("CATALOG: could not refresh", logs.output[0])
        self.assertEqual(self._catalog_item()["pb#alpha"], before)  # not rewritten as inactive
        self.assertEqual(self.catalog()["alpha"]["status"], "active")

    def test_the_serving_path_still_refuses_quietly_on_the_same_throttle(self) -> None:
        """`strict` is only for the refresh: the resolver every review goes
        through keeps its fail-closed None."""
        from botocore.exceptions import ClientError

        self.upload("alpha", "1.0.0")
        self.approve_and_activate("alpha", "1.0.0")
        throttle = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query"
        )
        with patch.object(playbook_versions, "get_active_version_record", side_effect=throttle):
            self.assertIsNone(reviews._read_active_release_bundle_hash("alpha", self.ddb))
            with self.assertRaises(ClientError):
                reviews._read_active_release_bundle_hash("alpha", self.ddb, strict=True)

    def _store_entry(self, entry: dict[str, Any]) -> None:
        self.ddb.Table(os.environ["PLAYBOOKS_TABLE"]).update_item(
            Key={"playbook_id": playbook_versions.CATALOG_RECORD_ID},
            UpdateExpression="SET #e = :v",
            ExpressionAttributeNames={"#e": "pb#alpha"},
            ExpressionAttributeValues={":v": entry},
        )

    def test_an_older_computation_cannot_overwrite_a_newer_entry(self) -> None:
        self.upload("alpha", "1.0.0")
        entry = dict(self._catalog_item()["pb#alpha"])
        entry["notes"] = "from the future"
        entry["refreshed_at"] = time.time_ns() + 10**12  # a newer computation's stamp
        self._store_entry(entry)
        playbook_versions.refresh_catalog_entry("alpha", self.ddb)  # older: loses silently
        self.assertEqual(self._catalog_item()["pb#alpha"]["notes"], "from the future")
        # and an older stored entry is overwritten by a newer computation
        entry["refreshed_at"] = 1
        self._store_entry(entry)
        playbook_versions.refresh_catalog_entry("alpha", self.ddb)
        self.assertEqual(self._catalog_item()["pb#alpha"]["notes"], "")

    def test_a_missing_record_warns_and_does_not_rebuild(self) -> None:
        self.upload("alpha", "1.0.0")
        self.ddb.Table(os.environ["PLAYBOOKS_TABLE"]).delete_item(
            Key={"playbook_id": playbook_versions.CATALOG_RECORD_ID}
        )
        spy = SpyResource(self.ddb)
        with self.assertLogs(playbook_versions.logger, level="WARNING") as logs:
            cat = self.catalog(spy)
        self.assertIn("CATALOG: no playbook catalog record exists", logs.output[0])
        self.assertEqual(list(cat), ["reg-one"])
        self.assertEqual(spy.ops("scan", "put_item"), [])  # no rebuild on a read miss


_BOOTSTRAP_SPEC = importlib.util.spec_from_file_location(
    "dts_bootstrap_118", REPO_ROOT / "deploy" / "dts" / "bootstrap.py"
)
dts_bootstrap = importlib.util.module_from_spec(_BOOTSTRAP_SPEC)  # type: ignore[arg-type]
_BOOTSTRAP_SPEC.loader.exec_module(dts_bootstrap)  # type: ignore[union-attr]


class BootstrapCatalogRebuildIsNonFatalTests(CatalogTestBase):
    def test_a_failing_rebuild_is_reported_and_the_bootstrap_carries_on(self) -> None:
        boom = RuntimeError("ValidationException: Item size has exceeded the maximum")
        with (
            patch.object(dts_bootstrap, "_ddb_resource", return_value=self.ddb),
            patch.object(
                dts_bootstrap.playbook_versions, "rebuild_playbook_catalog", side_effect=boom
            ),
            patch("builtins.print") as printed,
        ):
            dts_bootstrap.rebuild_playbook_catalog_118()  # must not raise
        said = " ".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("ERROR: playbook catalog record NOT rebuilt", said)
        self.assertIn("scripts/rebuild_playbook_catalog.py", said)

    def test_a_working_rebuild_still_reports_success(self) -> None:
        self.upload("alpha", "1.0.0")
        with (
            patch.object(dts_bootstrap, "_ddb_resource", return_value=self.ddb),
            patch("builtins.print") as printed,
        ):
            dts_bootstrap.rebuild_playbook_catalog_118()
        said = " ".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("playbook catalog record rebuilt", said)


# ---------------------------------------------------------------------------
# Spend: BatchGetItem over the N requested days
# ---------------------------------------------------------------------------


def _day(offset: int, now: float = NOW) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now - offset * 86400))


class SpendTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._mock_aws = mock_aws()
        self._mock_aws.start()
        self.ddb = boto3.resource("dynamodb", region_name="us-east-1")
        _create_tables(self.ddb)
        self.table = self.ddb.Table(os.environ["DAILY_SPEND_TABLE"])

    def tearDown(self) -> None:
        self._mock_aws.stop()

    def put_day(self, offset: int, reserved: int, settled: int, cap: int = 5000) -> None:
        self.table.put_item(
            Item={
                "spend_date": _day(offset),
                "reserved_usd_cents": reserved,
                "settled_usd_cents": settled,
                "daily_cap_usd_cents": cap,
            }
        )

    def ledger(self, days: Any = 30, ddb: Any = None) -> dict[str, Any]:
        return admin_dashboard.get_spend_ledger(ADMIN, ddb or self.ddb, days=days, now_epoch=NOW)


class SpendLedgerTests(SpendTestBase):
    def test_n_days_returns_the_existing_rows_newest_first_and_skips_missing_days(self) -> None:
        self.put_day(0, 300, 100)
        self.put_day(2, 50, 50)
        self.put_day(6, 900, 400)
        self.put_day(7, 1, 1)  # just outside a 7-day window
        out = self.ledger(days=7)
        self.assertEqual(out["window_days"], 7)
        self.assertEqual([d["spend_date"] for d in out["days"]], [_day(0), _day(2), _day(6)])
        self.assertEqual(out["days"][0]["reserved_usd_cents"], 300)
        self.assertEqual(out["days"][0]["outstanding_reservation_usd_cents"], 200)
        self.assertEqual(out["today"]["spend_date"], _day(0))
        self.assertEqual(out["spent_today_usd_cents"], 300)

    def test_a_quiet_today_is_still_well_formed(self) -> None:
        self.put_day(3, 10, 10)
        out = self.ledger(days=5)
        self.assertEqual(out["today"]["spend_date"], _day(0))
        self.assertEqual(out["today"]["reserved_usd_cents"], 0)
        self.assertEqual([d["spend_date"] for d in out["days"]], [_day(3)])

    def test_a_row_dated_after_today_is_not_in_the_window(self) -> None:
        self.put_day(-1, 5, 5)
        self.put_day(1, 7, 7)
        self.assertEqual([d["spend_date"] for d in self.ledger(days=3)["days"]], [_day(1)])

    def test_days_is_clamped_to_the_documented_bounds(self) -> None:
        self.assertEqual(self.ledger(days=0)["window_days"], 1)
        self.assertEqual(self.ledger(days=10_000)["window_days"], 90)
        self.assertEqual(self.ledger(days="junk")["window_days"], 30)

    def test_the_ledger_read_never_scans_the_spend_table(self) -> None:
        for offset in range(0, 40, 3):
            self.put_day(offset, offset + 1, offset)
        spy = SpyResource(self.ddb)
        out = self.ledger(days=30, ddb=spy)
        spend_ops = [
            c for c in spy.calls if c[0] in (os.environ["DAILY_SPEND_TABLE"], "<resource>")
        ]
        self.assertNotIn("scan", [c[1] for c in spend_ops])
        self.assertEqual(len(spy.batch_get_calls), 1)
        keys = spy.batch_get_calls[0]["RequestItems"][os.environ["DAILY_SPEND_TABLE"]]["Keys"]
        self.assertEqual([k["spend_date"] for k in keys], [_day(i) for i in range(30)])
        self.assertEqual(len(out["days"]), len([o for o in range(0, 40, 3) if o < 30]))


class SpendBatchingTests(SpendTestBase):
    def test_a_window_over_100_days_is_split_into_batches_of_at_most_100(self) -> None:
        dates = [_day(i) for i in range(250)]
        for offset in (0, 99, 100, 101, 199, 200, 249):
            self.put_day(offset, offset, offset)
        spy = SpyResource(self.ddb)
        rows = admin_dashboard._batch_get_spend_rows(spy, os.environ["DAILY_SPEND_TABLE"], dates)
        sizes = [
            len(c["RequestItems"][os.environ["DAILY_SPEND_TABLE"]]["Keys"])
            for c in spy.batch_get_calls
        ]
        self.assertEqual(sizes, [100, 100, 50])
        self.assertEqual(
            sorted(r["spend_date"] for r in rows),
            sorted(_day(o) for o in (0, 99, 100, 101, 199, 200, 249)),
        )

    def test_no_dates_makes_no_call(self) -> None:
        spy = SpyResource(self.ddb)
        self.assertEqual(
            admin_dashboard._batch_get_spend_rows(spy, os.environ["DAILY_SPEND_TABLE"], []), []
        )
        self.assertEqual(spy.calls, [])

    def test_window_keys_are_n_consecutive_utc_days_ending_today(self) -> None:
        keys = admin_dashboard._spend_window_keys(5, NOW)
        self.assertEqual(keys, [_day(i) for i in range(5)])
        self.assertEqual(len(set(admin_dashboard._spend_window_keys(400, NOW))), 400)


class FlakyBatchResource:
    """Reports every requested key as UnprocessedKeys for the first
    `fail_times` calls, as a throttled table does, then behaves."""

    def __init__(self, real: Any, fail_times: int) -> None:
        self._real = real
        self.fail_times = fail_times
        self.calls = 0

    def batch_get_item(self, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls <= self.fail_times:
            (name,) = kwargs["RequestItems"]
            return {"Responses": {name: []}, "UnprocessedKeys": kwargs["RequestItems"]}
        return self._real.batch_get_item(**kwargs)


class SpendUnprocessedKeysTests(SpendTestBase):
    def test_unprocessed_keys_are_retried_until_everything_is_read(self) -> None:
        for offset in range(5):
            self.put_day(offset, offset + 1, 0)
        flaky = FlakyBatchResource(self.ddb, fail_times=3)
        with patch.object(admin_dashboard.time, "sleep") as slept:
            rows = admin_dashboard._batch_get_spend_rows(
                flaky, os.environ["DAILY_SPEND_TABLE"], [_day(i) for i in range(5)]
            )
        self.assertEqual(sorted(r["spend_date"] for r in rows), sorted(_day(i) for i in range(5)))
        self.assertEqual(flaky.calls, 4)
        self.assertEqual(slept.call_count, 3)  # backed off between retries

    def test_retries_are_bounded_and_a_short_ledger_is_never_returned(self) -> None:
        for offset in range(5):
            self.put_day(offset, 1, 0)
        flaky = FlakyBatchResource(self.ddb, fail_times=10_000)
        with (
            patch.object(admin_dashboard.time, "sleep"),
            self.assertRaises(HTTPException) as ctx,
        ):
            admin_dashboard._batch_get_spend_rows(
                flaky, os.environ["DAILY_SPEND_TABLE"], [_day(i) for i in range(5)]
            )
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(flaky.calls, admin_dashboard._BATCH_GET_MAX_ATTEMPTS)


def _run_tests() -> int:
    suite = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(_run_tests())
