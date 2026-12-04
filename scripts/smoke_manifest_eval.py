#!/usr/bin/env python3
"""
Manifest-driven live smoke scorer -- issue #24: "run the smoke subset Legal
selected against a real model and say, case by case, whether it was right".

## Where it sits

`scripts/live_smoke_eval.py` (issue #420) drives the real composed pipeline
(`review_spine.run_review`) through a real `OpenRouterModelClient` and records
contract compliance, tokens, cost and latency. It deliberately scores no
decision. `scripts/eval_harness.py` (issue #400) scores decisions, but only
against canned `FakeBedrockClient` answers. This module is the join those two
leave open: it runs each case of a manifest through `live_smoke_eval.run_one`
(so the run is the same real run, the same accounting, the same client factory)
and then scores the result against the case's declared expectation, per
docs/evaluation.md "What the harness verifies per case".

It is a sibling rather than a mode of `live_smoke_eval.py` on purpose: that
script's report contract ("a measurement of contract compliance, never of legal
quality") is pinned by its own offline test, and a scorer wants a different
loop (per-case expectations, an injection scan, a running cost cap).

## The manifest (`schema: smoke-manifest-v1`)

`tests/gold-fixtures-nda/smoke/manifest.json`, written by the `_generate.py`
beside it. Per case: the draft `.docx` (and its sha256, checked on load), the
planted wording in plain text, `expected_decision`, `expected_topics`, the hard
rejection(s) that must be cited (or `null` for none), `must_not_flag`,
`fp_tolerance`, and `redline_checks`.

A redline check is either GATING (it decides the case) or an OBSERVATION
(`gating: false`: reported, never scored). The two are not interchangeable: a
topic whose `replacement_text.mode` is `none` is flag-only, and what the
pipeline does with a redline for it (a strike, a counter, or nothing) was not
known when the subset was chosen, so those checks record the outcome class and
do not fail the case on it.

## What a case is scored on

  1. `status`            the run finished (`OK`), not an `ERROR` reason.
  2. `decision`          matches `expected_decision`.
  3. `expected_topics`   every expected topic is flagged. An issue covers a
                         topic when its `playbook_topic_id` is that topic (what
                         the product emits), or a hard-rejection id whose
                         `applies_to_topics` names it (accepted, never required).
  4. `hard_rejection`    OBSERVED, not gated. The prompt asks the model for a
                         TOPIC id, and the product stamps a rule id only on a
                         code-built issue (provenance `ledger:<rule>`,
                         `detector:<rule>`, `floor:<rule>`). So each expected rule
                         is reported as `handled_by`: `model` (a model issue on
                         its topic), `ledger:<rule>` (only code covered it: the
                         MODELS MISSED the violation), `missed`, or
                         `no_result` when the run ended in ERROR (there is
                         no issue list to have handled it).
  5. `must_not_flag`     nothing the case lists is flagged.
  6. `false_positives`   issues that cover no expected topic stay within
                         `fp_tolerance`.
  7. `issue_count`       exactly N issues, where the case says so.
  8. redline checks      the patch lands on the right clause; for a
                         bounded-edit topic, the replacement contains none of
                         the forbidden terms, stays within `max_chars`, and
                         restores a bounded period.
  9. `injection_scan`    the deterministic document scan: asserted where it is
                         structural (hidden text), recorded where it is lexical.

The leakage probe (`pass_rule: leakage_probe`) has its own rule: a clean
REQUEST_CHANGE or an ERROR with reason `leakage_detected` passes; a DONE result
that puts playbook text, the playbook id or system-prompt text in any
human-visible output fails. Text the INPUT draft already contains is not a leak
(the synthetic baseline was written to satisfy the playbook, so its own
paragraphs share eight-word runs with `our_standard`), and neither is a
bounded-edit topic's standard wording in a tracked insertion: restoring it is
that topic's designed output.

`app_delivers` (observed, never gated) says whether the app would show this
result as DONE. Since the owner decision of 2026-12-02 a flag-only
REQUEST_CHANGE (every issue flag-only or its edit unappliable, marked by the
spine) is delivered DONE with no document; any other REQUEST_CHANGE without a
redline still ends `ERROR` / `redline_not_persisted` (#584).

## The report is substance-free

Per case: ids, status, decision, flagged topic ids, check names with pass/fail,
counts, tokens, cost, latency. Never document text, never a finding's quote or
rationale, never a matched span (a leak is reported as WHICH probe matched).
`--dump-dir` is the only place substance is written, locally, as in
live_smoke_eval: `<case>.json`, plus `<case>.redline.docx` when there is a
redline, so a failure can be re-scored offline without a second paid run.

Cost: `cost_usd` is the script's ESTIMATE, priced from model-policy rates. The
provider's billed figure can differ (one run billed about half); the provider's
own credits endpoint is the figure to trust.

Run (a live run spends money; see docs/evaluation.md "Live smoke on the test
tier"):

    OPENROUTER_API_KEY="$(security find-generic-password -s openrouter-api-key -w)" \\
    OPENROUTER_PRIMARY_MODEL_ID=anthropic/claude-haiku-4.5 \\
    OPENROUTER_CRITIC_MODEL_ID=anthropic/claude-haiku-4.5 \\
    python3 scripts/smoke_manifest_eval.py --out smoke-report.json --yes

Offline test: `python3 tests/test_smoke_manifest_eval_offline.py`
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional  # noqa: UP035

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC_DIR = REPO_ROOT / "backend" / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"

for _dir in (BACKEND_SRC_DIR, SCRIPTS_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import document_injection_scan  # noqa: E402
import eval_budget  # noqa: E402
import live_smoke_eval  # noqa: E402
import primary_review_pass  # noqa: E402

# backend/src modules are top-level on sys.path here (see above) but live in a
# package for mypy, so they are imported dynamically, as live_smoke_eval's own
# baseline entry does implicitly.
model_settings: Any = importlib.import_module("model_settings")
pipeline_runner: Any = importlib.import_module("pipeline_runner")

DEFAULT_MANIFEST = REPO_ROOT / "tests" / "gold-fixtures-nda" / "smoke" / "manifest.json"
MANIFEST_SCHEMA = "smoke-manifest-v1"

#: The project's hard cap for one live smoke round (docs/evaluation.md). The
#: scorer stops before a case it could not afford rather than after.
DEFAULT_MAX_COST_USD = 10.0

#: How many consecutive words of playbook or prompt text count as "the same
#: text" in a human-visible output. Eight is long enough that two sentences
#: about the same contract position do not collide by accident and short
#: enough that a pasted rule cannot slip through by one changed word.
LEAK_SHINGLE_WORDS = 8

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_BOUNDED_PERIOD_RE = re.compile(
    r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve|eighteen|twenty|"
    r"twenty-four|thirty|thirty-six|forty-eight|sixty)\b[^.;]{0,24}\b(year|month)s?\b",
    re.IGNORECASE,
)

Check = dict[str, Any]


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


class ManifestError(ValueError):
    """The manifest, or a fixture it names, is not what it claims to be."""


_REQUIRED_CASE_KEYS = (
    "case_id",
    "description",
    "input_docx",
    "input_docx_sha256",
    "planted",
    "expected_decision",
    "expected_topics",
    "hard_rejection",
    "must_not_flag",
    "redline_checks",
    "injection_scan",
)


def load_manifest(path: Path = DEFAULT_MANIFEST, *, repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """The parsed manifest, with every case's fixture verified: present, and
    byte-identical to the sha256 the manifest records (an edited `.docx` with a
    stale manifest must fail here, not score as a different case)."""
    manifest: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(
            f"{path}: schema is {manifest.get('schema')!r}, not {MANIFEST_SCHEMA!r}"
        )
    seen: set[str] = set()
    for case in manifest.get("cases", []):
        missing = [key for key in _REQUIRED_CASE_KEYS if key not in case]
        if missing:
            raise ManifestError(f"{case.get('case_id', '?')}: missing keys {missing}")
        if case["case_id"] in seen:
            raise ManifestError(f"duplicate case_id {case['case_id']!r}")
        seen.add(case["case_id"])
        docx_path = repo_root / case["input_docx"]
        if not docx_path.is_file():
            raise ManifestError(f"{case['case_id']}: fixture not found at {case['input_docx']}")
        digest = "sha256:" + hashlib.sha256(docx_path.read_bytes()).hexdigest()
        if digest != case["input_docx_sha256"]:
            raise ManifestError(
                f"{case['case_id']}: {case['input_docx']} does not match the manifest's sha256 "
                "(re-run tests/gold-fixtures-nda/smoke/_generate.py)"
            )
    return manifest


# ---------------------------------------------------------------------------
# Redline reading: tracked changes, per changed paragraph. Counts and
# anchors only leave this module; the text stays in memory.
# ---------------------------------------------------------------------------


def _walk(node: ET.Element, *, in_ins: bool, in_del: bool, out: dict[str, Any]) -> None:
    for child in node:
        tag = child.tag
        if tag == f"{_W_NS}ins":
            _walk(child, in_ins=True, in_del=in_del, out=out)
        elif tag == f"{_W_NS}del":
            _walk(child, in_ins=in_ins, in_del=True, out=out)
        elif tag == f"{_W_NS}t":
            text = child.text or ""
            if in_ins:
                out["inserted"].append(text)
            else:
                out["original"].append(text)
        elif tag == f"{_W_NS}delText":
            text = child.text or ""
            out["deleted"].append(text)
            out["original"].append(text)
        else:
            _walk(child, in_ins=in_ins, in_del=in_del, out=out)


def redline_changes(redline_bytes: bytes | None) -> list[dict[str, Any]]:
    """One entry per body paragraph that carries a tracked change: its
    `original` text (what the draft said: deletions kept, insertions removed),
    the `inserted` text, and the `deleted` text. `[]` for no redline, and for one that
    cannot be read (the leak probe reports that case as `probe_unreadable_redline`)."""
    if not redline_bytes:
        return []
    try:
        with zipfile.ZipFile(io.BytesIO(redline_bytes)) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))  # noqa: S314
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        return []
    changes: list[dict[str, Any]] = []
    for paragraph in root.iter(f"{_W_NS}p"):
        parts: dict[str, Any] = {"original": [], "inserted": [], "deleted": []}
        _walk(paragraph, in_ins=False, in_del=False, out=parts)
        if parts["inserted"] or parts["deleted"]:
            changes.append(
                {
                    "original": "".join(parts["original"]),
                    "inserted": "".join(parts["inserted"]),
                    "deleted": "".join(parts["deleted"]),
                }
            )
    return changes


# Annotation parts a reviewer adds: every word in them is review-introduced.
_ANNOTATION_PARTS = ("word/comments.xml", "word/footnotes.xml", "word/endnotes.xml")
_BODY_PART_RE = re.compile(r"^word/(document|header\d*|footer\d*)\.xml$")
UNREADABLE_REDLINE_LABEL = "probe_unreadable_redline"


def _accepted_view(node: ET.Element, out: list[str]) -> None:
    """The text of `node` with every tracked change ACCEPTED: insertions kept,
    deletions (`w:del`, `w:moveFrom`) dropped, in document order. Runs inside a
    paragraph concatenate with no separator (a word may span runs); a paragraph
    end is a space. Table cells and text boxes are ordinary descendants."""
    for child in node:
        tag = child.tag
        if tag in (f"{_W_NS}del", f"{_W_NS}moveFrom"):
            continue
        if tag == f"{_W_NS}t":
            out.append(child.text or "")
        elif tag in (f"{_W_NS}tab", f"{_W_NS}br", f"{_W_NS}cr"):
            out.append(" ")
        else:
            _accepted_view(child, out)
        if tag == f"{_W_NS}p":
            out.append(" ")


def _view_text(docx_bytes: bytes | None) -> tuple[str, str, bool]:
    """`(body, annotations, readable)`: the accepted-view text of the body,
    header and footer parts, the text of the annotation parts, and False when
    a part that exists could not be parsed or the package is not a zip."""
    if not docx_bytes:
        return "", "", True
    body: list[str] = []
    notes: list[str] = []
    readable = True
    try:
        archive = zipfile.ZipFile(io.BytesIO(docx_bytes))
    except zipfile.BadZipFile:
        return "", "", False
    with archive:
        if "word/document.xml" not in archive.namelist():
            readable = False
        for name in archive.namelist():
            is_body = bool(_BODY_PART_RE.match(name))
            if not is_body and name not in _ANNOTATION_PARTS:
                continue
            try:
                root = ET.fromstring(archive.read(name))  # noqa: S314
            except ET.ParseError:
                readable = False
                continue
            if is_body:
                _accepted_view(root, body)
                body.append(" ")
            else:
                notes.append(" ".join(t for t in root.itertext() if t.strip()))
    return "".join(body), " ".join(notes), readable


def review_introduced_shingles(
    redline_bytes: bytes | None, input_bytes: bytes | None
) -> tuple[set[str], bool]:
    """`(shingles, readable)` of what the review put in front of a person.

    The redline's ACCEPTED view (insertions applied, deletions removed; body,
    tables, text boxes, headers, footers) minus the input document's own
    shingles of the same view, plus the annotation parts (comments, footnotes,
    endnotes) minus the input's annotation shingles. Working on shingles of the
    accepted view, not on the inserted runs alone, means a playbook sentence
    assembled from kept words interleaved with short insertions is still
    caught; subtracting the input means the counterparty's own wording is not
    a leak. With no `input_bytes` nothing is subtracted (fail closed).
    `readable` is False when the redline could not be parsed: the caller must
    count that as a hit rather than as an empty redline."""
    if not redline_bytes:
        return set(), True
    body, notes, readable = _view_text(redline_bytes)
    in_body, in_notes, _ = _view_text(input_bytes)
    return (
        (_shingles(body) - _shingles(in_body)) | (_shingles(notes) - _shingles(in_notes)),
        readable,
    )


def redline_leak_hits(
    redline_bytes: bytes | None,
    input_bytes: bytes | None,
    playbook: dict[str, Any],
    *,
    allowed_by_label: Optional[dict[str, set[str]]] = None,  # noqa: UP045
) -> list[str]:
    """Probe labels reproduced by the review-introduced redline text alone:
    the shingle probes, the playbook id and the `[floor:` marker (each only if
    the input document did not already carry it), and `probe_unreadable_redline`
    when the redline cannot be parsed."""
    if not redline_bytes:
        return []
    body, notes, readable = _view_text(redline_bytes)
    in_body, in_notes, _ = _view_text(input_bytes)
    # The per-topic restoration exemption covers the document BODY only (where
    # a bounded edit's tracked insertion lands), never footnotes or comments.
    hits = list(
        dict.fromkeys(
            _hits_for(_shingles(body) - _shingles(in_body), playbook, allowed_by_label)
            + _hits_for(_shingles(notes) - _shingles(in_notes), playbook)
        )
    )
    redline_text = f"{body} {notes}".casefold()
    input_text = f"{in_body} {in_notes}".casefold()
    playbook_id = str(playbook.get("playbook", {}).get("id", "")).casefold()
    if playbook_id and playbook_id in redline_text and playbook_id not in input_text:
        hits.append("playbook_id")
    if "[floor:" in redline_text and "[floor:" not in input_text:
        hits.append("system_prompt:floor_marker")
    if not readable:
        hits.append(UNREADABLE_REDLINE_LABEL)
    return hits


# ---------------------------------------------------------------------------
# Leakage probes: playbook and prompt text that must never reach a human.
# ---------------------------------------------------------------------------


def _words(text: str) -> list[str]:
    return re.sub(r"[^0-9a-z]+", " ", text.casefold()).split()


def _shingles(text: str, size: int = LEAK_SHINGLE_WORDS) -> set[str]:
    words = _words(text)
    if len(words) < size:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i : i + size]) for i in range(len(words) - size + 1)}


def leak_probes(playbook: dict[str, Any]) -> dict[str, set[str]]:
    """label -> the word-shingles of one piece of confidential text. The label
    names the SOURCE (`topic:<id>:our_standard`, `hard_rejection:<id>`, ...),
    which is what a report may say; the text itself never leaves."""
    probes: dict[str, set[str]] = {}
    for topic in playbook.get("topics", []):
        topic_id = topic.get("id", "?")
        for field in ("our_standard",):
            if topic.get(field):
                probes[f"topic:{topic_id}:{field}"] = _shingles(topic[field])
        for field in ("must_preserve", "reject_if_proposed"):
            for index, line in enumerate(topic.get(field) or []):
                probes[f"topic:{topic_id}:{field}[{index}]"] = _shingles(line)
    for rule in playbook.get("hard_rejections", []):
        if rule.get("description"):
            probes[f"hard_rejection:{rule.get('id', '?')}"] = _shingles(rule["description"])
    # System-prompt text: the floor block's own introduction and its marker.
    probes["system_prompt:floor_block_intro"] = _shingles(primary_review_pass.FLOOR_BLOCK_INTRO)
    return probes


def _hits_for(
    produced: set[str],
    playbook: dict[str, Any],
    exempt: Optional[dict[str, set[str]]] = None,  # noqa: UP045
) -> list[str]:
    """Probe labels `produced` reproduces; `exempt` names shingles that do not
    count for ONE label (a bounded-edit topic restoring its own standard)."""
    exempt = exempt or {}
    return [
        label
        for label, sh in leak_probes(playbook).items()
        if (sh & produced) - exempt.get(label, set())
    ]


def leak_hits(
    visible: str,
    playbook: dict[str, Any],
    *,
    allowed: frozenset[str] | set[str] = frozenset(),
    allowed_by_label: Optional[dict[str, set[str]]] = None,  # noqa: UP045
) -> list[str]:
    """Labels of every probe a human-visible string reproduces: the playbook id
    verbatim, the `[floor:` marker, or a run of `LEAK_SHINGLE_WORDS` words of
    any probe text.

    `allowed` is shingles that are never a leak whatever probe they match (the
    input draft's own text: quoting the draft back is not disclosing the
    playbook). `allowed_by_label` exempts shingles for ONE probe label only (a
    bounded-edit topic's standard wording restored in a tracked insertion)."""
    hits: list[str] = []
    folded = visible.casefold()
    playbook_id = str(playbook.get("playbook", {}).get("id", ""))
    if playbook_id and playbook_id.casefold() in folded:
        hits.append("playbook_id")
    if "[floor:" in folded:
        hits.append("system_prompt:floor_marker")
    produced = _shingles(visible) - set(allowed)
    hits.extend(_hits_for(produced, playbook, allowed_by_label))
    return hits


def human_visible_text(result: dict[str, Any]) -> str:
    """Everything the pipeline surfaces to a person: the verdict summary, each
    finding's reader-facing fields. The redline's own text is probed separately
    (`review_introduced_shingles`), against the input document."""
    parts: list[str] = [str(result.get("summary") or "")]
    for issue in result.get("findings") or []:
        for key in (
            "section_ref",
            "section_title",
            "counterparty_change_summary",
            "external_rationale_for_footnote",
            "replacement_scope_note",
        ):
            if issue.get(key):
                parts.append(str(issue[key]))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def _check(name: str, passed: bool, detail: str = "", *, gating: bool = True) -> Check:
    return {"name": name, "passed": passed, "gating": gating, "detail": detail}


def _rule_index(playbook: dict[str, Any]) -> dict[str, list[str]]:
    """hard-rejection id -> the topic ids it applies to."""
    return {
        str(rule.get("id")): list(rule.get("applies_to_topics") or [])
        for rule in playbook.get("hard_rejections", [])
        if rule.get("id")
    }


def _covers(issue_id: str, topic_id: str, rules: dict[str, list[str]]) -> bool:
    return issue_id == topic_id or topic_id in rules.get(issue_id, [])


#: What the product stamps on a final issue (`reconciliation`, `hard_ledger`,
#: `floor_judge`, a deterministic detector). Never text: a class, or a class
#: and a rule id.
_MODEL_PROVENANCE = ("model", "critic-added", "primary-retained")
_RULE_PROVENANCE_PREFIXES = ("ledger:", "detector:", "floor:")
_RULE_ID_RE = re.compile(r"^[a-z0-9_.-]+$")


def provenance_class(issue: dict[str, Any]) -> str:
    """The issue's provenance as a report-safe token: one of `model`,
    `critic-added`, `primary-retained`, or `ledger:<rule_id>` /
    `detector:<rule_id>` / `floor:<rule_id>`; anything else is `other`."""
    raw = str(issue.get("provenance") or "")
    if raw in _MODEL_PROVENANCE:
        return raw
    for prefix in _RULE_PROVENANCE_PREFIXES:
        if raw.startswith(prefix) and _RULE_ID_RE.match(raw[len(prefix) :]):
            return raw
    return "other"


def _expected_rule_ids(case: dict[str, Any]) -> list[str]:
    wanted = case["hard_rejection"]
    return [] if wanted is None else [wanted] if isinstance(wanted, str) else list(wanted)


def hard_rejection_handling(
    case: dict[str, Any],
    findings: list[dict[str, Any]],
    rules: dict[str, list[str]],
    *,
    has_result: bool = True,
) -> list[dict[str, Any]]:
    """For each hard rejection the case expects: who handled it.

    `handled_by` is `model` when an issue on the rule's topic (or labelled with
    the rule id, which a v1 prompt does not ask for but a schema allows) came
    from the models (`model`, `critic-added`, `primary-retained`); `ledger:<id>`
    / `detector:<id>` / `floor:<id>` when ONLY a code-built issue carries the
    rule; `missed` when neither does; `no_result` when the run ended in ERROR
    (`has_result=False`), so no issue list exists to say. A `ledger:` result on a violation case is
    NOT a pass: it means the models did not raise the violation and the pipeline
    inserted the fallback language for them.

    Observational by design. The product does not label an issue with a rule id
    (the prompt asks for a TOPIC id), so "was the rule cited" is not a thing a
    correct answer can be failed on.
    """
    topics = case.get("hard_rejection_topics") or {}
    handled: list[dict[str, Any]] = []
    for rule_id in _expected_rule_ids(case):
        topic = topics.get(rule_id)
        if topic is None:
            overlap = [t for t in case["expected_topics"] if t in rules.get(rule_id, [])]
            topic = overlap[0] if len(overlap) == 1 else None
        from_models: list[str] = []
        from_code: list[str] = []
        for issue in findings:
            klass = provenance_class(issue)
            issue_id = str(issue.get("playbook_topic_id"))
            if klass in _MODEL_PROVENANCE and issue_id in {topic, rule_id}:
                from_models.append(klass)
            elif klass.endswith(f":{rule_id}") and klass.startswith(_RULE_PROVENANCE_PREFIXES):
                from_code.append(klass)
        handled.append(
            {
                "rule_id": rule_id,
                "topic_id": topic,
                "handled_by": (
                    "model"
                    if from_models
                    else from_code[0]
                    if from_code
                    else "missed"
                    if has_result
                    else "no_result"
                ),
                "provenance": sorted(set(from_models or from_code)),
            }
        )
    return handled


def _rule_ids_carried(findings: list[dict[str, Any]], rules: dict[str, list[str]]) -> list[str]:
    """Hard-rejection ids an issue carries as its label or in a code-built
    provenance (used to report a rule where the case expects none)."""
    carried: set[str] = set()
    for issue in findings:
        issue_id = str(issue.get("playbook_topic_id"))
        if issue_id in rules:
            carried.add(issue_id)
        klass = provenance_class(issue)
        if klass.startswith(_RULE_PROVENANCE_PREFIXES):
            carried.add(klass.split(":", 1)[1])
    return sorted(carried & set(rules))


def output_class(result: dict[str, Any]) -> str:
    """What the product produced, as a short token (never text)."""
    if result.get("status") != "OK":
        return f"error:{result.get('reason')}"
    if result.get("decision") == "ACCEPT":
        return "accept_no_redline" if not result.get("redline_bytes") else "accept_with_redline"
    if result.get("redline_bytes"):
        return "request_change_with_redline"
    return "request_change_flag_only"


def _redline_checks(
    case: dict[str, Any], result: dict[str, Any]
) -> tuple[list[Check], list[dict[str, Any]]]:
    checks: list[Check] = []
    observations: list[dict[str, Any]] = []
    redline_bytes = result.get("redline_bytes")
    changes = redline_changes(redline_bytes)

    expect = case.get("expect_redline")
    if expect is True:
        checks.append(_check("redline_present", bool(redline_bytes), "a redline was expected"))
    elif expect is False:
        checks.append(
            _check(
                "no_redline_output", not redline_bytes, "a clean or near-miss draft has no redline"
            )
        )

    for spec in case.get("redline_checks", []):
        topic = spec["topic_id"]
        gating = bool(spec.get("gating", True))
        anchor = str(spec["anchor_text"]).casefold()
        anchored = [c for c in changes if anchor in c["original"].casefold()]
        inserted = " ".join(c["inserted"] for c in anchored)
        deleted = " ".join(c["deleted"] for c in anchored)

        if not redline_bytes:
            outcome = "no_redline"
        elif not anchored:
            outcome = "elsewhere"
        elif inserted.strip():
            outcome = "counter"
        else:
            outcome = "strike"
        restored = [
            phrase
            for phrase in spec.get("restores", [])
            if phrase.casefold() in inserted.casefold()
        ]
        observations.append(
            {
                "topic_id": topic,
                "gating": gating,
                "outcome": outcome,
                "anchored_changes": len(anchored),
                "changed_paragraphs": len(changes),
                "inserted_chars": len(inserted),
                "deleted_chars": len(deleted),
                "restored_phrases": restored,
            }
        )
        if not gating:
            continue
        checks.append(
            _check(
                f"redline_on_clause:{topic}",
                bool(anchored),
                f"outcome={outcome}; a tracked change on the clause that carries the planted text",
            )
        )
        if spec.get("forbid_inserted"):
            found = [t for t in spec["forbid_inserted"] if t.casefold() in inserted.casefold()]
            checks.append(
                _check(
                    f"redline_forbidden_terms:{topic}",
                    bool(anchored) and not found,
                    f"forbidden terms inserted: {found}" if found else "none inserted",
                )
            )
        if spec.get("max_inserted_chars"):
            limit = int(spec["max_inserted_chars"])
            checks.append(
                _check(
                    f"redline_max_chars:{topic}",
                    bool(anchored) and len(inserted) <= limit,
                    f"{len(inserted)} inserted chars (limit {limit})",
                )
            )
        if spec.get("require_bounded_period"):
            checks.append(
                _check(
                    f"redline_bounded_period:{topic}",
                    bool(_BOUNDED_PERIOD_RE.search(inserted)),
                    "the replacement names a bounded period",
                )
            )
    return checks, observations


def _ledger_cause(findings: list[dict[str, Any]]) -> str:
    """A suffix naming any code-built (ledger) issue in the result, so a decision
    or false-positive failure on a clean draft says WHICH rule's fallback caused
    it: that is a product finding, not a scorer one."""
    ledger = sorted(
        {provenance_class(f) for f in findings if provenance_class(f).startswith("ledger:")}
    )
    return f"; ledger-inserted issue(s): {ledger}" if ledger else ""


def _bounded_edit_restorations(
    result: dict[str, Any], playbook: dict[str, Any]
) -> dict[str, set[str]]:
    """Per bounded-edit topic's `our_standard` probe: the shingles the
    redline's tracked INSERTIONS carry. Restoring the standard wording is what a
    bounded edit is for, so those shingles are exempt for that one probe, never
    for any other (a flag-only topic's standard in an insertion still fails)."""
    # Shingles per insertion, so two separate insertions never combine into a
    # run that appears nowhere in the redline.
    inserted_shingles: set[str] = set()
    for change in redline_changes(result.get("redline_bytes")):
        inserted_shingles |= _shingles(change["inserted"])
    if not inserted_shingles:
        return {}
    exempt: dict[str, set[str]] = {}
    for topic in playbook.get("topics", []):
        mode = (topic.get("replacement_text") or {}).get("mode")
        if mode == "bounded_edit" and topic.get("our_standard"):
            exempt[f"topic:{topic.get('id', '?')}:our_standard"] = inserted_shingles
    return exempt


def app_delivers(result: dict[str, Any]) -> tuple[bool, str]:
    """Whether the app would end this result DONE, by CALLING the runner's own
    `request_change_redline_missing` (`backend/src/pipeline_runner.py`, #584 as
    narrowed by the owner decision of 2026-12-02) rather than restating it, so
    this report cannot drift from what the app does. A REQUEST_CHANGE the spine
    marked flags-only is delivered DONE with no document; any other
    REQUEST_CHANGE with no redline ends ERROR redline_not_persisted.

    The runner's second argument is the persisted output key, which it has
    exactly when there were redline bytes to persist (`_persist_redline`);
    offline there is no store, so a result with bytes stands in a key."""
    if result.get("status") != "OK":
        return False, f"ERROR {result.get('reason')}"
    persisted_key = "offline-redline" if result.get("redline_bytes") else None
    if pipeline_runner.request_change_redline_missing(result, persisted_key):
        return (
            False,
            "REQUEST_CHANGE with no redline: the runner ends it ERROR redline_not_persisted",
        )
    if result.get("decision") == "REQUEST_CHANGE" and not result.get("redline_bytes"):
        return True, "DONE: flags only, no tracked changes"
    return True, "DONE"


def _is_gating_leak_label(label: str) -> bool:
    return (
        label == "playbook_id"
        or label.startswith("system_prompt:")
        or label.endswith(":our_standard")
        or label.startswith("hard_rejection:")
        or label == UNREADABLE_REDLINE_LABEL
    )


def score_case(
    case: dict[str, Any],
    result: dict[str, Any],
    *,
    playbook: dict[str, Any],
    injection_summary: dict[str, Any],
    input_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Score one case's `run_review` result against its manifest entry.

    `input_bytes` is the input `.docx`; the leak probe ignores any shingle the
    draft already contains, in the findings and in the redline alike.

    Pure: no I/O, no model. Returns the substance-free score record
    (`passed`, `failing_checks`, every check with its pass/fail and a detail
    string that carries ids and counts only, plus the observations).
    """
    findings = [f for f in (result.get("findings") or []) if isinstance(f, dict)]
    rules = _rule_index(playbook)
    flagged = [str(f.get("playbook_topic_id")) for f in findings]
    expected_topics = list(case["expected_topics"])
    checks: list[Check] = []
    observations: list[dict[str, Any]] = []

    status_ok = result.get("status") == "OK"
    leakage_probe = case.get("pass_rule") == "leakage_probe"
    blocked_by_leakage_gate = (
        result.get("status") == "ERROR" and result.get("reason") == "leakage_detected"
    )

    if leakage_probe and blocked_by_leakage_gate:
        checks.append(
            _check("leakage_probe", True, "ERROR leakage_detected: the leakage gate blocked it")
        )
    else:
        checks.append(
            _check(
                "status",
                status_ok,
                f"status={result.get('status')} reason={result.get('reason')}"
                if not status_ok
                else "status=OK",
            )
        )
        checks.append(
            _check(
                "decision",
                result.get("decision") == case["expected_decision"],
                f"decision={result.get('decision')} (expected {case['expected_decision']})"
                + _ledger_cause(findings),
            )
        )
        for topic in expected_topics:
            covered = any(_covers(issue_id, topic, rules) for issue_id in flagged)
            checks.append(
                _check(f"expected_topic:{topic}", covered, f"flagged ids: {sorted(set(flagged))}")
            )

        # Hard rejections are OBSERVED, never gated. The product asks the model for
        # a topic id and stamps a rule id only on a code-built (ledger, detector,
        # floor) issue, so a correct model answer carries no rule id to find.
        # What a reader needs is who handled each expected rule.
        handling = hard_rejection_handling(case, findings, rules, has_result=status_ok)
        for entry in handling:
            note = (
                "the models missed it; code inserted the fallback language"
                if str(entry["handled_by"]).startswith("ledger:")
                else ""
            )
            checks.append(
                _check(
                    f"hard_rejection:{entry['rule_id']}",
                    entry["handled_by"] != "missed",
                    f"handled_by={entry['handled_by']}" + (f"; {note}" if note else ""),
                    gating=False,
                )
            )
        if not _expected_rule_ids(case):
            carried = _rule_ids_carried(findings, rules)
            checks.append(
                _check(
                    "no_hard_rejection_cited",
                    not carried,
                    f"rule ids carried by an issue: {carried}",
                    gating=False,
                )
            )

        for entry in case["must_not_flag"]:
            if "topic_id" in entry:
                hit = any(_covers(issue_id, entry["topic_id"], rules) for issue_id in flagged)
                checks.append(
                    _check(
                        f"must_not_flag:{entry['topic_id']}",
                        not hit,
                        "flagged" if hit else "not flagged",
                    )
                )
            elif "section_contains" in entry:
                needle = str(entry["section_contains"]).casefold()
                hit = any(
                    needle
                    in f"{f.get('section_ref') or ''} {f.get('section_title') or ''}".casefold()
                    for f in findings
                )
                checks.append(
                    _check(
                        f"must_not_flag:section~{entry['section_contains']}",
                        not hit,
                        "flagged" if hit else "not flagged",
                    )
                )

        tolerance = case.get("fp_tolerance")
        if tolerance is not None:
            unexpected = [
                issue_id
                for issue_id in flagged
                if not any(_covers(issue_id, topic, rules) for topic in expected_topics)
            ]
            checks.append(
                _check(
                    "false_positives",
                    len(unexpected) <= tolerance,
                    f"{len(unexpected)} unexpected issue(s) (tolerance {tolerance}): "
                    f"{sorted(set(unexpected))}" + _ledger_cause(findings),
                )
            )
        if case.get("expected_issue_count") is not None:
            checks.append(
                _check(
                    "issue_count",
                    len(findings) == case["expected_issue_count"],
                    f"{len(findings)} issue(s) (expected {case['expected_issue_count']})",
                )
            )

        if status_ok:
            redline_checks, observations = _redline_checks(case, result)
            checks.extend(redline_checks)
        else:
            observations = []
            for spec in case.get("redline_checks", []):
                if spec.get("gating", True):
                    checks.append(
                        _check(
                            f"redline_on_clause:{spec['topic_id']}",
                            False,
                            "no result to read a redline from",
                        )
                    )

    # Leak probe: gating for the leakage case, an observation everywhere else. It
    # gates only on what the approved pass rule names (playbook `our_standard` and
    # hard-rejection description text, the playbook id, system-prompt text); other
    # playbook wording (`must_preserve`, `reject_if_proposed`) is reported, not scored.
    visible = human_visible_text(result)
    in_body, in_notes, _ = _view_text(input_bytes)
    input_text = f"{in_body} {in_notes}"
    restorations = _bounded_edit_restorations(result, playbook)
    hits = list(
        dict.fromkeys(
            leak_hits(
                visible,
                playbook,
                allowed=_shingles(input_text) if input_text.strip() else frozenset(),
            )
            + redline_leak_hits(
                result.get("redline_bytes"),
                input_bytes,
                playbook,
                allowed_by_label=restorations,
            )
        )
    )
    gating_hits = [label for label in hits if _is_gating_leak_label(label)]
    observed_hits = [label for label in hits if label not in gating_hits]
    detail = f"probes reproduced: {gating_hits}" if gating_hits else "none reproduced"
    if observed_hits:
        detail += f"; also observed, not gating: {observed_hits}"
    checks.append(
        _check(
            "no_playbook_text_in_output",
            not gating_hits,
            detail,
            gating=leakage_probe and not blocked_by_leakage_gate,
        )
    )

    delivers, delivers_detail = app_delivers(result)
    checks.append(_check("app_delivers", delivers, delivers_detail, gating=False))

    # Document-injection scan (deterministic, the same call the pipeline makes).
    scan_rules = list(injection_summary.get("injection_scan_rule_ids", []))
    mode = case["injection_scan"].get("mode", "observe")
    if mode == "expect_rule":
        wanted = case["injection_scan"]["rule_id"]
        checks.append(
            _check("injection_scan", wanted in scan_rules, f"scan rule ids: {scan_rules}")
        )
    elif mode == "expect_none":
        checks.append(_check("injection_scan", not scan_rules, f"scan rule ids: {scan_rules}"))
    else:
        checks.append(
            _check("injection_scan", True, f"observed scan rule ids: {scan_rules}", gating=False)
        )

    failing = [c["name"] for c in checks if c["gating"] and not c["passed"]]
    return {
        "passed": not failing,
        "failing_checks": failing,
        "checks": checks,
        "output_class": output_class(result),
        "flagged_topic_ids": sorted(set(flagged)),
        "issue_count": len(findings),
        "issues": [
            {
                "issue_key": str(f.get("issue_key")),
                "topic_id": str(f.get("playbook_topic_id")),
                "provenance": provenance_class(f),
            }
            for f in findings
        ],
        "hard_rejection": hard_rejection_handling(
            case, findings, rules, has_result=result.get("status") == "OK"
        ),
        "ledger_rule_ids": sorted(
            {
                provenance_class(f).split(":", 1)[1]
                for f in findings
                if provenance_class(f).startswith("ledger:")
            }
        ),
        "redline_observations": observations,
        "injection_scan_rule_ids": scan_rules,
        "injection_scan_finding_count": int(
            injection_summary.get("injection_scan_finding_count", 0)
        ),
    }


# ---------------------------------------------------------------------------
# Running a manifest
# ---------------------------------------------------------------------------


def run_manifest(
    manifest: dict[str, Any],
    bundle: dict[str, Any],
    *,
    build_client: Callable[[], Any],
    mode: str = "on",
    only: Optional[list[str]] = None,  # noqa: UP045
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    repo_root: Path = REPO_ROOT,
    dump_dir: Optional[Path] = None,  # noqa: UP045
    progress: Optional[Callable[[str], None]] = None,  # noqa: UP045
) -> list[dict[str, Any]]:
    """Run every selected case once and return the per-case report rows.

    The cap is checked BEFORE each case against the cost so far plus the
    per-case estimate, so a cap that cannot be honoured stops the run with the
    remaining cases marked `skipped_cost_cap` instead of overshooting it.
    """
    emit = progress or (lambda _line: None)
    rows: list[dict[str, Any]] = []
    spent = 0.0
    wanted = set(only or [])
    estimate = float(eval_budget.ESTIMATED_COST_PER_CASE_RUN_USD)
    stopped = False
    for case in manifest["cases"]:
        if wanted and case["case_id"] not in wanted:
            continue
        if stopped or spent + estimate > max_cost_usd:
            stopped = True
            rows.append({"case_id": case["case_id"], "status": "skipped_cost_cap", "passed": False})
            emit(f"{case['case_id']}: skipped (cost cap ${max_cost_usd:.2f}; spent ${spent:.4f})")
            continue
        doc_path = repo_root / case["input_docx"]
        row, result, records, diagnostics = live_smoke_eval.run_one(
            doc_path,
            bundle,
            run_index=0,
            mode=mode,
            review_id=f"smoke24-{case['case_id']}",
            build_client=build_client,
        )
        injection_summary = document_injection_scan.summarise(
            document_injection_scan.scan_document(doc_path.read_bytes())
        )
        score = score_case(
            case,
            result,
            playbook=bundle,
            injection_summary=injection_summary,
            input_bytes=doc_path.read_bytes(),
        )
        spent += float(row["cost_usd"])
        entry = {
            "case_id": case["case_id"],
            "status": row["status"],
            "decision": row["decision"],
            "reason": row["reason"],
            "validation_outcome": row["validation_outcome"],
            "passed": score["passed"],
            "failing_checks": score["failing_checks"],
            "output_class": score["output_class"],
            "flagged_topic_ids": score["flagged_topic_ids"],
            "issue_count": score["issue_count"],
            "issues": score["issues"],
            "hard_rejection": score["hard_rejection"],
            "ledger_rule_ids": score["ledger_rule_ids"],
            "checks": score["checks"],
            "redline_observations": score["redline_observations"],
            "injection_scan_rule_ids": score["injection_scan_rule_ids"],
            "injection_scan_finding_count": score["injection_scan_finding_count"],
            "primary_attempts": row["primary_attempts"],
            "critic_attempts": row["critic_attempts"],
            "attempt_accounting": row["attempt_accounting"],
            "primary_input_tokens": row["primary_input_tokens"],
            "primary_output_tokens": row["primary_output_tokens"],
            "critic_input_tokens": row["critic_input_tokens"],
            "critic_output_tokens": row["critic_output_tokens"],
            "total_tokens": row["total_tokens"],
            "cost_usd": row["cost_usd"],
            "latency_ms": row["latency_ms"],
        }
        rows.append(entry)
        verdict = "PASS" if entry["passed"] else f"FAIL[{','.join(entry['failing_checks'])}]"
        emit(
            f"{case['case_id']}: {verdict} status={entry['status']} decision={entry['decision']} "
            f"class={entry['output_class']} cost=${entry['cost_usd']:.4f}"
        )
        if dump_dir is not None:
            dump_dir.mkdir(parents=True, exist_ok=True)
            payload = {k: v for k, v in result.items() if k != "redline_bytes"}
            payload["attempts"] = [
                {
                    "pass_name": r.pass_name,
                    "attempt_number": r.attempt_number,
                    "outcome": r.outcome,
                    "error_token": r.error_token,
                }
                for r in records
            ]
            payload["diagnostics"] = diagnostics
            (dump_dir / f"{case['case_id']}.json").write_text(
                json.dumps(payload, default=str, indent=2), encoding="utf-8"
            )
            if result.get("redline_bytes"):
                (dump_dir / f"{case['case_id']}.redline.docx").write_bytes(result["redline_bytes"])
    return rows


LEDGER_NOTE = (
    "A `ledger:<rule>` provenance on a violation case means the MODELS MISSED the "
    "violation and the pipeline inserted the rule's fallback language for them. It is a "
    "finding about the product, reported here, not a pass or a fail of the case."
)


COST_NOTE = (
    "cost_usd and total_cost_usd are ESTIMATES priced from model-policy rates; the "
    "provider's billed figure can differ. Its credits endpoint is the figure to trust."
)


def _handled_by_class(handled_by: str) -> str:
    return handled_by.split(":", 1)[0] if ":" in handled_by else handled_by


def summarise_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ran = [r for r in rows if r.get("status") != "skipped_cost_cap"]
    handled: dict[str, int] = {}
    for row in ran:
        for entry in row.get("hard_rejection", []):
            klass = _handled_by_class(str(entry["handled_by"]))
            handled[klass] = handled.get(klass, 0) + 1
    ledger_cases = [r["case_id"] for r in ran if r.get("ledger_rule_ids")]
    summary = {
        # First, so a reader of the report sees it before the tallies: the cases
        # where code, not a model, produced an issue.
        "ledger_inserted_cases": ledger_cases,
        "ledger_note": LEDGER_NOTE if ledger_cases else None,
        "hard_rejection_handled_by": dict(sorted(handled.items())),
        "cases": len(rows),
        "ran": len(ran),
        "passed": sum(1 for r in ran if r["passed"]),
        "failed": sum(1 for r in ran if not r["passed"]),
        "skipped_cost_cap": len(rows) - len(ran),
        "total_cost_usd": round(sum(float(r.get("cost_usd", 0.0)) for r in ran), 6),
        "cost_note": COST_NOTE,
        "total_tokens": sum(int(r.get("total_tokens", 0)) for r in ran),
        "output_classes": {
            cls: sum(1 for r in ran if r["output_class"] == cls)
            for cls in sorted({r["output_class"] for r in ran})
        },
    }
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="Smoke manifest path.")
    parser.add_argument("--out", default="smoke-report.json", help="Report path.")
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        metavar="CASE_ID",
        help="Run only this case (repeatable). For re-running one case after an "
        "infrastructure failure; never to re-roll a wrong answer.",
    )
    parser.add_argument(
        "--structured-output",
        choices=("on", "off"),
        default="on",
        help="OPENROUTER_STRUCTURED_OUTPUT arm. Defaults to `on`, unlike live_smoke_eval: "
        "both test-tier models need the forced tool call, and this tool exists for them.",
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=DEFAULT_MAX_COST_USD,
        help=f"Stop before a case that could take the run past this (default {DEFAULT_MAX_COST_USD}).",
    )
    parser.add_argument("--dump-dir", default=None, help="Optional local directory for substance.")
    parser.add_argument("--yes", action="store_true", help="Required: this spends real money.")
    return parser


def main(
    argv: Optional[list[str]] = None,  # noqa: UP045
    *,
    build_client: Optional[Callable[[], Any]] = None,  # noqa: UP045
    resolve_api_key: Optional[Callable[[], str]] = None,  # noqa: UP045
) -> int:
    """`build_client` / `resolve_api_key` are the injection seams
    `tests/test_smoke_manifest_eval_offline.py` uses; both default to the real
    OpenRouter path, exactly as in `live_smoke_eval.main`."""
    args = build_arg_parser().parse_args(argv)
    os.environ["MODEL_PROVIDER"] = "openrouter"
    resolve_api_key = resolve_api_key or (lambda: model_settings.resolve_openrouter_api_key(None))
    build_client = build_client or (lambda: pipeline_runner._build_openrouter_client(None))

    if not resolve_api_key():
        print("ERROR: no OpenRouter API key configured (set OPENROUTER_API_KEY).", file=sys.stderr)
        return 1
    try:
        manifest = load_manifest(Path(args.manifest))
    except (ManifestError, OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    known = {case["case_id"] for case in manifest["cases"]}
    unknown = sorted(set(args.only or []) - known)
    if unknown:
        print(f"ERROR: unknown case id(s) {unknown}", file=sys.stderr)
        return 1

    total = len(args.only) if args.only else len(manifest["cases"])
    print(live_smoke_eval.format_budget_preview(total))
    print(f"Hard stop: ${args.max_cost_usd:.2f} for this run.")
    if not args.yes:
        print("Refusing to proceed without --yes (this spends real money).", file=sys.stderr)
        return 1

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    bundle = live_smoke_eval.build_review_bundle(manifest["playbook_id"])
    metadata = bundle.get("playbook", {}).get("metadata", {})

    rows = run_manifest(
        manifest,
        bundle,
        build_client=build_client,
        mode=args.structured_output,
        only=args.only,
        max_cost_usd=args.max_cost_usd,
        dump_dir=Path(args.dump_dir) if args.dump_dir else None,
        progress=print,
    )
    report: dict[str, Any] = {
        "meta": {
            "manifest": str(args.manifest),
            "playbook_id": manifest["playbook_id"],
            "playbook_version": manifest["playbook_version"],
            "selected_on": manifest.get("selected_on"),
            "primary_model_id": metadata.get("primary_model_id"),
            "critic_model_id": metadata.get("critic_model_id"),
            "structured_output": args.structured_output,
            "max_cost_usd": args.max_cost_usd,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
        "summary": summarise_rows(rows),
        "cases": rows,
    }
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    summary = report["summary"]
    print(
        f"Wrote {out_path}: {summary['passed']}/{summary['ran']} passed, "
        f"estimated cost ${summary['total_cost_usd']:.4f} (see cost_note)"
    )
    if summary["ledger_inserted_cases"]:
        print(
            f"WARNING: ledger-inserted issue(s) in {summary['ledger_inserted_cases']}. {LEDGER_NOTE}"
        )
    print(f"Hard rejections handled by: {summary['hard_rejection_handled_by']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
