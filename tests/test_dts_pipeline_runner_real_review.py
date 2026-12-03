#!/usr/bin/env python3
"""
Unit tests for backend/src/pipeline_runner.py's Phase 2 REAL pipeline body
(issue #259: "wire the review spine into the Docker Compose in-process runner via
OpenRouterModelClient").

## Root problem this proves fixed

Before this slice, the Docker Compose in-process runner's ONLY body was
`run_mock_pipeline` -- a canned, pre-baked synthetic-generic fixture copy
(the synthetic-generic registry entry's `mock_output_key`), never a genuinely computed review. This
test drives the NEW real-pipeline entry point (`pipeline_runner.
run_real_pipeline`) with `scripts/review_spine.py::run_review` (issue #239)
and a `FakeBedrockClient` (backend/src/model_client.py) injected in place
of a live OpenRouter call -- fully offline, no network -- and asserts:

  1. `InProcessStepFunctionsClient`'s default runner selects the real body
     when `MODEL_PROVIDER=openrouter`, and keeps selecting the existing
     mock body otherwise (the "flag/env var" the ticket's Scope asks for --
     `run_mock_pipeline` itself is UNCHANGED and remains directly callable,
     see tests/test_pipeline_runner_inprocess.py).
  2. A REQUEST_CHANGE-producing draft reaches DONE with a genuinely
     computed decision from the composed spine, never the synthetic-generic registry
     entry's `mock_output_key`, AND a real tracked-changes output object in
     S3 -- the fake model issue's `source_quote` matches the planted
     counterparty text verbatim, so issue #379's quote-based patcher
     (`scripts/redline_block_apply.py::apply_block_transcript`) addresses and
     applies it, and `_write_real_output` PUTs the result.
  3. An ACCEPT-producing draft (identical to the standard form) reaches
     DONE with decision=ACCEPT and no output object written.
  4. An unrecoverable exception mid-pipeline (an empty S3 upload object,
     since #401's new activation gate below now runs -- and passes --
     BEFORE `_fetch_upload_bytes`, an unregistered playbook_id no longer
     reaches `load_playbook` at all, see #401's own gate test) lands the
     review in a terminal state via the SHARED `reviews.record_stage_failure`
     (issue #258) -- carrying the actual failing stage name -- rather than
     leaving it wedged PENDING/RUNNING.
  5. Issue #401 (empty-shell foundation): `run_real_pipeline` re-resolves
     the active release bundle from `PLAYBOOKS_TABLE` (via
     `reviews.verify_submission_time_bundle`) before ever calling
     `_load_playbook_bundle` -- `FakeDDB`/`FakePlaybooksTable` below default
     every existing "synthetic-generic" call site to an already-matching active hash, so
     tests 2-4 exercise the SAME real-review behavior as before #401 landed;
     the dedicated gate behavior (empty store / stale hash -> quarantine,
     `_load_playbook_bundle` never called) is proven in
     tests/test_runtime_playbook_loading.py, this issue's own required-
     verification file.
  6. Issue #563: `_write_real_terminal` persists `normalization_notes` from
     a `run_review` result onto the reviews row when present, and leaves the
     key ABSENT (never a null placeholder) when the result carries none --
     the same convention `decision`/`summary`/`reason` already follow.
  7. Issue #95: the REQUEST_CHANGE-with-no-output downgrade in (2)'s writer
     strips the now-stale `decision` as well as downgrading `status`, and
     `_write_real_terminal` independently refuses to write a `decision`
     beside any terminal other than `DONE` -- the two halves of "a SYSTEM
     status must never carry a decision", each covered on its own so
     deleting either turns a test red.

Run standalone: `python3 tests/test_dts_pipeline_runner_real_review.py`
Exit codes: 0 = pass, 1 = fail

## Convention note

The ticket's "Required verification" names
`python3 backend/tests/test_dts_pipeline_runner_real_review.py`, but
`backend/tests/` does not exist anywhere in this repo -- every sibling
ticket in this cluster (#80/#81/#82/#83/#204/#239) and `scripts/check.sh`'s
own discovery loop use `tests/test_*.py` at the repo root only. Treated as
the same drafting-convention slip #239's PR (#295) already flagged; this
test lives at `tests/test_dts_pipeline_runner_real_review.py`, consistent
with every sibling ticket and picked up by the `scripts/check.sh` gate.
"""

from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
BACKEND_SRC_DIR = REPO_ROOT / "backend" / "src"

for _dir in (SCRIPTS_DIR, BACKEND_SRC_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

# `tests/synthetic_form_paragraphs.py` -- the synthetic-document fixture
# builder (issue #631). Explicit rather than relying on the script's own
# directory landing on sys.path.
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import os  # noqa: E402

os.environ.setdefault("REVIEWS_TABLE", "reviews-test")
os.environ.setdefault("UPLOADS_BUCKET", "uploads-test")
os.environ.setdefault("OUTPUTS_BUCKET", "outputs-test")
os.environ.setdefault("REVIEW_SUBMISSIONS_TABLE", "submissions-test")
os.environ.setdefault("DAILY_SPEND_TABLE", "daily-spend-test")
os.environ.setdefault("PLAYBOOKS_TABLE", "playbooks-test")

import pipeline_runner as pr  # noqa: E402, I001
from critic_final_result import critic_keeps  # noqa: E402
import synthetic_form_paragraphs as sfp_module  # noqa: E402
import model_client as model_client_module  # noqa: E402
from fake_model_queues import seeded_by_model  # noqa: E402

REVIEW_ID = "00000000-0000-4000-a000-000000000099"

_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)

_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    "</Relationships>"
)

_DOC_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _heading_p(text: str, level: int = 1) -> str:
    return (
        f'<w:p><w:pPr><w:pStyle w:val="Heading{level}"/></w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>'
    )


def _body_p(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def _build_docx_bytes(body_paragraphs_xml: str) -> bytes:
    import zipfile

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f"<w:document {_DOC_NS}><w:body>{body_paragraphs_xml}<w:sectPr/></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _RELS_XML)
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


def _build_draft_docx(overrides: dict[str, str]) -> bytes:
    """Every standard-form anchor carried over VERBATIM except the anchors
    in `overrides` -- same recipe as tests/test_review_spine.py's
    _build_draft_docx (issue #239), so every anchor NOT overridden diffs as
    "unchanged" and only the planted anchors produce real hunks."""
    standard = sfp_module.load(playbook_id="synthetic-generic")
    parts = []
    for std_para in standard:
        if std_para.get("absent_from_form", False):
            continue
        text = overrides.get(std_para["anchor"], std_para["text"])
        parts.append(_heading_p(std_para["heading"]))
        parts.append(_body_p(text))
    return _build_docx_bytes("".join(parts))


_SEC8_STANDARD_TEXT = (
    "$150,000 mutual aggregate liability cap; mutual exclusion of "
    "consequential, special, punitive, incidental, and indirect damages; "
    "no implied warranties beyond those expressly set forth. Neither party "
    "shall be liable to the other for consequential damages."
)
_SEC8_DRAFT_TEXT = "Each party's liability under this Agreement shall be unlimited."


def _block_id_for_text(docx_bytes: bytes, text: str) -> str:
    """The code-assigned block id of the paragraph whose text is `text`,
    resolved through the SAME production code the pipeline uses (issue
    #627). Derived, never typed in: a `"p0007"` written by hand is an
    address no document has, and the transcript that named it would be
    rejected by `block_transcript.validate_block_patches`."""
    import extraction_normalization_stage as ens

    normalized = ens.extract_and_normalize(docx_bytes)
    assert normalized["status"] == "normalized", normalized
    for block_id, block in ens.build_block_map(normalized["paragraphs"]).items():
        if block["text"] == text:
            return block_id
    raise AssertionError(f"no block in the fixture document carries {text!r}")


def _canonical_planted_draft() -> bytes:
    """The draft `.docx` every consumer of `_primary_request_change_response`
    builds: the synthetic standard form with Section 8 replaced by
    `_SEC8_DRAFT_TEXT`. Cached because building it reads the standard form
    off disk and several suites call this per test."""
    global _CANONICAL_PLANTED_DRAFT
    if _CANONICAL_PLANTED_DRAFT is None:
        _CANONICAL_PLANTED_DRAFT = _build_draft_docx({"sec-8": _SEC8_DRAFT_TEXT})
    return _CANONICAL_PLANTED_DRAFT


_CANONICAL_PLANTED_DRAFT: bytes | None = None


def _primary_request_change_response(docx_bytes: bytes | None = None) -> str:
    """A v3 REQUEST_CHANGE carrying a real block transcript (issue #627).

    Under the block-transcript contract an edit names a code-assigned block
    id and reproduces that block's own characters, so this fixture is only
    valid against the document it was written for. `docx_bytes` names that
    document; omitted, it defaults to `_canonical_planted_draft()` -- the
    exact draft every suite that shares this fixture builds. Both the id and
    the deleted text are DERIVED from those bytes by the same production
    code the pipeline uses, never typed in, so the fixture cannot address a
    block the document does not have.
    """
    if docx_bytes is None:
        docx_bytes = _canonical_planted_draft()
    patches = [
        {
            "block_id": _block_id_for_text(docx_bytes, _SEC8_DRAFT_TEXT),
            "segments": [
                {"op": "delete", "text": _SEC8_DRAFT_TEXT, "issue_key": "I1"},
                {"op": "insert", "text": _SEC8_STANDARD_TEXT, "issue_key": "I1"},
            ],
        }
    ]
    return json.dumps(
        {
            "block_patches": patches,
            "block_ops": [],
            "decision": "REQUEST_CHANGE",
            "confidence_state": "OK",
            "confidence_band": None,
            "issues": [
                {
                    "issue_key": "I1",
                    "section_ref": "sec-8",
                    "section_title": "Limitation on Liability",
                    "counterparty_change_summary": (
                        "Counterparty removed the liability cap and "
                        "consequential-damages exclusion from Section 8."
                    ),
                    "decision": "REQUEST_CHANGE",
                    "external_rationale_for_footnote": (
                        "Section 8 must retain the standard aggregate "
                        "liability cap and mutual damages exclusions."
                    ),
                    "playbook_topic_id": "limitation-of-liability",
                    "internal_precedent_citation": None,
                    "provenance": "model",
                }
            ],
            "critic_delta": None,
            "verdict_summary": (
                "One issue identified in Section 8 requiring attention "
                "before your organization can accept this draft."
            ),
        }
    )


def _critic_no_delta_response(docx_bytes: bytes | None = None) -> str:
    """The critic's final result standing behind the primary's one issue
    (`I1`). Issue #138 / ADR 0001: the critic's response IS the final review,
    so agreeing means restating the issue and its edit with a KEEP
    disposition (`critic_final_result.critic_keeps`) -- pass the SAME
    `docx_bytes` the primary's transcript was built over."""
    return critic_keeps(_primary_request_change_response(docx_bytes))


def _primary_accept_response() -> str:
    return json.dumps(
        {
            "decision": "ACCEPT",
            "confidence_state": "OK",
            "confidence_band": None,
            "issues": [],
            "critic_delta": None,
            "verdict_summary": "No changes identified relative to your standard positions.",
        }
    )


def _critic_accept_response() -> str:
    return json.dumps(
        {
            "decision": "ACCEPT",
            "confidence_state": "OK",
            "confidence_band": None,
            "issues": [],
            "critic_delta": None,
            # Issue #138: the critic's summary is the final one.
            "verdict_summary": "No changes identified relative to your standard positions.",
        }
    )


def _load_bundle() -> dict[str, Any]:
    with open(
        REPO_ROOT / "tests" / "fixtures" / "playbooks" / "synthetic-generic-v1.0.0.json",
        encoding="utf-8",
    ) as fh:
        return json.load(fh)


def _fake_client(primary_response: str, critic_response: str) -> Any:
    """A FakeBedrockClient keyed by the OPENROUTER model ids (issue #259
    patches the bundle's metadata to OpenRouter-form ids before calling
    run_review -- see pipeline_runner._bundle_with_openrouter_model_ids),
    proving the real path never falls back to the Bedrock-form ids the raw
    playbook bundle carries."""
    primary_id = model_client_module.openrouter_primary_model_id()
    critic_id = model_client_module.openrouter_critic_model_id()
    return model_client_module.FakeBedrockClient(
        seeded_by_model((primary_id, [primary_response]), (critic_id, [critic_response]))
    )


# ---------------------------------------------------------------------------
# Fakes: generic DynamoDB reviews table (parses SET ... clauses / simple
# ConditionExpressions -- the exact three shapes pipeline_runner emits:
# _mark_running, _write_real_terminal, reviews.record_stage_failure) + S3.
# ---------------------------------------------------------------------------


def _conditional() -> Exception:
    exc = Exception("ConditionalCheckFailedException")
    exc.response = {"Error": {"Code": "ConditionalCheckFailedException"}}
    return exc


class FakeReviewsTable:
    def __init__(self, status: str = "PENDING"):
        self.item: dict[str, Any] = {"review_id": REVIEW_ID, "status": status}

    def update_item(
        self,
        Key,
        UpdateExpression,
        ConditionExpression=None,
        ExpressionAttributeNames=None,
        ExpressionAttributeValues=None,
    ):
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        cur_status = self.item.get("status")
        if ConditionExpression == "#s = :pending" and cur_status != values.get(":pending"):
            raise _conditional()
        # QA W8 item 5: the real pipeline's terminal and progress writes are
        # conditional on the row still being RUNNING.
        if ConditionExpression == "#s = :running" and cur_status != values.get(":running"):
            raise _conditional()
        if (
            ConditionExpression == "attribute_not_exists(#s) OR #s <> :error"
            and cur_status == values.get(":error")
        ):
            raise _conditional()
        set_clause = UpdateExpression.split("SET", 1)[1]
        for assignment in set_clause.split(","):
            field_token, _, val_token = assignment.strip().partition("=")
            field = names.get(field_token.strip(), field_token.strip())
            self.item[field] = values[val_token.strip()]


class FakePlaybooksTable:
    """Minimal stand-in for PLAYBOOKS_TABLE (issue #401): only `get_item` is
    needed -- run_real_pipeline's new verify_active_bundle stage
    (reviews.verify_submission_time_bundle) only ever READS this table on
    the matching-hash path this file exercises; the mismatch/quarantine
    path (which also writes to REVIEWS_TABLE) is proven separately in
    tests/test_runtime_playbook_loading.py."""

    def __init__(self, active_hashes: dict[str, str]):
        self._active_hashes = dict(active_hashes)

    def get_item(self, Key):
        playbook_id = Key["playbook_id"]
        active_hash = self._active_hashes.get(playbook_id)
        if active_hash is None:
            return {}
        return {"Item": {"playbook_id": playbook_id, "active_release_bundle_hash": active_hash}}


class FakeDDB:
    def __init__(
        self,
        reviews_table: FakeReviewsTable,
        playbooks_table: "FakePlaybooksTable | None" = None,  # noqa: UP037
    ):
        self._reviews = reviews_table
        # Issue #401: defaults "synthetic-generic" to already resolving as active with
        # the SAME hash _payload() stamps on release_bundle_hash, so every
        # pre-existing call site below that doesn't care about the
        # activation gate itself keeps exercising the SAME real-review
        # behavior (REQUEST_CHANGE/ACCEPT/exception-recovery) as before
        # #401's gate was added.
        self._playbooks = playbooks_table or FakePlaybooksTable({"synthetic-generic": "hash-1"})

    def Table(self, name):
        if name == os.environ["PLAYBOOKS_TABLE"]:
            return self._playbooks
        return self._reviews


class FakeS3:
    def __init__(self, uploads: dict[str, bytes] | None = None):
        self._uploads = uploads or {}
        self.puts: list[dict[str, Any]] = []

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self._uploads[Key])}

    def put_object(self, Bucket, Key, Body, **_kwargs):
        self.puts.append({"Bucket": Bucket, "Key": Key, "Body": Body})


def _payload(playbook_id: str = "synthetic-generic") -> dict[str, Any]:
    return {
        "review_id": REVIEW_ID,
        "owner_sub": "user-1",
        "playbook_id": playbook_id,
        "upload_s3_key": f"uploads/user-1/{REVIEW_ID}/in.docx",
        "release_bundle_hash": "hash-1",
    }


class TestDefaultRunnerSelectsRealVsMock(unittest.TestCase):
    def test_openrouter_flag_selects_real_pipeline(self) -> None:
        with (
            patch.object(pr, "run_real_pipeline") as real,
            patch.object(pr, "run_mock_pipeline") as mock,
            patch.object(pr, "_ddb_resource", return_value="ddb"),
            patch.object(pr, "_s3_client", return_value="s3"),
            patch.dict(os.environ, {"MODEL_PROVIDER": "openrouter"}),
        ):
            pr.InProcessStepFunctionsClient._default_runner(REVIEW_ID, _payload())
        real.assert_called_once()
        mock.assert_not_called()

    def test_unset_flag_keeps_selecting_mock_pipeline(self) -> None:
        env = dict(os.environ)
        env.pop("MODEL_PROVIDER", None)
        with (
            patch.object(pr, "run_real_pipeline") as real,
            patch.object(pr, "run_mock_pipeline") as mock,
            patch.object(pr, "_ddb_resource", return_value="ddb"),
            patch.object(pr, "_s3_client", return_value="s3"),
            patch.dict(os.environ, env, clear=True),
        ):
            pr.InProcessStepFunctionsClient._default_runner(REVIEW_ID, _payload())
        mock.assert_called_once()
        real.assert_not_called()


class TestRunRealPipeline(unittest.TestCase):
    def test_request_change_reaches_done_with_output_object(self) -> None:
        """Issue #379: REQUEST_CHANGE reaches DONE with a genuinely computed
        decision from the composed spine AND a real tracked-changes output
        object in S3 -- the fake model issue's source_quote matches the
        planted counterparty text verbatim, so the quote-based patcher
        (scripts/redline_block_apply.py::apply_block_transcript) addresses and
        applies it. This differs from the mock pipeline (run_mock_pipeline,
        unaffected by #379), which still PUTs its own pre-baked fixture --
        the two paths are independent by design."""
        docx_bytes = _build_draft_docx({"sec-8": _SEC8_DRAFT_TEXT})
        client = _fake_client(
            _primary_request_change_response(docx_bytes), _critic_no_delta_response(docx_bytes)
        )
        reviews_table = FakeReviewsTable()
        s3 = FakeS3({f"uploads/user-1/{REVIEW_ID}/in.docx": docx_bytes})

        with patch.object(pr, "_settle_reservation") as settle:
            pr.run_real_pipeline(
                REVIEW_ID,
                _payload(),
                dynamodb_resource=FakeDDB(reviews_table),
                s3_client=s3,
                model_client=client,
            )

        self.assertEqual(reviews_table.item["status"], "DONE")
        self.assertEqual(reviews_table.item["decision"], "REQUEST_CHANGE")
        self.assertEqual(reviews_table.item.get("output_s3_key"), f"outputs/{REVIEW_ID}/out.docx")
        # Issue #416 added a second put -- outputs/{rid}/analysis.json -- so this
        # asserts THE REDLINE was written rather than a total object count,
        # which is what it always meant.
        keys = [put["Key"] for put in s3.puts]
        self.assertIn(f"outputs/{REVIEW_ID}/out.docx", keys)
        self.assertIn(f"outputs/{REVIEW_ID}/analysis.json", keys)
        settle.assert_called_once()

    def test_accept_reaches_done_with_no_output_object(self) -> None:
        docx_bytes = _build_draft_docx({})  # identical to the standard form
        client = _fake_client(_primary_accept_response(), _critic_accept_response())
        reviews_table = FakeReviewsTable()
        s3 = FakeS3({f"uploads/user-1/{REVIEW_ID}/in.docx": docx_bytes})

        with patch.object(pr, "_settle_reservation"):
            pr.run_real_pipeline(
                REVIEW_ID,
                _payload(),
                dynamodb_resource=FakeDDB(reviews_table),
                s3_client=s3,
                model_client=client,
            )

        self.assertEqual(reviews_table.item["status"], "DONE")
        self.assertEqual(reviews_table.item["decision"], "ACCEPT")
        self.assertNotIn("output_s3_key", reviews_table.item)
        # No output DOCUMENT, which is what this test is named for: an ACCEPT
        # has nothing to redline. Issue #416's analysis artifact is a
        # different thing and IS written here -- an accepted review is one
        # somebody may well want to interrogate later ("why was this fine?"),
        # so persisting the reasoning is exactly as useful as on the
        # REQUEST_CHANGE path.
        keys = [put["Key"] for put in s3.puts]
        self.assertNotIn(f"outputs/{REVIEW_ID}/out.docx", keys)
        self.assertEqual(keys, [f"outputs/{REVIEW_ID}/analysis.json"])

    def test_flag_only_request_change_reaches_done_with_no_output(self) -> None:
        """Owner decision 2026-12-02 (issue #24), changing #584 deliberately.

        Before it, this exact review ended `ERROR` / `redline_not_persisted`
        (the history below). A REQUEST_CHANGE whose every issue is flag-only
        produced no redline at all, so there was nothing to persist: it is now
        delivered `DONE` with its decision and issues, no output object, and
        no `failing_stage`. The other half of #584 -- a redline that WAS
        produced and is not in object storage -- stays an error:
        `test_produced_redline_not_persisted_still_errors` below.

        The original #584 note: Issue #584 (live evidence, review c81d29c0-...): every issue the
        model raised was TRUE flag-only (no `proposed_replacement_text`), so
        `redline_generate.generate_redline`'s own "nothing to attempt"
        branch returns `status="OK"`, `decision="REQUEST_CHANGE"`,
        `docx_bytes=None` -- a genuine finding with nothing to download.
        Prove the OLD behavior first (this assertion must FAIL against the
        pre-#584 tree: it would see status=DONE, output_s3_key absent, no
        failing_stage), then that the fix flips it to a non-DONE terminal
        with `failing_stage`/`reason` populated -- and that the analysis
        (the findings) is still written for investigation, exactly as the
        ticket's evidence describes ("the analysis worked; only the
        artifact is missing")."""
        # Issue #627: under the block-transcript contract "TRUE flag-only" is
        # an issue with NO EDITS at all -- `proposed_replacement_text` is
        # derived from the transcript, not authored, so emptying that string
        # no longer expresses it (and the model is told not to send the key).
        # Dropping the transcript is the shape the live evidence describes:
        # a genuine finding with nothing to apply.
        flag_only_issue = json.loads(_primary_request_change_response())
        flag_only_issue["block_patches"] = []
        flag_only_issue["block_ops"] = []
        docx_bytes = _build_draft_docx({"sec-8": _SEC8_DRAFT_TEXT})
        # Issue #585: limitation-of-liability's mode is 'bounded_edit' (not
        # 'none'), so an empty proposed_replacement_text on this
        # REQUEST_CHANGE issue is now a pen-rules violation
        # (EMPTY_REPLACEMENT_TEXT) that consumes one retry before demoting
        # to flag-only -- two identical primary responses queued so the
        # model "persists" in returning no replacement text across the
        # retry, same as it did live, and the pass still reaches the
        # genuinely-empty-after-retry state this test exercises.
        primary_id = model_client_module.openrouter_primary_model_id()
        critic_id = model_client_module.openrouter_critic_model_id()
        client = model_client_module.FakeBedrockClient(
            seeded_by_model(
                (primary_id, [json.dumps(flag_only_issue), json.dumps(flag_only_issue)]),
                # Issue #138: the critic restates the flag-only issue it keeps.
                (critic_id, [critic_keeps(flag_only_issue)]),
            )
        )
        reviews_table = FakeReviewsTable()
        s3 = FakeS3({f"uploads/user-1/{REVIEW_ID}/in.docx": docx_bytes})

        with patch.object(pr, "_settle_reservation") as settle:
            pr.run_real_pipeline(
                REVIEW_ID,
                _payload(),
                dynamodb_resource=FakeDDB(reviews_table),
                s3_client=s3,
                model_client=client,
            )

        self.assertEqual(reviews_table.item["status"], "DONE")
        self.assertEqual(reviews_table.item["decision"], "REQUEST_CHANGE")
        self.assertNotIn("reason", reviews_table.item)
        self.assertNotIn("failing_stage", reviews_table.item)
        self.assertNotIn("output_s3_key", reviews_table.item)
        keys = [put["Key"] for put in s3.puts]
        self.assertNotIn(f"outputs/{REVIEW_ID}/out.docx", keys)
        self.assertIn(f"outputs/{REVIEW_ID}/analysis.json", keys)
        # The issues reach the attorney through the analysis artifact, each
        # listed in `changes_not_applied` with its own reason.
        analysis = json.loads(
            next(put["Body"] for put in s3.puts if put["Key"].endswith("analysis.json"))
        )
        self.assertEqual(len(analysis["findings"]), 1)
        self.assertEqual(len(analysis["analysis_report"]["changes_not_applied"]), 1)
        self.assertEqual(analysis["analysis_report"]["report_type"], "flag_only_report")
        settle.assert_called_once()

    def test_produced_redline_not_persisted_still_errors(self) -> None:
        """The half of #584 the owner decision of 2026-12-02 keeps: the spine
        produced a redline (the same review as the positive control above),
        and nothing was persisted -- simulated by the output writer returning
        no key. That is `ERROR` / `redline_not_persisted`, never DONE, and the
        row carries no decision (issue #95)."""
        docx_bytes = _build_draft_docx({"sec-8": _SEC8_DRAFT_TEXT})
        client = _fake_client(
            _primary_request_change_response(docx_bytes), _critic_no_delta_response(docx_bytes)
        )
        reviews_table = FakeReviewsTable()
        s3 = FakeS3({f"uploads/user-1/{REVIEW_ID}/in.docx": docx_bytes})

        with (
            patch.object(pr, "_settle_reservation"),
            patch.object(pr, "_write_real_output", return_value=None),
        ):
            pr.run_real_pipeline(
                REVIEW_ID,
                _payload(),
                dynamodb_resource=FakeDDB(reviews_table),
                s3_client=s3,
                model_client=client,
            )

        self.assertEqual(reviews_table.item["status"], "ERROR")
        self.assertEqual(reviews_table.item.get("reason"), "redline_not_persisted")
        self.assertEqual(reviews_table.item.get("failing_stage"), "persist_result")
        self.assertNotIn("output_s3_key", reviews_table.item)
        # Issue #95: a SYSTEM status never carries the spine's decision.
        self.assertIsNone(reviews_table.item.get("decision"))

    def test_request_change_redline_missing_rule(self) -> None:
        """The shared #584 predicate (runner and AWS review-stage Lambda)."""
        flags = {"decision": "REQUEST_CHANGE", "flags_only_review": True, "redline_bytes": None}
        self.assertFalse(pr.request_change_redline_missing(flags, None))
        # No flag: no evidence the review was flag-only, so still an error.
        self.assertTrue(pr.request_change_redline_missing({"decision": "REQUEST_CHANGE"}, None))
        # Bytes were produced: never flags-only, whatever the flag says.
        produced = {**flags, "redline_bytes": b"PK"}
        self.assertTrue(pr.request_change_redline_missing(produced, None))
        self.assertFalse(pr.request_change_redline_missing(produced, "outputs/x/out.docx"))
        self.assertFalse(pr.request_change_redline_missing({"decision": "ACCEPT"}, None))

    def test_unhandled_exception_records_stage_failure_not_wedged(self) -> None:
        """A missing upload object blows up at the fetch-upload stage
        (botocore ClientError / KeyError) -- the review must land on a
        terminal status via reviews.record_stage_failure (issue #258),
        carrying the real failing stage, rather than staying RUNNING
        forever.

        Uses the default (registered, active-per-FakeDDB) "synthetic-generic"
        playbook_id and empty S3 uploads, so the failure is unambiguously
        at fetch_upload -- NOT at #401's verify_active_bundle gate, which
        this test does not exercise (see
        tests/test_runtime_playbook_loading.py for that: an unregistered
        playbook_id now fails CLOSED at verify_active_bundle, before
        load_playbook, via the exact same "no active bundle" mechanism as
        a genuinely empty playbook store -- a real behavior improvement
        this test previously could not have distinguished from a generic
        unhandled exception)."""
        reviews_table = FakeReviewsTable()
        s3 = FakeS3({})

        with patch.object(pr, "_settle_reservation") as settle:
            pr.run_real_pipeline(
                REVIEW_ID,
                _payload(),
                dynamodb_resource=FakeDDB(reviews_table),
                s3_client=s3,
                model_client=object(),
            )

        self.assertNotIn(reviews_table.item["status"], ("PENDING", "RUNNING"))
        self.assertEqual(reviews_table.item.get("failing_stage"), "fetch_upload")
        settle.assert_called_once()

    def test_no_active_bundle_never_reaches_load_playbook(self) -> None:
        """Issue #401: an empty/non-matching PLAYBOOKS_TABLE must stop
        run_real_pipeline BEFORE it ever calls _load_playbook_bundle (the
        one function that reads playbooks/<id>.json off disk) -- the
        review is quarantined via the existing, now-wired step-10 check
        (reviews.verify_submission_time_bundle) instead."""
        reviews_table = FakeReviewsTable()
        empty_playbooks = FakePlaybooksTable({})  # nothing active anywhere
        s3 = FakeS3({f"uploads/user-1/{REVIEW_ID}/in.docx": b"must never be read"})

        with (
            patch.object(pr, "_settle_reservation") as settle,
            patch.object(pr, "_load_playbook_bundle") as load_bundle,
        ):
            pr.run_real_pipeline(
                REVIEW_ID,
                _payload(),
                dynamodb_resource=FakeDDB(reviews_table, empty_playbooks),
                s3_client=s3,
                model_client=object(),
            )

        load_bundle.assert_not_called()
        self.assertEqual(reviews_table.item["status"], "QUARANTINED")
        self.assertEqual(reviews_table.item["quarantine_reason"], "submission_time_bundle_retired")
        settle.assert_called_once()


class TestNormalizationNotesPersisted563(unittest.TestCase):
    """Issue #563: `_write_real_terminal` persists `normalization_notes`
    from a `run_review` result onto the reviews row the SAME "absent, never
    a null placeholder" way `decision`/`summary`/`reason` already are --
    mirroring the established assertNotIn precedent for this convention at
    tests/test_review_opf_lineage.py:457 and :483."""

    def test_normalization_notes_present_reaches_the_review_row(self) -> None:
        notes = (
            "Paragraph 'Limitation on Liability': pending tracked change "
            "(author: counterparty, status: unresolved) accepted-all into "
            "the operative draft."
        )
        table = FakeReviewsTable(status="RUNNING")
        pr._write_real_terminal(
            REVIEW_ID,
            {"status": "OK", "decision": "REQUEST_CHANGE", "normalization_notes": notes},
            output_s3_key=None,
            dynamodb_resource=FakeDDB(table),
        )
        self.assertEqual(table.item.get("normalization_notes"), notes)

    def test_normalization_notes_absent_leaves_the_key_absent(self) -> None:
        table = FakeReviewsTable(status="RUNNING")
        pr._write_real_terminal(
            REVIEW_ID,
            {"status": "OK", "decision": "ACCEPT"},
            output_s3_key=None,
            dynamodb_resource=FakeDDB(table),
        )
        self.assertNotIn("normalization_notes", table.item)


class TestDeletedRequoteKeyIsNotPersisted628(unittest.TestCase):
    """Issue #628 deleted the bounded address-repair pass, so `run_review`
    can never put a `requote` key on a result and `_write_real_terminal`
    must no longer look for one.

    Kept rather than deleted with the pass: the row-write branch was added by
    issue #569 specifically because nothing covered it, and asserting the key
    is now ABSENT even when a caller hands one in is what proves the branch is
    gone rather than merely unexercised.
    """

    def test_a_stale_requote_key_on_a_result_never_reaches_the_row(self) -> None:
        table = FakeReviewsTable(status="RUNNING")
        pr._write_real_terminal(
            REVIEW_ID,
            {
                "status": "OK",
                "decision": "REQUEST_CHANGE",
                # A shape no producer can build any more -- passed in
                # deliberately, as the strongest available proof that the
                # writer no longer has a branch for it.
                "requote": {"attempted": 1, "recovered": 1, "still_failed": 0},
            },
            output_s3_key=None,
            dynamodb_resource=FakeDDB(table),
        )
        self.assertNotIn("requote", table.item)

    def test_an_ordinary_result_leaves_the_key_absent(self) -> None:
        table = FakeReviewsTable(status="RUNNING")
        pr._write_real_terminal(
            REVIEW_ID,
            {"status": "OK", "decision": "ACCEPT"},
            output_s3_key=None,
            dynamodb_resource=FakeDDB(table),
        )
        self.assertNotIn("requote", table.item)


class TestDecisionNeverWrittenBesideANonDoneStatus95(unittest.TestCase):
    """Issue #95: `_write_real_terminal` emits a `decision = :d` SET clause
    for a `DONE` terminal and for no other one.

    This is the ticket's SECOND, independent backstop for the invariant
    `frontend/src/outcome.ts` states and `scripts/review_spine.py`'s
    `_terminal` names -- "a SYSTEM status must never carry a decision" --
    and it needs coverage of its own precisely BECAUSE it is defence in
    depth. `run_real_pipeline`'s #584 branch now strips `decision` upstream
    (`TestRunRealPipeline.
    test_request_change_with_no_output_does_not_reach_done` above), so no
    end-to-end path leaves a stale decision for this guard to catch: the
    guard's condition is never the thing doing the work there. Without the
    cases below, deleting the `terminal ==
    reviews.REVIEW_STATUS_SUCCESS_TERMINAL` half of that condition leaves
    every suite in this repo green -- a guard indistinguishable from dead
    code, which is not an enforced invariant.

    Driven through `_write_real_terminal` directly, the way the two classes
    above drive it. The refusal cases assert with `assertNotIn`: no SET
    clause named the field, so the key is ABSENT rather than null -- the
    same convention `normalization_notes`/`requote` assert. The `DONE` case
    asserts the value itself, since there the field must actually be there.
    """

    def _write(self, result: dict[str, Any]) -> FakeReviewsTable:
        table = FakeReviewsTable(status="RUNNING")
        pr._write_real_terminal(
            REVIEW_ID, result, output_s3_key=None, dynamodb_resource=FakeDDB(table)
        )
        return table

    def test_the_95_shape_never_reaches_the_row(self) -> None:
        """A caller that downgraded `status` at the persist boundary but
        forgot to strip the spine's original decision -- exactly what the
        #584 branch did before this ticket. Handed in deliberately, as the
        only way to reach this writer with the shape now stripped upstream.
        """
        table = self._write(
            {
                "status": "ERROR",
                "decision": "REQUEST_CHANGE",
                "reason": "redline_not_persisted",
            }
        )
        self.assertEqual(table.item["status"], "ERROR")
        self.assertNotIn("decision", table.item)
        # The guard drops the one offending field; it does not fail the
        # write or disturb the rest of the terminal row.
        self.assertEqual(table.item.get("reason"), "redline_not_persisted")
        self.assertIn("failed_at", table.item)

    def test_every_other_non_done_terminal_is_refused_too(self) -> None:
        """Not wired to one status string or one decision string. The guard
        keys off "is this the success terminal", so the other non-DONE
        terminals this writer is handed are refused the same way, whichever
        decision rode in on the result."""
        for status_value in ("ERROR", "CANCELLED"):
            for decision_value in ("ACCEPT", "REQUEST_CHANGE"):
                with self.subTest(status=status_value, decision=decision_value):
                    table = self._write({"status": status_value, "decision": decision_value})
                    self.assertEqual(table.item["status"], status_value)
                    self.assertNotIn("decision", table.item)

    def test_a_done_terminal_still_carries_its_decision(self) -> None:
        """The other half of the guard, so it cannot be satisfied by simply
        never writing a decision at all: `DONE` is the one status a decision
        IS a legitimate fact about, and the whole app reads it from here."""
        for decision_value in ("ACCEPT", "REQUEST_CHANGE"):
            with self.subTest(decision=decision_value):
                table = self._write({"status": "OK", "decision": decision_value})
                self.assertEqual(table.item["status"], "DONE")
                self.assertEqual(table.item.get("decision"), decision_value)


def _run_tests() -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(TestDefaultRunnerSelectsRealVsMock))
    suite.addTests(loader.loadTestsFromTestCase(TestRunRealPipeline))
    suite.addTests(loader.loadTestsFromTestCase(TestNormalizationNotesPersisted563))
    suite.addTests(loader.loadTestsFromTestCase(TestDeletedRequoteKeyIsNotPersisted628))
    suite.addTests(loader.loadTestsFromTestCase(TestDecisionNeverWrittenBesideANonDoneStatus95))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(_run_tests())
