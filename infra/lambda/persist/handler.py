"""
Persist stage Lambda — issue #189 (spend-reservation settlement fix).

Two jobs (issue #189 spend settlement; issue #188 terminal-state write):

  1. Spend settlement (issue #189): settle the worst-case spend reservation
     taken at submission time (see backend/src/reviews.py -> reserve_spend /
     compute_worst_case_reservation_usd_cents) against actual ledgered
     spend, so a completed review's reservation is released back to the
     day's daily_spend budget instead of being held until UTC midnight (the
     daily cap 429'd the third review of any day because settle_spend() had
     zero callers).

  2. Terminal-state write (issue #188): flip the `reviews` row from RUNNING
     to its terminal success state and land the pipeline result onto it --
     `status` (DONE for REQUEST_CHANGE/ACCEPT, ERROR otherwise -- issue
     #133 retired the "manual review" terminal), `decision`, `summary`,
     `reason`, and -- ONLY when the
     redline stage confirmed it copied the output object
     (`output_object_written`) -- `output_s3_key`. Without this, a review
     never leaves RUNNING and `GET /api/reviews/{id}/output` never has a key
     to serve (issue #188: "nothing ever sets a review to DONE, and no
     output object is ever written").

Data-class split (issue #70 AC B): persist owns the DynamoDB terminal-state
write (it runs on pipelineDynamoDbRole, which has reviews-table read/write
and no S3 grant). Materializing the output .docx object is the REDLINE
stage's job (infra/lambda/redline/handler.py, on the outputs-bucket role) --
persist only records the key the redline stage says it wrote. The full REAL
persist job (real decision/provenance/critic deltas from the live pipeline)
is still #80-#83 (the review stage itself is real since issue #29; this
handler writes its terminal result).

Self-contained, same as every other infra/lambda/* package (issue #59
convention -- see infra/lambda/orphan_reconciler/handler.py's own duplicate
of "ensure execution started"): this Lambda's deployment asset is
infra/lambda/persist/ only (lambda.Code.fromAsset in pipeline-stack.ts), so
it cannot import backend/src/reviews.py (that module ships inside the
separate backend container image, and neither container has the other's
source on its filesystem). settle_spend() and
compute_worst_case_reservation_usd_cents() below are therefore mirrors, not
imports, of backend/src/reviews.py's functions of the same name.
tests/test_spend_reservation_settlement.py cross-checks both copies stay
numerically identical, so a fix to one that isn't mirrored to the other
fails CI rather than silently drifting.

Spend scope: the review stage (infra/lambda/review_stage/handler.py, issue
#29) now makes REAL Bedrock calls, but it holds no DynamoDB access and does not
report cost, so this handler still settles every review at the hardcoded $0
below. TODO #240: thread the real per-call ledgered cost (and the Floor-judge
reservation the in-process runner takes) through, so the daily cap sees real
spend on the AWS path.

Pass-through: this returns the event unchanged (plus the settlement and
terminal-state side effects) so the state machine's chain keeps working when
the real persist stage lands.

Input event shape (from the redline stage, pointer-only; the review stage's
output shape -- see infra/lambda/review_stage/handler.py -- plus
`output_object_written` once the redline stage has verified the object):
  {
    "review_id": "...",
    "decision": "REQUEST_CHANGE" | null,
    "reason": null | "playbook_coming_soon" | "unknown_playbook",
    "output_s3_key": null | "outputs/<review_id>/out.docx",
    "summary": "..."
  }

Environment variables:
  REVIEW_SUBMISSIONS_TABLE    DynamoDB review_submissions table name
  DAILY_SPEND_TABLE           DynamoDB daily_spend counter table name
"""

import os
import time
from typing import Any

import boto3
from botocore.exceptions import ClientError

REVIEW_SUBMISSIONS_TABLE = os.environ.get("REVIEW_SUBMISSIONS_TABLE", "")
DAILY_SPEND_TABLE = os.environ.get("DAILY_SPEND_TABLE", "")
REVIEWS_TABLE = os.environ.get("REVIEWS_TABLE", "")

# Decisions that mean "the pipeline finished successfully" -> terminal
# status DONE. Anything else (no decision: an unregistered playbook, a
# classified model failure, a fail-closed spine result) did not complete, so it is ERROR with its
# `reason` token -- issue #133: a review never concludes as "manual review
# required".
_DONE_DECISIONS = frozenset({"REQUEST_CHANGE", "ACCEPT"})

# ---------------------------------------------------------------------------
# Cost-model constants -- MIRROR of backend/src/reviews.py (see that
# module's constants block for the full derivation/rationale). Both copies
# are cross-checked by tests/test_spend_reservation_settlement.py.
#
# Issue #625 (owner decision 2026-08-25): raised 80_000 -> 100_000 when
# outline mode was deleted -- one full-quality review up to the cap, a
# loud `document_too_large` failure above it. Reservations scale with this
# constant automatically (the formula below), and rise with it.
#
# Issue #144 (owner decision 2026-10-05, taken by the orchestrator): raised
# 100_000 -> 170_000 to PRESERVE document capacity when the gate moved onto
# the calibrated input estimate (2.5 chars/token + the ~9,300-token tool
# schema, ~1.6x the old 4-chars/token system+user figure). A document the
# old gate estimated at just under 100,000 now estimates ~169,300, so 170_000
# admits it; the cap now prices real billed tokens (estimate ~7% high).
#
# Issue #137: raised 170_000 -> 175_000. One model-facing tool schema now
# serves both passes, so the counted schema grew 9,318 -> 11,057 tokens and
# that same document estimates 171,055. 175_000 is the smallest round cap
# that admits it with >= 3,000 tokens (3,945) of headroom for future schema
# growth. Schema growth adds 1:1 to that document's estimate -- raise this
# cap by the same amount (tests/test_document_size_policy_625.py [8c]).
# ---------------------------------------------------------------------------
MAX_INPUT_TOKENS = 175_000
# Issue #658: the worst-case per-attempt OUTPUT budget. reviews.py derives
# this from `model_client.output_budget_for_document(MAX_INPUT_TOKENS,
# model_client.DEFAULT_MAX_OUTPUT_TOKENS)` -- the sizing function both review
# passes call. This deployable cannot import it (it ships as its own
# standalone Lambda asset with neither backend/src nor model-policy/ on its
# filesystem, see the module docstring), so the RESULT is mirrored here as a
# literal and tests/test_spend_reservation_settlement.py fails CI if the two
# ever disagree.
MAX_OUTPUT_TOKENS = 32_000
MAX_RETRIES_PER_PASS = 1
# Issue #658: truncation's own retry allowance -- a real extra model call the
# reservation must price. Mirror of reviews.py's constant of the same name.
MAX_TRUNCATION_RETRIES_PER_PASS = 1
REGIONAL_PRICING_PREMIUM = 1.10
# Issue #148: the reviewer runs on the critic's model (Opus 4.8) by default,
# so both passes are priced at the Opus regional rate. Mirror of reviews.py.
PRIMARY_INPUT_RATE_USD_PER_MILLION = 5.50
PRIMARY_OUTPUT_RATE_USD_PER_MILLION = 27.50
CRITIC_INPUT_RATE_USD_PER_MILLION = 5.50
CRITIC_OUTPUT_RATE_USD_PER_MILLION = 27.50

# Spend scope (see module docstring): this stage is not told what the review
# stage spent, so every review settles at $0 actual spend. TODO #240.
# (The constant keeps its historical name; tests cross-check it.)
MOCK_PIPELINE_ACTUAL_USD_CENTS = 0


def _ddb():
    return boto3.resource("dynamodb")


def _settled_cents(event: dict[str, Any], reservation_cents: int | None) -> int:
    """What to settle this review at. FAIL SAFE (issue #29): the review stage
    makes real Bedrock calls but measures no cost, so a review that made any
    (`model_calls_made` > 0, a number the stage reports) keeps its WHOLE
    reservation as the charge -- the daily cap stays an upper bound on spend --
    instead of being refunded at $0. A review that made none (unknown playbook,
    bundle mismatch, a stage predating the field) settles at $0. TODO #240:
    settle actual usage-derived cost and give the Floor judge its reservation."""
    calls = event.get("model_calls_made")
    if isinstance(calls, int) and not isinstance(calls, bool) and calls > 0:
        if reservation_cents is None:
            return compute_worst_case_reservation_usd_cents()
        return reservation_cents
    return MOCK_PIPELINE_ACTUAL_USD_CENTS


def compute_worst_case_reservation_usd_cents() -> int:
    """MIRROR of backend/src/reviews.py's function of the same name.

    Issue #628 removed the conditional extra primary-priced pass issue #569
    added here (the address-repair pass, its module and its env flag are all
    deleted), in the same commit reviews.py dropped it -- so this
    settlement-side copy cannot drift from the reserve-side figure.
    """
    attempts_per_pass = 1 + MAX_RETRIES_PER_PASS + MAX_TRUNCATION_RETRIES_PER_PASS
    primary_usd = MAX_INPUT_TOKENS * (
        PRIMARY_INPUT_RATE_USD_PER_MILLION / 1_000_000
    ) + MAX_OUTPUT_TOKENS * (PRIMARY_OUTPUT_RATE_USD_PER_MILLION / 1_000_000)
    critic_usd = MAX_INPUT_TOKENS * (
        CRITIC_INPUT_RATE_USD_PER_MILLION / 1_000_000
    ) + MAX_OUTPUT_TOKENS * (CRITIC_OUTPUT_RATE_USD_PER_MILLION / 1_000_000)
    usd = attempts_per_pass * (primary_usd + critic_usd)
    return int(round(usd * 100))  # noqa: RUF046


def _stored_reservation_cents(submission: dict[str, Any]) -> int | None:
    """The amount this submission's reservation stored (#33), or None for a
    row written before it was persisted."""
    raw = submission.get("spend_reservation_usd_cents")
    try:
        return None if raw is None else max(0, int(raw))
    except (TypeError, ValueError):
        return None


def settle_spend(
    actual_usd_cents: int,
    dynamodb_resource: Any,
    now_epoch: float | None = None,
    reservation_amount_cents: int | None = None,
) -> None:
    """MIRROR of backend/src/reviews.py's settle_spend -- reconciles the
    worst-case reservation against ledgered actual spend on today's
    daily_spend row. Reverses the amount stored on the submission row
    (`spend_reservation_usd_cents`, #33) when given; the hardcoded regional
    constant only for a row written before that was persisted."""
    table = dynamodb_resource.Table(DAILY_SPEND_TABLE)
    now_epoch = time.time() if now_epoch is None else now_epoch
    spend_date = time.strftime("%Y-%m-%d", time.gmtime(now_epoch))
    if reservation_amount_cents is None:
        reservation_amount_cents = compute_worst_case_reservation_usd_cents()
    delta = actual_usd_cents - reservation_amount_cents
    table.update_item(
        Key={"spend_date": spend_date},
        UpdateExpression=(
            "SET reserved_usd_cents = reserved_usd_cents + :delta, "
            "settled_usd_cents = if_not_exists(settled_usd_cents, :zero) + :actual"
        ),
        ExpressionAttributeValues={
            ":delta": delta,
            ":actual": actual_usd_cents,
            ":zero": 0,
        },
    )


def _find_submission_for_review(review_id: str, dynamodb_resource: Any) -> dict[str, Any] | None:
    """Same keyed lookup-by-review_id as
    infra/lambda/orphan_reconciler/handler.py's _find_submission_for_review
    and backend/src/pipeline_runner.py's _find_submission_by_review_id
    (issue #262) -- review_submissions is keyed by idempotency_key, not
    review_id, and the pointer-only event this stage receives carries only
    review_id.

    An unpaginated Scan only ever sees its first (<=1MB) page, so once the
    table outgrows one page a target row on a later page is silently
    invisible and the reservation it owns never settles. The lookup reads the
    `review_id-index` GSI (infra/lib/nested/data-stack.ts) via Table.query().

    Issue #67: the scan+filter fallback for a stand-in without `.query()` is
    gone -- a real boto3 Table always has `.query`, so it was dead in
    production and live only under hand-rolled fakes."""
    from boto3.dynamodb.conditions import Key

    table = dynamodb_resource.Table(REVIEW_SUBMISSIONS_TABLE)
    resp = table.query(
        IndexName="review_id-index",
        KeyConditionExpression=Key("review_id").eq(review_id),
    )
    items = resp.get("Items", [])
    return items[0] if items else None


def _write_terminal_reviews_state(event: dict[str, Any], dynamodb_resource: Any) -> None:
    """Issue #188: flip the reviews row RUNNING -> terminal success state and
    land the pipeline result onto it.

    Terminal status: DONE for a REQUEST_CHANGE/ACCEPT decision; ERROR
    otherwise (an unregistered playbook, a classified model failure, and the
    review chain's fail-closed paths), with the `reason` token carried
    verbatim and no decision (issue #133).

    A DONE row is additionally stamped `completed_at` (issue #71) -- the
    input `reviews.review_duration_estimate` measures against `created_at`.

    Coupling (issue #188 decision): `output_s3_key` is recorded ONLY when the
    redline stage set `output_object_written` -- so the download affordance is
    never advertised for an object that was never materialized.

    Never clobbers ERROR: the write is conditional on the row not already
    being ERROR, so a failure the shared error handler recorded (a race
    between this stage and a Catch, or the orphan reconciler) is not
    overwritten with a spurious success. A ConditionalCheckFailedException is
    swallowed as a no-op.
    """
    if not REVIEWS_TABLE:
        return
    review_id = event.get("review_id")
    if not review_id:
        return

    decision = event.get("decision")
    terminal_status = "DONE" if decision in _DONE_DECISIONS else "ERROR"

    set_clauses = ["#status = :status", "updated_at = :now"]
    names = {"#status": "status"}
    values: dict[str, Any] = {
        ":status": terminal_status,
        ":now": str(int(time.time())),
        ":error": "ERROR",
        # A review the owner stopped. StopExecution (backend/src/reviews.py::
        # stop_running_execution) prevents any FURTHER state from running, but
        # it cannot kill the Lambda already in flight -- so this stage can
        # legitimately arrive here moments after the row went CANCELLED, and
        # without this guard it would overwrite that with DONE and hand the
        # reviewer the redline they cancelled. Mirrors the same refusal in
        # backend/src/reviews.py::mark_cancelled, from the other side.
        ":cancelled": "CANCELLED",
    }
    # Issue #71: the moment this review reached DONE, stamped only on that
    # transition -- the same field, on the same terms, that
    # `backend/src/pipeline_runner.py::_write_real_terminal` writes on the
    # in-process path, so a duration is measurable whichever runner produced
    # the row. `updated_at` beside it moves on every later administrative
    # touch and cannot serve. An ERROR row gets none: it did not complete.
    if terminal_status == "DONE":
        set_clauses.append("completed_at = :completed_at")
        values[":completed_at"] = values[":now"]
    # A decision is only ever a fact about a DONE row (outcome.ts's invariant).
    if terminal_status == "ERROR":
        # The moment it failed (issue #472), and -- when the review stage named
        # one -- the stage it failed in (issue #616 in-process parity).
        set_clauses.append("failed_at = :now")
        failing_stage = event.get("failing_stage")
        if isinstance(failing_stage, str) and failing_stage:
            set_clauses.append("failing_stage = :failing_stage")
            values[":failing_stage"] = failing_stage
    if decision is not None and terminal_status == "DONE":
        set_clauses.append("decision = :decision")
        values[":decision"] = decision
    summary = event.get("summary")
    if summary is not None:
        set_clauses.append("summary = :summary")
        values[":summary"] = summary
    reason = event.get("reason")
    if reason is not None:
        set_clauses.append("reason = :reason")
        values[":reason"] = reason
    output_s3_key = event.get("output_s3_key")
    if output_s3_key and event.get("output_object_written"):
        set_clauses.append("output_s3_key = :okey")
        values[":okey"] = output_s3_key
    # Fail-closed internal analysis report (real-pipeline extraction path;
    # the review stage does not set this key today).
    if event.get("analysis_report_s3_key"):
        set_clauses.append("has_analysis_report = :has_ar")
        set_clauses.append("analysis_report_reason = :arr")
        values[":has_ar"] = True
        values[":arr"] = reason

    table = dynamodb_resource.Table(REVIEWS_TABLE)
    try:
        table.update_item(
            Key={"review_id": review_id},
            UpdateExpression="SET " + ", ".join(set_clauses),
            ConditionExpression=(
                "attribute_not_exists(#status) OR (#status <> :error AND #status <> :cancelled)"
            ),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            # Row is already ERROR (a failure was recorded first) or CANCELLED
            # (the owner stopped it while this stage was in flight). Either
            # way that terminal state was written deliberately and wins --
            # leave it.
            return
        raise


def handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    """Step Functions task entry point for the persist stage.

    Two side effects, then passes the event through unchanged so downstream
    stages (audit) and the eventual real persist implementation (#80-#83) are
    unaffected:

      1. Terminal-state write (issue #188): land the review's terminal
         status/decision/output onto the reviews row. Runs for every
         completed review, independent of whether a spend reservation is
         settled below.
      2. Spend settlement (issue #189): reconcile the worst-case reservation.
         A submission with no recorded spend_reservation_id (a legacy row, or
         one whose reservation the orphan reconciler already released on the
         dead-execution path racing this normal-completion path) is a no-op
         -- settling twice would double-credit the daily_spend row.
    """
    review_id = event.get("review_id")
    if not review_id:
        return event

    dynamodb_resource = _ddb()

    # (1) Terminal-state write -- independent of the spend-settlement guards
    # below, so a review still reaches DONE/ERROR even when
    # there is no reservation left to settle.
    _write_terminal_reviews_state(event, dynamodb_resource)

    # (2) Spend settlement.
    submission = _find_submission_for_review(review_id, dynamodb_resource)
    if not submission or not submission.get("spend_reservation_id"):
        return event
    if submission.get("reservation_released"):
        # Already settled/released by the orphan reconciler's dead-execution
        # path (race between this normal-completion path and that
        # recovery path) -- do not double-credit daily_spend.
        return event

    reservation_cents = _stored_reservation_cents(submission)
    settle_spend(
        _settled_cents(event, reservation_cents),
        dynamodb_resource,
        reservation_amount_cents=reservation_cents,
    )

    submissions_table = dynamodb_resource.Table(REVIEW_SUBMISSIONS_TABLE)
    submissions_table.update_item(
        Key={"idempotency_key": submission["idempotency_key"]},
        UpdateExpression="SET reservation_released = :true, updated_at = :now",
        ExpressionAttributeValues={
            ":true": True,
            ":now": str(int(time.time())),
        },
    )

    return event
