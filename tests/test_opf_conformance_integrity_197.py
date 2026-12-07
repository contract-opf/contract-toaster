#!/usr/bin/env python3
"""Our reduced intake integrity check, held against the engine's conformance vectors (#197).

Owner decision, 2026-12-07 (issue #197): this repo does NOT port the engine's
`build_digest_v5`. `scripts/opf_integrity.py` stays a reduced check (#195), and
this gate is what keeps it honest: it replays the engine's published OPF 0.6
conformance vectors, vendored byte-for-byte under
`playbooks/opf/conformance-0.6/` (provenance in `playbooks/opf/README.md`), so
any drift between our check and the engine fails the build.

The engine publishes only VALID vectors (an `{input, expected}` pair each); it
publishes no tampered ones. So the tampered cases here are derived from those
vectors: each case edits one derived value of an otherwise-valid document, the
way a forger would, then re-stamps `identity.section_digests` so the section
digests cannot be what catches it. Three assertions:

  1. every valid vector, assembled as the engine emits it, passes our check (and
     our recomputed section digests equal the engine's `expected.section_digests`);
  2. every tampered case in a class our check covers (COVERED_CLASSES) is
     refused, and each class is exercised on at least one vector;
  3. every tampered case in a class our check deliberately does not re-derive
     (NOT_RE_DERIVED_CLASSES: capped lists, labels, part maps) PASSES, as an
     explicit expected-pass list. If a later change makes the check catch one,
     this test fails and the class has to move to COVERED_CLASSES on purpose:
     the documented scope of the check and its behaviour cannot drift apart.

A forged value in those three classes is still caught only by the content hash
and the engine-side validator (`scripts/opf_integrity.py` docstring).
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import opf_canonicalize  # noqa: E402
import opf_integrity  # noqa: E402
import opf_load  # noqa: E402

Doc = dict[str, Any]
#: A mutator edits the document in place and returns whether it found something to edit.
Mutator = Callable[[Doc], bool]


def vector_paths() -> list[Path]:
    paths = sorted(opf_load.OPF_CONFORMANCE_VECTORS_DIR.glob("*.json"))
    assert paths, "no conformance vectors found: the vendored set moved"
    return paths


def assemble(path: Path) -> Doc:
    """A whole document as the engine emits it: the vector's input plus its
    expected derived sections and identity."""
    vector = json.loads(path.read_text(encoding="utf-8"))
    doc = copy.deepcopy(vector["input"])
    for key in ("digest", "manifest", "dossiers", "provenance_index"):
        doc[key] = copy.deepcopy(vector["expected"][key])
    doc["identity"] = {
        "section_digests": copy.deepcopy(vector["expected"]["section_digests"]),
        "content_hash": vector["expected"]["content_hash"],
    }
    return doc


def our_check(doc: Doc) -> list[str]:
    """What intake runs over a document's derived content (`opf_load`)."""
    return opf_integrity.derivation_errors(doc) + opf_integrity.list_citation_span_errors(doc)


def restamp(doc: Doc) -> Doc:
    """What a forger does after an edit: recompute the section digests."""
    doc["identity"]["section_digests"] = opf_canonicalize.compute_section_digests(doc)
    return doc


def _digest_clauses(doc: Doc) -> list[Doc]:
    return [c for c in doc["digest"].get("clauses", []) if isinstance(c, dict)]


def _entries(doc: Doc, *lists: str) -> list[Doc]:
    return [
        entry
        for clause in _digest_clauses(doc)
        for name in lists
        for entry in clause.get(name, [])
        if isinstance(entry, dict)
    ]


# --- covered classes: our check claims to catch these ------------------------


def digest_total(doc: Doc) -> bool:
    clauses = _digest_clauses(doc)
    if not clauses:
        return False
    clauses[0]["n_deals"] += 1
    return True


def digest_perspective(doc: Doc) -> bool:
    if "perspective" not in doc or "perspective" not in doc["digest"]:
        return False
    doc["digest"]["perspective"] = {"party": "someone-else"}
    return True


def digest_clause_title(doc: Doc) -> bool:
    clauses = _digest_clauses(doc)
    if not clauses:
        return False
    clauses[0]["title"] = f"{clauses[0].get('title')} (edited)"
    return True


def digest_clause_unknown(doc: Doc) -> bool:
    clauses = _digest_clauses(doc)
    if not clauses:
        return False
    clauses[0]["id"] = "clause.no-such-clause"
    return True


def absence_count(doc: Doc) -> bool:
    clauses = _digest_clauses(doc)
    if not clauses:
        return False
    clauses[0]["n_signed_without_verified"] = clauses[0].get("n_signed_without_verified", 0) + 1
    return True


def absence_pointer(doc: Doc) -> bool:
    for clause in _digest_clauses(doc):
        for deal in clause.get("verified_absent_deals", []):
            deal["absence_id"] = "absence.no-such-record"
            return True
    return False


def dangling_precedent(doc: Doc) -> bool:
    for entry in _entries(doc, "signed_variants", "refused_asks", "changed_openings"):
        if entry.get("precedent_ids"):
            entry["precedent_ids"][0] = "prec.dangling"
            return True
    return False


def manifest_rule_altered(doc: Doc) -> bool:
    rules = doc["manifest"].get("hard_rules", [])
    if not rules:
        return False
    rules[0]["statement"] = f"{rules[0].get('statement')} (edited)"
    return True


def manifest_rule_dropped(doc: Doc) -> bool:
    rules = doc["manifest"].get("hard_rules", [])
    if not rules:
        return False
    rules.pop()
    return True


def retired_line_still_active(doc: Doc) -> bool:
    invariants = doc["floor"].get("invariants", [])
    if not invariants:
        return False
    doc["floor"]["x_retired"] = [{"id": invariants[0]["id"]}]
    return True


def dossier_names_no_clause(doc: Doc) -> bool:
    if not doc["dossiers"]:
        return False
    doc["dossiers"]["clause.no-such-clause"] = {}
    return True


def list_citation_with_span(doc: Doc) -> bool:
    for entry in _entries(doc, "signed_variants", "refused_asks", "changed_openings"):
        ref = entry.get("ref")
        if isinstance(ref, dict) and "char_span" in ref:
            ref["clause_path"] = "1, 2"
            return True
    return False


def section_digest_forged(doc: Doc) -> bool:
    # Deliberately NOT re-stamped by the caller: this class is the forgery of
    # the declared section digest itself.
    doc["identity"]["section_digests"]["evidence"] = "sha256:" + "0" * 64
    return True


#: name -> (mutator, re-stamp section digests after editing?)
COVERED_CLASSES: dict[str, tuple[Mutator, bool]] = {
    "digest-total": (digest_total, True),
    "digest-perspective": (digest_perspective, True),
    "digest-clause-title": (digest_clause_title, True),
    "digest-clause-unknown": (digest_clause_unknown, True),
    "absence-count": (absence_count, True),
    "absence-pointer": (absence_pointer, True),
    "dangling-precedent": (dangling_precedent, True),
    "manifest-rule-altered": (manifest_rule_altered, True),
    "manifest-rule-dropped": (manifest_rule_dropped, True),
    "retired-line-still-active": (retired_line_still_active, True),
    "dossier-names-no-clause": (dossier_names_no_clause, True),
    "list-citation-with-span": (list_citation_with_span, True),
    "section-digest-forged": (section_digest_forged, False),
}


# --- classes the reduced check deliberately does not re-derive ---------------
# (the part of build_digest_v5 that #197 decided not to port)


def capped_variant_text_edited(doc: Doc) -> bool:
    entries = _entries(doc, "signed_variants")
    if not entries:
        return False
    entries[0]["text"] = f"{entries[0].get('text')} (edited)"
    return True


def capped_list_truncated(doc: Doc) -> bool:
    for clause in _digest_clauses(doc):
        if len(clause.get("signed_variants", [])) > 1:
            clause["signed_variants"].pop()
            return True
    return False


def label_flipped(doc: Doc) -> bool:
    entries = [
        e for e in _entries(doc, "signed_variants") if e.get("label") in ("mixed", "equivalent")
    ]
    if not entries:
        return False
    entries[0]["label"] = "more_protective" if entries[0]["label"] == "mixed" else "mixed"
    return True


def part_map_edited(doc: Doc) -> bool:
    entries = [e for e in _entries(doc, "signed_variants") if e.get("part_map")]
    if not entries:
        return False
    entries[0]["part_map"] = [*reversed(entries[0]["part_map"]), "="]
    return True


NOT_RE_DERIVED_CLASSES: dict[str, Mutator] = {
    "capped-variant-text": capped_variant_text_edited,
    "capped-list-truncated": capped_list_truncated,
    "label": label_flipped,
    "part-map": part_map_edited,
}


class ConformanceVectorsAgainstOurCheck(unittest.TestCase):
    def test_every_valid_vector_passes_our_check(self) -> None:
        for path in vector_paths():
            doc = assemble(path)
            self.assertEqual(our_check(doc), [], path.name)
            # Drift guard: our section-digest recomputation equals the engine's.
            self.assertEqual(
                opf_canonicalize.compute_section_digests(doc),
                doc["identity"]["section_digests"],
                path.name,
            )

    def test_every_tampered_vector_in_a_covered_class_is_refused(self) -> None:
        applied: dict[str, list[str]] = {name: [] for name in COVERED_CLASSES}
        for name, (mutate, stamp) in COVERED_CLASSES.items():
            for path in vector_paths():
                doc = assemble(path)
                if not mutate(doc):
                    continue
                if stamp:
                    restamp(doc)
                applied[name].append(path.name)
                self.assertTrue(
                    our_check(doc),
                    f"{name} on {path.name} was NOT refused: our check no longer covers it",
                )
        for name, vectors in applied.items():
            self.assertTrue(vectors, f"covered class {name} found no vector to tamper (vacuous)")

    def test_the_documented_gaps_pass_as_an_explicit_expected_pass_list(self) -> None:
        applied: dict[str, list[str]] = {name: [] for name in NOT_RE_DERIVED_CLASSES}
        for name, mutate in NOT_RE_DERIVED_CLASSES.items():
            for path in vector_paths():
                original = assemble(path)
                doc = copy.deepcopy(original)
                if not mutate(doc):
                    continue
                applied[name].append(path.name)
                self.assertNotEqual(doc, original, f"{name} on {path.name} changed nothing")
                restamp(doc)
                self.assertEqual(
                    our_check(doc),
                    [],
                    f"{name} on {path.name} is now refused: the reduced check grew. Move the "
                    "class to COVERED_CLASSES and update scripts/opf_integrity.py's scope note.",
                )
        for name, vectors in applied.items():
            self.assertTrue(vectors, f"gap class {name} found no vector to tamper (vacuous)")

    def test_a_covered_tamper_is_refused_by_intake_itself(self) -> None:
        """The same refusal through the real intake path (`opf_load`), not just
        the helper: a hard-rule edit on vector 008 with a re-stamped hash."""
        path = next(p for p in vector_paths() if p.name.startswith("008-"))
        doc = assemble(path)
        self.assertTrue(manifest_rule_altered(doc))
        restamp(doc)
        doc["identity"]["content_hash"] = opf_canonicalize.content_hash(doc)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "tampered.opf.json"
            target.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaises(opf_load.OpfDerivedMismatchError) as caught:
                opf_load.load_opf_document(target)
        self.assertIn("/manifest/hard_rules/0", str(caught.exception))

    def test_the_two_class_lists_do_not_overlap(self) -> None:
        self.assertFalse(set(COVERED_CLASSES) & set(NOT_RE_DERIVED_CLASSES))


if __name__ == "__main__":
    unittest.main()
