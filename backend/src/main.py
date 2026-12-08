"""
ContractToaster Review API — App Runner hello-world container (issue #55).

Endpoints:
  GET /health   — public, liveness only.
                  Returns {"status": "ok"}.  No build details (intentional:
                  liveness probes must not leak version info publicly).

  GET /version  — allowlisted (requires a valid Cognito JWT).
                  Returns version, commit SHA, image digest, and uptime_seconds.

  GET /whoami   — authenticated echo endpoint. NOT advertised in the OpenAPI
                  schema (issue #588: the deployed reverse proxy
                  (deploy/dts/nginx.conf) only forwards /api/, /version,
                  /health, and /openapi.json to this backend, so a schema
                  entry for /whoami misrepresented it as reachable). Still
                  mounted and functional for direct callers of the API
                  origin.
                  Returns the verified Cognito claims so callers can prove JWT
                  verification is working end-to-end (issue #55 AC).

  GET /api/me   — authenticated capability route (issue #235): the caller's
                  own resolved role, e.g. {"is_admin": bool}. Always 200 for
                  any active user (never 403s a non-admin), so the SPA can
                  decide whether to render admin UI before it paints. Also
                  carries default_credentials_warning (#469).
  POST /api/me/password — authenticated: change the CALLER'S OWN password
                  (issue #469). Only valid for a username/password row (400
                  for an SSO row); 401 if current_password is wrong, 400 if
                  new_password is under demo_auth.MIN_PASSWORD_LENGTH chars.
  GET /api/me/preferences — authenticated: the CALLER'S OWN preferences
                  (issue #523). Never another user's — there is no admin
                  variant of this route by design (epic #519 decision 3).
  PUT /api/me/preferences — authenticated: partial update of the CALLER'S
                  OWN preferences (issue #523). 400 on an unknown key or a
                  rejected value; 403 on a body naming another user.

  GET /api/users            — admin: the allowlist view (issue #92).
  POST /api/users           — admin: add a user, SSO or username/password (#232).
  PATCH /api/users/{sub}    — admin: set admin flag / lifecycle status (#92).
  DELETE /api/users/{sub}   — admin: remove a user, either type (#232).
  GET /api/users/sync-status — admin: Workspace/SSO sync-job visibility (#92).

  GET  /api/admin/auth-mode  — admin: demo auth-mode setting (sso/password/
                                both) — stored+served (#232).
  POST /api/admin/auth-mode  — admin: set the demo auth-mode setting (#232).
  POST /api/auth/login       — unauthenticated: username/password sign-in for
                                the demo auth feature, gated by the stored
                                auth-mode setting (#232). Cognito SSO sign-in
                                remains the separate, existing hosted-UI flow
                                (unaffected by this route). Sets an httpOnly/
                                Secure/SameSite=Strict session cookie rather
                                than returning the token in the body (#468).
  POST /api/auth/logout      — unauthenticated: clears the password-mode
                                session cookie set by /api/auth/login (#468).
                                POST /api/auth/login also 429s a (username,
                                source-IP) currently throttled/locked-out
                                from repeated failures (#469).

  GET  /api/admin/retention                     — admin: retention settings (#94).
  POST /api/admin/retention                     — admin: request a retention change,
                                                    dual-controlled for retroactive
                                                    reductions per #13/#61 (#94).
  POST /api/admin/retention/pending/{id}/confirm — admin: a DIFFERENT admin confirms a
                                                   parked reduction (W6.7).
  POST /api/admin/retention/pending/{id}/cancel  — admin: withdraw a parked reduction (W6.7).
  POST /api/admin/retention/preview              — admin: pre-sweep purge preview (#94).
  GET  /api/admin/retention/holds                — admin: legal-hold list view (#94).
  POST /api/admin/retention/holds/{review_id}    — admin: place a legal hold (#94).
  DELETE /api/admin/retention/holds/{review_id}  — admin: release a legal hold (#94);
                                                   body {"reason": str} required (W6.5).

  GET  /api/admin/diagnostics/recent-failures  — admin: why recent reviews
                      failed (#443) — a bounded, newest-first list of recent
                      non-OK terminal reviews carrying ONLY review_id,
                      created_at, failing_stage, the #442 `reason` token, and
                      the terminal status. `?limit=N` is clamped into
                      [1, reviews.RECENT_FAILURES_MAX_LIMIT]. Deliberately not
                      a log viewer: no stack trace, exception message, prompt
                      or document substance, or key material is reachable
                      through it (the response is an explicit field
                      projection, see reviews.list_recent_failures).

  GET  /api/admin/spend          — admin: the spend ledger + reconcile view
                      (#252) — today's reserved/settled totals against the
                      configured daily ceiling, a bounded trailing window of
                      the same, and `outstanding_reservation_usd_cents` (the
                      reserved-but-never-settled remainder #59/#61's
                      reconcile procedure acts on). `?days=N` is clamped
                      and is a CALENDAR window, not a row count.
                      Read-only: the reconcile ACTION is not part of this
                      slice.
                      Since #653 it also carries the ceiling actually
                      ENFORCED (an admin-set cap outranks the compose file),
                      what today has spent against it, what is left, and
                      whether the next review would be admitted.
  POST /api/admin/spend-cap      — admin: set that ceiling without a redeploy
                      (#653); null reverts to DAILY_SPEND_CAP_USD_CENTS. It
                      has no GET of its own — the cap is read off
                      /api/admin/spend beside the spend it bounds.
  GET  /api/review-cost-estimate — authenticated: what the NEXT review costs
                      (#653) — the expected figure with a low/high range, how
                      it was derived (`estimate_basis`), and the worst case it
                      reserves, and nothing else. Optional `playbook_id` and
                      `words` (the preflight word count) make it follow the
                      playbook's prompt and the document's size; without them
                      it is the policy constant. No instance-wide totals, no
                      cap, no model ids: it is the price of the caller's own
                      next action, which is why it is not admin-gated.
                      The settled cost of a review is not here: it rides the
                      owner's `GET /api/reviews/{id}` and History rows as
                      `actual_usd_cents`/`actual_cost_failed` (plus the
                      submit-time `estimated_usd_cents`), owner-or-admin only.
  GET  /api/review-duration-estimate — authenticated: how long a review of
                      this playbook has actually been taking (#71) — p50/p90
                      seconds and the sample's median word count, measured
                      from the last 50 finished reviews. Aggregates only; a
                      sample under five rows answers with nulls.
  GET  /api/admin/health         — admin: pipeline health (#252) — review
                      counts by status, stale in-flight (PENDING/RUNNING)
                      reviews with a bounded oldest-first sample, and
                      concurrency occupancy against PIPELINE_MAX_CONCURRENCY.
                      `?stale_after_seconds=N` is clamped. Distinct from the
                      public `/health` liveness probe above, which is
                      unchanged.
  GET  /api/admin/manual-review  — admin: the failures queue (#252/#37/#133)
                      — every failed (ERROR) review, newest first, with its
                      reason token, wait time and 24-hour-SLA state
                      (RUNBOOK.md -> "Failures queue: owner and SLA").
                      Filterable by `?reason=`, `?status_filter=` and
                      `?triage=`; an unrecognised filter value is a 400,
                      never silently ignored.
                      `counts` is computed over the unfiltered queue.
  GET  /api/admin/releases       — admin: release activity + the per-review
                      cost-outlier flag (#252) — recent release-bundle
                      activations/rollbacks with bundle content hashes, read
                      from the append-only audit trail, plus reviews whose
                      real ledgered cost is an outlier against the median of
                      a BOUNDED sample of the model-invocation ledger
                      (ARCHITECTURE.md -> "Security posture": a possible
                      injection or runaway signal). `?limit=N` is clamped.

  All four of the above are an explicit field projection, exactly like the
  diagnostics route: no document substance, rationale, S3 key, execution
  ARN, or key material is reachable through any of them, and each 403s a
  non-admin rather than returning a filtered 200 (they are instance-wide
  operational views with no "your own row" subset).

  POST /api/admin/playbooks
                      — admin: create a brand-new playbook_id AND its first
                        version, atomically (#485) — the only way, besides a
                        `playbooks/registry.json` entry baked into the
                        image, a new contract type can come to exist.
                        Multipart upload of an OPF `.opf.html` bundle or
                        bare `.opf.json` document (never a legacy v1 JSON,
                        which carries no identity to derive); the new
                        playbook_id is the document's own
                        `agreement_type.id` (opf_load.agreement_type_keys),
                        never operator free-text. Refused (409) if that
                        identity already matches a registered playbook
                        (opf_load.match_registry_playbook) or an
                        already-created DB playbook — either way, the
                        remedy is uploading a version onto that existing
                        playbook_id instead. Otherwise behaves exactly like
                        the versions-upload route below (same size cap,
                        hash computation, schema/hash/injection validation,
                        S3 writes, append-only version row).

  POST /api/admin/playbooks/{playbook_id}/versions/{version}/legal-approval
                      — admin: record legal approval of the EXACT
                        content_hash named in the body for a version — the
                        missing product path for Gate 7's step 2 (docs/
                        playbook-governance.md "Gate 7"). A deliberate,
                        audited operator act, never a side effect of
                        uploading or activating. Body: {"content_hash":
                        str}; a value that does not match the version's own
                        recorded content_hash is refused (409), never
                        silently recorded. An unknown version is 404.

  POST /api/admin/playbooks/{playbook_id}/versions/{version}/activate
                      — admin: activate a playbook release-bundle version,
                        Gate-7-enforced and wired to the resolver (#242).
                        Asserts content_hash == legal_approval.content_hash
                        before activating; on success writes
                        playbooks.active_release_bundle_hash so
                        reviews.resolve_active_release_bundle_hash actually
                        serves the newly activated bundle. A mismatch is
                        rejected with HTTP 409; an unknown version is 404.

  PATCH /api/admin/playbooks/{playbook_id}/versions/{version}/notes
                      — admin: set/replace the mutable `notes` string on a
                        playbook version (#411) — the ONE field that may
                        change after upload; content_hash/status stay
                        immutable. Body: {"notes": str}. Appends one
                        audit row (identifiers + notes_length, never the
                        note text) on change; surfaced read-only in
                        GET /api/playbooks (the active version's notes)
                        and in playbook_versions.list_playbook_version_trail.
                        An unknown version is 404.

  POST /api/admin/playbooks/{playbook_id}/pen-rules/validate
                      — admin: validate a candidate pen-rules /
                        posture-override document against a submitted OPF
                        (#432), reusing scripts/bind_bundle.py's fail-closed
                        validators. Returns one machine-readable error per
                        failure (unknown floor_ref, stale
                        parent_section_digest, non-monotonic version, colliding
                        floor_additions id). Read-only: validation only, no
                        persistence, no audit row — and zero runtime effect:
                        no live review consumes a v2 pen-rules/posture
                        *overrides* bundle (the document this route
                        validates), even though issue #479 made the pipeline
                        consume an activated OPF *document*. See
                        src.bundle_authoring.

  POST /api/admin/playbooks/{playbook_id}/versions
                      — admin: multipart upload of a new playbook version's
                        content (#430; parsing/validation/storage added by
                        #478). Rejected outright (413) over
                        `src.upload_validation.MAX_UPLOAD_SIZE_BYTES`, before
                        anything parses the body. The content hash is
                        computed server-side over the uploaded bytes and is
                        the value recorded; a client-supplied `content_hash`
                        form field, if present, is validated against it (400
                        on mismatch) but never trusted as the stored value.
                        The upload is detected (OPF `.opf.html` bundle / bare
                        OPF `.json` / legacy v1 `.json`), schema-validated,
                        agreement-type matched (OPF only), stub-basis
                        watermark checked (refused unless
                        `accept_stub_basis=true`), checked for a
                        `(playbook_id, version)` conflict (409, read BEFORE
                        either S3 write so a conflict can never orphan
                        bytes), then persisted to the uploads S3 bucket —
                        both at a content-addressed key and, for round-trip
                        retrievability, at a second key holding the ORIGINAL
                        uploaded bytes — BEFORE the version row is recorded.
                        Any failure (413/400/409) names the failing check;
                        nothing is written on any of them. New rows land
                        status="draft" (append-only — the version row is
                        itself the upload audit record).
                        Activation is the separate, Gate-7'd route above.

  GET /api/admin/playbooks/{playbook_id}/versions
                      — admin: the full version-upload trail for a playbook,
                        oldest first (#430) — playbook_id, version,
                        uploaded_by, uploaded_at, notes, content_hash,
                        artifact_kind, opf_content_hash, storage_key (#478,
                        each absent when not recorded), accepted_stub_basis
                        only, never document substance. Empty list for a
                        playbook with no uploads.

  GET /api/admin/playbooks/{playbook_id}/versions/{version}/download
                      — admin: generate a short-lived presigned S3 download URL
                        for a stored playbook version artifact. Scoped to
                        playbooks/{playbook_id}/, returns 410 if purged from S3,
                        appends one playbook_version_downloaded audit row.

  POST /api/admin/playbooks/{playbook_id}/versions/{version}/rollback
                      — admin: roll back to a previously-activated version
                        (#430, resolver wiring fixed by #462) — restores it
                        as active, demoting the current active version, and
                        appends one release_bundle_rollback audit row. On
                        success also writes playbooks.active_release_bundle_
                        hash to the restored content_hash, the same write
                        the activate route performs, so reviews.resolve_
                        active_release_bundle_hash actually serves the
                        rolled-back bundle. Does not re-run Gate 7 (docs/
                        playbook-governance.md "Gate 7 on rollback"). An
                        unknown version is 404; a target that has never
                        been successfully activated is 409.

  GET  /api/admin/playbooks/{playbook_id}/instructions
                      — admin: the current standing-instructions version for
                        a playbook plus its append-only history, newest
                        first, capped ~50 (issue #482, epic #481). An
                        unknown playbook_id is 404; a playbook with nothing
                        ever saved returns current=null and an empty
                        history.

  POST /api/admin/playbooks/{playbook_id}/instructions
                      — admin: save a new standing-instructions version
                        (#482). Body: {"text": str, "expected_current_
                        version": int | None}. Append-only — always creates
                        version N+1, never edits a prior version.
                        `expected_current_version` gives compare-and-set
                        semantics: a stale page (or a losing concurrent
                        save) gets HTTP 409 with the actual current version
                        in the body, never a silent overwrite. HTTP 400 for
                        text over 10,000 characters; 404 for an unknown
                        playbook_id. Appends one audit row (identifiers +
                        text length only, never the text itself).

  POST /api/corpus — admin: corpus ingestion (#197). Runs the real ingestion
                      pipeline (clause extraction, content-addressed
                      clause_ids, polarity separation, embeddings,
                      staging-index ingestion, manifest hashing) over
                      caller-supplied already-extracted paragraphs and
                      returns the resulting draft/failed staging snapshot.
                      Never activates the snapshot (issue #20's separate
                      admin action). Embeddings use the deterministic
                      hash-based stand-in (see src/corpus.py) until a real
                      Bedrock/Titan client is wired in (follow-up).

  POST /api/reviews                    — multipart .docx upload -> hostile-
                                          file gauntlet -> idempotent
                                          submission (issue #84, mounted by
                                          #186). See src/review_routes.py's
                                          module docstring for the full
                                          route table and rationale; that
                                          module was fully implemented and
                                          tested but deliberately not
                                          mounted here until #186 (this is
                                          the "no user-facing review flow"
                                          fix: #186 mounts the router).
  GET  /api/reviews                    — caller's own reviews; admin: all.
  GET  /api/reviews/{review_id}        — status + result payload.
  GET  /api/reviews/{review_id}/output — scoped presigned download.

Environment variables (set at container build time via Dockerfile ARG/ENV):
  VERSION        — application version (e.g. 0.1.0)
  COMMIT_SHA     — git commit SHA baked in by CI
  IMAGE_DIGEST   — immutable ECR image digest (e.g. sha256:…)

Environment variables (DynamoDB, consumed by src/users.py):
  USERS_TABLE        — users table name (PK: cognito_sub)
  AUDIT_TABLE        — audit table name (append-only)
  SYNC_STATUS_TABLE  — sync_status table name (PK: sync_type)

Environment variables (DynamoDB, consumed by src/demo_auth.py — issue #232):
  AUTH_SETTINGS_TABLE — auth-mode settings table name (PK: setting_id).
                         USERS_TABLE and AUDIT_TABLE above are shared with
                         src/users.py (same tables, no schema change).

Environment variables (DynamoDB/S3, consumed by src/retention.py):
  REVIEWS_TABLE              — reviews table name (PK: review_id)
  RETENTION_SETTINGS_TABLE   — retention_settings table name (PK: setting_id)
  UPLOADS_BUCKET             — uploads S3 bucket name
  OUTPUTS_BUCKET             — outputs S3 bucket name

Environment variables (DynamoDB, consumed by src/user_preferences.py — #523):
  USER_PREFERENCES_TABLE     — per-user preferences table (PK: cognito_sub).
                                Read and written ONLY for the caller's own
                                sub; there is no admin-over-others path.

These lists are documentation, not the check. `_lifespan` calls
`src.startup_checks.verify_required_env` (issue #655), which derives the
required set from the source at boot — every `os.environ[<name>]` under
`backend/src`, in this module and every other — and exits non-zero naming
every missing variable at once. A prose list here could drift; that pass
cannot. Names only ever reach the log, never values.

Security invariants:
  - /health is public and returns ONLY liveness status.  Build details must
    not leak on the unauthenticated path (threat model: information disclosure).
  - /version and /whoami require a verified Cognito Bearer token.
  - The JWT middleware independently re-verifies the email domain and the
    Google 'hd' claim against the configured ALLOWED_EMAIL_DOMAINS
    (two-layer hosted-domain enforcement, backend half — the frontend/Cognito
    edge is the first layer).
  - Every /api/* route additionally re-checks `users.status == active` on
    every request (src.users.require_active_user) — the DynamoDB users row
    is the authoritative, backend-side gate described in ARCHITECTURE.md ->
    "Security defaults", independent of the pre-token Lambda's edge check
    and independent of token TTL. A suspended/deprovisioned user is denied
    on their very next call.
  - CloudWatch must never log document content, rationales, or PII.
    uvicorn is started with --no-access-log to avoid logging request bodies.
"""

import contextlib  # noqa: I001
import hashlib
import logging
import os
import time
import uuid
from typing import Any

import boto3
from fastapi import (
    Body,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse

from src import config
from src import pipeline_runner
from src import purge_scheduler
from src import runner_recovery
from src import startup_checks
from src.admin_dashboard import (
    MANUAL_REVIEW_DEFAULT_LIMIT,
    RELEASE_ACTIVITY_DEFAULT_LIMIT,
    SPEND_LEDGER_DEFAULT_DAYS,
    STALE_IN_FLIGHT_SECONDS_DEFAULT,
    get_pipeline_health,
    get_release_activity,
    get_spend_ledger,
    list_manual_review_queue,
)
from src.audit_queries import AUDIT_QUERY_DEFAULT_LIMIT, run_audit_query
from src.auth import get_current_user
from src.authz import is_admin
from src.bundle_authoring import validate_pen_rules_document
from src.corpus import deterministic_embed, run_ingestion_request
from src.download import generate_presigned_playbook_download_url
from src.demo_auth import (
    DEMO_SESSION_COOKIE_NAME,
    add_user,
    change_own_password,
    change_own_password_and_reissue,
    clear_demo_session_cookie,
    client_ip_from_request,
    default_credentials_warning,
    enforce_default_credentials_rotation,
    enforce_session_version,
    get_auth_mode_settings,
    password_sign_in,
    remove_user,
    revoke_demo_session,
    set_auth_mode,
    set_demo_session_cookie,
)
from src.entity_roster import (
    get_entity_roster,
    set_entity_roster,
)
from src.model_settings import (
    clear_model_key,
    get_model_key_settings,
    get_model_selection_settings,
    set_daily_spend_cap_cents,
    set_model_key,
    set_model_selection,
)
from src.playbook_instructions import (
    PlaybookInstructionsConflictError,
    PlaybookInstructionsTooLargeError,
    get_current_instructions,
    list_instructions_history,
    save_instructions,
)
from src import playbook_upload as playbook_upload_module
from src.playbook_upload import (
    PlaybookUploadRejected,
    original_artifact_key,
    storage_key_for,
    validate_playbook_upload,
)
from src.playbook_versions import (
    PlaybookVersionApprovalMismatchError,
    PlaybookVersionConflictError,
    PlaybookVersionGate7MismatchError,
    PlaybookVersionNotFoundError,
    PlaybookVersionRollbackError,
    activate_release_bundle,
    MAX_NOTES_CHARS as MAX_PLAYBOOK_NOTES_CHARS,
    get_playbook_version_record,
    list_playbook_version_trail,
    record_legal_approval,
    record_playbook_version_download,
    record_playbook_version_upload,
    remove_playbook,
    rename_playbook,
    rollback_release_bundle,
    update_playbook_version_notes,
    version_already_recorded,
)
from src.review_routes import checksum_sha256_b64, router as review_router
from src import reviews as reviews_module
from src.reviews import (
    RECENT_FAILURES_DEFAULT_LIMIT,
    list_recent_failures,
    review_cost_estimate,
    review_duration_estimate,
)
from src.upload_validation import MAX_UPLOAD_SIZE_BYTES
from src.retention import (
    RETENTION_WINDOW_FOREVER,
    cancel_pending_reduction,
    confirm_pending_reduction,
    get_retention_settings,
    list_legal_holds,
    preview_purge_sweep,
    release_legal_hold,
    request_retention_change,
    set_legal_hold,
)
from src.user_preferences import get_preferences, save_preferences
from src.users import get_sync_status, list_users, require_active_user, update_user

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Application startup time — used to compute uptime_seconds in /version.
# ---------------------------------------------------------------------------
_START_TIME: float = time.monotonic()

#: QA 2026-10-31 item 13: returned (as `warning`) by the playbook-version upload
#: route for a legacy v1 document. A v1 upload is validated, hashed and stored,
#: but the runner executes the registry's file on disk, so the row resolves as
#: active only while its bytes equal that file's
#: (`reviews._v1_row_matches_registry_bytes`). Pointer text only, no document
#: content.
V1_UPLOAD_WARNING: str = (
    "A legacy v1 upload is recorded, but the uploaded copy is never what runs: "
    "reviews execute the playbook file shipped in this deployment's registry. A v1 "
    "version stays usable only if its bytes are identical to that file; otherwise "
    "reviews for this playbook are refused. Author changes in OPF 0.6."
)


# ---------------------------------------------------------------------------
# DynamoDB resource dependency — lazily constructed so import-time (e.g. unit
# tests that only exercise /health) never requires AWS credentials.
# ---------------------------------------------------------------------------


def get_dynamodb_resource() -> Any:
    return boto3.resource("dynamodb", **config.boto3_client_kwargs("dynamodb"))


def get_s3_client() -> Any:
    return boto3.client("s3", **config.boto3_client_kwargs("s3"))


def get_embed_fn() -> Any:
    """Embedding-function dependency for POST /api/corpus (issue #197).

    Defaults to `corpus.deterministic_embed` (the hash-based stand-in) so
    the pipeline is fully exercisable without a live Bedrock call. The real
    embedding client is a follow-up, injected the same way `AvClient` is
    injected into `upload_validation.run_upload_gauntlet` -- swap this
    dependency, not the call sites.
    """
    return deterministic_embed


def get_active_user_row(
    request: Request,
    current_user: dict[str, Any] = Depends(get_current_user),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> dict[str, Any]:
    """FastAPI dependency: re-verify `users.status == active` on every
    request (backend-side gate, independent of the edge/token layers), then
    (issue #586) refuse the request outright if the caller's OWN row still
    verifies against its shipped seed default password -- unless this
    request is one of the two rotation-flow routes
    (demo_auth.DEFAULT_CREDENTIALS_ENFORCEMENT_EXEMPT_PATHS) a caller needs
    to see and clear that warning. No-op for any row where
    `default_credentials_warning` is False (every SSO caller, and any
    password caller who has already rotated).

    A demo session token is also checked against the row's current token
    version (`demo_auth.enforce_session_version`), on the row just read: a
    token from before a password change, a sign-out, or a delete-and-recreate
    of the same username is refused with 401. Cognito tokens are untouched."""
    caller_row = require_active_user(current_user.get("sub", ""), dynamodb_resource)
    enforce_session_version(current_user, caller_row)
    enforce_default_credentials_rotation(caller_row, request.url.path)
    return caller_row


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Verify the environment, then start and stop the DTS retention purge
    cadence (issue #509).

    `verify_required_env` (issue #655) runs FIRST and outside the
    never-let-a-cadence-stop-the-API `except` below: every name any module in
    `backend/src` dereferences with `os.environ[...]` must be set, or the
    process exits non-zero here instead of starting and 500ing later on
    whichever endpoint happens to reach the missing name first. That is the
    #654 incident: the container came up fine with a configuration it could
    not serve, and the only symptom was a Review tab that looked like an
    unbuilt feature. See `src/startup_checks.py` for why the required set is
    derived from source rather than listed by hand.

    `verify_demo_token_secret` runs second, also at the top level: when
    AUTH_MODE wires password sign-in, an unset, short, placeholder or
    single-character DEMO_TOKEN_SECRET exits the boot (QA 2026-10-31, report
    #3) rather than signing sessions anyone could forge.

    `ensure_entity_roster_table` (issue #59, audit finding F9) runs next and
    for the same reason: the entity-roster table is provisioned ONCE here
    instead of by a `create_table` on every roster read, which is what
    `src/entity_roster.py` did until #59. On the Docker Compose target it
    creates the table if `deploy/dts/bootstrap.py` did not; on the AWS target
    the table is CDK-managed and a missing one exits by name rather than
    being conjured at runtime without a CMK or a removal policy.

    The sweep itself has been correct since #454, but on the Docker Compose
    target nothing invoked it — `preview_purge_sweep` was the only thing this
    module imported, so an operator saw a healthy preview while uploaded
    contracts and outputs accumulated forever.

    `start_purge_scheduler` returns None on the AWS target, where the Lambda
    owns the cadence and starting a second one would double-sweep the same
    rows. That None is the ordinary outcome there, not a failure.

    `runner_recovery.recover_orphaned_reviews` (issue #62) runs next, and
    only on the Docker Compose target. A review runs there on an in-process
    thread pool, so every redeploy killed whatever was mid-flight with the
    row still RUNNING: History showed a review that never ended, the
    worst-case spend reservation was never settled, and the health endpoint
    counted it as in-flight forever. The AWS target has
    `infra/lambda/orphan_reconciler` for the equivalent condition and is
    excluded here — a live Step Functions execution must be asked about, not
    assumed dead because a container restarted.

    The target test is `config.deploy_target()`, which is the not-AWS half of
    `purge_scheduler.scheduler_enabled()` — deliberately that half and not
    the whole predicate: `PURGE_SWEEP_ENABLED=0` turns the retention cadence
    off, and an operator who does that has not asked for orphaned reviews to
    stay RUNNING forever.

    Building the clients here rather than taking the FastAPI dependencies is
    deliberate: this runs outside any request, and the scheduler holds them for
    the process's life.

    The `finally` is the other half of #62, for the restart this process is
    itself about to be on the wrong side of: the runner pool is shut down
    without waiting and without letting queued work start, and every review
    it was still holding gets a cancel intent recorded, so the model client's
    cancel checkpoints stop spending during the container's grace period.
    Both are no-ops on the AWS target, where the in-process runner singleton
    is never built.
    """
    startup_checks.verify_required_env()
    startup_checks.verify_demo_token_secret()
    startup_checks.ensure_entity_roster_table(get_dynamodb_resource())
    process_started_at = int(time.time())
    if config.deploy_target() == "dts":
        try:
            runner_recovery.recover_orphaned_reviews(
                get_dynamodb_resource(), process_started_at=process_started_at
            )
        except Exception:  # noqa: BLE001 - never let recovery stop the API booting
            logger.warning("RUNNER_RECOVERY: orphaned-review recovery could not run; API continues")
    handle = None
    try:
        handle = purge_scheduler.start_purge_scheduler(
            s3_client=get_s3_client(),
            dynamodb_resource=get_dynamodb_resource(),
        )
    except Exception:  # noqa: BLE001 - never let a cadence stop the API booting
        logger.warning("PURGE_SWEEP: cadence could not be started; API continues")
    try:
        yield
    finally:
        if handle is not None:
            handle.stop()
        _stop_inprocess_runner()


def _stop_inprocess_runner() -> None:
    """Shutdown half of issue #62: drop the runner pool and tell every review
    it was still holding to stop.

    Ordered ids-first: `shutdown(cancel_futures=True)` drops queued work, and
    a queued review that never ran has a row this process must still speak
    for. Each step is guarded on its own — a failure to record one intent
    must not skip the rest, and nothing here may turn a shutdown into a
    traceback. Every one of these reviews is recovered at the next boot by
    `runner_recovery`; the cancel intent is what stops spend in the meantime.
    """
    try:
        in_flight = pipeline_runner.in_flight_review_ids()
        pipeline_runner.shutdown_inprocess_runner()
    except Exception:  # noqa: BLE001 - a shutdown must not raise
        logger.warning("RUNNER_SHUTDOWN: could not stop the in-process runner pool")
        return
    for review_id in in_flight:
        try:
            reviews_module.record_cancel_intent(review_id, get_dynamodb_resource())
        except Exception:  # noqa: BLE001 - one failed stamp must not skip the rest
            logger.warning(
                "RUNNER_SHUTDOWN: could not record a cancel intent for an in-flight review"
            )


app = FastAPI(
    lifespan=_lifespan,
    title="ContractToaster Review API",
    description="Contract review tool API — App Runner backend (issue #55).",
    version=os.environ.get("VERSION", "dev"),
    # Disable the default /docs and /redoc on the public path in prod;
    # callers should use /openapi.json only when authenticated.
    # (Phase 0: left enabled for development convenience.)
)

# Review API (issue #84's handlers; mounted here per issue #186 — the
# "no user-facing review flow exists" fix). See src/review_routes.py's
# module docstring for the route table and the auth/idempotency/audit
# contract each route implements.
app.include_router(review_router)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.get("/health", include_in_schema=True)
async def health() -> JSONResponse:
    """Public liveness probe.

    Returns {"status": "ok"} and nothing else.  Build details must not appear
    on the public liveness path (information disclosure risk).
    """
    return JSONResponse(content={"status": "ok"})


@app.get("/version", include_in_schema=True)
async def version(
    _current_user: dict[str, Any] = Depends(get_current_user),  # noqa: B008
) -> JSONResponse:
    """Allowlisted (authenticated) version endpoint.

    Returns version, commit SHA, image digest, and uptime_seconds.
    Requires a valid Cognito JWT with an email/hd claim in ALLOWED_EMAIL_DOMAINS.

    Promotion of a new signed digest updates the running service; the
    authenticated /version shows the new commit SHA after a deliberate
    promotion (not on raw push to main).
    """
    uptime = time.monotonic() - _START_TIME
    return JSONResponse(
        content={
            "version": os.environ.get("VERSION", "dev"),
            "commit": os.environ.get("COMMIT_SHA", "unknown"),
            "image_digest": os.environ.get("IMAGE_DIGEST", "unknown"),
            "uptime_seconds": round(uptime, 2),
        }
    )


@app.get("/whoami", include_in_schema=False)
async def whoami(
    current_user: dict[str, Any] = Depends(get_current_user),  # noqa: B008
) -> JSONResponse:
    """Authenticated echo endpoint — proves JWT verification end-to-end.

    Returns a safe subset of the verified Cognito claims: sub, email, and
    token_use.  The full claims dict is not returned to avoid leaking
    internal claim names to callers.

    Per issue #55 AC: "A /whoami (or equivalent) authenticated echo endpoint
    proves it end-to-end."

    Issue #588: NOT advertised in the OpenAPI schema (`include_in_schema=
    False`). The deployed reverse proxy (`deploy/dts/nginx.conf`) only
    forwards `/api/`, `/version`, `/health`, and `/openapi.json` to this
    backend; any other path a real browser requests -- including this one
    -- falls through to nginx's own SPA-fallback `location /` block and
    gets back `index.html`, not this handler. The route stays mounted (it
    has a real caller: tests/test_demo_auth_232.py exercises it as a
    cookie-auth round-trip proxy, and it is the local/Docker-Compose
    demo-auth path's echo -- see that test's docstring for why /api/me
    doesn't substitute for it there) and still works for any caller that
    reaches the API origin directly; it is only removed from the
    *published* contract so the schema stops promising a path the
    primary (browser-facing) origin cannot actually deliver.
    """
    return JSONResponse(
        content={
            "sub": current_user.get("sub", ""),
            "email": current_user.get("email", ""),
            "token_use": current_user.get("token_use", ""),
        }
    )


@app.get("/api/me", include_in_schema=True)
async def get_me(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
) -> JSONResponse:
    """Authenticated capability route (issue #235): resolved role for
    pre-render admin-UI gating.

    Every existing endpoint that would reveal `is_admin` already 403s a
    non-admin caller, so the SPA had no route to call to learn "am I an
    admin?" before rendering (see #234). This route fixes that: it always
    returns 200 for any active user and never 403s a legitimate non-admin.

    `is_admin` is derived from the caller's DynamoDB `users` row (already
    fetched by `get_active_user_row` -> `require_active_user`) via
    `src.authz.is_admin` — never a JWT/Cognito claim (ARCHITECTURE.md ->
    "Group-naming misnomer"). No secrets or tokens are included.

    `cognito_sub` (issue #473) is the caller's own primary key, already
    known to them (it is the identity behind their own session) — it lets
    the Users & access UI recognize "this row is me" client-side to
    proactively disable/hide self-targeting actions the server would
    refuse, without trusting any client-side claim of *privilege*.

    `username` (issue #468) is present for a password-type row (`None` for
    an SSO row, which has no `username` attribute) — the password-mode SPA
    uses this to restore "Signed in as <username>" from the httpOnly
    session cookie on page load/reload, without ever holding a token to
    decode client-side.

    `default_credentials_warning` (issue #469) is true when the caller is
    STILL signed in with a shipped seed default (admin/admin, user/user) --
    always false for an SSO row. Restoring this on every /api/me call (not
    just the login response) is what makes the banner persist across a
    reload and clear the instant the password is rotated (demo_auth.
    change_own_password rewrites password_hash, so the very next check
    against the seed default stops matching).
    """
    return JSONResponse(
        content={
            "is_admin": is_admin(caller_row),
            "cognito_sub": caller_row.get("cognito_sub", ""),
            "username": caller_row.get("username"),
            "default_credentials_warning": default_credentials_warning(caller_row),
        }
    )


@app.post("/api/me/password", include_in_schema=True)
async def post_me_password(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Authenticated: change the CALLER'S OWN password (issue #469).

    Body: {"current_password": str, "new_password": str}. Only valid for a
    username/password-type row -- an SSO row has no password to change
    (HTTP 400). Raises HTTP 401 if current_password does not match the
    stored hash, 400 if new_password is under demo_auth.MIN_PASSWORD_LENGTH
    characters. On success the row's password_hash is rotated (so the OLD
    password stops working on the caller's next login) and one
    `password_changed` audit row is appended -- identifiers only, never a
    plaintext password or the hash itself.

    Every session issued before the change ends (the row's token version
    moves with the hash). On a deployment that wires password sign-in the
    response carries a fresh session cookie, so the caller who changed the
    password stays signed in while every other session does not.
    """
    current_password = body.get("current_password", "")
    new_password = body.get("new_password", "")
    if config.auth_mode() in ("password", "both"):
        result, token = change_own_password_and_reissue(
            current_password, new_password, caller_row, dynamodb_resource
        )
        response = JSONResponse(content=result)
        set_demo_session_cookie(response, token)
        return response
    result = change_own_password(current_password, new_password, caller_row, dynamodb_resource)
    return JSONResponse(content=result)


@app.get("/api/me/preferences", include_in_schema=True)
async def get_me_preferences(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Authenticated: the CALLER'S OWN preferences (issue #523, epic #519 F).

    There is deliberately no `/api/users/{sub}/preferences` counterpart and
    no admin variant of this route: epic #519 decision 3 makes the notes-mode
    preference per-user with no admin override in either direction, so the
    only subject this route can ever address is the caller's own
    (`src.user_preferences` derives the key from `caller_row`, never from
    input). Always 200 for an active user — an untouched preference reads
    back as its documented default rather than a 404.
    """
    return JSONResponse(content=get_preferences(caller_row, dynamodb_resource))


@app.put("/api/me/preferences", include_in_schema=True)
async def put_me_preferences(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Authenticated: change the CALLER'S OWN preferences (issue #523).

    Body: {"preferences": {"<known key>": <value>, ...}} — a partial update;
    unmentioned keys keep whatever the row already holds. HTTP 400 for an
    unknown preference key or a value its spec rejects (including a
    `notes_mode` of `internal`/`both` while the #572 kill switch is off),
    403 for a body naming another user's `cognito_sub`. Returns the same
    shape the GET returns.
    """
    return JSONResponse(content=save_preferences(body, caller_row, dynamodb_resource))


@app.get("/api/users", include_in_schema=True)
async def get_users(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the allowlist view (issue #92).

    Lists every `users` row — active, suspended, and deprovisioned —
    including JIT-created rows, so an admin can see group-sync status and
    take a lifecycle action. Raises HTTP 403 for a non-admin caller.
    """
    users = list_users(caller_row, dynamodb_resource)
    return JSONResponse(content={"users": users})


@app.post("/api/users", include_in_schema=True)
async def post_users(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: add a user, either type (issue #232).

    Body (SSO): {"user_type": "sso", "email": str, "is_admin": bool=False}
    Body (password): {"user_type": "password", "username": str,
                       "password": str, "is_admin": bool=False}
    Raises HTTP 403 for a non-admin caller, 400 for a missing field or
    unknown user_type, 409 if the target already exists.
    """
    created = add_user(body, caller_row, dynamodb_resource)
    return JSONResponse(content=created)


@app.get("/api/users/sync-status", include_in_schema=True)
async def get_users_sync_status(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: Workspace/SSO deprovisioning sync-job visibility (issue #92).

    Read-only surface of the last sync run's outcome (last run, changes
    made, fail-closed state). Raises HTTP 403 for a non-admin caller.

    Registered before the /api/users/{sub} path parameter route so
    "sync-status" is never captured as a `sub` value.
    """
    sync_status = get_sync_status(caller_row, dynamodb_resource)
    return JSONResponse(content=sync_status)


@app.patch("/api/users/{sub}", include_in_schema=True)
async def patch_user(
    sub: str = Path(...),
    updates: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: set admin flag and/or lifecycle status for a user (issue #92).

    Body may contain `is_admin` (bool) and/or `status`
    (active|suspended|deprovisioned). Every mutation is audited. Raises
    HTTP 403 for a non-admin caller, 400 for an invalid payload, 404 if the
    target user does not exist, and 409 if the update would strip admin
    access (suspend, deprovision, or revoke-admin) from the LAST active
    admin, self-targeting or not.
    """
    updated = update_user(sub, updates, caller_row, dynamodb_resource)
    return JSONResponse(content=updated)


@app.delete("/api/users/{sub}", include_in_schema=True)
async def delete_user_route(
    sub: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: remove a user, either SSO or username/password (issue #232).

    Raises HTTP 403 for a non-admin caller, 404 if the target does not
    exist, 409 if an admin targets their own row.
    """
    result = remove_user(sub, caller_row, dynamodb_resource)
    return JSONResponse(content=result)


@app.get("/api/admin/auth-mode", include_in_schema=True)
async def get_admin_auth_mode(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the demo auth-mode setting — sso/password/both, stored+served
    (issue #232). Raises HTTP 403 for a non-admin caller."""
    settings = get_auth_mode_settings(caller_row, dynamodb_resource)
    return JSONResponse(content=settings)


@app.post("/api/admin/auth-mode", include_in_schema=True)
async def post_admin_auth_mode(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: set the demo auth-mode setting (issue #232).

    Body: {"auth_mode": "sso" | "password" | "both"}. Raises HTTP 403 for a
    non-admin caller, 400 for an invalid mode value.
    """
    result = set_auth_mode(body["auth_mode"], caller_row, dynamodb_resource)
    return JSONResponse(content=result)


@app.get("/api/admin/model-key", include_in_schema=True)
async def get_admin_model_key(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: status of the instance-wide model-provider (OpenRouter) API key.

    Returns whether a key is loaded, which source it came from (admin-set row
    or the OPENROUTER_API_KEY env var), when the stored one was last set and
    by whom, and a non-reversible `key_fingerprint` (issue #651) — never the
    key itself, and never any substring of it (src/model_settings.py is
    write-only by design). Raises HTTP 403 for a non-admin caller.
    """
    settings = get_model_key_settings(caller_row, dynamodb_resource)
    return JSONResponse(content=settings)


@app.post("/api/admin/model-key", include_in_schema=True)
async def post_admin_model_key(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: set the instance-wide model-provider (OpenRouter) API key.

    Body: {"api_key": str}. Overrides OPENROUTER_API_KEY for every subsequent
    review. Set-new only: there is no route that reads a stored key back, so
    a rotation replaces the value rather than editing it. Raises HTTP 403 for
    a non-admin caller, 400 for a key that is empty, too short, contains
    whitespace or does not carry OpenRouter's key prefix, or on a deployment
    with no admin-managed key store (the AWS/Bedrock target).
    """
    result = set_model_key(body.get("api_key", ""), caller_row, dynamodb_resource)
    return JSONResponse(content=result)


@app.delete("/api/admin/model-key", include_in_schema=True)
async def delete_admin_model_key(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: clear the admin-set model-provider API key, reverting to
    OPENROUTER_API_KEY. Idempotent. Raises HTTP 403 for a non-admin caller.
    """
    result = clear_model_key(caller_row, dynamodb_resource)
    return JSONResponse(content=result)


@app.get("/api/admin/model-selection", include_in_schema=True)
async def get_admin_model_selection(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: which models reviews run on, and which ones may be chosen
    (issue #445).

    Returns the selectable catalogue from model-policy/openrouter.json (ids,
    tier labels, notes, per-million rates) plus the stored and effective
    primary/critic ids. A SIBLING of /api/admin/model-key rather than an
    extension of it, so the key route's write-only response shape is
    untouched — nothing here reads or returns key material. Raises HTTP 403
    for a non-admin caller.
    """
    settings = get_model_selection_settings(caller_row, dynamodb_resource)
    return JSONResponse(content=settings)


@app.post("/api/admin/model-selection", include_in_schema=True)
async def post_admin_model_selection(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: set the instance-wide primary/critic model choice (issue #445).

    Body: {"primary_model_id": str|null, "critic_model_id": str|null} — each
    must be on model-policy/openrouter.json's `selectable` allowlist, or
    ""/null to revert that role to the policy default. Takes effect on the
    next review, no redeploy. Raises HTTP 403 for a non-admin caller, 400 for
    an unlisted model or on a deployment with no settings store.
    """
    result = set_model_selection(
        body.get("primary_model_id"),
        body.get("critic_model_id"),
        caller_row,
        dynamodb_resource,
    )
    return JSONResponse(content=result)


@app.post("/api/admin/spend-cap", include_in_schema=True)
async def post_admin_spend_cap(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: set the instance-wide daily spend ceiling (issue #653).

    Body: {"daily_cap_usd_cents": int|null} — null reverts to the deployment's
    own `DAILY_SPEND_CAP_USD_CENTS`. Takes effect on the next reservation, no
    redeploy. Lowering it below what today has already committed is allowed and
    means the next submission is refused; it never claws back spend already
    made. Raises HTTP 403 for a non-admin caller, 400 for a non-integer or
    out-of-range value or on a deployment with no settings store.
    """
    result = set_daily_spend_cap_cents(
        body.get("daily_cap_usd_cents"), caller_row, dynamodb_resource
    )
    return JSONResponse(content=result)


@app.get("/api/review-cost-estimate", include_in_schema=True)
async def get_review_cost_estimate(
    playbook_id: str | None = Query(None, min_length=1, max_length=256),
    words: int | None = Query(None, ge=0, le=10_000_000),
    _caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
    s3_client: Any = Depends(get_s3_client),  # noqa: B008
) -> JSONResponse:
    """Authenticated: what the next review will cost (issue #653, epic #649).

    Any active user, not just an admin: this is the price of the thing the
    reviewer is about to do, and it is the one spend fact they need BEFORE
    pressing the button. It carries no instance-wide totals, no cap and no
    model ids — those stay on the admin-only /api/admin/spend, per
    `admin_dashboard`'s "instance-wide operational view" boundary.

    `playbook_id` and `words` (the caller's OWN preflight word count, the
    same inputs `/api/review-duration-estimate` takes) make the figure follow
    the playbook's prompt and the document's size. Either missing -- or a
    playbook whose prompt cannot be derived -- gives the policy constant, so a
    caller that sends neither gets exactly what this route returned before.

    Returns the expected cost with its low/high range and basis, and the
    worst case the submission reserves; see `reviews.review_cost_estimate`
    for why both, and for the allowlist that keeps a figure added to the admin
    ledger from arriving here by accident.
    """
    basis = (
        pipeline_runner.review_prompt_basis(playbook_id, dynamodb_resource, s3_client)
        if playbook_id and words
        else None
    )
    return JSONResponse(
        content=review_cost_estimate(
            dynamodb_resource, playbook_id=playbook_id or "", words=words, basis=basis
        )
    )


@app.get("/api/review-duration-estimate", include_in_schema=True)
async def get_review_duration_estimate(
    playbook_id: str = Query(..., min_length=1, max_length=256),
    words: int | None = Query(None, ge=0, le=10_000_000),
    _caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Authenticated: how long a review of `playbook_id` has actually been
    taking on this deployment (issue #71, 2026-09-05 diagnostic G12).

    Any active user, on the same reasoning as `/api/review-cost-estimate`
    beside it: this is a fact about the thing the reviewer is about to do,
    and the projection is an allowlist of four aggregates
    (`reviews.REVIEW_DURATION_ESTIMATE_FIELDS`) over at least five finished
    reviews -- no review id, no owner, no filename, nothing document-derived.

    `words` is the caller's OWN preflight word count (issue #491). It is
    validated here so a malformed value is a 422 rather than something the
    client silently mis-scales with, but it deliberately does not change the
    response: `median_words` is returned instead, and the caller scales the
    percentiles by `words / median_words` itself. Keeping the arithmetic on
    the caller's side is what lets the answer be identical for every reviewer
    of a playbook -- the word count belongs to one document, the sample does
    not.
    """
    return JSONResponse(content=review_duration_estimate(playbook_id, dynamodb_resource))


@app.get("/api/admin/entity-roster", include_in_schema=True)
async def get_admin_entity_roster(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the deployment's roster of OUR OWN legal entity names (issue
    #678).

    Returns the stored names, whether this deployment has a roster store at
    all, and when/by whom it was last set. The roster is organisation-scoped
    configuration — every playbook is reviewed against the same one — and at
    review time it is unioned with the governing playbook's own
    `perspective.party` into a single flat recognition set. Raises HTTP 403
    for a non-admin caller.
    """
    return JSONResponse(content=get_entity_roster(caller_row, dynamodb_resource))


@app.put("/api/admin/entity-roster", include_in_schema=True)
async def put_admin_entity_roster(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: replace the roster of our own legal entity names (issue #678).

    Body: {"entities": [str, ...]} — a whole-list replace, taking effect on
    the next review with no redeploy. An empty list clears the roster and
    reviews fall back to the playbook's own `perspective.party` alone.
    Raises HTTP 403 for a non-admin caller, 400 for a malformed list (a
    non-string entry, an over-long name, a name carrying a control
    character, or too many names) or on a deployment with no roster store.
    """
    result = set_entity_roster(body.get("entities"), caller_row, dynamodb_resource)
    return JSONResponse(content=result)


@app.post("/api/auth/login", include_in_schema=True)
async def post_auth_login(
    request: Request,
    body: dict[str, Any] = Body(...),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Unauthenticated: username/password sign-in for the demo auth feature
    (issue #232), gated by the stored auth-mode setting. This is deliberately
    NOT behind get_active_user_row/get_current_user — a caller attempting to
    log in does not yet hold a Cognito bearer token. The existing Cognito
    hosted-UI SSO flow is unaffected by this route.

    Body: {"username": str, "password": str}. On success returns the user
    summary and sets a short-lived, httpOnly/Secure/SameSite=Strict session
    cookie (issue #468) that get_current_user verifies on subsequent
    /api/* requests in `password`/`both` mode — the token itself is never
    present in the response body, so it is never reachable from page JS
    (see demo_auth.py's session-cookie posture comment). Raises HTTP 403 if
    the stored mode does not permit password sign-in, 429 if this (username,
    source-IP) is currently throttled/locked out from repeated failures
    (issue #469 — see demo_auth.py's login-throttle comment), 401 for an
    unknown user or wrong password, 403 if the matched row's lifecycle
    status is not active.
    """
    result, token = password_sign_in(
        body["username"],
        body["password"],
        dynamodb_resource,
        client_ip=client_ip_from_request(request),
    )
    response = JSONResponse(content=result)
    set_demo_session_cookie(response, token)
    return response


@app.post("/api/auth/logout", include_in_schema=True)
async def post_auth_logout(
    request: Request,
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Unauthenticated: clears the password-mode session cookie (issue
    #468). Safe to call with no session present (e.g. double sign-out, an
    already-expired cookie) — always 200. Cognito/Amplify sign-out is a
    separate client-side flow (Authenticator's own signOut) and is
    unaffected by this route.

    When the request carries a demo session that still verifies and is
    current, the user's token version is incremented, so that token -- and
    every other session of the same user -- stops working server-side
    rather than only leaving this browser's cookie jar
    (`demo_auth.revoke_demo_session`). A stale or invalid token changes
    nothing."""
    token = request.cookies.get(DEMO_SESSION_COOKIE_NAME)
    if not token:
        scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            token = credentials.strip() or None
    revoke_demo_session(token, dynamodb_resource)
    response = JSONResponse(content={"signed_out": True})
    clear_demo_session_cookie(response)
    return response


@app.get("/api/admin/retention", include_in_schema=True)
async def get_admin_retention(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: retention settings — the retention slider's current state and
    any in-flight pending retroactive reduction (issue #94). Raises HTTP 403
    for a non-admin caller."""
    settings = get_retention_settings(caller_row, dynamodb_resource)
    return JSONResponse(content=settings)


@app.post("/api/admin/retention", include_in_schema=True)
async def post_admin_retention(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: request a retention-window change (issue #94).

    Body: {"retention_window_days": int | "forever", "reason": str}
    Forward-looking changes apply immediately, single-admin. A retroactive
    reduction never applies from this request (W6.7): it is parked as a
    pending record (`reason` required) that a DIFFERENT admin confirms via
    POST /api/admin/retention/pending/{pending_id}/confirm, any admin
    cancels, or the purge sweep applies after 72 hours. Raises HTTP 403 for
    a non-admin caller, 400 for a window outside [0, 1095] days and not the
    `"forever"` sentinel (issue #34), for a reduction without a reason, or
    for a body still carrying the retired `second_admin_confirmation`
    field; 409 when a reduction is already pending.
    """
    if body.get("second_admin_confirmation") is not None:
        # The free-text "second admin" was self-attested (QA report #7).
        # Refused rather than ignored, so an old client cannot believe it
        # dual-controlled anything.
        raise HTTPException(
            status_code=400,
            detail=(
                "second_admin_confirmation is no longer accepted. A reduction is "
                "confirmed by a different admin from the pending-reductions list."
            ),
        )
    raw_window = body["retention_window_days"]
    # "forever" must pass through untouched -- int() on it raises ValueError
    # before request_retention_change's own validation ever runs.
    window_days = raw_window if raw_window == RETENTION_WINDOW_FOREVER else int(raw_window)
    result = request_retention_change(
        window_days,
        caller_row,
        dynamodb_resource,
        reason=body.get("reason", ""),
    )
    return JSONResponse(content=result)


@app.post("/api/admin/retention/pending/{pending_id}/confirm", include_in_schema=True)
async def post_admin_retention_pending_confirm(
    pending_id: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: confirm a parked retention reduction (W6.7). The confirmer is
    the authenticated caller -- an admin (strict `is_admin is True`) who is
    not the requester. Raises HTTP 403 for a non-admin or for the requester,
    404 for an unknown or no-longer-pending id."""
    result = confirm_pending_reduction(pending_id, caller_row, dynamodb_resource)
    return JSONResponse(content=result)


@app.post("/api/admin/retention/pending/{pending_id}/cancel", include_in_schema=True)
async def post_admin_retention_pending_cancel(
    pending_id: str = Path(...),
    body: dict[str, Any] | None = Body(None),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: withdraw a parked retention reduction (W6.7). Body:
    {"reason": str} (optional). Any admin may cancel, including the
    requester. Raises HTTP 403 for a non-admin, 404 for an unknown or
    no-longer-pending id."""
    result = cancel_pending_reduction(
        pending_id, caller_row, dynamodb_resource, reason=(body or {}).get("reason", "")
    )
    return JSONResponse(content=result)


@app.post("/api/admin/retention/preview", include_in_schema=True)
async def post_admin_retention_preview(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: pre-sweep purge preview — "this change will purge N objects"
    (issue #94). Body: {"proposed_window_days": int}. Raises HTTP 403 for a
    non-admin caller.

    Registered before /api/admin/retention/holds/{review_id} is irrelevant
    here (different sub-path, "preview" vs "holds"), but kept adjacent to
    the settings routes above for readability.
    """
    preview = preview_purge_sweep(int(body["proposed_window_days"]), caller_row, dynamodb_resource)
    return JSONResponse(content=preview)


@app.get("/api/admin/retention/holds", include_in_schema=True)
async def get_admin_retention_holds(
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the legal-hold list view (issue #94). Raises HTTP 403 for a
    non-admin caller.

    Registered before /api/admin/retention/holds/{review_id} so "holds"
    (the list) is never captured as a review_id path parameter.
    """
    holds = list_legal_holds(caller_row, dynamodb_resource)
    return JSONResponse(content={"holds": holds})


@app.post("/api/admin/retention/holds/{review_id}", include_in_schema=True)
async def post_admin_retention_hold(
    review_id: str = Path(...),
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
    s3_client: Any = Depends(get_s3_client),  # noqa: B008
) -> JSONResponse:
    """Admin: place a legal hold on a review, mirrored to the storage layer
    (issue #94 / #61). Body: {"reason": str}. Raises HTTP 403 for a
    non-admin caller, 400 for an empty reason, 404 for an unknown review."""
    result = set_legal_hold(
        review_id, body.get("reason", ""), caller_row, dynamodb_resource, s3_client
    )
    return JSONResponse(content=result)


@app.delete("/api/admin/retention/holds/{review_id}", include_in_schema=True)
async def delete_admin_retention_hold(
    review_id: str = Path(...),
    body: dict[str, Any] | None = Body(None),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
    s3_client: Any = Depends(get_s3_client),  # noqa: B008
) -> JSONResponse:
    """Admin: release a legal hold on a review, mirrored to the storage
    layer (issue #94 / #61). Body: {"reason": str} -- required (W6.5), and
    recorded on the row and in the audit row. Raises HTTP 403 for a
    non-admin caller, 400 for a missing or blank reason, 404 for an unknown
    review, 409 when the review is not held, 503 when storage or the audit
    trail refused (nothing is changed)."""
    reason = (body or {}).get("reason", "")
    if not isinstance(reason, str):
        reason = ""
    result = release_legal_hold(review_id, reason, caller_row, dynamodb_resource, s3_client)
    return JSONResponse(content=result)


@app.get("/api/admin/diagnostics/recent-failures", include_in_schema=True)
async def get_admin_diagnostics_recent_failures(
    limit: int = RECENT_FAILURES_DEFAULT_LIMIT,
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: why recent reviews failed (issue #443).

    Returns a BOUNDED list of recent non-OK terminal reviews, newest first,
    each carrying only `review_id`, `created_at`, `failing_stage`, the #442
    `reason` token, and the terminal `status`. `limit` is clamped into
    [1, `reviews.RECENT_FAILURES_MAX_LIMIT`], so no request can turn this
    into a full-table dump.

    This is NOT a log viewer, and deliberately so: no stack trace, exception
    message, prompt or document substance, key material, or raw endpoint is
    reachable through it. The response is projected through
    `reviews._RECENT_FAILURE_FIELDS`; see `reviews.list_recent_failures`.

    Raises HTTP 403 for a non-admin caller.
    """
    failures = list_recent_failures(caller_row, dynamodb_resource, limit=limit)
    return JSONResponse(content={"failures": failures})


@app.get("/api/admin/spend", include_in_schema=True)
async def get_admin_spend(
    days: int = SPEND_LEDGER_DEFAULT_DAYS,
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the spend ledger + reconcile view (issue #252).

    Today's reserved/settled totals against the configured daily ceiling,
    plus a bounded trailing window of the same, over the `daily_spend`
    counter rows #61/#59 already maintain. Idempotent and read-only: the
    abandoned-reservation reconcile ACTION is deliberately not part of this
    slice (issue #252 Scope: "All read-only"), so this surfaces the
    condition — `outstanding_reservation_usd_cents` — without acting on it.
    `days` is clamped into [1, admin_dashboard.SPEND_LEDGER_MAX_DAYS] and is
    a CALENDAR window — the last N UTC days ending today, not the N most
    recent rows, which are different windows on a deployment that has been
    idle (a daily-spend row exists only for a day that had spend).

    Raises HTTP 403 for a non-admin caller.
    """
    ledger = get_spend_ledger(caller_row, dynamodb_resource, days=days)
    return JSONResponse(content=ledger)


@app.get("/api/admin/health", include_in_schema=True)
async def get_admin_pipeline_health(
    stale_after_seconds: int = STALE_IN_FLIGHT_SECONDS_DEFAULT,
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the pipeline-health summary (issue #252).

    Review counts by status, stale in-flight (PENDING/RUNNING) reviews with a
    bounded oldest-first sample, and concurrency occupancy against
    PIPELINE_MAX_CONCURRENCY. UNRELATED to the public `GET /health` liveness
    probe above, which is unchanged and still leaks no build or operational
    detail. Every row is an explicit field projection (see
    admin_dashboard._STALE_REVIEW_FIELDS) — no document substance, no S3 key.

    Raises HTTP 403 for a non-admin caller.
    """
    health = get_pipeline_health(
        caller_row, dynamodb_resource, stale_after_seconds=stale_after_seconds
    )
    return JSONResponse(content=health)


@app.get("/api/admin/manual-review", include_in_schema=True)
async def get_admin_manual_review_queue(
    status_filter: str | None = None,
    triage: str | None = None,
    reason: str | None = None,
    limit: int = MANUAL_REVIEW_DEFAULT_LIMIT,
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the failures queue, filterable (issues #252 / #37 / #133).

    Every failed review (`ERROR`; a legacy pre-#133 manual-review row is
    reported as `ERROR` too), newest first, with its reason token, how long
    it has waited and whether it has passed the 24-hour SLA (RUNBOOK.md ->
    "Failures queue: owner and SLA"). `reason` selects one reason token (or
    "all"); `status_filter` accepts only "ERROR"/"all", so a caller still
    asking for a retired status is refused; `triage` selects
    pending/triaged/none against
    `disposition.legal_triage_status`. `counts` is computed over the
    UNFILTERED queue, so it is the tile figure regardless of the filter.
    `limit` is clamped into [1, admin_dashboard.MANUAL_REVIEW_MAX_LIMIT].

    Raises HTTP 403 for a non-admin caller, 400 for an unrecognised filter
    value (never a silently-ignored parameter).
    """
    queue = list_manual_review_queue(
        caller_row,
        dynamodb_resource,
        status_filter=status_filter,
        triage=triage,
        limit=limit,
        reason=reason,
    )
    return JSONResponse(content=queue)


@app.get("/api/admin/releases", include_in_schema=True)
async def get_admin_releases(
    limit: int = RELEASE_ACTIVITY_DEFAULT_LIMIT,
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: release activity + the per-review cost-outlier flag (#252).

    Recent release-bundle activations/rollbacks with their bundle content
    hashes, read from the append-only audit trail rather than from a mutable
    current-state row, plus reviews whose real ledgered cost is an outlier
    against the deployment's median — flagged, per ARCHITECTURE.md ->
    "Security posture", as a possible injection or runaway signal. The
    outlier block reports `available: false` on a deployment with no
    model-invocation ledger (#414) rather than failing the request, and its
    baseline is the median of a BOUNDED sample of that ledger
    (admin_dashboard.COST_OUTLIER_LEDGER_ROWS_DEFAULT rows — the ledger is
    append-only, so an uncapped read would grow forever), reported back as
    `cost_outliers.sample_row_cap` / `.truncated`.
    `limit` is clamped into [1, admin_dashboard.RELEASE_ACTIVITY_MAX_LIMIT].

    Raises HTTP 403 for a non-admin caller.
    """
    activity = get_release_activity(caller_row, dynamodb_resource, limit=limit)
    return JSONResponse(content=activity)


@app.get("/api/audit", include_in_schema=True)
async def get_audit(
    query: str | None = None,
    review_id: str | None = None,
    actor: str | None = None,
    month: str | None = None,
    since: str | None = None,
    until: str | None = None,
    component: str | None = None,
    value: str | None = None,
    playbook_id: str | None = None,
    playbook_version: str | None = None,
    limit: int = AUDIT_QUERY_DEFAULT_LIMIT,
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the docs/audit-queries.md catalogue, as a query API (issue #253).

    With no `query`, returns the catalogue index — which investigations can
    be run and with which parameters — so the #93 audit explorer builds its
    picker from the backend rather than from a second, drifting copy of the
    catalogue. With a `query`, runs that entry.

    EVERY entry is key/index access: a partition-key or GSI Query, or a
    primary-key GetItem/BatchGetItem. Nothing here scans `audit` or
    `reviews`, and a catalogue component with no index behind it is refused
    with 400 naming the missing index rather than served by a scan (see
    audit_queries.ROLLBACK_UNINDEXED_COMPONENTS). `limit` is clamped into
    [1, audit_queries.AUDIT_QUERY_MAX_LIMIT], so no request can turn an
    investigation into a full-table dump.

    Every response carries a `retention_boundary` block (issue #34) saying
    whether the answer survives a review's retention window, and the entries
    whose producers are dormant or unwired say so in the payload rather than
    returning a bare empty list that reads as an all-clear.

    Raises HTTP 403 for a non-admin caller, 400 for an unrecognised query
    name or a missing/invalid parameter, 404 for an unknown playbook version.
    """
    result = run_audit_query(
        caller_row,
        dynamodb_resource,
        query=query,
        params={
            "review_id": review_id,
            "actor": actor,
            "month": month,
            "since": since,
            "until": until,
            "component": component,
            "value": value,
            "playbook_id": playbook_id,
            "playbook_version": playbook_version,
            "limit": limit,
        },
    )
    return JSONResponse(content=result)


@app.post("/api/admin/playbooks", include_in_schema=True)
async def post_admin_playbook_create(
    file: UploadFile = File(...),  # noqa: B008
    version: str = Form(...),
    accept_stub_basis: bool = Form(False),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
    s3_client: Any = Depends(get_s3_client),  # noqa: B008
) -> JSONResponse:
    """Admin: create a brand-new playbook_id AND its first version,
    atomically (issue #485) — the missing counterpart to `POST .../
    {playbook_id}/versions` below, which can only ever ADD a version to a
    playbook_id that already exists (a `playbooks/registry.json` entry
    baked into the image, or a playbook this very route already created).
    Before this route, the only way a new playbook_id could come to exist
    was a registry entry, which requires a new image.

    Identity is READ FROM THE ARTIFACT, never taken as operator free-text:
    the new playbook_id is the uploaded OPF document's own
    `agreement_type.id` (`scripts/opf_load.py::agreement_type_keys(doc)`
    puts the id ahead of any aliases, so `[0]` is always the id once the
    document is schema-valid) — an operator cannot typo or choose a
    different identity than the one the schema-validated, hash-verified
    document itself declares. This is why creation accepts only an OPF
    artifact: a legacy v1 playbook carries no `agreement_type` block at
    all, so `opf_load.load_opf_document`'s own version check refuses it
    with a legible "/opf_version: missing or unsupported version" — never a
    bespoke branch here, the same failure any other OPF validation problem
    produces.

    Refuses (409) a document whose agreement_type already matches an
    EXISTING playbook — registered (`opf_load.match_registry_playbook`,
    previously dead code, wired here rather than reimplemented) or
    DB-created (a `playbook_versions` row already exists for the derived
    id) — naming the conflicting playbook_id: the correct action is
    `POST .../{playbook_id}/versions` on that id, not a duplicate playbook.

    Otherwise this is `POST .../{playbook_id}/versions` below's own flow,
    reusing the exact same tested engine (`src.playbook_upload`) rather
    than reimplementing any of it: the same size cap
    (`MAX_UPLOAD_SIZE_BYTES`), the same server-computed
    `"sha256:" + sha256(bytes)` content hash, the same schema/identity-hash/
    injection-scan validation and stub-basis watermark gate
    (`playbook_upload._finish_opf`), the same content-addressed S3 writes
    (canonical text + original bytes), and the same append-only
    `playbook_versions` row (`record_playbook_version_upload`) — see that
    route's docstring for the shared mechanics this one only adds the
    "derive + reserve the identity" step in front of.

    Body (multipart/form-data): `file` (an OPF `.opf.html` bundle or bare
    `.opf.json` document), `version` (the new version identifier), optional
    `accept_stub_basis` (default false — required to accept an artifact
    watermarked `compiler.stub_basis_present`). Raises HTTP 403 for a
    non-admin caller, 413 over `MAX_UPLOAD_SIZE_BYTES`, 400 for a
    missing/blank `version`, an unrecognized filename, or any artifact
    validation failure (including a legacy v1 upload, which has no
    `agreement_type` to derive identity from), 409 if the derived
    playbook_id already exists (registered or DB-created) or if
    `(playbook_id, version)` was already recorded.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to create a playbook.",
        )
    if not version.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must include a non-empty 'version' field.",
        )
    contents = await file.read()
    # Size cap BEFORE anything else touches the bytes -- same reasoning as
    # the versions-upload route below (issue #478 fix round 1).
    if len(contents) > MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(f"Upload exceeds the maximum allowed size of {MAX_UPLOAD_SIZE_BYTES} bytes."),
        )
    computed_hash = "sha256:" + hashlib.sha256(contents).hexdigest()

    filename = file.filename or ""
    lower_name = filename.lower()
    is_html = (
        lower_name.endswith(".opf.html")
        or lower_name.endswith(".html")
        or lower_name.endswith(".htm")
    )
    is_json = lower_name.endswith(".json")
    if not is_html and not is_json:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unrecognized playbook upload filename {filename!r}: expected a "
                ".json (OPF) or .opf.html/.html (OPF bundle) file."
            ),
        )

    # Local import, same sys.path seam `_require_registered_playbook` below
    # uses: `scripts/` was already added to sys.path by the `src.
    # playbook_upload` / `src.playbook_versions` imports at the top of this
    # module, both of which insert it idempotently at their own import time.
    import opf_load

    try:
        doc = playbook_upload_module._load_opf_from_bytes(
            contents, suffix=".opf.html" if is_html else ".json"
        )
    except opf_load.OpfValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Playbook creation requires a valid OPF artifact -- identity is "
                f"derived from its agreement_type: {exc}"
            ),
        ) from exc
    except PlaybookUploadRejected as exc:
        # Issue #676: `_load_opf_from_bytes` now also enforces the
        # spec-normative minimums (`playbook_upload.OPF_UPLOAD_MINIMUMS`),
        # which raise PlaybookUploadRejected rather than OpfValidationError.
        # Without this branch that rejection would escape this route as an
        # unhandled 500 instead of the actionable 4xx the admin needs -- the
        # `_finish_opf` call further down already catches the same exception
        # type for the same reason.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except UnicodeDecodeError as exc:
        error_id = uuid.uuid4().hex
        # NOT `%r` here, unlike the other #124 log sites. UnicodeDecodeError's
        # `args` are `(encoding, object, start, end, reason)`, so its repr
        # embeds the ENTIRE object being decoded -- the whole uploaded
        # playbook, bounded only by MAX_UPLOAD_SIZE_BYTES (25 MiB). That would
        # put raw document text in CloudWatch, which ARCHITECTURE.md's
        # "Prompt / output logging policy" prohibits outright, and would open a
        # wider leak than the HTTP-body one #124 closes. Log the named,
        # payload-free fields that say where and why the decode failed instead;
        # tests/test_playbook_upload_log_redaction_124.py holds this.
        logger.error(
            "PLAYBOOK_UPLOAD_UTF8_DECODE_FAILED error_id=%s encoding=%s reason=%s start=%s end=%s",
            error_id,
            exc.encoding,
            exc.reason,
            exc.start,
            exc.end,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Upload is not valid UTF-8 text.",
        ) from exc

    keys = opf_load.agreement_type_keys(doc)
    if not keys:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "OPF validation failed at /agreement_type/id: a playbook document "
                "must carry an agreement_type.id to derive a new playbook_id from."
            ),
        )
    playbook_id = keys[0]

    registry_match = opf_load.match_registry_playbook(doc)
    if registry_match is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This document's agreement_type already matches the registered "
                f"playbook_id {registry_match!r}. Upload a new version onto that "
                f"playbook_id (POST /api/admin/playbooks/{registry_match}/versions) "
                "instead of creating a duplicate."
            ),
        )
    if list_playbook_version_trail(playbook_id, dynamodb_resource):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"playbook_id {playbook_id!r} already exists. Upload a new version "
                f"onto it (POST /api/admin/playbooks/{playbook_id}/versions) instead "
                "of creating a duplicate."
            ),
        )

    try:
        validated = playbook_upload_module._finish_opf(
            doc,
            playbook_id=playbook_id,
            accept_stub_basis=accept_stub_basis,
            source_was_html=is_html,
        )
    except PlaybookUploadRejected as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Belt-and-suspenders re-check immediately before either S3 write --
    # same ordering rationale as the versions-upload route's own pre-check
    # (issue #478 fix round 1): a race between the DB read above and this
    # write must still never orphan bytes in S3.
    if version_already_recorded(playbook_id, version, dynamodb_resource):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"playbook version already recorded: playbook_id={playbook_id!r} "
                f"version={version!r} (append-only — re-uploads must use a new "
                "version identifier)"
            ),
        )

    storage_bytes = validated.storage_text.encode("utf-8")
    storage_hash_hex = hashlib.sha256(storage_bytes).hexdigest()
    storage_key = storage_key_for(playbook_id, storage_hash_hex)
    uploads_bucket = os.environ.get("UPLOADS_BUCKET", "")
    if not uploads_bucket:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="UPLOADS_BUCKET not configured.",
        )
    # Issue #53: both puts carry `ChecksumSHA256` so the object store proves
    # it holds the bytes these hashes (and the row's `content_hash`) name --
    # same integrity contract as review_routes._put_upload_object.
    s3_client.put_object(
        Bucket=uploads_bucket,
        Key=storage_key,
        Body=storage_bytes,
        ChecksumSHA256=checksum_sha256_b64(storage_hash_hex),
    )
    original_hash_hex = hashlib.sha256(contents).hexdigest()
    s3_client.put_object(
        Bucket=uploads_bucket,
        Key=original_artifact_key(playbook_id, original_hash_hex, filename=filename),
        Body=contents,
        ChecksumSHA256=checksum_sha256_b64(original_hash_hex),
    )

    try:
        result = record_playbook_version_upload(
            playbook_id=playbook_id,
            version=version,
            uploader_identity=caller_row.get("cognito_sub", ""),
            dynamodb_resource=dynamodb_resource,
            content_hash=computed_hash,
            artifact_kind=validated.artifact_kind,
            opf_content_hash=validated.opf_content_hash,
            storage_key=storage_key,
            accepted_stub_basis=validated.accepted_stub_basis,
        )
    except PlaybookVersionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return JSONResponse(
        content={
            "playbook_id": result.get("playbook_id"),
            "version": result.get("version"),
            "status": result.get("status"),
            "content_hash": result.get("content_hash"),
            "artifact_kind": result.get("artifact_kind"),
            "opf_content_hash": result.get("opf_content_hash"),
            "storage_key": result.get("storage_key"),
            "accepted_stub_basis": result.get("accepted_stub_basis", False),
            "uploaded_by": result.get("uploaded_by"),
            "uploaded_at": (
                int(result["uploaded_at"]) if result.get("uploaded_at") is not None else None
            ),
            # Issue #44: short rules the leakage gate does not guard.
            "unguarded_short_rules": validated.unguarded_short_rules,
        }
    )


@app.post(
    "/api/admin/playbooks/{playbook_id}/versions/{version}/legal-approval",
    include_in_schema=True,
)
async def post_admin_playbook_version_legal_approval(
    playbook_id: str = Path(...),
    version: str = Path(...),
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: record legal approval of a specific (playbook_id, version,
    content_hash) — the missing product path for Gate 7's step 2 (docs/
    playbook-governance.md "Gate 7"). `playbook_versions.
    activate_release_bundle` has enforced step 3
    (`content_hash == legal_approval.content_hash`) since issue #242, but
    nothing in the product ever wrote `legal_approval` — only a test, via a
    raw `update_item`, ever had — so the shipped Activate button could
    never succeed against a real upload.

    A deliberate, audited operator act — separate from, and a precondition
    for, activation; never a side effect of uploading or activating a
    version (see `src.sample_playbooks`'s own Gate-7-bypass rationale,
    which this route must not widen). Body: `{"content_hash": str}` — the
    EXACT hash (as shown on this version's row) the caller is vouching for;
    a value that does not match the version's own recorded `content_hash`
    is refused (409), never silently recorded.

    Raises HTTP 403 for a non-admin caller, 400 for a missing/non-string/
    empty `content_hash`, 404 for an unknown `(playbook_id, version)`, 409
    for a content_hash mismatch.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to record legal approval for a playbook version.",
        )
    content_hash = body.get("content_hash")
    if not isinstance(content_hash, str) or not content_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must include a non-empty string 'content_hash' field.",
        )
    actor_identity = caller_row.get("cognito_sub", "")
    try:
        result = record_legal_approval(
            playbook_id=playbook_id,
            version=version,
            content_hash=content_hash,
            actor_identity=actor_identity,
            dynamodb_resource=dynamodb_resource,
        )
    except PlaybookVersionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PlaybookVersionApprovalMismatchError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    legal_approval = result.get("legal_approval") or {}
    return JSONResponse(
        content={
            "playbook_id": result.get("playbook_id"),
            "version": result.get("version"),
            "content_hash": legal_approval.get("content_hash"),
            "approved_by": legal_approval.get("approved_by"),
            "approved_at": (
                int(legal_approval["approved_at"])
                if legal_approval.get("approved_at") is not None
                else None
            ),
        }
    )


@app.post(
    "/api/admin/playbooks/{playbook_id}/versions/{version}/activate",
    include_in_schema=True,
)
async def post_admin_playbook_version_activate(
    playbook_id: str = Path(...),
    version: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: activate a playbook release-bundle version (issue #242).

    Enforces Gate 7 (`playbook_versions.content_hash ==
    playbook_versions.legal_approval.content_hash`) before activating, and
    on success writes `playbooks.active_release_bundle_hash` so
    `reviews.resolve_active_release_bundle_hash` actually serves the newly
    activated bundle -- see `src.playbook_versions.activate_release_bundle`
    for the full contract.

    Raises HTTP 403 for a non-admin caller, 404 for an unknown
    `(playbook_id, version)`, and 409 for a Gate 7 mismatch (the version's
    content_hash does not match its recorded legal approval -- the bundle
    cannot be activated).
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to activate a playbook version.",
        )
    actor_identity = caller_row.get("cognito_sub", "")
    try:
        result = activate_release_bundle(
            playbook_id=playbook_id,
            version=version,
            actor_identity=actor_identity,
            dynamodb_resource=dynamodb_resource,
        )
    except PlaybookVersionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PlaybookVersionGate7MismatchError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    # Build an explicit, JSON-safe response rather than serializing the raw
    # DynamoDB item -- `uploaded_at` round-trips through boto3's resource
    # API as a Decimal, which json.dumps cannot serialize directly.
    return JSONResponse(
        content={
            "playbook_id": result.get("playbook_id"),
            "version": result.get("version"),
            "status": result.get("status"),
            "content_hash": result.get("content_hash"),
            "uploaded_by": result.get("uploaded_by"),
            "uploaded_at": (
                int(result["uploaded_at"]) if result.get("uploaded_at") is not None else None
            ),
        }
    )


@app.post(
    "/api/admin/playbooks/{playbook_id}/versions",
    include_in_schema=True,
)
async def post_admin_playbook_version_upload(
    playbook_id: str = Path(...),
    file: UploadFile = File(...),  # noqa: B008
    version: str = Form(...),
    content_hash: str | None = Form(None),
    accept_stub_basis: bool = Form(False),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
    s3_client: Any = Depends(get_s3_client),  # noqa: B008
) -> JSONResponse:
    """Admin: upload a new playbook release-bundle version (issue #430,
    extended by issue #478 to parse, validate, and persist the bytes).

    Multipart upload of a new version's content. The content hash is computed
    server-side over the uploaded bytes (`"sha256:" + sha256(bytes)`) and is
    the value recorded -- a client-supplied `content_hash` form field, when
    present, is treated only as an integrity claim to validate against the
    server-computed hash, never trusted as the stored value (a mismatch is
    rejected with HTTP 400). New rows land `status="draft"`; the version row
    is itself the append-only upload audit record (see
    `src.playbook_versions.record_playbook_version_upload`). Activation is a
    separate, Gate-7-enforced admin action
    (`POST .../versions/{version}/activate` above).

    Issue #478: the uploaded bytes are no longer dropped. The body is first
    checked against `src.upload_validation.MAX_UPLOAD_SIZE_BYTES` (413 if
    over-cap, before anything parses it), then detected (OPF `.opf.html`
    bundle, bare OPF `.json` -- OPF 0.6 only, issues #128/#177 -- or legacy v1
    `.json`), validated
    (`src.playbook_upload.validate_playbook_upload` -- schema,
    `identity.content_hash`, injection scan, agreement-type match, stub-basis
    watermark), and -- only once a `(playbook_id, version)` conflict has
    already been ruled out -- persisted to the uploads S3 bucket at a
    content-addressed key (`playbooks/{playbook_id}/{hash}.json`, plus the
    ORIGINAL uploaded bytes at a second key for every artifact kind, so
    `content_hash` always addresses a retrievable object) BEFORE the version
    row is recorded. A file that fails any check is refused with HTTP
    413/400/409 naming the failing check, and nothing is written -- the
    conflict check runs as a read before either S3 write, precisely so a
    409 never leaves orphaned bytes behind.

    Body (multipart/form-data): `file` (the version content), `version` (the
    new version identifier), optional `content_hash` (an integrity claim, the
    full `"sha256:<hex>"` form), optional `accept_stub_basis` (default false
    -- required to accept an OPF artifact watermarked
    `compiler.stub_basis_present`). Raises HTTP 403 for a non-admin caller,
    413 for a body over `MAX_UPLOAD_SIZE_BYTES`, 400 for a missing/blank
    `version`, a content-hash mismatch, or any artifact-validation failure
    (bad JSON, schema violation, hash mismatch, agreement-type mismatch, or
    an un-accepted stub-basis watermark), 409 if `(playbook_id, version)` was
    already uploaded (append-only -- re-uploads must use a new version
    identifier).
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to upload a playbook version.",
        )
    if not version.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must include a non-empty 'version' field.",
        )
    contents = await file.read()
    # Size cap BEFORE anything else touches the bytes -- parsing, schema
    # validation, canonicalization, and the injection scan all cost more
    # than hashing, so an over-cap body must never reach them (issue #478
    # fix round 1: this route previously read, JSON-parsed, and fully
    # schema-validated an unbounded body before ever checking its size).
    if len(contents) > MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(f"Upload exceeds the maximum allowed size of {MAX_UPLOAD_SIZE_BYTES} bytes."),
        )
    # Server-computed hash is authoritative; a client-supplied hash is only
    # ever validated against it, never trusted as the value we record.
    computed_hash = "sha256:" + hashlib.sha256(contents).hexdigest()
    if content_hash is not None and content_hash != computed_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Content-hash mismatch: the uploaded bytes do not match the "
                "supplied content_hash (the server computes the hash itself; a "
                "client-supplied hash is validated, never trusted)."
            ),
        )

    try:
        validated = validate_playbook_upload(
            filename=file.filename or "",
            contents=contents,
            playbook_id=playbook_id,
            accept_stub_basis=accept_stub_basis,
        )
    except PlaybookUploadRejected as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Reject a (playbook_id, version) conflict BEFORE writing anything to
    # S3 -- issue #478 fix round 1: writing the artifact first and only then
    # discovering the version row already exists (via
    # record_playbook_version_upload's ConditionExpression, below) orphaned
    # the just-written bytes on every re-upload 409, since nothing pointed
    # back at them. This is a plain read; the ConditionExpression on the
    # eventual put_item remains the actual append-only enforcement (races
    # this pre-check cannot see are still caught there).
    if version_already_recorded(playbook_id, version, dynamodb_resource):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"playbook version already recorded: playbook_id={playbook_id!r} "
                f"version={version!r} (append-only — re-uploads must use a new "
                "version identifier)"
            ),
        )

    # Persist the validated artifact to the uploads S3 bucket at a
    # content-addressed key BEFORE recording the version row -- a row is
    # never recorded for bytes that were not (or could not be) written.
    storage_bytes = validated.storage_text.encode("utf-8")
    storage_hash_hex = hashlib.sha256(storage_bytes).hexdigest()
    storage_key = storage_key_for(playbook_id, storage_hash_hex)
    uploads_bucket = os.environ.get("UPLOADS_BUCKET", "")
    if not uploads_bucket:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="UPLOADS_BUCKET not configured.",
        )
    # Issue #53: both puts carry `ChecksumSHA256` so the object store proves
    # it holds the bytes these hashes (and the row's `content_hash`) name --
    # same integrity contract as review_routes._put_upload_object.
    s3_client.put_object(
        Bucket=uploads_bucket,
        Key=storage_key,
        Body=storage_bytes,
        ChecksumSHA256=checksum_sha256_b64(storage_hash_hex),
    )
    # "...plus the original artifact" (issue #478 step 3): the raw uploaded
    # bytes, kept alongside the canonical text above at a key that can never
    # collide with it -- for EVERY artifact kind (not only `.opf.html`), so
    # the row's `content_hash` (the hash of these exact raw bytes) always
    # addresses a retrievable object (fix round 1, AC1's round-trip check).
    original_hash_hex = hashlib.sha256(contents).hexdigest()
    s3_client.put_object(
        Bucket=uploads_bucket,
        Key=original_artifact_key(playbook_id, original_hash_hex, filename=file.filename or ""),
        Body=contents,
        ChecksumSHA256=checksum_sha256_b64(original_hash_hex),
    )

    try:
        result = record_playbook_version_upload(
            playbook_id=playbook_id,
            version=version,
            uploader_identity=caller_row.get("cognito_sub", ""),
            dynamodb_resource=dynamodb_resource,
            content_hash=computed_hash,
            artifact_kind=validated.artifact_kind,
            opf_content_hash=validated.opf_content_hash,
            storage_key=storage_key,
            accepted_stub_basis=validated.accepted_stub_basis,
        )
    except PlaybookVersionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    response: dict[str, Any] = {
        "playbook_id": result.get("playbook_id"),
        "version": result.get("version"),
        "status": result.get("status"),
        "content_hash": result.get("content_hash"),
        "artifact_kind": result.get("artifact_kind"),
        "opf_content_hash": result.get("opf_content_hash"),
        "storage_key": result.get("storage_key"),
        "accepted_stub_basis": result.get("accepted_stub_basis", False),
        "uploaded_by": result.get("uploaded_by"),
        "uploaded_at": (
            int(result["uploaded_at"]) if result.get("uploaded_at") is not None else None
        ),
    }
    # Issue #44: playbook rules shorter than the leakage corpus's minimum gram
    # length load and are used as usual, but are not forbidden phrases; the
    # admin sees which (rule id/path and length, never the text).
    response["unguarded_short_rules"] = validated.unguarded_short_rules
    if result.get("artifact_kind") == "v1":
        # QA 2026-10-31 item 13: a v1 document is recorded and hashed but never
        # executed; reviews use the registry's file on disk.
        response["warning"] = V1_UPLOAD_WARNING
    return JSONResponse(content=response)


@app.get(
    "/api/admin/playbooks/{playbook_id}/versions",
    include_in_schema=True,
)
async def get_admin_playbook_versions(
    playbook_id: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the full version-upload trail for a playbook, oldest first
    (issue #430).

    Returns identifiers, timestamps, and the mutable `notes` field only --
    `playbook_id`, `version`, `uploaded_by`, `uploaded_at`, `notes` -- never
    document substance (see
    `src.playbook_versions.list_playbook_version_trail`). A playbook with no
    uploaded versions returns an empty list. Raises HTTP 403 for a non-admin
    caller.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to view a playbook's version trail.",
        )
    trail = list_playbook_version_trail(playbook_id, dynamodb_resource)
    return JSONResponse(content={"versions": trail})


@app.get(
    "/api/admin/playbooks/{playbook_id}/versions/{version}/download",
    include_in_schema=True,
)
async def get_admin_playbook_version_download(
    playbook_id: str = Path(...),
    version: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
    s3_client: Any = Depends(get_s3_client),  # noqa: B008
) -> JSONResponse:
    """Admin: generate a presigned download URL for a stored playbook version artifact.

    Validates that:
      1. Caller is an admin (HTTP 403 otherwise).
      2. Version row exists and has a storage_key recorded (HTTP 404 otherwise).
      3. Storage key is scoped to playbooks/{playbook_id}/ with no path traversal (HTTP 403).
      4. Object exists in S3 (HTTP 410 if purged/missing).

    On success:
      - Appends a playbook_version_downloaded audit entry.
      - Returns a 60-second presigned URL with Cache-Control: no-store.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to download a playbook version.",
        )
    record = get_playbook_version_record(playbook_id, version, dynamodb_resource)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Playbook version '{playbook_id}' '{version}' not found.",
        )
    storage_key = record.get("storage_key")
    if not storage_key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Playbook version '{playbook_id}' '{version}' has no stored artifact.",
        )

    response = generate_presigned_playbook_download_url(
        playbook_id=playbook_id,
        version=version,
        storage_key=storage_key,
        caller_user_row=caller_row,
        s3_client=s3_client,
    )
    record_playbook_version_download(
        playbook_id=playbook_id,
        version=version,
        actor_identity=caller_row.get("cognito_sub", ""),
        storage_key=storage_key,
        dynamodb_resource=dynamodb_resource,
    )
    return response


@app.post(
    "/api/admin/playbooks/{playbook_id}/versions/{version}/rollback",
    include_in_schema=True,
)
async def post_admin_playbook_version_rollback(
    playbook_id: str = Path(...),
    version: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: roll back to a previously-active playbook version (issue #430,
    resolver wiring fixed by issue #462).

    Restores a version this module previously demoted from `active` to
    `retired` as the active bundle; any currently-active version is demoted to
    `retired` as part of the same rollback, and one append-only audit row
    (`release_bundle_rollback`) is written. On success also writes
    `playbooks.active_release_bundle_hash` to the restored version's
    `content_hash` -- the same resolver write `.../activate` performs -- so
    `reviews.resolve_active_release_bundle_hash` actually serves the
    rolled-back bundle instead of continuing to run reviews under the bundle
    that was just rolled back -- see
    `src.playbook_versions.rollback_release_bundle`. Rolling back to a
    version that was never successfully activated is not a rollback (callers
    should activate it instead); rollback itself deliberately does not
    re-run Gate 7 (docs/playbook-governance.md "Gate 7 on rollback").

    Raises HTTP 403 for a non-admin caller, 404 for an unknown
    `(playbook_id, version)`, and 409 if the target version has never been
    successfully activated -- there is nothing to roll back to.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to roll back a playbook version.",
        )
    try:
        result = rollback_release_bundle(
            playbook_id=playbook_id,
            version=version,
            actor_identity=caller_row.get("cognito_sub", ""),
            dynamodb_resource=dynamodb_resource,
        )
    except PlaybookVersionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PlaybookVersionRollbackError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    # Same JSON-safe construction as the activate route: `uploaded_at` is a
    # Decimal off the DynamoDB item and must be coerced to int.
    return JSONResponse(
        content={
            "playbook_id": result.get("playbook_id"),
            "version": result.get("version"),
            "status": result.get("status"),
            "content_hash": result.get("content_hash"),
            "uploaded_by": result.get("uploaded_by"),
            "uploaded_at": (
                int(result["uploaded_at"]) if result.get("uploaded_at") is not None else None
            ),
        }
    )


@app.patch(
    "/api/admin/playbooks/{playbook_id}/versions/{version}/notes",
    include_in_schema=True,
)
async def patch_admin_playbook_version_notes(
    playbook_id: str = Path(...),
    version: str = Path(...),
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: set/replace the `notes` field on a playbook version (issue
    #411) — the one deliberately-mutable field on an otherwise-immutable
    `playbook_versions` row. `content_hash`/`status`/`uploaded_by`/
    `uploaded_at` are untouched by this route; re-uploading a version's
    content is still rejected elsewhere (append-only). See
    `src.playbook_versions.update_playbook_version_notes` for the full
    contract, including its audit posture (identifiers + notes_length
    only — never the note text itself).

    Body: `{"notes": str}`. Raises HTTP 403 for a non-admin caller, 400 if
    `notes` is missing or not a string, 404 for an unknown
    `(playbook_id, version)`.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to update playbook version notes.",
        )
    notes = body.get("notes")
    if not isinstance(notes, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must include a string 'notes' field.",
        )
    if len(notes) > MAX_PLAYBOOK_NOTES_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"'notes' is limited to {MAX_PLAYBOOK_NOTES_CHARS} characters.",
        )
    actor_identity = caller_row.get("cognito_sub", "")
    try:
        result = update_playbook_version_notes(
            playbook_id=playbook_id,
            version=version,
            notes=notes,
            actor_identity=actor_identity,
            dynamodb_resource=dynamodb_resource,
        )
    except PlaybookVersionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return JSONResponse(
        content={
            "playbook_id": result.get("playbook_id"),
            "version": result.get("version"),
            "notes": result.get("notes", ""),
        }
    )


@app.post(
    "/api/admin/playbooks/{playbook_id}/pen-rules/validate",
    include_in_schema=True,
)
async def post_admin_playbook_pen_rules_validate(
    playbook_id: str = Path(...),
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
) -> JSONResponse:
    """Admin: validate a candidate pen-rules / posture-override document for a
    playbook (issue #432) — the backend surface an authoring UI (separate,
    dependent ticket) calls before it can offer to bind one.

    Reuses `scripts/bind_bundle.py`'s own fail-closed validators (never
    reimplements them) and returns one machine-readable error per failure —
    `unknown_floor_ref`, `stale_parent_section_digest`, `non_monotonic_version`,
    `colliding_floor_additions` (plus `playbook_id_mismatch`) — so the frontend
    can point at the specific offending field. See
    `src.bundle_authoring.validate_pen_rules_document` for the request/response
    contract, including why the OPF document is supplied in the body.

    Read-only: validation only, **no persistence** and therefore no audit
    entry. Even a valid document has zero runtime effect — no live review
    consumes a v2 pen-rules/posture *overrides* bundle (the document this
    route validates): `pipeline_runner._load_opf_bundle_if_active` hard-codes
    `"overrides": None` on every OPF bundle it builds, so this route's output
    is never read by `review_knowledge.resolve_knowledge`. This is narrower
    than it used to be — issue #479 made the pipeline consume an activated
    OPF *document* itself — but the overrides bundle stays unconsumed;
    persist/activate is a deliberate follow-up. Raises HTTP 403 for a
    non-admin caller and HTTP 400
    for a malformed body (missing/non-object `opf`, or a wrong-typed field). A
    well-formed document that fails a rule is a 200 with `valid: false`, not an
    HTTP error.
    """
    result = validate_pen_rules_document(playbook_id, body, caller_row)
    return JSONResponse(content=result)


def _require_registered_playbook(playbook_id: str, dynamodb_resource: Any = None) -> None:
    """404 for a playbook_id neither registered nor created in the DB.
    The catalog's source of truth (see `src.review_routes._load_playbook_catalog`)
    is the union of registered playbooks and DB-created playbooks with versions.
    """
    import playbook_registry  # local import: same sys.path seam src.sample_playbooks uses

    if playbook_id in playbook_registry.list_playbook_ids():
        return
    if dynamodb_resource is not None:
        try:
            from src import playbook_versions

            if playbook_versions.list_playbook_version_trail(playbook_id, dynamodb_resource):
                return
        except Exception:  # noqa: BLE001, S110
            pass

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Unknown playbook_id: {playbook_id!r}",
    )


@app.get(
    "/api/admin/playbooks/{playbook_id}/instructions",
    include_in_schema=True,
)
async def get_admin_playbook_instructions(
    playbook_id: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: the current standing-instructions version for a playbook plus
    its append-only history (issue #482, epic #481).

    Returns `{"current": {version, text, saved_by, saved_at} | null,
    "history": [...]}` — history newest-first, capped ~50 (see
    `src.playbook_instructions.list_instructions_history`). A playbook with
    nothing ever saved returns `current: null` and an empty history, never
    an error.

    Raises HTTP 403 for a non-admin caller, 404 for a playbook_id the
    registry does not list.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to view standing instructions.",
        )
    _require_registered_playbook(playbook_id, dynamodb_resource)

    current = get_current_instructions(playbook_id, dynamodb_resource)
    history = list_instructions_history(playbook_id, dynamodb_resource)

    def _shape(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": int(item["version"]),
            "text": item.get("text", ""),
            "saved_by": item.get("saved_by"),
            "saved_at": int(item["saved_at"]) if item.get("saved_at") is not None else None,
        }

    return JSONResponse(
        content={
            "current": _shape(current) if current else None,
            "history": [_shape(item) for item in history],
        }
    )


@app.post(
    "/api/admin/playbooks/{playbook_id}/instructions",
    include_in_schema=True,
)
async def post_admin_playbook_instructions(
    playbook_id: str = Path(...),
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: save a new standing-instructions version for a playbook
    (issue #482, epic #481) — append-only, always creates version N+1.

    Body: `{"text": str, "expected_current_version": int | None}`.
    `expected_current_version` gives compare-and-set semantics: when
    supplied and it no longer matches the actual current version (a stale
    admin page, or a losing concurrent save), the save is refused with
    HTTP 409 and the actual current version in the body, rather than
    silently superseding a save the caller never saw — see
    `src.playbook_instructions.save_instructions` for the full contract,
    including the append-only conditional write that makes two concurrent
    saves unable to both claim the same version number.

    Text is trusted first-party admin input — the same trust class as
    `toaster_guidance` (`src.review_routes.post_review`'s per-review
    free-text box) — never logged in full: this route logs only
    `playbook_id`/`version`/text length at INFO, never the text itself, and
    the audit row `save_instructions` appends carries the same
    identifiers-only shape.

    Raises HTTP 403 for a non-admin caller, 400 if `text` is missing/not a
    string or over 10,000 characters, 404 for an unknown playbook_id, and
    409 for a version conflict (`{"detail": ..., "current_version": int}`).
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to save standing instructions.",
        )
    _require_registered_playbook(playbook_id, dynamodb_resource)

    text = body.get("text")
    if not isinstance(text, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must include a string 'text' field.",
        )
    expected_current_version = body.get("expected_current_version")
    if expected_current_version is not None and not isinstance(expected_current_version, int):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'expected_current_version' must be an integer or null.",
        )

    actor_identity = caller_row.get("cognito_sub", "")
    try:
        result = save_instructions(
            playbook_id=playbook_id,
            text=text,
            saved_by=actor_identity,
            dynamodb_resource=dynamodb_resource,
            expected_current_version=expected_current_version,
        )
    except PlaybookInstructionsTooLargeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except PlaybookInstructionsConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "current_version": exc.current_version,
            },
        ) from exc

    # Never the text itself — identifiers + length only (module docstring
    # "Security invariants": CloudWatch must never log document content).
    logger.info(
        "PLAYBOOK_INSTRUCTIONS_SAVE: playbook_id=%s version=%s text_length=%s",
        playbook_id,
        result["version"],
        len(text),
    )

    return JSONResponse(
        content={
            "playbook_id": playbook_id,
            "version": int(result["version"]),
            "saved_by": result.get("saved_by"),
            "saved_at": int(result["saved_at"]) if result.get("saved_at") is not None else None,
        }
    )


@app.patch("/api/admin/playbooks/{playbook_id}", include_in_schema=True)
async def patch_admin_playbook(
    playbook_id: str = Path(...),
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: rename a playbook — set the catalog `display_name` (issue
    #412). A presentation-only override stored on the `playbooks` DB row so
    it survives a deploy (the registry is baked into the image); the
    `playbook_id` every version row and review record is keyed on is NOT
    touched. An empty string restores the registry's shipped name.

    Body: `{"display_name": str}`. Raises HTTP 403 for a non-admin caller,
    400 if `display_name` is missing or not a string, 404 for a
    playbook_id the registry does not list.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to rename a playbook.",
        )
    display_name = body.get("display_name")
    if not isinstance(display_name, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must include a string 'display_name' field.",
        )
    _require_registered_playbook(playbook_id, dynamodb_resource)
    result = rename_playbook(
        playbook_id=playbook_id,
        display_name=display_name,
        actor_identity=caller_row.get("cognito_sub", ""),
        dynamodb_resource=dynamodb_resource,
    )
    return JSONResponse(content=result)


@app.delete("/api/admin/playbooks/{playbook_id}", include_in_schema=True)
async def delete_admin_playbook(
    playbook_id: str = Path(...),
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    dynamodb_resource: Any = Depends(get_dynamodb_resource),  # noqa: B008
) -> JSONResponse:
    """Admin: remove a playbook from the catalog (issue #412) — deletes its
    `playbook_versions` rows, clears the active bundle, and writes the
    `removed` tombstone the catalog filters on. See
    `src.playbook_versions.remove_playbook` for why the tombstone is
    load-bearing (the registry is a file baked into the image, so the entry
    would otherwise re-appear on the next request).

    Removal is currently a ONE-WAY DOOR for every playbook alike: nothing in
    this codebase clears the tombstone. Issue #433 retired the bespoke
    re-activate-the-sample path, which used to clear it for the shipped
    sample only, and deliberately did not replace it with a seed that
    re-installs on restart — a container restart resurrecting a playbook an
    admin removed would be worse than removal being irreversible. A generic
    restore belongs with the Playbooks admin surface (issue #434).

    Raises HTTP 403 for a non-admin caller, 404 for a playbook_id the
    registry does not list.
    """
    if not is_admin(caller_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privilege required to remove a playbook.",
        )
    _require_registered_playbook(playbook_id, dynamodb_resource)
    result = remove_playbook(
        playbook_id=playbook_id,
        actor_identity=caller_row.get("cognito_sub", ""),
        dynamodb_resource=dynamodb_resource,
    )
    return JSONResponse(content=result)


@app.post("/api/corpus", include_in_schema=True)
async def post_corpus(
    body: dict[str, Any] = Body(...),  # noqa: B008
    caller_row: dict[str, Any] = Depends(get_active_user_row),  # noqa: B008
    embed_fn: Any = Depends(get_embed_fn),  # noqa: B008
) -> JSONResponse:
    """Admin: corpus ingestion (issue #197).

    Runs the real ingestion pipeline over caller-supplied, already-extracted
    paragraphs -- clause extraction, content-addressed clause_ids, polarity
    separation, embeddings, staging-index ingestion, manifest hashing -- and
    returns the resulting draft (or failed) staging snapshot. Never
    activates the snapshot; activation is a separate, deliberate admin
    action (issue #20), outside this route's scope. Raises HTTP 403 for a
    non-admin caller.

    Body: {"source_document_id": str, "document_type": str,
    "paragraphs": [{"heading": str, "text": str}, ...],
    "corpus_snapshot_version": str, "playbook_id": str (optional),
    "counterparty_name": str | None (optional), "date": str | None
    (optional)}.

    Real `.docx` paragraph extraction is issue #80's job; this route's input
    is the same already-extracted-paragraphs shape corpus.py's module
    docstring documents as this pipeline's stub seam.
    """
    result = run_ingestion_request(
        caller_user_row=caller_row,
        source_document_id=body["source_document_id"],
        document_type=body["document_type"],
        paragraphs=body["paragraphs"],
        corpus_snapshot_version=body["corpus_snapshot_version"],
        # Issue #289: playbook_id=None -> run_ingestion_request/run_ingestion
        # resolve the registry's current default (playbook_registry.
        # default_playbook_id()) rather than a literal baked in here.
        playbook_id=body.get("playbook_id"),
        counterparty_name=body.get("counterparty_name"),
        date=body.get("date"),
        embed_fn=embed_fn,
    )
    # `_staging_index` is an in-process handle only (a live StagingIndex
    # object) -- never serialized to a response, same invariant as the
    # persisted DynamoDB snapshot record (see corpus.run_ingestion).
    result.pop("_staging_index", None)
    return JSONResponse(content=result)
