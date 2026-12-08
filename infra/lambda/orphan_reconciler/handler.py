"""
Orphan reconciler Lambda — issue #59.

Runs on a short EventBridge schedule (see pipeline-stack.ts) and repairs two
classes of stuck review:

  1. PENDING with no execution_arn — the submission record was written but
     the process crashed (or timed out) before StartExecution ran. This
     re-drives "ensure execution started" for any submission older than a
     short threshold with no execution_arn recorded.

  2. Dead-execution — a review is non-terminal (PENDING or RUNNING) and has
     an execution_arn, but DescribeExecution shows the Step Functions
     execution already reached a terminal status (FAILED, TIMED_OUT, or
     ABORTED) without its Catch/finally states running (a hard kill: process
     kill, Lambda OOM, Fargate SIGKILL, or an execution terminated
     externally). The reconciler transitions the review to ERROR, releases
     the spend reservation, and releases the held concurrency slot.

See ARCHITECTURE.md -> Data flow (execution-level timeout / semaphore lease
recovery) and RUNBOOK.md -> "Reviews are stuck in PENDING / RUNNING" for the
full narrative this handler implements.

Only the re-drive re-attempts StartExecution; if the re-drive itself fails
repeatedly, the stale-PENDING CloudWatch alarm (#57) is the escalation path
to a human -- this handler does not page directly.

Environment variables:
  REVIEWS_TABLE               DynamoDB reviews table name
  REVIEW_SUBMISSIONS_TABLE    DynamoDB review_submissions table name
  SEMAPHORE_TABLE             DynamoDB concurrency-semaphore table name
  DAILY_SPEND_TABLE           DynamoDB daily_spend counter table name
  STATE_MACHINE_ARN           ARN of the contract-toaster-{env} state machine
  STALE_PENDING_THRESHOLD_SECONDS  age (seconds) after which an ARN-less
                               submission is considered stale (default 120)
"""

import json
import logging
import os
import time
from collections.abc import Iterator
from typing import Any

import boto3
from botocore.exceptions import ClientError

REVIEWS_TABLE = os.environ.get("REVIEWS_TABLE", "")
REVIEW_SUBMISSIONS_TABLE = os.environ.get("REVIEW_SUBMISSIONS_TABLE", "")
SEMAPHORE_TABLE = os.environ.get("SEMAPHORE_TABLE", "")
DAILY_SPEND_TABLE = os.environ.get("DAILY_SPEND_TABLE", "")
STATE_MACHINE_ARN = os.environ.get("STATE_MACHINE_ARN", "")
STALE_PENDING_THRESHOLD_SECONDS = int(os.environ.get("STALE_PENDING_THRESHOLD_SECONDS", "120"))

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Per-run scan caps (issue #229).
#
# DynamoDB applies a FilterExpression AFTER reading up to 1 MB, so one scan()
# call only ever sees the first page; orphans past it were silently invisible.
# Both reconcile scans now follow LastEvaluatedKey, bounded per run so the
# Lambda stays inside its timeout, and RESUME where the previous run stopped.
#
# Bounds (whichever fires first stops that scan):
#   * time: SCAN_TIME_BUDGET_SECONDS per table, checked before EVERY item (a
#     page of `reviews` can hold ~1,000 rows, each costing a describe_execution
#     call, so a between-pages check alone could overrun the Lambda timeout).
#     pipeline-stack.ts sets the function timeout to 2 minutes (120 s); the two
#     scans run back to back at 45 s each = 90 s, leaving 30 s for the one
#     in-flight item at the stop (a describe_execution plus its writes), the
#     page read that precedes it, the cursor write and the cold start.
#   * pages: MAX_SCAN_PAGES pages read per run, for tables whose pages are
#     quick to filter.
# A stop logs a WARNING "orphan_reconciler scan cap reached: cap=pages|time ..."
# naming the condition that fired.
#
# Resume cursor: terminal rows never leave these tables, so a scan that always
# restarted at the front would re-read the same first pages every run and never
# reach a row beyond the cap. Instead each run stores the scan's resume key in
# a checkpoint item (_CURSOR_KEY_PREFIX + table label) in the existing
# semaphore table, which this function already reads and writes (no new
# grant). The key is the last fully processed item's primary key on a time
# stop, or the last completed page's LastEvaluatedKey on a page-cap stop; the
# next run passes it as ExclusiveStartKey. When a scan reaches the end of the
# table the checkpoint is deleted, so the following run wraps to the start.
# If the checkpoint cannot be read or written the run logs it and scans from
# the start: still correct, only no longer guaranteed to reach the tail.
MAX_SCAN_PAGES = int(os.environ.get("RECONCILER_MAX_SCAN_PAGES", "25"))
SCAN_TIME_BUDGET_SECONDS = float(os.environ.get("RECONCILER_SCAN_TIME_BUDGET_SECONDS", "45"))
_CURSOR_KEY_PREFIX = "orphan-reconciler-cursor#"

# ---------------------------------------------------------------------------
# Cost-model constants (issue #189 fix) -- MIRROR of backend/src/reviews.py
# (see that module's constants block for the full derivation/rationale) and
# of infra/lambda/persist/handler.py's own copy. This Lambda's deployment
# asset is infra/lambda/orphan_reconciler/ only, so it cannot import either
# of those modules; tests/test_spend_reservation_settlement.py cross-checks
# all three copies stay numerically identical.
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

# A dead execution is killed before any settlement ledger entry can be
# written, so its actual spend is unknowable -- settle at $0 actual,
# crediting the FULL worst-case reservation back to the day's budget. This
# is conservative in the user's favor (never under-credits) and matches
# settle_spend()'s documented contract ("possibly to $0 actual spend").
DEAD_EXECUTION_ACTUAL_USD_CENTS = 0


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


# Step Functions terminal-but-not-successful statuses. A dead execution in
# any of these statuses without a corresponding terminal `reviews` row means
# the Catch/finally states never ran (hard kill).
DEAD_EXECUTION_STATUSES = {"FAILED", "TIMED_OUT", "ABORTED"}

NON_TERMINAL_REVIEW_STATUSES = {"PENDING", "RUNNING"}


def _ddb():
    return boto3.resource("dynamodb")


def _sfn():
    return boto3.client("stepfunctions")


def _release_reservation(review_id: str, submission: dict[str, Any]) -> None:
    """Release the unspent worst-case spend reservation for this review.

    Settlement on the dead-execution path reconciles the reservation against
    whatever was actually ledgered (possibly $0 if the execution died before
    any model attempt) -- never silently drops the reservation, per the
    "cost ledger in a finally path" AC (issue #189).

    Issue #189 fix: this previously only set a `reservation_released` flag
    on the submission row and never touched daily_spend.reserved_usd_cents,
    so a dead execution's worst-case reservation ($11.06 today -- 3 attempts
    x 175K in + 3 attempts x 32K out per pass, both passes on Opus since
    issue #148; $8.84 with the Sonnet reviewer after issue #137 raised
    MAX_INPUT_TOKENS to 175_000; $8.71 at issue #144's 170_000; $6.86 after issue #658 raised the output
    budget and gave truncation its own attempt; $2.46 before that, $2.11
    before issue #625 raised MAX_INPUT_TOKENS to 100_000 -- per-model
    rates, see the module constants above) held its slice of the daily cap
    PERMANENTLY,
    accumulating until UTC midnight regardless of how many reviews actually
    completed. The flag is retained (audit marker + the idempotency guard
    below) but the credit-back to daily_spend now actually happens.

    Idempotent: if a race let the persist stage's normal-completion
    settlement (infra/lambda/persist/handler.py) run first,
    `reservation_released` is already true and this is a no-op -- crediting
    daily_spend twice for the same reservation would corrupt the ledger.
    """
    reservation_id = submission.get("spend_reservation_id")
    if not reservation_id:
        return
    if submission.get("reservation_released"):
        return

    settle_spend(
        DEAD_EXECUTION_ACTUAL_USD_CENTS,
        _ddb(),
        reservation_amount_cents=_stored_reservation_cents(submission),
    )

    table = _ddb().Table(REVIEW_SUBMISSIONS_TABLE)
    table.update_item(
        Key={"idempotency_key": submission["idempotency_key"]},
        UpdateExpression="SET reservation_released = :true, updated_at = :now",
        ExpressionAttributeValues={
            ":true": True,
            ":now": str(int(time.time())),
        },
    )


def _release_semaphore_slot(review_id: str) -> None:
    """Reclaim a concurrency-semaphore slot held by a dead execution.

    Slot-reaper half of the lease/TTL design (see ARCHITECTURE.md ->
    "Semaphore lease / slot-leak recovery"): even if the state machine's own
    Catch/finally release state never ran, the reconciler independently
    reconciles held slots against live executions and reclaims any slot
    whose execution is no longer RUNNING.
    """
    if not SEMAPHORE_TABLE:
        return
    table = _ddb().Table(SEMAPHORE_TABLE)
    # Slots are also self-expiring via DynamoDB TTL (see pipeline-stack.ts
    # semaphore table `ttl` attribute); this explicit delete is best-effort
    # immediate reclaim so a burst of retries does not wait out the TTL.
    try:  # noqa: SIM105
        table.delete_item(Key={"lock_name": f"review-slot#{review_id}"})
    except ClientError:
        pass


def _transition_review_to_error(review_id: str, failing_stage: str, reason: str) -> None:
    table = _ddb().Table(REVIEWS_TABLE)
    table.update_item(
        Key={"review_id": review_id},
        UpdateExpression=(
            "SET #status = :error, failing_stage = :stage, "
            "error_reason = :reason, updated_at = :now"
        ),
        ConditionExpression="#status IN (:pending, :running)",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":error": "ERROR",
            ":stage": failing_stage,
            ":reason": reason,
            ":now": str(int(time.time())),
            ":pending": "PENDING",
            ":running": "RUNNING",
        },
    )


def _ensure_execution_started(submission: dict[str, Any]) -> str:
    """Idempotent StartExecution wrapper -- same contract as the API path.

    If ExecutionAlreadyExists, records/returns the existing execution rather
    than treating it as an error (the deterministic execution name IS the
    dedup key in the no-SQS design).

    Re-drives with the pointer-only `execution_input` persisted on the
    submission record at create time (backend/src/reviews.py ->
    create_submission_record). There is no "{}" fallback: a submission
    without a stored execution_input predates this field and must not be
    silently re-driven with an empty payload that would KeyError on the
    first pipeline stage (acquireSlot reads event["review_id"]).
    """
    sfn = _sfn()
    execution_name = submission["execution_name"]
    execution_input = submission["execution_input"]
    try:
        resp = sfn.start_execution(
            stateMachineArn=STATE_MACHINE_ARN,
            name=execution_name,
            input=execution_input,
        )
        arn = resp["executionArn"]
    except sfn.exceptions.ExecutionAlreadyExists:
        # Deterministic name collision -- look up the existing execution ARN.
        existing = sfn.describe_execution(
            executionArn=(
                f"{STATE_MACHINE_ARN.replace(':stateMachine:', ':execution:')}:{execution_name}"
            )
        )
        arn = existing["executionArn"]

    now = str(int(time.time()))

    table = _ddb().Table(REVIEW_SUBMISSIONS_TABLE)
    table.update_item(
        Key={"idempotency_key": submission["idempotency_key"]},
        UpdateExpression="SET execution_arn = :arn, updated_at = :now",
        ExpressionAttributeValues={":arn": arn, ":now": now},
    )

    review_id = submission.get("review_id")
    if review_id:
        reviews_table = _ddb().Table(REVIEWS_TABLE)
        reviews_table.update_item(
            Key={"review_id": review_id},
            UpdateExpression="SET execution_arn = :arn, updated_at = :now",
            ExpressionAttributeValues={":arn": arn, ":now": now},
        )

    return arn


def _now() -> float:
    return time.monotonic()


def _load_cursor(label: str) -> dict[str, Any] | None:
    """The saved ExclusiveStartKey for this table's scan, or None (start at the front)."""
    if not SEMAPHORE_TABLE:
        return None
    try:
        item = (
            _ddb()
            .Table(SEMAPHORE_TABLE)
            .get_item(Key={"lock_name": _CURSOR_KEY_PREFIX + label})
            .get("Item")
        )
        raw = item.get("cursor") if item else None
        loaded = json.loads(raw) if isinstance(raw, str) else None
        return loaded if isinstance(loaded, dict) and loaded else None
    except (ClientError, ValueError):
        logger.warning("orphan_reconciler cursor unreadable: table=%s; scanning from start", label)
        return None


def _save_cursor(label: str, key: dict[str, Any] | None) -> None:
    """Persist the resume key, or clear the checkpoint when `key` is None (wrap)."""
    if not SEMAPHORE_TABLE:
        return
    table = _ddb().Table(SEMAPHORE_TABLE)
    try:
        if key is None:
            table.delete_item(Key={"lock_name": _CURSOR_KEY_PREFIX + label})
        else:
            table.put_item(
                Item={
                    "lock_name": _CURSOR_KEY_PREFIX + label,
                    "cursor": json.dumps(key, sort_keys=True),
                    "updated_at": str(int(time.time())),
                }
            )
    except ClientError:
        logger.warning("orphan_reconciler cursor not saved: table=%s", label)


def _scan_items(
    table: Any, label: str, key_attrs: tuple[str, ...], **scan_kwargs: Any
) -> Iterator[dict[str, Any]]:
    """Yield matching items, following LastEvaluatedKey, resuming from the saved
    cursor, bounded per run by MAX_SCAN_PAGES and SCAN_TIME_BUDGET_SECONDS.

    A lazy generator: the code after `yield` runs once the consumer has fully
    processed the item, so `last_done` is always an item that is finished and
    the time budget covers the consumer's work. On a stop it saves the resume
    cursor and logs which condition fired; on reaching the end of the table it
    clears the cursor so the next run starts again from the front."""
    started = _now()
    start_key = _load_cursor(label)
    resume_from = start_key
    pages = 0
    last_done: dict[str, Any] | None = None

    def stop(reason: str, key: dict[str, Any] | None) -> None:
        _save_cursor(label, key)
        logger.warning(
            "orphan_reconciler scan cap reached: cap=%s table=%s pages=%d elapsed_s=%.1f "
            "max_pages=%d budget_s=%.0f; resuming from a saved cursor next run",
            reason,
            label,
            pages,
            _now() - started,
            MAX_SCAN_PAGES,
            SCAN_TIME_BUDGET_SECONDS,
        )

    while True:
        kwargs = dict(scan_kwargs)
        if start_key is not None:
            kwargs["ExclusiveStartKey"] = start_key
        resp = table.scan(**kwargs)
        pages += 1
        for item in resp.get("Items", []):
            if _now() - started >= SCAN_TIME_BUDGET_SECONDS:
                stop("time", last_done or resume_from)
                return
            yield item
            last_done = {k: item[k] for k in key_attrs}
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            _save_cursor(label, None)
            return
        # The whole page is done: its LastEvaluatedKey is the furthest safe cursor.
        last_done = None
        resume_from = start_key
        if pages >= MAX_SCAN_PAGES:
            stop("pages", start_key)
            return
        if _now() - started >= SCAN_TIME_BUDGET_SECONDS:
            stop("time", start_key)
            return


def _reconcile_arnless_submissions() -> list[str]:
    """Re-drive 'ensure execution started' for stale ARN-less submissions."""
    table = _ddb().Table(REVIEW_SUBMISSIONS_TABLE)
    now = int(time.time())
    redriven: list[str] = []

    # Scan is acceptable here (one row per submission attempt, short schedule,
    # not per-request) but it MUST page: see _scan_items and issue #229.
    for submission in _scan_items(
        table,
        "review_submissions",
        ("idempotency_key",),
        FilterExpression="attribute_not_exists(execution_arn)",
    ):
        created_at = int(submission.get("created_at", now))
        age_seconds = now - created_at
        if age_seconds < STALE_PENDING_THRESHOLD_SECONDS:
            continue
        if not submission.get("execution_input"):
            # No stored pointer-only payload to re-drive with (e.g. a
            # submission record written before execution_input persistence
            # existed). Re-driving with an empty "{}" would KeyError on the
            # first pipeline stage -- skip rather than start a broken
            # execution; the stale-PENDING alarm (#57) still covers this row.
            continue
        _ensure_execution_started(submission)
        redriven.append(submission["idempotency_key"])

    return redriven


def _reconcile_dead_executions() -> list[str]:
    """DescribeExecution on non-terminal reviews with an ARN; resolve dead ones.

    Covers both RUNBOOK.md Observation 2 (PENDING with a dead ARN) and
    Observation 3 (stale RUNNING past the state-machine execution-level
    timeout, which Step Functions itself converts to TIMED_OUT).
    """
    sfn = _sfn()
    reviews_table = _ddb().Table(REVIEWS_TABLE)
    resolved: list[str] = []

    for review in _scan_items(
        reviews_table,
        "reviews",
        ("review_id",),
        FilterExpression="#status IN (:pending, :running) AND attribute_exists(execution_arn)",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":pending": "PENDING", ":running": "RUNNING"},
    ):
        review_id = review["review_id"]
        execution_arn = review["execution_arn"]
        try:
            desc = sfn.describe_execution(executionArn=execution_arn)
        except ClientError:
            continue

        exec_status = desc.get("status")
        if exec_status not in DEAD_EXECUTION_STATUSES:
            continue

        submission = _find_submission_for_review(review_id)
        _transition_review_to_error(
            review_id,
            failing_stage="unknown_dead_execution",
            reason=f"execution_{exec_status.lower()}",
        )
        if submission:
            _release_reservation(review_id, submission)
        _release_semaphore_slot(review_id)
        resolved.append(review_id)

    return resolved


def _find_submission_for_review(review_id: str) -> dict[str, Any] | None:
    """Keyed lookup-by-review_id (issue #262 pattern; same as
    infra/lambda/persist/handler.py's _find_submission_for_review and
    backend/src/pipeline_runner.py's _find_submission_by_review_id): an
    unpaginated Scan only ever sees its first (<=1MB) page, so a target row
    on a later page is silently invisible and the dead execution's
    reservation is never released. The lookup reads the `review_id-index`
    GSI (infra/lib/nested/data-stack.ts) via Table.query().

    Issue #67: the scan+filter fallback for a stand-in without `.query()` is
    gone -- a real boto3 Table always has `.query`, so it was dead in
    production and live only under hand-rolled fakes."""
    from boto3.dynamodb.conditions import Key

    table = _ddb().Table(REVIEW_SUBMISSIONS_TABLE)
    resp = table.query(
        IndexName="review_id-index",
        KeyConditionExpression=Key("review_id").eq(review_id),
    )
    items = resp.get("Items", [])
    return items[0] if items else None


def handler(_event: dict[str, Any] = None, _context: Any = None) -> dict[str, Any]:  # noqa: RUF013
    """EventBridge-scheduled entry point."""
    redriven = _reconcile_arnless_submissions()
    resolved = _reconcile_dead_executions()
    return {
        "redriven_submissions": redriven,
        "resolved_dead_executions": resolved,
    }
