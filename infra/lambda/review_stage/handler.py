"""
Review stage Lambda -- issue #29: the real review, on the AWS Step Functions
path. It replaces the mock review stage (infra/lambda/mock_review, deleted),
which returned a canned decision and pointed at a pre-baked redline.

This stage runs the SAME tested chain the Docker Compose target runs
in-process -- `scripts/review_spine.py::run_review` (extract -> normalize ->
primary -> critic -> reconcile -> leakage scan -> redline) -- driven by
`backend/src/model_client.py::LiveBedrockModelClient` (issue #238), against
the checked-in release bundle for `playbook_id` (its model ids overridden by
the Bedrock model policy -- see `_bundle_with_policy_model_ids`). It is the ONE stage that
reads the upload and produces the redline, so the downstream `redline` stage
is now a fail-closed existence check rather than a copy (see
infra/lambda/redline/handler.py).

PACKAGING. Unlike every other infra/lambda/* package this one is a
CONTAINER-IMAGE Lambda: the chain needs `backend/src`, a closure of
`scripts/` modules, `playbooks/`, `model-policy/` and the backend's Python
dependencies, none of which fit the "this directory is the asset" convention
the self-contained handlers use. The image (infra/lambda/review_stage/
Dockerfile, built from the REPO ROOT context) mirrors the repo tree under
/var/task -- the layout backend/Dockerfile mirrors under /app -- so the
`parents[2]`-relative REPO_ROOT arithmetic in model_client / review_spine /
playbook_registry stays true. `_runtime_root()` below finds that root both in
the image and in a source checkout (the unit tests).

POINTER-ONLY PAYLOAD RULE (issue #19): the input and output of this Lambda
carry S3 keys, review_id, and decision / reason tokens ONLY -- never document
text, prompt text, findings, a summary or any model output. Step Functions
persists state input/output in execution history (retained, console-visible,
no classification boundary). The model-written verdict summary, findings and
analysis report therefore go to storage: `outputs/<review_id>/analysis.json`
(the same artifact, written by the same function, as the in-process runner).
The `summary` field this stage's predecessor returned inline is NOT returned
here -- it was a fixed non-substantive string, and the real one is model
prose. (TODO #240: persist cannot read S3, so the reviews row has no
`summary` on this path until the persist stage is reworked.)

Input event shape (from the state machine, pointer-only):
  {
    "review_id": "...",
    "playbook_id": "synthetic-nda-sample" | ...,
    "upload_s3_key": "uploads/<owner_sub>/<review_id>/in.docx",
    "owner_sub": "...",
    # optional review-input fields, threaded exactly as the in-process runner
    # reads them from the same execution input:
    "toaster_guidance": "...", "notes_mode": "...", "markup_intensity": "...",
    "instructions_text": "...",
    # issues #176 / #48: the counterparty the preflight card showed, for the
    # leakage scan (absent when none was detected):
    "counterparty_name": "...", "counterparty_is_guess": true,
    "semaphore_acquired": true, ...
  }

Output shape (pointer-only):
  {
    "review_id": "...",
    "decision": "REQUEST_CHANGE" | "ACCEPT" | null,
    "reason": null | "<failure reason token>",
    "output_s3_key": null | "outputs/<review_id>/out.docx",
    "analysis_s3_key": "outputs/<review_id>/analysis.json",   # when written
    "summary": null,
    "model_calls_made": <int>,            # spend: persist keeps the reservation
    "failing_stage": "run_review",        # on ERROR results only
    "semaphore_acquired": ..., "semaphore_wait_attempts": ..., "semaphore_give_up": ...
  }

`output_s3_key` is scoped to exactly `outputs/<review_id>/` -- the per-review
prefix backend/src/download.py::_validate_s3_key_bound_to_review enforces
before presigning a download (issue #71 AC2). It is a CLAIM, not yet a fact
the row may record: this stage deliberately does NOT set
`output_object_written`; the redline stage verifies the object exists and sets
it, and persist records `output_s3_key` only when it is set (issue #188).

FAILURE MAPPING (issue #133 retired MANUAL_REVIEW_REQUIRED; a review that does
not complete is ERROR + a `reason` token, with no decision):
  - an expected fail-closed result from `run_review` (oversized document,
    unnormalizable input, leakage block, ...) -> returned as decision null +
    the spine's own reason token;
  - an unregistered playbook -> reason `unknown_playbook`;
  - a classified model/provider failure (rate limit, timeout, unavailable
    model, ...) -> returned the same way, with
    `pipeline_runner.classify_failure_reason`'s token, so the row says WHY;
  - anything `classify_failure_reason` cannot classify -> a sanitized
    `ReviewStageError` is RAISED (type name only, never the exception text,
    which can quote the document), so the state machine's shared Catch records
    `failing_stage` = `run_review` with the honest `unhandled_exception` token
    (see TransitionToErrorFunction in pipeline-stack.ts).

KNOWN GAPS vs the in-process runner (deliberate, not forgotten):
  - SPEND. The in-process runner reserves a Floor-judge top-up
    (`reserve_floor_spend`) and settles actual model cost. This Lambda does
    neither: it passes no `reserve_floor_spend` and measures no cost. It
    reports only `model_calls_made`, and persist then KEEPS THE RESERVATION AS
    THE CHARGE for any review that made a model call (a conservative bound on
    the daily cap, not a refund). A review that raises (unclassified failure)
    goes through the shared Catch, which does not settle. TODO #240: real
    accounting -- Floor-judge reservation and actual-cost settlement.
  - It reads no DynamoDB, by design (this role holds no table grants): no
    runtime active-bundle re-verification (`verify_submission_time_bundle`),
    no admin-uploaded OPF bundle (only the checked-in registry bundle), no
    entity roster, no invocation ledger, no live progress stages, no
    cancellation checkpoint, no legal-hold tagging of the objects it writes.

Environment variables:
  UPLOADS_BUCKET   S3 bucket the upload is read from
  OUTPUTS_BUCKET   S3 bucket the redline and analysis artifact are written to
  OUTPUTS_KMS_KEY_ID  ARN of the outputs CMK (hardened profile only); when set, every
                   outputs write carries the key's required encryption context
  AWS_REGION       set by the Lambda runtime; the Bedrock region
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import boto3

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def _runtime_root() -> Path:
    """The directory holding `scripts/review_spine.py`: /var/task in the image
    (handler.py sits at its top), the repository root in a source checkout
    (this file is infra/lambda/review_stage/handler.py)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "scripts" / "review_spine.py").is_file():
            return parent
    raise RuntimeError("review stage runtime tree not found (scripts/review_spine.py missing)")


_ROOT = _runtime_root()
for _dir in (_ROOT / "backend" / "src", _ROOT / "scripts"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import pipeline_runner  # noqa: E402
import playbook_registry  # noqa: E402
import review_spine  # noqa: E402
from attempt_diagnostics import make_attempt_diagnostic_write  # noqa: E402

# The failure-stage token the state machine's Catch records for this stage
# (pipeline-stack.ts withStageErrorHandling). `run_review` is the token the
# frontend's STAGE_EXPLANATIONS already explains.
FAILING_STAGE = "run_review"

REASON_UNKNOWN_PLAYBOOK = "unknown_playbook"
REASON_REDLINE_NOT_PERSISTED = "redline_not_persisted"
# The token the in-process runner records (as the quarantine reason) when the
# bundle a review was submitted against is not the bundle that would run it
# (backend/src/reviews.py::QUARANTINE_REASON_SUBMISSION_TIME_BUNDLE_RETIRED).
REASON_BUNDLE_MISMATCH = "submission_time_bundle_retired"

_CARRIED_FIELDS = ("semaphore_acquired", "semaphore_wait_attempts", "semaphore_give_up")


class ReviewStageError(RuntimeError):
    """An unclassifiable failure, re-raised with NO exception text: the message
    is the exception TYPE name only, because Step Functions' Catch payload
    (`Cause`) carries the message and a model/document exception can quote the
    document."""


def _s3() -> Any:
    return boto3.client("s3")


class _EncryptionContextS3:
    """An S3 client wrapper that stamps the outputs-key encryption context on
    every PutObject into this review's `outputs/<review_id>/` prefix.

    The outputs CMK's key policy (kms-keys-stack.ts) DENIES GenerateDataKey
    unless the request carries `contract-toaster:data-class=outputs` AND a
    `contract-toaster:review-id` context key. S3 sends that context to KMS only
    when the PutObject supplies `SSEKMSEncryptionContext` (base64 JSON), which
    in turn requires `ServerSideEncryption=aws:kms`; the key id is named
    explicitly (OUTPUTS_KMS_KEY_ID) rather than left to the bucket default.
    The in-process writers (`_write_real_output`, `_write_real_analysis`,
    `attempt_diagnostics`) pass none, so wrapping the client covers all of
    them, and any future writer, at once. Decrypts need nothing here: S3 reuses
    the context it stored with the object.

    Applied only when OUTPUTS_KMS_KEY_ID is set (the hardened profile; under
    `profile=minimal` there is no outputs CMK and no such policy)."""

    def __init__(self, inner: Any, review_id: str, key_id: str, outputs_bucket: str) -> None:
        self._inner = inner
        self._review_id = review_id
        self._key_id = key_id
        self._outputs_bucket = outputs_bucket

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def put_object(self, **kwargs: Any) -> Any:
        if kwargs.get("Bucket") == self._outputs_bucket and str(kwargs.get("Key", "")).startswith(
            f"outputs/{self._review_id}/"
        ):
            context = {
                "contract-toaster:data-class": "outputs",
                "contract-toaster:review-id": self._review_id,
            }
            kwargs["ServerSideEncryption"] = "aws:kms"
            kwargs["SSEKMSKeyId"] = self._key_id
            kwargs["SSEKMSEncryptionContext"] = base64.b64encode(
                json.dumps(context, separators=(",", ":"), sort_keys=True).encode("utf-8")
            ).decode("ascii")
        return self._inner.put_object(**kwargs)


class _CountingClient:
    """Counts model invocations (attempts, successful or not: a failed call can
    still be billed) and otherwise delegates everything to the real client. The
    count is the only fact about spend this stage can report pointer-only; see
    persist's settlement."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.invocations = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def invoke(self, **kwargs: Any) -> Any:
        self.invocations += 1
        return self._inner.invoke(**kwargs)


def _registry_bundle_hash(playbook_id: str) -> str | None:
    """`sha256:<hex>` of the raw bytes of the registry file this stage will run
    -- the same value backend/src/reviews.py::_v1_row_matches_registry_bytes
    requires an active v1 row to carry, and so the `release_bundle_hash` a
    review of a registry playbook is submitted with. None if it cannot be read
    (this stage then cannot vouch for the bundle)."""
    try:
        entry = playbook_registry.resolve_playbook(playbook_id)
        return "sha256:" + hashlib.sha256(Path(entry.playbook_path).read_bytes()).hexdigest()
    except (playbook_registry.PlaybookNotRegisteredError, OSError, TypeError):
        return None


def _build_model_client() -> Any:
    # Via pipeline_runner's own module binding, so the client's exception
    # classes are the ones `classify_failure_reason` isinstance-checks (the
    # backend can be imported as `src.model_client` or as bare `model_client`,
    # which are distinct module objects).
    return pipeline_runner.model_client.LiveBedrockModelClient(
        region_name=os.environ.get("AWS_REGION") or None
    )


def _bundle_with_policy_model_ids(bundle: dict[str, Any]) -> dict[str, Any]:
    """Pin the review's primary/critic model ids to the Bedrock model policy.

    `review_spine.run_review` takes its model ids from the bundle's own
    `playbook.metadata` first and falls back to the policy only when absent. A
    checked-in bundle can carry stale ids (the sample NDA playbook still names
    Sonnet 4.6 as the critic, which the policy retired in issue #148), and this
    stage's IAM grant covers EXACTLY the policy's model ARNs -- so a bundle id
    that disagrees with the policy would be an AccessDenied on the critic call,
    after the primary had already been paid for. The in-process OpenRouter path
    does the same override (`pipeline_runner._bundle_with_openrouter_model_ids`).
    Returns a shallow-patched copy; the loaded bundle is never mutated."""
    patched = dict(bundle)
    playbook_section = dict(patched.get("playbook", {}))
    metadata = dict(playbook_section.get("metadata", {}))
    metadata["primary_model_id"] = pipeline_runner.model_client.primary_model_id()
    metadata["critic_model_id"] = pipeline_runner.model_client.critic_model_id()
    playbook_section["metadata"] = metadata
    patched["playbook"] = playbook_section
    return patched


def _result(review_id: str, event: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """The pointer-only output. Issue #190 (review round 1): every stage
    LambdaInvoke uses `outputPath: '$.Payload'` with no `resultPath` merge, so
    this return value WHOLLY REPLACES the state-machine payload. The
    concurrency-semaphore flags are threaded through explicitly so
    ReleaseConcurrencySlot still sees them and decrements the counter for a
    successful review; dropping them would leak a slot per review."""
    out: dict[str, Any] = {
        "review_id": review_id,
        "decision": None,
        "reason": None,
        "output_s3_key": None,
        "summary": None,
        # A number, pointer-only safe: how many model calls this stage made.
        # Persist uses it to keep the spend reservation as the charge (TODO #240).
        "model_calls_made": 0,
    }
    out.update(fields)
    for name in _CARRIED_FIELDS:
        out[name] = event.get(name)
    return out


def _error(review_id: str, event: dict[str, Any], reason: str, **fields: Any) -> dict[str, Any]:
    # `failing_stage` mirrors what the in-process runner records on a failed
    # row (issue #616): persist writes it, so the UI names the stage.
    return _result(
        review_id,
        event,
        decision=None,
        reason=reason,
        output_s3_key=None,
        failing_stage=FAILING_STAGE,
        **fields,
    )


def run_review_stage(
    event: dict[str, Any],
    *,
    s3_client: Any,
    client: Any,
) -> dict[str, Any]:
    """The stage body, with the S3 client and the model client injected (the
    unit tests' seam; `handler` supplies the real ones)."""
    review_id = event["review_id"]
    playbook_id = event.get("playbook_id", "")
    upload_key = event["upload_s3_key"]
    if not review_id or "/" in review_id or not upload_key.startswith("uploads/"):
        # Malformed pointer. Fail closed via the shared Catch rather than
        # building an output key from an attacker-shaped id.
        raise ReviewStageError("invalid_pointer")

    try:
        bundle = _bundle_with_policy_model_ids(pipeline_runner._load_playbook_bundle(playbook_id))
    except playbook_registry.PlaybookNotRegisteredError:
        return _error(review_id, event, REASON_UNKNOWN_PLAYBOOK)

    # Fail closed unless the bundle this stage will run is the one the review
    # was submitted against. The hashes ARE comparable: the submission records
    # the active row's `content_hash`, which for a registry (v1) playbook is
    # "sha256:" + sha256(raw registry file bytes) (reviews._v1_row_matches_
    # registry_bytes), recomputed here from the file the image carries. An
    # admin-activated OPF artifact has a different hash and is not in this
    # image, so it is refused rather than silently run as the registry bundle.
    # A missing hash is a mismatch: every real execution input carries one.
    expected_hash = _registry_bundle_hash(playbook_id)
    if expected_hash is None or event.get("release_bundle_hash") != expected_hash:
        return _error(review_id, event, REASON_BUNDLE_MISMATCH)

    counting = _CountingClient(client)
    outputs_key_id = os.environ.get("OUTPUTS_KMS_KEY_ID")
    if outputs_key_id and s3_client is not None:
        s3_client = _EncryptionContextS3(
            s3_client, review_id, outputs_key_id, os.environ.get("OUTPUTS_BUCKET", "")
        )

    try:
        docx_bytes = s3_client.get_object(Bucket=os.environ["UPLOADS_BUCKET"], Key=upload_key)[
            "Body"
        ].read()
        result = review_spine.run_review(
            docx_bytes,
            bundle,
            counting,
            review_id=review_id,
            # Issues #176 / #48: parity with `run_real_pipeline` -- the name is
            # the leakage scan's current-counterparty name, used only where
            # the document itself carries it.
            detected_counterparty_name=event.get("counterparty_name") or None,
            detected_counterparty_is_guess=event.get("counterparty_is_guess") is not False,
            toaster_guidance=event.get("toaster_guidance") or "",
            notes_mode=event.get("notes_mode") or "external",
            markup_intensity=event.get("markup_intensity") or "medium",
            instructions_text=event.get("instructions_text") or "",
            attempt_diagnostic_write=make_attempt_diagnostic_write(review_id, s3_client),
            # TODO #240: pass `reserve_floor_spend` and settle ACTUAL cost --
            # real spend accounting, parity with run_real_pipeline. Until
            # then persist keeps the whole reservation as the charge for any
            # review that made a model call (`model_calls_made`), which bounds
            # the daily cap conservatively instead of refunding real spend.
            reserve_floor_spend=None,
        )
        # Model provenance: ids, not substance. The policy ids this run used.
        result = {
            **result,
            "model_ids": {
                "primary_model_id": bundle["playbook"]["metadata"]["primary_model_id"],
                "critic_model_id": bundle["playbook"]["metadata"]["critic_model_id"],
            },
        }
        output_key = pipeline_runner._write_real_output(review_id, result, s3_client)
        analysis_key = pipeline_runner._write_real_analysis(review_id, result, s3_client)
    except Exception as exc:  # noqa: BLE001 - fail closed, never echo the exception
        reason = pipeline_runner.classify_failure_reason(exc)
        # Type name and token only: never the message (no substance in logs).
        logger.error(
            "review stage failed for %s: reason=%s exc_type=%s",
            review_id,
            reason,
            type(exc).__name__,
        )
        if reason == pipeline_runner.FAILURE_REASON_UNCLASSIFIED:
            raise ReviewStageError(f"review_stage_failed: {type(exc).__name__}") from None
        return _error(review_id, event, reason, model_calls_made=counting.invocations)

    if result.get("status") != "OK":
        # An expected fail-closed result: no decision, the spine's reason
        # token. The analysis artifact above is kept -- it is the evidence.
        return _error(
            review_id,
            event,
            result.get("reason") or pipeline_runner.FAILURE_REASON_UNCLASSIFIED,
            analysis_s3_key=analysis_key,
            model_calls_made=counting.invocations,
        )
    # Issue #584, narrowed by the owner decision of 2026-12-02 (issue #24): a
    # flag-only REQUEST_CHANGE that produced no redline completes with no
    # document; a produced redline that was not persisted is still an error.
    if pipeline_runner.request_change_redline_missing(result, output_key):
        return _error(
            review_id,
            event,
            REASON_REDLINE_NOT_PERSISTED,
            analysis_s3_key=analysis_key,
            model_calls_made=counting.invocations,
        )
    return _result(
        review_id,
        event,
        decision=result.get("decision"),
        reason=None,
        output_s3_key=output_key,
        analysis_s3_key=analysis_key,
        model_calls_made=counting.invocations,
    )


def handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    """Step Functions task entry point for the review stage."""
    return run_review_stage(event, s3_client=_s3(), client=_build_model_client())
