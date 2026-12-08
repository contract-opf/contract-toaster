#!/usr/bin/env python3
"""
Rebuild the playbook catalog record -- issue #118. OFFLINE / MAINTENANCE.

`GET /api/playbooks` reads ONE record in the `playbooks` table (the item keyed
`__catalog__`) instead of scanning `playbook_versions`. Every writer keeps it
current, but a deployment that held playbooks BEFORE that change has no record
yet, so its DB-created playbooks are missing from the review dial until this
runs once. It also repairs any drift (a refresh that failed and was logged).

    # Against a deployed environment (set the table names it uses):
    PLAYBOOKS_TABLE=... PLAYBOOK_VERSIONS_TABLE=... AUDIT_TABLE=... \\
        python3 scripts/rebuild_playbook_catalog.py

It scans `playbook_versions` once, so run it from an operator shell or a
deploy step, never from a request path. The Compose/DTS bootstrap runs the
same function on every start.
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (REPO_ROOT / "scripts", REPO_ROOT / "backend"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import playbook_registry  # noqa: E402
from src import playbook_versions  # noqa: E402


def rebuild(dynamodb_resource: Any) -> dict[str, Any]:
    """Rebuild the record from the source rows plus the registry's ids."""
    return playbook_versions.rebuild_playbook_catalog(
        dynamodb_resource, playbook_registry.list_playbook_ids()
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    for name in ("PLAYBOOKS_TABLE", "PLAYBOOK_VERSIONS_TABLE"):
        if not os.environ.get(name):
            print(f"ERROR: {name} is not set.", file=sys.stderr)
            return 1

    import boto3  # type: ignore[import-untyped]  # local: importable without AWS credentials

    result = rebuild(boto3.resource("dynamodb"))
    print(f"Playbook catalog record rebuilt: {result['playbooks']} playbook(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
