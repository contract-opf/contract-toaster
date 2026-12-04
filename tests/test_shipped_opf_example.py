#!/usr/bin/env python3
"""The OPF 0.6 example shipped for a first run installs through the admin UI path.

`playbooks/samples/nda-example.opf.json` is the playbook the README's quickstart
tells a new user to upload first, so the first review they run exercises the
OPF path (evidence, precedent, Floor) rather than only the legacy v1 sample the
bootstrap seeds. It is a byte-identical copy of playbook-engine's public NDA
example, which this repo already vendors as the test fixture
`tests/fixtures/opf/engine-nda-example.opf.json` (a synthetic playbook:
invented parties only).

These tests pin the two things the README promises:

  1. the shipped copy is the vendored engine example, byte for byte, so a
     re-vendor of the fixture cannot leave a stale copy behind for users;
  2. it goes through the same routes the Playbooks tab drives --
     `POST /api/admin/playbooks` ("Upload new playbook"), then
     `.../legal-approval` + `.../activate` ("Approve & activate") -- and ends
     up the ACTIVE version of a NEW playbook_id that collides with nothing in
     `playbooks/registry.json`.

Exit codes: 0 = all tests pass, 1 = one or more failed.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

# Reuses the create route's moto + TestClient harness (and its env setup).
from test_playbook_create_485 import PlaybookCreateTestBase, pv  # noqa: E402

SHIPPED = REPO_ROOT / "playbooks" / "samples" / "nda-example.opf.json"
VENDORED = REPO_ROOT / "tests" / "fixtures" / "opf" / "engine-nda-example.opf.json"

#: The example's own agreement_type.id, which the create route derives the
#: new playbook_id from.
EXPECTED_PLAYBOOK_ID = "nda"


class ShippedCopyIsTheVendoredExample(unittest.TestCase):
    def test_byte_identical(self) -> None:
        self.assertEqual(
            SHIPPED.read_bytes(),
            VENDORED.read_bytes(),
            "playbooks/samples/nda-example.opf.json drifted from the vendored engine "
            "example; copy tests/fixtures/opf/engine-nda-example.opf.json over it.",
        )


class ShippedExampleInstallsThroughTheAdminRoutes(PlaybookCreateTestBase):
    def test_upload_approve_and_activate(self) -> None:
        resp = self._create(SHIPPED.read_bytes(), SHIPPED.name, version="1.0.0")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["playbook_id"], EXPECTED_PLAYBOOK_ID)
        self.assertEqual(body["artifact_kind"], "opf-0.6")
        self.assertEqual(body["status"], pv.STATUS_DRAFT)

        base = f"/api/admin/playbooks/{EXPECTED_PLAYBOOK_ID}/versions/1.0.0"
        row = self.versions_table.get_item(
            Key={"playbook_id": EXPECTED_PLAYBOOK_ID, "version": "1.0.0"}
        )["Item"]
        approval = self.client.post(
            f"{base}/legal-approval", json={"content_hash": row["content_hash"]}
        )
        self.assertEqual(approval.status_code, 200, approval.text)
        activated = self.client.post(f"{base}/activate")
        self.assertEqual(activated.status_code, 200, activated.text)

        row = self.versions_table.get_item(
            Key={"playbook_id": EXPECTED_PLAYBOOK_ID, "version": "1.0.0"}
        )["Item"]
        self.assertEqual(row["status"], pv.STATUS_ACTIVE)


if __name__ == "__main__":
    unittest.main()
