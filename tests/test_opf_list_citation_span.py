#!/usr/bin/env python3
"""Intake refuses a list citation that carries a char_span (OPF-SPEC §4).

A list citation names several clauses in one `clause_path` separated by `, `
(an `our_standard`, or a signed/opening text, joined from several clauses
cites them all). The spec says it "carries no `char_span`" and that a
validator MUST reject one that does: no single span covers a joined text.
playbook-engine's validator enforces the same rule (`_check_text_within_span`).

These tests mutate the engine's NDA example (a synthetic playbook: invented
parties only), re-stamp the hash and section digests as a compiler would, and
require intake to refuse the span-carrying list citation with a pointer-only
message, while the same list citation without a span still loads.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import opf_canonicalize  # noqa: E402
import opf_integrity  # noqa: E402
import opf_load  # noqa: E402

NDA = REPO_ROOT / "tests" / "fixtures" / "opf" / "engine-nda-example.opf.json"

#: A clause_path value the error message must never echo.
SECRET_PATH = "2, 5, 7"


def _doc() -> dict:
    return json.loads(NDA.read_text(encoding="utf-8"))


def _restamp(doc: dict) -> dict:
    doc["identity"]["section_digests"] = opf_canonicalize.compute_section_digests(doc)
    doc["identity"]["content_hash"] = opf_canonicalize.content_hash(doc)
    return doc


def _load(doc: dict) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "p.opf.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return opf_load.load_opf_document(path)


def _first_signed_ref(doc: dict) -> tuple[int, dict]:
    for index, record in enumerate(doc["evidence"]["precedent"]):
        signed = record.get("signed_text")
        if isinstance(signed, dict) and isinstance(signed.get("ref"), dict):
            return index, signed["ref"]
    raise AssertionError("the NDA example carries no signed_text citation")


class ListCitationSpan(unittest.TestCase):
    def test_the_untouched_example_has_no_finding(self) -> None:
        self.assertEqual(opf_integrity.list_citation_span_errors(_doc()), [])

    def test_a_list_citation_with_a_char_span_is_refused_on_intake(self) -> None:
        doc = _doc()
        index, ref = _first_signed_ref(doc)
        self.assertIn("char_span", ref)
        ref["clause_path"] = SECRET_PATH
        with self.assertRaises(opf_load.OpfCitationError) as caught:
            _load(_restamp(doc))
        message = str(caught.exception)
        self.assertIn(f"/evidence/precedent/{index}/signed_text/ref/char_span", message)
        self.assertNotIn(SECRET_PATH, message)
        # Reported as an ordinary validation failure, so the upload routes'
        # existing `except opf_load.OpfValidationError` turns it into a 4xx.
        self.assertIsInstance(caught.exception, opf_load.OpfValidationError)

    def test_a_list_citation_on_our_standard_is_refused_too(self) -> None:
        doc = _doc()
        doc["evidence"]["clauses"][0]["our_standard"]["source_ref"]["clause_path"] = SECRET_PATH
        with self.assertRaises(opf_load.OpfCitationError) as caught:
            _load(_restamp(doc))
        self.assertIn(
            "/evidence/clauses/0/our_standard/source_ref/char_span", str(caught.exception)
        )

    def test_the_same_list_citation_without_a_span_is_not_flagged(self) -> None:
        doc = _doc()
        _, ref = _first_signed_ref(doc)
        ref["clause_path"] = SECRET_PATH
        del ref["char_span"]
        self.assertEqual(opf_integrity.list_citation_span_errors(doc), [])

    def test_a_single_clause_citation_keeps_its_span(self) -> None:
        doc = _doc()
        _, ref = _first_signed_ref(doc)
        ref["clause_path"] = "8.1"
        self.assertEqual(opf_integrity.list_citation_span_errors(doc), [])


if __name__ == "__main__":
    unittest.main()
