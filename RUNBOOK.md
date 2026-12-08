# Runbook

Operating procedures for `contract-toaster`. Architecture lives in [ARCHITECTURE.md](ARCHITECTURE.md).

## Conventions

- AWS accounts: **prod and dev are separate accounts** (legal-facing data — see [docs/data-handling.md](docs/data-handling.md) and [ARCHITECTURE.md](ARCHITECTURE.md)). v1 deliberately avoids an elaborate multi-account org structure, but production is isolated in its own account. Every command below is account-scoped; confirm which account you are in with `aws sts get-caller-identity` before acting.
  - Dev account: `123456789012`
  - Prod account: `<prod-account-id>` (separate; never holds dev credentials and never reachable from a developer laptop)
- Region: `us-east-1`
- Google Workspace domain: `company.com`
- Production URL: `https://contract-toaster.company.com` (planned; defaults to the service-assigned URL until DNS is wired)
- Repo: `github.com/contract-opf/contract-toaster`
- Container registry: ECR, per account. Production is pinned to an **immutable image digest** — never a `latest` tag and never an auto-mutating branch hook.

## Prerequisites for any operator

```bash
# Required tools
brew install awscli gh node
npm install -g aws-cdk

# AWS credentials
aws configure                    # or use AWS SSO
aws sts get-caller-identity      # confirm <account-id> matches the environment table above

# GitHub
gh auth login
```

You will need IAM permissions at minimum: CloudFormation, S3, DynamoDB, Cognito, App Runner, Amplify, Bedrock (incl. Knowledge Bases + S3 Vectors), Step Functions, ECR, CodeBuild, CloudWatch, CloudTrail, Budgets, IAM (for CDK role creation), KMS, Lambda. There is no SQS in the review entry path — the API starts Step Functions directly (see [ARCHITECTURE.md](ARCHITECTURE.md)). During development, an `AdministratorAccess` permission set assumed via SSO (short-lived credentials, no static keys) is acceptable **in the dev account only**. Production access is a separate SSO permission set in the prod account; tighten before promoting to production.

### Local development

Local development runs against a **synthetic corpus and synthetic documents only**. Production legal documents are never reachable from a developer laptop: prod is a separate AWS account, developer SSO does not grant prod credentials, and dev never holds prod keys. Do not copy, mirror, or point local tooling at prod buckets, the prod corpus, or the prod KB. If you need a realistic document for testing, generate or redact a synthetic one; see [docs/data-handling.md](docs/data-handling.md) for the synthetic-data rules and the rationale.

## Day-one bootstrap (one-time per environment)

The first deploy of an environment requires steps that won't be needed again.

1. **Enable Bedrock model access and record granted quotas.** AWS Console → Bedrock → Model access → Manage model access → enable every model named by the current **model-policy matrix** ([ARCHITECTURE.md](ARCHITECTURE.md) → Model selection): today the pinned single-region **Anthropic Claude Opus 4.8** on BOTH passes (the critic — the senior reviewer with the last word, pinned at or above the reviewer's tier per ADR 0001 / issue #136 — and, since issue #148, the reviewer, so the two passes share one prompt cache), plus any explicitly approved fallback model. Wait for status `Access granted`. **An embedding model is NOT required**: retrieval is dormant by decision and nothing is embedded, so no Knowledge Base embedding access is needed — grant it only if retrieval is revived (see [docs/rag-dormant.md](docs/rag-dormant.md) §5.4). One-time per-account action; do it in each account (dev and prod). This matrix is a **deliberate pin**, not an automatic "newest/best" selection; any newer model is adopted only after it clears recertification (see "Model recertification" below). Use the **single-region native model ID invoked against the regional endpoint** — verify the exact invocable ID at this step (AWS occasionally renames IDs / version suffixes differ by model). Do **not** use a cross-region inference profile: both `global.` and the geo `us.`/`eu.`/`apac.` profiles are forbidden for residency (a geo profile can route to another region). The request schema omits sampling params (`temperature`, `top_p`, `top_k`) that AWS no longer supports for this model generation.

   **Record the granted on-demand quota** for each pinned model: AWS Console → Service Quotas → Amazon Bedrock → search for "Tokens per minute" and "Requests per minute" for `claude-opus-4-8` (since issue #148 both passes draw on this one quota). Record the granted values in `model-policy/bedrock-us-east-1.json` under `models.primary.granted_tpm`, `models.primary.granted_rpm`, `models.critic.granted_tpm`, `models.critic.granted_rpm`. Then re-derive the `review_throughput_ceiling` and `max_eval_parallelism` fields (formulas are inline in the artifact). Commit the updated artifact in a PR (CODEOWNERS requires admin/GC approval). The eval harness reads `max_eval_parallelism` to set its token-bucket rate limit — an unrecorded or stale quota value causes the harness to throttle or under-utilize capacity. If the default quota is too low for the eval harness, request an increase via AWS Support before running CI evaluations.

2. **Confirm Google OAuth client.** Cognito needs Google OAuth client credentials (client ID + secret). These come from Google Cloud Console → APIs & Services → Credentials → an OAuth 2.0 client of type "Web application", with authorized redirect URI matching the Cognito hosted-UI domain. The client ID and secret are stored in AWS Secrets Manager under `contract-toaster/cognito/google-oauth`; CDK reads from there.

3. **Reserve the DNS name.** If using `contract-toaster.company.com`, ensure the parent zone exists in Route 53 (or wherever your organization manages DNS) and that a delegation or CNAME can be added later. Not required for first deploy.

4. **Bootstrap CDK.** From `infra/`:
    ```bash
    cdk bootstrap aws://<account-id>/us-east-1
    ```

5. **Set stack parameters.** Copy `infra/cdk.context.example.json` to `infra/cdk.context.json` and fill in `githubOwner`, `alarmsEmail`, `appDomain`, `adminEmail` (the GC's `@company.com` address), `hostedDomain`, and `allowedEmailDomains` (the email domains Cognito sign-ins may come from) — see `infra/README.md` "Deploy identity context" for what each controls. `infra/cdk.context.json` is **git-ignored**; it holds this deployment's real tenant values and is never committed (issue #409).

6. **First deploy.** Provision infrastructure first, then promote an image (the two are separate concerns now — infra is CDK, the running image is a pinned digest):
    ```bash
    cdk synth
    cdk deploy --all
    ```
    This stands up ECR, the CodeBuild pipeline, and the App Runner service with **no** image pinned. Trigger the first CI build (push to `main` runs CodeBuild → tests/scans → signs the image → pushes to ECR), then promote the resulting digest as described in "Deploying a code change". Note: CDK must **not** read OAuth secrets at synth time — they are resolved at runtime via dynamic references, so synthesized templates never contain secret material.

7. **Know which tables the stack owns, and what happens when one is missing.** The tables `infra/lib/nested/data-stack.ts` declares are created by CDK — including the entity-roster table `contract-toaster-entity-roster-<env>`, whose name App Runner receives as `ENTITY_ROSTER_TABLE`. The API **creates none of them at runtime** (issue #59, audit finding F9): until #59, `backend/src/entity_roster.py` issued a `create_table` on every roster read and swallowed the "already exists" error, which put a write-class call on a read path and would have produced a table with no CMK, no PITR and no removal policy had the role ever been allowed to make one. Instead `backend/src/startup_checks.py::ensure_entity_roster_table` runs one `describe_table` in the ASGI lifespan, and on this AWS target a missing table **refuses the boot** with:

    ```
    STARTUP: refusing to start — the entity-roster table named by ENTITY_ROSTER_TABLE does not exist. …
    ```

    That is a restart loop, which is the intended outcome: deploy the stack (or point `ENTITY_ROSTER_TABLE` at the table it created) rather than restarting the service and hoping. Only a genuinely absent table is fatal — a throttle or a `DescribeTable` permission gap logs a warning and starts, because the roster degrades to the playbook's own `perspective.party` by design. On the **Docker Compose target** the same helper creates the table at startup if `deploy/dts/bootstrap.py` has not already; see [deploy/dts/README.md](deploy/dts/README.md) → "Our own legal entities".

8. **Verify health.** Visit the App Runner URL `/health` (public) and confirm liveness. For the deployed version, commit SHA, and serving **image digest**, call the **allowlisted `/version`** endpoint with a valid token (build details are not exposed unauthenticated). App Runner deployment metadata also shows the serving digest.

9. **Verify Cognito.** Visit the Amplify URL, sign in with a `@company.com` Google account, confirm successful sign-in and that a row exists in DynamoDB `users`.

10. **Install the first playbook.** The image ships with one brand-free sample playbook, `synthetic-nda-sample` ("Synthetic NDA Sample"). **On this AWS path it is NOT installed for you** — the seed that installs it (`backend/src/sample_playbooks.py::seed_shipped_playbook`) runs only from the Docker Compose deploy bootstrap (`deploy/dts/bootstrap.py`, the container `deploy/dts/docker-compose.yml` starts), which App Runner does not run. Here, install a playbook the ordinary way: upload a version and activate it through the admin playbook routes. There is no bespoke one-click sample activation any more (issue #433 retired it), so nothing about the shipped sample is a special case — it installs and activates through the same `record_playbook_version_upload` / `activate_playbook_version` functions as anything else. Verify either way with `GET /api/playbooks` (the playbook you installed should read `active`); until something is active, submissions are correctly refused with `503 no active playbook`. To run your own tenant playbook, upload your playbook JSON (an OPF 0.6 document, authored against `playbooks/opf/playbook.schema-0.6.json`; a legacy v1 file runs only if it is byte-identical to the shipped sample) as a **draft** version through the normal admin UI and activate the release bundle: playbook hash, prompt hash, canonical standard-form hash, anchor-map hash, model-policy hash, corpus snapshot, evaluation run ID, and Legal approval. (Once we have a corpus, seed it as a draft corpus snapshot and activate only after curation and retrieval regression checks pass.)

11. **Verify alarm delivery (bootstrap acceptance — required before declaring prod operable).** An unconfirmed SNS email subscription receives no alarm mail — silent monitoring failure is the exact defect this step closes. Two sub-steps, both required:

    a. **Confirm the SNS email subscription.** After CDK deploys the SNS topic and its email subscription targeting `legal-eng@company.com`, AWS sends a confirmation email to that address. Open the email and click **Confirm subscription**. Verify in the AWS Console (SNS → Topics → `contract-toaster-alarms-<env>` → Subscriptions) that the subscription status shows **Confirmed**, not **PendingConfirmation**. Do not proceed to sub-step (b) until status is **Confirmed** — an unconfirmed subscription will silently drop every alarm notification.

    b. **Send a test alarm and confirm receipt.** Force one alarm into ALARM state to prove end-to-end delivery:
       ```bash
       # The 5xx alarm as deployed (infra/lib/nested/observability-stack.ts); <env> is dev or prod
       aws cloudwatch set-alarm-state \
         --alarm-name contract-toaster-<env>-apprunner-5xx-rate \
         --state-value ALARM \
         --state-reason "Bootstrap acceptance test — verifying SNS→email delivery" \
         --region us-east-1
       ```
       Wait up to 5 minutes. Confirm that an alarm notification email arrives at `legal-eng@company.com`. After confirming receipt, restore the alarm:
       ```bash
       aws cloudwatch set-alarm-state \
         --alarm-name contract-toaster-<env>-apprunner-5xx-rate \
         --state-value OK \
         --state-reason "Bootstrap acceptance test complete — restoring to OK" \
         --region us-east-1
       ```
       Record the date, the alarm name used, and the name of the person who confirmed receipt in the environment's bootstrap log (or in the PR/issue that tracks this deployment). This record is the documented proof that monitoring is live and reachable. The environment is not considered prod-operable until this receipt is confirmed and recorded.

## Routine operations

### Deploying a code change

**A merge to `main` does not change production.** Merging only triggers CI; promotion to prod is a deliberate, separate step. This is intentional — production renders legal output, so no merge may silently alter its behavior.

On the Docker Compose target a deploy restarts the API container, which ends
any review running inside it. That is handled automatically — see "What a
redeploy does to running reviews (Docker Compose target)" below for what the
operator should expect to see afterwards.

**A deploy that changes the worst-case reservation** (any change to
`MAX_INPUT_TOKENS`, the output ceiling, the retry budget or the pinned
rates — e.g. issue #144 moved it from 686 to 871 cents on Bedrock and from
624 to 792 on OpenRouter, and issue #137 from 871 to 884 and from 792 to
804; a deploy carrying both moves 686 to 884 and 624 to 804. Issue #136's
role swap moved each model's rate to the other pass but left both totals at
884 and 804, because both passes are priced at the same caps — it needs no
drain) leaves the day's `reserved_usd_cents` slightly
wrong for any review that reserved under the old code and settles under the
new: settlement recomputes the reservation instead of reading the stored
figure (the #459 residual), so it releases the NEW amount. The counter runs
low by the difference per in-flight review until UTC midnight resets it.
Either drain in-flight reviews before promoting, or accept the drift for the
rest of the day; it never blocks a review that should start.

The flow:

```bash
# 1. Make the change
git checkout -b phase-N/short-description
# ... make changes, commit ...
bash scripts/land.sh    # gates, then push + `gh pr create --fill`
# ... review, merge to main ...
```

`scripts/land.sh` (issue #64) refuses to run on `main`, runs
`ruff check … && ruff format --check … && mypy` (issues #65 and #90, first because it is the cheapest gate),
`npm test`, `scripts/check.sh` and `tests/lint-brand-free.py`, and pushes
nothing if any of them is red — it reads `check.sh`'s exit code directly, so exit 2
(FLAKY-UNRESOLVED) and exit 3 (another gate run holds the lock) both stop the
landing. It invokes `check.sh` with no arguments, so the full suite is always
what a landing is measured against; `check.sh --only <glob>` (issue #68) is a
development convenience, and its exit 4 — nothing ran, because the glob matched
nothing — cannot arise here. Nor can an exported `CHECK_ONLY` narrow it:
`check.sh` clears that variable before it parses its arguments, so the flag is
the only way in. `.githooks/pre-push` refuses a direct push to `main`; opt in
with `bash scripts/setup-hooks.sh`, override a deliberate direct push with
`LAND_TO_MAIN=1`.

Two notes on that guard:

- **When the plan allows branch protection, turn it on** and require the
  `CI pipeline` and `brand-free-gate` status checks on `main`. Today the
  repository's GitHub plan returns 403 for branch protection and rulesets, which
  is the only reason the control is local. Retire the `LAND_TO_MAIN` escape
  hatch at the same time.
- **The hook replaces the `pre-commit` framework's pre-push stage**, which is
  where `.pre-commit-config.yaml` registers the counterparty-name lint:
  `core.hooksPath` bypasses that framework. `.githooks/pre-push` therefore runs
  `tests/lint-counterparty-names.py` itself (fail-open), except when
  `LAND_TO_MAIN`, `CI` or `CONTRACT_TOASTER_LOOP` is set, where it exits
  immediately so it can never block CI or the autonomous loop. Those paths are
  covered by the `counterparty-name-gate.yml` workflow instead.

A `ci-main-red` issue filed by a red run on `main` is closed automatically by
the next green run on `main` (the `close-main-red` job in
`.github/workflows/ci-pipeline.yml`), with a comment naming the green commit.

```text
# 2. CI runs automatically on main (CodeBuild or equivalent):
#    - runs tests and security scans
#    - builds the container image
#    - SIGNS the image
#    - pushes it to ECR
#    The build records an immutable image DIGEST (sha256:...). Note it from the
#    CodeBuild logs or `aws ecr describe-images`.
```

```bash
# 3. Promote that digest to an environment (dev first, then prod after sign-off).
#    Promotion pins the App Runner service to the exact, signed digest — never a
#    tag, never "latest". Use the promotion helper / CDK context, e.g.:
cd infra
cdk deploy --context imageDigest=sha256:<digest> --context env=dev
# verify in dev, then:
cdk deploy --context imageDigest=sha256:<digest> --context env=prod
```

Promotion verifies the image signature before App Runner is repointed; an unsigned or tampered digest is refused.

**Promoting to prod.** The GitHub Actions `ci-pipeline.yml` promote job refuses `promote=prod` (its STEP G, before it takes AWS credentials). CI builds and signs into `contract-toaster-api-dev` only, while prod's App Runner service pulls from `contract-toaster-api-prod` in the prod account, and the workflow has no role that can copy an image and its cosign signature across accounts — promoting anyway would audit and pin a digest prod cannot pull. Until a cross-account copy role exists, an operator holding credentials for both accounts copies the image *and* its signature with `cosign copy <dev-registry>/contract-toaster-api-dev@sha256:<digest> <prod-registry>/contract-toaster-api-prod@sha256:<digest>` (the digest is unchanged by the copy), then runs the prod account's CodeBuild promote project with `IMAGE_DIGEST=sha256:<digest>` — it verifies the signature *in the prod repository*, writes the audit row and updates the SSM parameter — and finally `cdk deploy --context env=prod --context imageDigest=sha256:<digest>`. Promoting to dev through the workflow is unaffected. Confirm the authenticated `/version` endpoint (or App Runner deployment metadata) reports the digest you promoted. Production is only ever mutated by an explicit promotion of a named digest — nothing auto-mutates it.

For infrastructure changes (`infra/`):

```bash
cd infra
cdk diff                         # preview
cdk deploy --context env=<dev|prod>   # apply (account-scoped)
```

Run `cdk diff` after any merge that touches `infra/` to see what a deploy would change. Infra changes do not flow automatically either — they are applied per account with an explicit `cdk deploy`.

### Rolling back a code deploy

Rollback is **re-promotion of the last-known-good digest**, not a git revert. The previous image is still in ECR.

```bash
# Find the digest that was serving before the bad promotion:
#   - the previous /version value you recorded, or
#   - `aws ecr describe-images --repository-name contract-toaster` history, or
#   - the promotion audit entry.
cd infra
cdk deploy --context imageDigest=sha256:<previous-good-digest> --context env=prod
```

App Runner repoints to the prior signed digest immediately; the bad image stays in ECR for forensics. Only after the service is stable do you fix forward: revert the offending commit on `main`, let CI produce a new signed digest, and promote that. Do not delete ECR images during an active rollback.

For infrastructure: identify the previous stable revision of `infra/`, check it out, and `cdk deploy --context env=prod`. CloudFormation handles the rollback; do not delete and recreate resources by hand.

### Revising the standard form

> **Retired 2026-09-02 (issue #631).** This procedure is no longer executable.
> The anchor-map builder (`scripts/build_anchor_map.py`), the standard-form diff
> and the two anchor CI gates it depends on were deleted with the rest of the
> anchor-map / standard-form-diff subsystem — issue spotting has been LLM-native
> since the 2026-07-22 decision (D3), and an edit is addressed by block
> transcript, not by a section anchor. The committed `standard-forms/` artifacts
> and the `anchor_map_hash` / `standard_form_hash` release-bundle fields remain
> valid governed history; do not recompute them. Revising a tenant's canonical
> standard form is **not a supported operation today** — it needs a rebuilt
> toolchain first. The procedure below is kept as the record of what it was.

The canonical standard form (in `standard-forms/`) is versioned in lockstep with
the playbook.  A revision to the form must go through this procedure — an informal
edit breaks the content-address guarantee and will fail the heading-hash drift and
form-coverage CI gates.

**When to use this procedure:** any time your canonical EIAA standard form
`.docx` changes — including wording edits, renumbering, adding or removing sections,
or restructuring §10 sub-clauses.

**Version-bump semantics** (what "versioned in lockstep" means for semver):

| Type of standard-form change | Playbook semver bump required |
|------------------------------|-------------------------------|
| Wording edit to a section that changes the `heading_hash` of any anchor | **minor** (new section headings require a new anchor_map_hash) |
| Adding a new section that needs a new topic | **minor** |
| Removing a section that had a topic | **minor** |
| Renumbering sections (changes `heading_hash` or anchor assignments) | **minor** |
| Structural restructuring (e.g., splitting or merging §10 sub-clauses) | **major** |
| Typo / formatting corrections that do NOT change any `heading_hash` | **patch** |

A **patch** bump is the only case that does not require a new anchor migration
record; confirm by running `python3 tests/anchor/test_heading_hash_drift.py` — it
must pass before committing.

**Procedure:**

1. **Edit the `.docx`.** Make the intended change in Word or LibreOffice.  Do not
   commit until the steps below are complete.

2. **Rebuild the anchor map.**
   ```bash
   pip install python-docx          # one-time
   python3 scripts/build_anchor_map.py --docx standard-forms/contract-toaster-vX.Y.Z.docx
   ```
   Note the printed `anchor_map_hash` and `standard_form_hash`.

3. **Identify heading-hash drift.** Compare the new anchor map with the previous
   one (diff the `anchors` block).  Any anchor whose `heading_hash` changed is a
   **drift candidate** and requires a migration record.

4. **Author migration records** for each drifted anchor.  Add an entry to
   `anchor_migrations` in `playbooks/contract-toaster-vX.Y.Z.json`:
   ```json
   {
     "anchor": "sec-8",
     "from_heading_hash": "sha256:<old-hash>",
     "to_heading_hash":   "sha256:<new-hash>",
     "from_standard_form_hash": "sha256:<old-form-hash>",
     "to_standard_form_hash":   "sha256:<new-form-hash>",
     "reason": "Section renumbered from §8 to §9 in v1.1 to accommodate new Insurance section.",
     "approved_by": "<name>, General Counsel",
     "approved_at": "2026-XX-XXTXX:XX:XXZ"
   }
   ```
   **GC sign-off is required** on each migration record — adding a record is a
   legal-content change and requires GC approval (enforced by CODEOWNERS on
   `playbooks/`).

5. **Update `coverage_exempt_anchors`** if the revision adds a section that has
   no playbook topic and should remain exempt (e.g. a preamble, signature block,
   or a structural parent heading). `coverage_exempt_anchors` and
   `coverage_exempt_rationales` are **canonical in the anchor map**
   (`standard-forms/contract-toaster-vX.Y.Z.anchor-map.json`), as siblings of `anchors` — not
   in the playbook. Add the anchor and a reviewed rationale there. An exemption is
   a property of the standard-form section, so it is governed alongside the form.

6. **Update the release bundle fields** in the playbook:
   - `playbook.release.standard_form_hash` ← the new `standard_form_hash`
   - `playbook.release.anchor_map_hash`     ← the new `anchor_map_hash`

7. **Run CI gates locally:**
   ```bash
   python3 tests/anchor/test_heading_hash_drift.py
   python3 tests/anchor/test_form_coverage.py
   python3 tests/detector/test_empty_scope_gate.py
   python3 tests/detector/test_d2_new_section_violations.py
   ```
   All must pass before opening a PR.

8. **Open a PR** with the `.docx`, the new anchor map, and the updated playbook.
   CODEOWNERS requires GC + engineering review.  The heading-hash drift gate and
   form-coverage gate run in CI on every change to `standard-forms/` or `playbooks/`.

9. **Activate the new release bundle** after all gates pass and legal approval is
   recorded.  Past reviews remain pegged to the bundle they ran against; reviews
   that ran under a bundle whose standard form is now revised are **not** retroactively
   quarantined unless the GC determines the revision changed the legal position
   in a material way (in which case follow the "Rolling back a bad playbook or
   prompt" procedure).

### Adding a new playbook version

This is the canonical Contract Toaster review-improvement loop. Every step is
in the admin UI's **Playbooks** tab (`frontend/src/AdminPlaybooks.tsx`), which
calls the `/api/admin/playbooks/...` routes listed in
[ARCHITECTURE.md → Routes](ARCHITECTURE.md#routes).

1. In the playbook's version table, **Download** the active version.
2. Edit it locally against the OPF 0.6 schema (`playbooks/opf/playbook.schema-0.6.json`), and bump its version:
   patch for clarifications, minor for new topics or footnote templates,
   major for structural changes. **Author in OPF 0.6.** A legacy v1 upload is
   recorded and hashed, but the uploaded copy is never what runs: reviews use
   the playbook file shipped in the image, so an active v1 version is honoured
   only while its bytes are identical to that file, and reviews for the
   playbook are refused (`503 no active playbook`) otherwise, even though the
   version table can read "active". The upload response and the Playbooks tab
   say so. If you hit that 503, roll back to the previous version or activate
   an OPF version of the playbook.
3. **Upload a new version.** The server parses and validates it, computes the
   content hash itself, and stores it as `draft`.
4. Run the release gates that live outside the product: schema validation,
   detector coverage, prompt/gold-set regression, stochastic stability and
   redline fixtures (see [docs/playbook-governance.md](docs/playbook-governance.md)).
   The product enforces only one of them, **Gate 7**: a version activates only
   when a recorded legal approval names its exact content hash.
5. **Approve and activate** the version. Approval and activation are separate
   audited acts; a version that is already approved shows a plain
   **Activate**. Only reviews submitted after activation use it; past reviews
   stay pegged to the bundle hash they ran under.

To return to an earlier version, use **Roll back** on it (offered only on a
`retired` version, i.e. one that was active before). See the next section for
what that does and does not do.

**Seeding the playbook catalog record (issue #118).** `GET /api/playbooks`
reads one maintained record in the `playbooks` table instead of scanning
`playbook_versions`. Upload, activate, rollback, the notes edit, rename and
remove keep it current, but two things leave it stale. A deployment that
already held playbooks has no record until it is rebuilt: its DB-created
playbooks are missing from the review dial and the registry's own show as
"coming soon". And a playbook's "active" status depends on the image's
registry and playbook files, so **an image promotion can change it with no
write to refresh it**. The Docker Compose bootstrap rebuilds the record on
every start (a failure there is logged as an error and does not stop the
stack). On AWS run `python3 scripts/rebuild_playbook_catalog.py` **after every
image promotion**, with `PLAYBOOKS_TABLE` and `PLAYBOOK_VERSIONS_TABLE` set
(and credentials for the environment); it is safe to re-run, and it is also
the repair if a refresh failure was logged (`CATALOG: could not refresh the
catalog entry`). A request that finds no record at all does not rebuild it
(the rebuild is a scan); it logs a warning, `CATALOG: no playbook catalog
record exists`, so alert on that line after a promotion.

### Rolling back a bad playbook or prompt

When an active playbook version is producing wrong output (a hard rejection
that should not fire, a missed rejection, a leaked-policy summary), roll it
back rather than authoring a fix under pressure.

**What exists today:**

1. Admin UI → **Playbooks** → the playbook's version table → **Roll back** on
   the last-known-good version (`POST /api/admin/playbooks/{playbook_id}/versions/{version}/rollback`).
   It sets that version `active`, demotes the current one to `retired`, and
   points `playbooks.active_release_bundle_hash` at the restored bundle, so the
   next submission uses it. The bad version's row and stored artifact are kept.
2. The rollback writes one append-only `release_bundle_rollback` audit row.
   `GET /api/admin/releases` lists recent activations and rollbacks.
3. **Nothing is quarantined automatically.** Reviews already run under the bad
   bundle keep their status, and reviews `RUNNING` at rollback time finish
   normally. Find the affected population yourself: each review row records
   the `release_bundle_hash` and `playbook_hash` it ran under (the
   `reviews.playbook_hash-index` GSI serves the second), and
   [docs/audit-queries.md](docs/audit-queries.md) / `GET /api/audit` hold the
   matching investigations. Tell
   any attorney who received one of those outputs.
4. The one automatic `QUARANTINED` write is narrower: a review **submitted**
   under a bundle that was retired before its execution **started** is refused
   at execution start (see "Review quarantined because its submission-time
   bundle was retired before execution" below).
5. Ask the uploader to re-run an affected review; a re-run is a new review
   under the restored bundle.

**PLANNED, not built** (see [docs/implementation-status.md](docs/implementation-status.md)):
quarantining every review run under the bad bundle on rollback, a continuous
sweep that quarantines reviews landing `DONE` after it, a per-bundle
"quarantined reviews" count, and marking re-run originals `SUPERSEDED`.

Rollback is the immediate control; authoring a corrected new version comes
after the bad one is out of service.

### Suspending intake (deactivate without a successor)

Use this when you need to stop new reviews entirely: the **first-ever version
is found bad and there is nothing to roll back to**, or intake must stop during
an investigation before a replacement is ready.

**There is no deactivate route or button today.** Deactivating the active
bundle while keeping the playbook (and later re-activating it) is **PLANNED**
— see [docs/implementation-status.md](docs/implementation-status.md) and
ARCHITECTURE.md's "Release-bundle deactivate action". What you can do now:

| Situation | Action that exists |
|-----------|--------------------|
| A bad version exists and a known-good earlier version is available | **Roll back** (previous section) |
| Stop all new reviews, reversibly | Settings tab → set the **daily spend ceiling** to the minimum (1 cent; `POST /api/admin/spend-cap`). Every new submission is then refused with `429` before any spend. Clearing it (`null`) restores the deployment's `DAILY_SPEND_CAP_USD_CENTS`. Audited. On a deployment with no settings store, lower `DAILY_SPEND_CAP_USD_CENTS` and redeploy instead |
| Stop particular reviewers | **Users** tab → set their status to `suspended` (`PATCH /api/users/{sub}`) |
| Withdraw the playbook for good | **Remove** it on the Playbooks tab (`DELETE /api/admin/playbooks/{playbook_id}`). Submissions for it then get `503 "no active playbook"`. This is a **one-way door**: it deletes the playbook's version rows; bringing it back means uploading it again |

In every case, reviews already `PENDING` or `RUNNING` are not aborted; their
bundle was resolved at submission. To stop one, use its **Cancel**
(`POST /api/reviews/{review_id}/cancel`). Nothing is quarantined
automatically (see the previous section). When the problem is fixed, upload
and activate a corrected version, restore the ceiling, and tell reviewers the
tool is back.

### Onboarding a reviewer

This is the canonical admission path (see [ARCHITECTURE.md](ARCHITECTURE.md) → Authentication). A reviewer is anyone with access to submit documents for review; they are not admins. The pre-token Lambda checks `legal-admin@company.com` group membership and JIT-creates the active `users` row on first sign-in — there is no other non-bootstrap admission path.

> **Group-naming note:** The group `legal-admin@company.com` is a **misnomer** — it covers all ContractToaster users, not only admins. Non-admin reviewers must be in this group. The `is_admin` flag in the DynamoDB `users` row is the sole admin-privilege gate; group membership is only the access allowlist. See [ARCHITECTURE.md → Authentication](ARCHITECTURE.md#authentication--cognito-federated-to-google) for the authoritative note.

1. **Add to the Google group.** In Google Workspace admin console, add the user's `@company.com` account to the `legal-admin@company.com` group. The user must be in the group **before** they sign in; the pre-token Lambda will deny sign-in for a user not yet in the group.
2. **User signs in.** The user visits the Amplify URL and signs in via Google SSO. On successful sign-in, the pre-token Lambda confirms group membership and creates an `active` row in DynamoDB `users`.
3. **Verify the row.** Admin UI → Users → confirm the new user appears with `status=active`. The user can now submit documents for review.

If sign-in is denied with a `403` after the group add, confirm the group membership is visible in the Directory API (propagation can take a few minutes). Do not attempt to create the `users` row manually — let the Lambda create it on sign-in.

To revoke reviewer access, see "Deprovisioning a user" below or wait for the next sync run (≤ 1 hour) after removing them from the group.

### Adding a new admin

The admission path for a new admin is identical to onboarding a reviewer (above): the user must be in the `legal-admin@company.com` group before signing in. After sign-in creates their `active` row, an existing admin elevates them.

1. **Add to the Google group.** In Google Workspace admin console, add the user's `@company.com` account to the `legal-admin@company.com` group. This step must happen before sign-in — the pre-token Lambda checks group membership and will deny sign-in for a user not yet in the group.
2. **User signs in once via Google SSO.** The pre-token Lambda confirms group membership and creates their `users` row with `is_admin=false`.
3. **Existing admin elevates them.** Admin UI → Users → find the new user → toggle **Admin**.
4. The change is logged in `audit`.

There is no other path to admin. Do not edit the DynamoDB `users` table directly except in the documented emergency procedure below.

### Deprovisioning a user

Domain membership is not authorization (see [ARCHITECTURE.md](ARCHITECTURE.md) → Authentication), so removing access is an explicit action — a terminated or transferred employee must not retain access through a lingering token or a JIT-created row.

1. Admin UI → Users → find the user → set **status** to `suspended` for temporary removal or `deprovisioned` for a terminated/transferred user. This is the authoritative gate: the API rejects every request from a non-`active` user regardless of token state, and the next poll/upload fails closed.
2. **Revoke tokens.** Suspension/deprovisioning triggers Cognito global sign-out / token revocation for that user, so an outstanding access or refresh token cannot be replayed. Confirm the user can no longer reach an authenticated endpoint.
3. **Source of truth is the directory.** A periodic sync from Google Workspace/SSO marks users who are no longer in the directory (or no longer in the required allowlist/group) as `deprovisioned` automatically; this catches departures that never came through the admin UI. The sync also re-checks last-auth so dormant accounts surface for review. Do not rely on the sync alone for an urgent removal — suspend or deprovision in the UI immediately, then let the sync confirm.
4. **In-flight reviews.** Suspending or deprovisioning a user does not abort their running Step Functions executions — those finish and write their results so the audit trail stays complete. The non-active user simply cannot start new reviews, poll, or download outputs. If a security incident requires stopping in-flight work, stop the specific executions in the Step Functions console and mark the reviews `ERROR`.
5. The status change and any token revocation are logged to `audit`.

To re-enable a returning employee, set status back to `active`; they sign in normally and the directory sync stops flagging them.

### Adding a document to the corpus

**Mostly PLANNED.** Retrieval is dormant by owner decision
([docs/rag-dormant.md](docs/rag-dormant.md)), so no review reads a corpus
today and there is no Corpus screen in the admin UI. What exists is the
ingestion half, as an admin API: `POST /api/corpus` runs the real ingestion
pipeline (clause extraction, content-addressed `clause_id`s, polarity
separation, embeddings, staging-index ingestion, manifest hash) over
caller-supplied, already-extracted paragraphs and returns a **draft** staging
snapshot. It never activates the snapshot, and nothing activates one yet.

The target procedure, for when retrieval is revived: upload an executed
agreement with its document type (`executed-final`, `accepted-draft`,
`rejected-draft`), counterparty and date; Legal curates clause metadata
(`reusable_precedent`, `approved_use_scope`, polarity, supersession);
retrieval regression and leakage tests run against the candidate snapshot;
only then is it activated, and reviews record the snapshot they used. There is
no "retrain" step either way: the model is unchanged, only the precedent set.

### Viewing the audit log

`GET /api/audit` (admin) serves the [docs/audit-queries.md](docs/audit-queries.md)
catalogue as a query API: with no `query` parameter it returns the list of
investigations and their parameters; with one it runs that investigation
(key/index access only, `limit` clamped). There is **no Audit screen and no
CSV export** in the admin UI yet (**PLANNED**); call the route directly, or
query the DynamoDB table with the catalogue's queries.

### Audit table key change

The audit table's partition key is `partition` (the `YYYY-MM` month bucket)
and its sort key `timestamp` (`"{epoch}#{event_id}"`) — the shape every
writer puts and the DTS table has always had. AWS stacks synthesized before
this change declared the partition key as `pk`, so on those deployments
**every backend audit write failed** (DynamoDB rejects an item missing the
table's key attribute) and the table holds only the CI promotion rows, which
were written in the old `pk` shape.

A key change is a table replacement, and CloudFormation will not replace a
custom-named table in place, so the CDK gives the table a new logical ID
(`AuditLogTable`). The old resource leaves the stack under its `RETAIN`
policy — it is not deleted — and the new one is created under the same name,
which only succeeds once the old table is gone. On an environment deployed
before the change:

1. **Back it up.** `aws dynamodb create-backup --table-name contract-toaster-audit-<env> --backup-name audit-pk-shape-<date>`.
   Record the backup ARN on the change ticket; this backup is the only
   copy of the old promotion rows. (PITR does not survive table deletion
   beyond its own 35-day window; the on-demand backup does.)
2. **Delete the old table** with an operator role. The immutability
   policy denies `UpdateItem`/`DeleteItem` to every principal, not
   `DeleteTable`; treat this as a break-glass-grade action and record it on
   the ticket.
3. **Deploy** (`cdk deploy`). The new table, its GSIs and its stream are
   created; the stream ARN changes, so anything consuming
   `AuditTableStreamArn` picks up the new output on the same deploy.
4. **Verify** with an audited admin action, then `GET /api/audit` — the row
   must come back.

The old rows are not migrated: they are promotion records in a shape the
audit query API does not read. Restore the backup to a side table if one is
ever needed. A fresh environment needs none of this.

### Changing document retention

Admin UI → Settings → **Document retention** slider (0 days–3 years, default 90). On save:

- The retention purge worker deletes documents in `uploads`/`outputs` older than the new window, but only for **terminal** reviews and only for files **not under legal hold**. Setting `0` is a purge of all eligible stored documents — it will **not** touch documents whose review is still running or that are on hold.
- Each review snapshots the retention setting in force when it was created; changing the slider does not retroactively re-govern a review's documents against a stricter window mid-pipeline. Active executions are excluded from any purge.
- This affects documents and matched confidential substance fields. Per-review non-substantive facts in `reviews` (decision, cost, hashes, timestamps) are retained indefinitely and are unaffected. Confidential *substance* — clause text, rationale, model summaries, substantive critic deltas — is cleared or deleted with the document unless legal hold applies; see [docs/data-handling.md](docs/data-handling.md).
- The action is logged to `audit`. Lowering the window is destructive and cannot be undone — confirm before saving.

**Dual-control requirement for retroactive reductions.** A retroactive reduction — lowering the retention window below its current value — is a single-admin, immediately destructive action on unversioned S3 objects (deletes are real and irreversible). To prevent accidental or compromised-session destruction, retroactive reductions require one of the following before the sweep runs:

- **Saving a reduction parks it.** The requester must give a reason (required). Nothing is lowered yet: the reduction is listed on the Document retention panel as pending, with the requester, the reason, and the time it will apply. A second reduction cannot be requested while one is pending (409) — cancel the first.
- **Second admin confirmation.** A different admin, signed in as themselves, opens the panel and clicks **Confirm reduction** (twice — it is a two-step button). The requester's own Confirm button is disabled and the server refuses it (403); there is no field to type another admin's name. API: `POST /api/admin/retention/pending/{pending_id}/confirm`. The confirmation is logged to `audit` (`retention_reduction_confirmed`) with both actors, the old and new window values, and the reason.
- **72-hour delay with GC alarm.** If a second admin is unavailable, the reduction enters a *pending* state for 72 hours. The GC (General Counsel) alarm fires as soon as the reduction is parked, so Legal is aware before anything is deleted. **AWS:** the backend writes one `RETENTION_REDUCTION_REQUESTED` line to the App Runner application log; a metric filter counts it and the `contract-toaster-retention-reduction-<env>` CloudWatch alarm notifies the alarms SNS topic — subscribe the GC's address to that topic (it otherwise reaches only the `alarmsEmail` subscriber). **DTS:** set `RETENTION_ALERT_URL` to an Uptime Kuma push monitor that notifies Legal ([deploy/dts/README.md](deploy/dts/README.md)); unset, DTS has no out-of-band alarm and the reduction is visible only on the retention panel and in `audit`. The reduction applies itself at the end of the delay (the next purge sweep after it: the Lambda on AWS, the in-process sweep on DTS; audited as `retention_reduction_applied_after_delay`) unless any admin cancels it first with **Cancel reduction** (`POST /api/admin/retention/pending/{pending_id}/cancel`, audited as `retention_reduction_cancelled`).

Forward-looking changes — raising the window, or setting a future-effective date — are not retroactive reductions and continue to apply single-admin with immediate effect. Moving **to** `forever` is a forward-looking change (single-admin, immediate); moving **away from** `forever` to any finite window is always a retroactive reduction and requires dual control, same as any other reduction.

The dual-control / delay requirement is enforced server-side: `POST /api/admin/retention` never lowers the window for a reduction, and rejects the retired `second_admin_confirmation` field with 400. The authoritative policy and purge invariant are in [docs/data-handling.md](docs/data-handling.md) (purge invariant 5). The threat context (admin-UI XSS reaching this path) is in [docs/threat-model.md](docs/threat-model.md) → Malicious admin or compromised session.

**`forever` / indefinite preservation (issue #34).** In addition to the bounded 0-day–3-year window, `POST /api/admin/retention` accepts the literal setting `"forever"` — records snapshotted at it are never purge-eligible, at any age. Use it for a class of review that must stay answerable indefinitely (e.g. executed agreements a GC wants recoverable years later) rather than relying on the 90-day default. `GET /api/admin/retention` returns the full set of selectable options (`window_options`, including `forever`) alongside the current and default windows. The admin-UI slider surfacing this option as a selectable choice (rather than the API alone) is tracked separately.

### Placing and releasing a legal hold

A legal hold **overrides document retention**: a held review is never purged, regardless of the retention slider or a `0`-day setting. This exists to prevent evidence destruction; the authoritative policy lives in [docs/data-handling.md](docs/data-handling.md) → Legal hold.

**To place a hold:**

1. Admin UI → Document retention → pick the **review** → **Place legal hold**, with a matter reference and reason. (Corpus documents cannot be held: a corpus legal hold is PLANNED, not implemented — see [docs/data-handling.md](docs/data-handling.md) → Hold flags.)
2. This sets the per-review `legal_hold` flag. The purge worker skips anything with the flag set, even documents far past the retention window and even at retention `0`.
3. The storage layer is marked too: every object the review owns is tagged `contract-toaster:legal-hold=true`, which the bucket-policy deny reads; an object written for the review later while it is held is tagged as it is written. If the tagging fails the hold is not placed at all and the UI says so — retry. Application roles cannot delete held objects by bypassing the app.
4. The action is logged to `audit` with actor, target, matter reference, and reason.

**To release a hold:**

1. Only release on explicit instruction from counsel managing the matter. Admin UI → the held item → type the release reason (required; name who authorized the release and the matter reference) → **Release legal hold** (click twice to confirm). The reason is stored on the review row and in the audit entry. If the UI reports the release could not be applied to stored documents, nothing changed; retry, and if it persists check the service's S3 tagging permissions.
2. On release, the item returns to normal retention governance — it is **not** purged immediately; it becomes eligible for purge under the current window at the next worker run.
3. The release is logged to `audit`.

If a retention change and a hold ever appear to conflict, the hold wins. Never work around a hold by hand-deleting objects or bypassing object lock.

**Governance-bypass rule.** `s3:BypassGovernanceRetention` is reserved for MFA break-glass only. Any bypass session must carry a reason/ticket tag, emits CloudTrail/EventBridge alerts, and requires post-incident review. Do not use governance bypass to remove an object under legal hold; release the hold through the documented workflow first.

### Adjusting the daily spend ceiling

Admin UI → Settings → **Daily spend ceiling** (default `$20/day`). The dashboard shows today's spend against the ceiling. Once the cap is reached, new reviews are refused with a clear message until the next day; in-flight reviews finish.

The cap is enforced by an **atomic reservation**, not a pre-check: before a pipeline starts, the API conditionally increments a daily DynamoDB spend counter by a **worst-case estimate priced from the per-review caps** (max input tokens + the fail-closed output ceiling × both passes × every allowed attempt, at uncached pricing — the real token cost is not known until extraction, which happens later in the pipeline); if that would exceed the ceiling the increment fails and the review is refused. Actual cost is **settled** against the counter after the run (every model attempt is ledgered, including failures and retries). Reserving from the caps is what makes concurrent submissions safe — several uploads at once cannot each slip under the cap before any settles. Note this means the cap admits **one** reservation held at once at the default `$20` (~$11.06 reserved per review at the 175,000-token input cap, issues #144, #137, since issue #148 put the reviewer on the critic's Opus model — it was ~2 at ~$8.84 before), and ~20 typical reviews run one after another as each settles. A second submission while one review is in flight is refused until the first settles; raise the ceiling (below) where reviews are routinely submitted together. Since issue #658 the reservation is **not** an upper bound on settle: a large document on a model declaring a 128,000-token output cap can settle at ~$26.90, so settlement sometimes corrects *upward*. The documented max-reviews/day figure and that residual live with the per-review caps. The same reservation/ledger also governs **CI evaluation** Bedrock spend so the harness cannot bypass the ceiling.

**Users hitting the daily cap mid-day.** When a user receives a "daily limit reached" error on a legitimate review (not just a retry), the ceiling is full. Diagnose and resolve in this order:

1. **Check for phantom reservations first.** `GET /api/admin/spend` (the Settings tab shows today's figures) reports `outstanding_reservation_usd_cents`, today's reserved-but-never-settled remainder. There is no Cost ledger screen and **no reconcile action yet** (both **PLANNED**); until there is, a phantom reservation clears itself at the day boundary. A persistent outstanding remainder with no review in flight behind it (`GET /api/admin/health`) is an abandoned reservation inflating the counter. Do not edit the counter by hand — a blind edit races live reservations; raise the ceiling for the rest of the day instead (step 2).
2. **If no phantoms, the cap is legitimately full.** At the default `$20/day` ceiling, ~20 typical reviews (or one reservation held at once, since issue #148) exhaust the budget (see [ARCHITECTURE.md](ARCHITECTURE.md) → Cost shape for the arithmetic; one ~80-page review can settle at ~$27 and fill it on its own). If the daily volume is regularly hitting this, raise the ceiling:
   - Admin UI → Settings → **Daily spend ceiling** → increase (e.g. to `$50/day`, which allows ~4 concurrent reservations at ~$11.06 each, or ~50 typical reviews per day, while still bounding blast radius).
   - The new ceiling applies immediately; in-flight reviews unaffected.
3. **After a ceiling raise, put it back** the next day if phantom reservations were the cause; the counter starts clean at the day boundary.
4. Log the ceiling change to the audit record (the change writes an audit entry automatically).

If the cap fills during an abnormal burst (suspected runaway or injection attempt), do **not** raise the ceiling — leave it in place and investigate the cost outlier in the audit log.

**Clearing a stuck reservation.** If a pipeline dies between reserving and settling (e.g., the execution is aborted before the settle step), its estimate can sit on the counter as "phantom" spend, making today look more expensive than it is. To diagnose: compare the counter's reserved total against the sum of settled, ledgered attempts for the day. A persistent gap with no active execution behind it is an abandoned reservation. The admin reconcile action that would settle it to its actual (often zero) cost is **PLANNED**, not built. Do not edit the counter by hand, because a blind edit races live reservations. The daily counter resets at the day boundary, so a stuck reservation self-clears the next day; reconcile sooner only if it is blocking legitimate reviews under the cap.

### Duplicate submissions and idempotent retries

`POST /api/reviews` is **idempotent** by design (see [ARCHITECTURE.md](ARCHITECTURE.md)). A retry — client double-click, network timeout, mobile re-send — carries the same idempotency key: a **client-supplied key** if the client sends one (the robust path), otherwise one derived from uploader + file hash + active release-bundle hash + a fixed-width timestamp bucket. Because a derived key would change at a bucket boundary, the API checks **both the current and previous bucket** for an existing submission before creating one, so a retry that straddles a boundary still collides instead of double-running. The API first creates or fetches a submission record. Spend is reserved once per `review_id`, the upload pointer and execution ARN/status are stored on that record, and retries perform an idempotent "ensure execution started" against the deterministic Step Functions execution name. A duplicate does not start a second pipeline or reserve spend twice: it returns the **existing** review. A deliberate **re-review of the same file is an explicit "review again" action** that mints a fresh key on purpose — it is not something a retry can trigger. There is no SQS buffer or DLQ on the entry path to inspect — the API talks to Step Functions directly.

Operationally this means: if a user reports "I submitted twice," expect to find **one** submission, **one** review, and one execution in the Step Functions console. If a submission has no execution ARN, rerun the admin "ensure execution started" action; do not create a second review. If you genuinely see two executions for the same submission, that is a bug (the key was not stable) — capture the two execution names and the request log for that review ID rather than just deleting one.

### Model recertification (quarterly)

The model is governed by an explicit **model-policy matrix** ([ARCHITECTURE.md](ARCHITECTURE.md) → Model selection), not an automatic "newest/best" choice. The pinned matrix (today Opus 4.8 on both the reviewer and the critic pass, in `us-east-1`, with any fallback separately approved) is re-examined **every quarter**, and unconditionally whenever AWS announces a model change affecting our pin.

> **The embedding model is NOT part of this recurring obligation today.** Retrieval is dormant by decision and nothing is embedded, so there is no embedding model to recertify and no GC approval owed for one. The obligation **re-activates the moment retrieval is revived** — at which point a change to the embedding model (or any re-embedding) requires admin (GC) approval and a new corpus snapshot version, because it changes retrieval and therefore legal output. See [docs/rag-dormant.md](docs/rag-dormant.md) §5.4 and [ARCHITECTURE.md](ARCHITECTURE.md) → Retrieval status.

1. Review what AWS now lists in Bedrock for the region. New entries do **not** auto-adopt — the current pin stays in force until a candidate clears this process.
2. If considering a change, run the candidate through the evaluation harness / gold test set (see [ARCHITECTURE.md](ARCHITECTURE.md) and the eval docs) and compare decisions, false-positive rate, and redline-patch behavior against the incumbent. Recertification is a gated regression test, not a console toggle.
3. Re-confirm the **request contract** for the chosen model: exact pinned **single-region native** model ID (never a `global.`/`us.`/`eu.`/`apac.` inference profile), and the request schema with unsupported sampling params omitted (`temperature`, `top_p`, `top_k`; verify the equivalent for any candidate). Account for adaptive-only extended thinking if used.
4. **Re-verify and record the granted on-demand quota** for each pinned model (AWS Console → Service Quotas → Amazon Bedrock). Update `model-policy/bedrock-us-east-1.json` with the current `granted_tpm` and `granted_rpm` values and re-derive `review_throughput_ceiling` and `max_eval_parallelism` (derivation formulas are inline in the artifact). If quota has changed — either increased by a prior request or adjusted by AWS — update the eval harness rate-limit settings before running CI. An outdated quota figure causes the harness to throttle (too aggressive) or waste CI time on unnecessary serialization (too conservative). This step is **required** each quarter even when the model pin is unchanged.
5. Record the recertification outcome — primary model ID, critic model ID, optional fallback, granted quota figures, derived throughput ceiling and eval parallelism, date, who certified, eval results, and cost assumptions — in `audit`, even when the outcome is "no change; pin reaffirmed".
6. Adopting a new model is a config change that ships through normal CI and promotion (build → sign → ECR → promote a digest), not a hot edit in the console.

## Reviewer workflow guidance

### Running a review again with the same settings

A review often needs a second run: it burnt, an admin activated a different
playbook version, or you want the same document reviewed at a different markup
intensity. Before issue #70 that meant re-selecting the contract type, the
markup dial, the footnote audience and re-typing your instructions from memory.

**Where the control is.** Two places, and both do the same thing:

- on the **Review tab**, beside *Toast another slice* on a burnt review — that
  key clears the failure, *Run again* clears it **and** puts your settings back;
- on the **History tab**, the ↻ action on any row (accessible name: *"Run again
  with this review's settings"*). It switches you to the Review tab and prefills
  from there.

**What comes back.** The contract type, the markup dial, the footnote audience
and the per-review instructions that review ran under — read from the review's
own record (`GET /api/reviews/{id}`), not from whatever your controls happened
to be set to. A review that ran at the default markup intensity comes back as
**Medium**, which is the setting that sends no instruction at all — the same
request it originally made.

**What does not come back: the document.** The picker stays empty and says so:
*"Choose the document again — Run again restores your settings, not the file."*
Choose the file again and press the lever. Nothing is submitted until you do.

This is deliberate (owner decision, 2026-09-13), and it is worth knowing why,
because the alternative looks free and is not:

- The input document is served as a **presigned URL on the storage origin**, and
  the app's Content-Security-Policy `connect-src` does not allow the page to
  read another origin on either deployment target. The existing *Download the
  input document* action works because it is a link the browser navigates, which
  that policy does not cover; a background fetch is a different thing and would
  be blocked in production.
- Every presign **spends one of your daily document-download slots** (a day is
  the UTC calendar day: the count resets at 00:00 UTC, not at local midnight)
  and writes
  a `review_input_downloaded` audit row. A silent re-fetch would have charged
  you for a download you never asked for and put a document read in the audit
  log that nobody performed.

**If it says "We couldn't restore those settings just now."** The record could
not be read — transient, and nothing was lost: the review you pressed it from is
still on screen and your controls have not moved. Press it again, or set the
four controls by hand.

**If it says "That review is still running."** You pressed ↻ while a review was
in flight on the Review tab. Restoring settings clears the Review tab, and
clearing it would take the running review off your screen without stopping it on
the server — it would keep running, and keep costing, with nothing on screen to
watch it or to save its result. So the press is refused and the running review
is left alone. Wait for it to finish, or press *Stop review* first, then press ↻
again.

### Counterparty sent a PDF — what to do

v1 accepts `.docx` only. If a school or counterparty sends a PDF, the tool rejects it with a format-specific message (not the generic hostile-file error — see [ARCHITECTURE.md → Wrong-format rejection UX](ARCHITECTURE.md#wrong-format-rejection-ux--pdf-and-legacy-doc-v1-scope)). The reviewer should take one of the following paths:

**Preferred path — request the .docx original from the school.**
Contact the school or counterparty and ask them to send the Word (.docx) document directly. Most schools author the agreement in Word and have the `.docx` available; the PDF is often an export for transmittal. Email template:

> "Thank you for sending the agreement. To process it through our review tool, we need the original Word (.docx) file rather than the PDF export. Could you please send the .docx version?"

This is the recommended path. A `.docx` sourced directly from the school retains any tracked changes the school applied, which is important for the review.

**Fallback — PDF-to-.docx conversion (use with caution).**
If the school cannot or will not provide the `.docx` original, a PDF can be converted to `.docx` using Word (File → Open → select the PDF) or Adobe Acrobat (Export → Microsoft Word). **Important caveats before submitting a converted file:**

- **Tracked changes are not preserved through PDF conversion.** A PDF is a flat rendered representation; it does not carry the `.docx` revision history. A converted `.docx` will show the school's changes as plain text, not as tracked-change marks. The review tool will still diff against your standard form and flag deviations, but the attorney should be aware that the revision history visible in a native `.docx` is absent.
- **Conversion fidelity varies.** Complex tables, special characters, footnotes, and non-standard fonts can convert imperfectly. Review the converted document for obvious formatting errors before submitting.
- **Scanned PDFs (image-only) require OCR.** A scanned PDF contains no machine-readable text; Word's PDF import will attempt OCR, but accuracy varies. Prefer the `.docx` original if the school can provide it.

After conversion, open the `.docx` in Word, do a quick visual pass, and then upload it. Note in your review record that the file was obtained via PDF conversion (not from the school's `.docx` original) so the context is preserved.

**Counterparty sent a legacy `.doc` file (Word 97–2003).**
The tool also rejects legacy `.doc` binary files with a tailored message. The fix is straightforward: open the `.doc` in Word, save it as `.docx` (File → Save As → Word Document), and re-upload. Tracked changes and most content should survive this conversion intact; verify visually before submitting.

### Internal-notes marker on a generated redline

Issue #513 retired the attorney-approval framing this procedure used to describe, and the export
marker is no longer unconditional. A generated redline `.docx` carries an **internal-notes export
marker** — *"contains internal notes — not for external transmission"* — **iff** that review's
notes mode actually put internal-audience content in scope (`internal`/`both`; today unreachable in
production while issue #572's `NOTES_MODE_ENABLED` kill switch is off, so every review currently
produces a document with no marker in any part). The marker carries no approval semantics: nothing
in this product requires or enforces attorney approval, and the marker does not gate, sign, or
record anything. Placement is the same on every generation path — the running every-page
header/footer, for first-party and counterparty (third-party) paper alike (issue #629 moved
third-party onto the shared block compiler). No delivered redline you will ever hold carries a
cover page: that placement belonged to the standalone writer used for fixture generation, which
issue #631 deleted (retired 2026-09-02).

**There is no de-marking procedure, and none is coming.** The marker is not decoration on top of an
otherwise-safe document — it is a signal that the document's footnotes and rationale text actually
carry internal-audience content, placed there because the notes mode asked for it. Deleting the
marker text from the header/footer would not delete that content; it would just
make an internal-notes document LOOK external-safe while still carrying internal-audience commentary
a counterparty was never meant to see. Do not edit a marked `.docx` to remove the marker and send it
on.

**If a generated redline carries this marker:** treat that specific export as not for external
transmission, full stop. If the counterparty needs the substance of the review, that means a
different export — one generated with a notes mode that excludes internal content in the first
place — not an edited copy of the marked one. If you are unsure whether a document in hand carries
internal notes, do not guess: check the notes mode the review was submitted with, or re-run the
review with notes mode set to exclude internal content.

**What a ship-ready document actually contains, per notes mode (issue #524, epic #519).** The
marker answers "is this copy for us?" — it does not answer "what is in it?". A review's **notes
mode** decides both, and it is chosen per review on the Review tab (issue #523):

| Notes mode | Footnotes in the delivered `.docx` | Export marker | Carries content written for us only? |
|---|---|---|---|
| `none` | none at all — bare tracked changes (`word/footnotes.xml` is omitted, not emitted empty) | absent | No |
| `external` | the counterparty-facing rationale per applied change, unmarked | absent | No |
| `internal` | your own team's note only, behind `[INTERNAL] NOT FOR THE COUNTERPARTY:` | present | **Yes** |
| `both` | both notes against the same change, external first — only the internal one marked | present | **Yes** |

The last two rows are the documents that are not the version to send externally; the first two were
never given internal-audience content to hold. (What the tool never does is bless the sending: the
substance of any redline is still yours to review before it leaves — nothing here enforces,
requires, or records approval.) `internal` and `both` are the two modes that put your own reasoning
in the file, and they are exactly the two that carry the marker. Both are unselectable
in production while issue #572's `NOTES_MODE_ENABLED` kill switch is off, so every review run today
lands in the top two rows and produces a document with no marker in any part. Third-party
counterparty paper renders no internal footnote at all today — see
[docs/output-contract.md → Which rationale becomes a footnote](docs/output-contract.md#which-rationale-becomes-a-footnote-the-reviews-notes-mode-issue-522-epic-519-item-d)
for that path's per-mode behaviour.

**Accepting all tracked changes does not strip the footnotes — it promotes them.** Each footnote
reference is emitted inside the change's `<w:ins>` run while the footnote body is ordinary
untracked text, so accepting all changes turns a footnote into plain body text rather than removing
it. That is deliberate (a footnote that vanished on accept-all would take the counterparty-facing
rationale with it), and it is why **"accept all changes and send it" is not a way to clean an
internal-notes document**: in an accept-all-then-send workflow the `[INTERNAL]` marking in the
footnote text is the last thing standing between your note and the counterparty. There is no
clean-copy conversion step to run; the clean copy is a review run in `none` or `external` in the
first place.

**The download filename is not a signpost.** A redline downloads as `<original name>-redline.docx`
in every notes mode (`backend/src/download.py::redline_filename_for`) — the filename does not say
whether the document carries internal notes, and epic #519's signposted-filename idea did not ship
(`frontend/src/notesMode.ts` records the same thing for the submission UI). The in-document marker
and the review's own notes mode are the only signals; a file sitting in a downloads folder tells
you nothing on its own.

See [docs/output-contract.md → Tool-recommendation framing and the internal-notes export marker](docs/output-contract.md#tool-recommendation-framing-and-the-internal-notes-export-marker-issue-513) for the policy rationale and [docs/threat-model.md → External-communication guardrail](docs/threat-model.md#external-communication-guardrail) for the threat framing.

## Incident response

### Bedrock returns errors

Check the App Runner logs (CloudWatch log group `/aws/apprunner/contract-toaster/*`). Common causes:

- **AccessDeniedException** — Bedrock model access not enabled. See bootstrap step 1.
- **ThrottlingException** — Hit Bedrock per-account quota. The pipeline and the eval harness both perform exponential-backoff retries on `ThrottlingException`; these retries are **classified separately from genuine errors** and do **not** fire the `bedrock-invocation-errors` alarm. A sustained quota-pressure signal fires the dedicated `bedrock-throttle-retries` alarm instead (threshold: 5 `ThrottlingException` retries per 5-minute window). Check the `bedrock-throttle-retries` CloudWatch alarm and the `model-policy/bedrock-us-east-1.json` artifact: if the granted quota has changed or the eval harness is running without the rate-limiter, that explains the pressure. As a short-term stopgap, the backend retries with exponential backoff until the quota window refreshes. For a sustained fix, request a quota increase via AWS Support (AWS Console → Service Quotas → Amazon Bedrock → "Tokens per minute for claude-opus-4-8") and update `model-policy/bedrock-us-east-1.json` once the increase is granted.
- **ValidationException with "input is too long"** — This exception from the model layer indicates **cap misconfiguration** in step 14 of the pipeline, not a document that is simply too large. The step-14 cap check (see [ARCHITECTURE.md → Data flow](ARCHITECTURE.md) step 14) is the single authoritative failure point for oversized documents: when a document's assembled prompt would exceed `max_input_tokens`, the review terminates *before any model call* with `status=ERROR` and `reason=document_too_large`, and the user sees that outcome directly. A model-side "input is too long" ValidationException is therefore unreachable in correct operation. **If this exception fires in production, the `max_input_tokens` cap is misconfigured** (set too high relative to the model's actual context limit) — correct the cap value in the active model-policy configuration and redeploy. There is no document-splitting or segmentation procedure; that is not the remediation path. Affected reviews will have landed `ERROR` with `reason=document_too_large` if the oversized-document check worked; if the cap was misconfigured and the exception escaped to the model layer, treat it as an operational incident (cap repair + re-run of affected reviews).

### Review quarantined because its submission-time bundle was retired before execution

When a release bundle is rolled back or retired between the moment a user submits a review (step 3) and the moment the Step Functions execution begins (step 10), the pipeline detects that the bundle recorded on the submission record is no longer `active`. Rather than silently running under the newly active bundle, the review transitions to `QUARANTINED` with reason `submission_time_bundle_retired`. This is the defined behavior — see [ARCHITECTURE.md](ARCHITECTURE.md) data-flow step 10.

**Who sees this.** The review lands in `QUARANTINED` status before any LLM work runs. The concurrency slot and unspent spend reservation are released. The user is shown a `QUARANTINED` result with a message that the bundle in effect when they submitted is no longer active.

**Operator steps:**

1. **Confirm the rollback was intentional.** Open Admin UI → Release bundles → version history and confirm that the bundle retirement was deliberate. If the bundle was retired by accident, re-activate it: one click restores it to `active`, and the user can re-submit.
2. **Notify the user.** The user must re-submit their document explicitly against the now-active bundle. There is no automatic re-run: a re-run would use a different bundle than the one in the original idempotency key, which is a deliberate re-review, not a retry.
3. **Log the incident.** The `audit` table records the `QUARANTINED` transition with reason `submission_time_bundle_retired`, the review ID, the retired bundle hash, and the active bundle hash at the time execution started.
4. **Mark the original `SUPERSEDED` after replacement.** Once the user re-submits and the new review is `DONE`, mark the quarantined original `SUPERSEDED` so the audit trail is linked.

If you are seeing a large number of reviews quarantined for this reason, check whether a bundle rollback happened without prior notice to active reviewers. Consider temporarily holding further bundle activations until in-flight reviews drain (see "Rolling back a bad playbook or prompt" above for the rollback procedure and reviewer-notification steps).

### Reviews are stuck in PENDING / RUNNING

Reviews run in a Step Functions execution, so most failures self-classify: a failed stage transitions the review to `ERROR` with the failing stage recorded. Find the review's execution in the Step Functions console to see exactly which stage failed and why. Three distinct stuck observations, each with a different remediation:

**Observation 1 — PENDING with no `execution_arn`.** The submission record exists but no Step Functions execution was ever started (e.g. a crash between upload persistence and `StartExecution`). The orphan reconciler automatically re-runs "ensure execution started" for stale ARN-less submissions. The stale-`PENDING` alarm fires only if that automatic re-drive keeps failing — at which point inspect the submission record and run the admin "ensure execution started" action manually (it calls `StartExecution` with the deterministic name and records the resulting ARN or existing execution). As a last resort, an admin can mark the review `ERROR` and the user re-uploads.

**Observation 2 — PENDING with a dead ARN (PENDING-with-dead-ARN).** The review row is `PENDING` and has an `execution_arn`, but the Step Functions execution is in a terminal status (`FAILED`, `TIMED_OUT`, or `ABORTED`) — the execution died before its error-handling states ran, so the review row was never transitioned. This case is invisible to the missing-ARN alarm (there is an ARN) but is caught by the reconciler's DescribeExecution check: the reconciler calls DescribeExecution on non-terminal reviews with an ARN and, on finding a terminal execution status, transitions the review to `ERROR`, releases the spend reservation, and releases the concurrency slot. The stale-`PENDING` alarm covers this case — a `PENDING` review whose ARN resolves to a terminal execution is treated as a stuck review. If you see this, no manual action should be needed once the reconciler runs; if it persists, inspect the execution history in the Step Functions console for the root cause.

**Observation 3 — Stale RUNNING (execution timeout fired; slot recovery).** The review row is `RUNNING` and the Step Functions execution age exceeds the state-machine-level execution timeout. The execution-level timeout automatically terminates the execution to `TIMED_OUT`, which the reconciler then detects (same dead-execution path as Observation 2) and resolves to `ERROR` with slot and reservation release. The stale-`RUNNING` alarm fires when a `RUNNING` review's execution age exceeds the execution-level timeout; this pages on-call for investigation. The slot-reaper / semaphore lease TTL reclaims any leaked concurrency slot independently of the reconciler so subsequent reviews are not permanently blocked. If the alarm fires: confirm the execution timed out in the Step Functions console, check for upstream causes (Lambda OOM, Fargate SIGKILL, Bedrock throttle loop), and verify the reconciler has run and transitioned the review. If the concurrency cap shows saturation after a timeout event, force a slot reconcile from the admin UI.

**Reconciler scan cap and resume cursor (issue #229).** Both reconciler scans follow `LastEvaluatedKey` and are bounded per run: 25 pages, or 45 s per table checked before every item (so a page of ~1,000 reviews cannot overrun the 2-minute Lambda timeout; two scans at 45 s leave 30 s for the one in-flight item, the cursor write and the cold start). A stop logs `orphan_reconciler scan cap reached: cap=pages` or `cap=time`, naming the table. Terminal rows never leave these tables, so the scan does not restart at the front: each run saves a resume cursor in a checkpoint item (`orphan-reconciler-cursor#reviews` and `orphan-reconciler-cursor#review_submissions`, in the semaphore table, which the function already writes) and the next run continues from it. When a scan reaches the end of the table the item is deleted and the following run starts again from the front, so every row is reached once per full sweep. A table larger than one run's cap therefore takes several runs (2 minutes apart) per sweep; a cap line on every run is expected for a large table, not a fault. If a cursor cannot be read or written the run logs `cursor unreadable` / `cursor not saved` and scans from the front: still correct, but rows beyond the cap are not reached, so investigate the semaphore-table grants. To force a sweep from the front, delete the two checkpoint items.

### What a redeploy does to running reviews (Docker Compose target)

Everything in "Reviews are stuck in PENDING / RUNNING" above is the **AWS
target**, where a review is a Step Functions execution that outlives the
container and `infra/lambda/orphan_reconciler` can ask whether it is still
alive. On the **Docker Compose target** a review runs on an in-process thread
pool inside the API container itself (`backend/src/pipeline_runner.py`), so a
redeploy, an OOM kill or a plain `docker compose restart` takes the run away
with the process. Before issue #62 nothing was left to write a terminal: the
row stayed `RUNNING` forever, History showed a review that never ended, the
worst-case spend reservation was never settled, and `GET /api/admin/health`
counted it as in-flight indefinitely.

Two automatic halves now cover that, both in `backend/src/main.py::_lifespan`:

- **On the way out.** The runner pool is shut down without waiting and
  without letting queued work start, and a cancel intent is recorded for
  every review it was still holding — so the model client's cancel
  checkpoints stop spending during the container's grace period.
- **On the way back in.** `backend/src/runner_recovery.py::recover_orphaned_reviews`
  runs once, before the purge cadence. Every non-terminal review that is not
  a Step Functions run and whose row was last written *before this process
  started* becomes `ERROR` with `reason=runner_restarted`; its spend
  reservation is settled through the same function the cancel route uses, and
  an audit row is written with `action=review_runner_restarted`.

**What the operator should expect after a redeploy.** A count line in the
container log —
`RUNNER_RECOVERY: recovered N review(s) left running by a previous process`
— and nothing else; review identifiers are in the audit table, not the log.
The reviewers of those reviews see "The service restarted while your review
was running" and are told to start again. Nothing needs doing by hand.

**When it is worth looking.** If reviews are still stuck `RUNNING` after a
restart, check that `DEPLOY_TARGET=dts` is set (recovery is skipped on the
AWS target by design) and look for
`RUNNER_RECOVERY: orphaned-review recovery could not run; API continues`,
which means the boot read itself failed and the API came up anyway. If N is
large after every deploy, the deploys are landing on top of live reviews.
Nothing drains them automatically: pause autopull and wait for the queue to
empty first (see "Coolify deployments and autopull" below).

### Coolify deployments and autopull (Docker Compose target)

A Coolify-hosted Docker Compose deployment (`deploy/dts/docker-compose.coolify.yml`)
is rolled forward **from the box itself** by `coolify-autopull`, a systemd
timer that runs `deploy/dts/autopull/coolify-autopull.sh` every five minutes.
Installation, the env file and every operating command are in
[deploy/dts/README.md → Automatic roll-forward from the box](deploy/dts/README.md#automatic-roll-forward-from-the-box).
What an operator needs to know:

- **How it rolls forward.** `dts-image-publish.yml` publishes `:latest`
  images only after a green CI run for a **push** to this repository's
  `main`. Each autopull run pulls them; if the backend and frontend disagree on
  `org.opencontainers.image.revision` it waits. When the digests change it
  checks, through the GitHub compare API, that the new revision is on the
  `main` of `AUTOPULL_GITHUB_REPO` (`identical` or `behind`). If it is not, or
  the check cannot be made, it **refuses**: it re-tags the images back to the
  last rolled-out digests and exits 1. Leave `AUTOPULL_GITHUB_REPO` unset and
  this check is skipped, so set it. It then checks the digests' keyless cosign
  signature from the publish workflow: by default (`AUTOPULL_COSIGN=warn`) an
  unsigned image or a box without cosign only logs a warning, and
  `AUTOPULL_COSIGN=enforce` refuses the rollout like the check above; how to
  flip it is in
  [deploy/dts/README.md → Signature verification](deploy/dts/README.md#signature-verification-cosign).
  The publish workflow's signing step runs after the push and is **non-blocking
  until one signed run has passed** (`continue-on-error`): a failed signing step
  (the runner cannot reach Fulcio, Rekor or the OIDC endpoint) shows as a warning
  annotation, not a red publish job, and `:latest` is already out and unsigned
  (fine in `warn`, refused under `enforce`). Remove that line from the workflow
  once a signed run has succeeded.
  Otherwise it calls Coolify's restart endpoint on localhost, waits up to `AUTOPULL_VERIFY_SECONDS` (default 420)
  for healthy containers at the new revision, and rolls back to the previous
  digests if they never get there.
- **A rollout restarts in-flight reviews; there is no drain.** The restart
  replaces the API container, and reviews run on a thread pool inside it.
  Every review that is `PENDING` or `RUNNING` at that moment ends `ERROR` with
  `reason=runner_restarted` when the new container starts (see "What a
  redeploy does to running reviews" above), and its uploader has to submit it
  again. Autopull does not wait for the queue to empty. If that matters,
  **pause autopull** first, wait until `GET /api/admin/health` shows nothing
  in flight, then roll forward by hand.
- **Pause and resume.** `systemctl stop coolify-autopull.timer` pauses it (a
  run already in progress finishes); `systemctl start coolify-autopull.timer`
  resumes it, and the next run rolls out whatever was published meanwhile.
  To roll forward by hand while paused, run
  `systemctl start coolify-autopull.service` once. To pin a commit instead,
  change the Coolify compose image tags from `:latest` to `:<short-sha>`.
  While the timer is stopped, the `AUTOPULL_HEARTBEAT_URL` monitor reports a
  missed heartbeat, which is expected.
- **Demo logins.** The first bootstrap of a deployment seeds `admin/admin` and
  `user/user`, and only the first: they do not come back once deleted. On any
  deployment reachable from the internet, delete them as
  [deploy/dts/README.md → Demo users, seeded once](deploy/dts/README.md#demo-users-seeded-once)
  describes.

### A wrong decision was rendered

This is the case the audit log is designed for — but **what's actually available depends on the
review's retention window** (`retention_window_at_creation`; admin-configurable, including a
`forever` / indefinite-preservation setting — see [docs/data-handling.md](docs/data-handling.md)
→ "Document retention and purge safety"; the answerable/not-answerable boundary is spelled out in
[docs/audit-queries.md](docs/audit-queries.md) → "Substance retention boundary"). Check which tier
you're in before promising a requester the reasoning is recoverable:

**Still inside the review's retention window (or its window is `forever`).** Full substance is
available. From the admin UI:

1. Pull up the review.
2. Click **View audit detail** — see the release-bundle hash, playbook hash/version, prompt hash/version, standard-form hash, model-policy hash, corpus snapshot, scanner rules, token counts, `verdict_summary`, and `issue_rationale_text`.
3. Determine whether the issue is:
   - **Playbook gap** — add a topic, an acceptable variation, or a structured hard rejection. Cut a new draft playbook and activate only through the release-bundle gates.
   - **Retrieval gap** — relevant precedent wasn't in the active corpus snapshot. Add it to a draft corpus snapshot, curate, test, and activate.
   - **Model error** — log it, raise with Anthropic if pattern emerges, consider re-prompting.
4. If the review is being relied on, tell its attorney not to rely on it, activate the corrected version, and have it re-run. There is no product action that marks a review `QUARANTINED` or `SUPERSEDED` by hand yet (**PLANNED**); record the decision in the incident note.

**Past the review's retention window.** The purge worker has already cleared `verdict_summary` and
`issue_rationale_text` from the row and deleted the uploaded document, redline, and
`analysis_report` from S3 (purge invariant 4). **View audit detail** still shows the hashes,
`decision`, and `attorney_disposition` — enough to prove *that* the same playbook/prompt/corpus
inputs would recur under a re-run, and to still act on steps 3–4 above at the bundle level (a
playbook or corpus gap doesn't require the specific review's own text to fix going forward). What
it cannot do is recover *why* the attorney accepted or rejected that specific draft, or reproduce
the draft's actual text — that reasoning is gone, not merely hidden. Don't promise a requester it
can be pulled up; say so and point them at the boundary explanation in
[docs/audit-queries.md](docs/audit-queries.md).

**If this keeps happening for a class of review that matters** — e.g. executed agreements a GC
wants answerable years later — the fix is to set that environment's default retention window (or
the window for reviews meeting a criterion your process applies before submission) to `forever`,
not to try to recover reasoning that's already been purged. See "Changing document retention"
below.

### Output flagged for prompt/policy leakage (output scanning alert)

Before any `.docx` is generated, model output is scanned for prompt leakage, internal-policy/playbook leakage, and excessive precedent quotation (retrieved precedent is treated as untrusted, too — see [docs/threat-model.md](docs/threat-model.md) → Prompt injection). When the scanner flags a review:

1. **The flagged output is not released.** The review does not produce a downloadable redline; it terminates as `ERROR` with `reason=leakage_detected` — a failure, not a legal decision (there is no retry for a leak; see [ARCHITECTURE.md](ARCHITECTURE.md) → review statuses). Confirm no attorney has already pulled the output.
2. Open the review's audit detail: which scanner rule fired, the active release bundle, and the precedents retrieved. Do **not** paste the raw flagged output into CloudWatch, Slack, or a ticket — it may contain the system prompt or confidential clause text. Inspect it in the controlled admin view only.
3. Triage the cause:
   - **Injection via the uploaded document or a corpus precedent** — hostile text instructed the model to reveal its prompt. Treat retrieved precedent as untrusted too: if a corpus document is the source, quarantine the corpus snapshot and re-run affected reviews after a clean snapshot is active (see "Rolling back a bad playbook or prompt" for the quarantine-and-re-run pattern).
   - **Prompt/playbook regression** — a recent release bundle is over-quoting policy. Roll it back (see "Rolling back a bad playbook or prompt").
4. Log the incident in `audit` with the review ID, the rule that fired, and the disposition. If a leak was actually delivered to a user before the scanner caught a sibling case, escalate via your organization's standard security path.

### Audit-table denied-mutation alarm

The `audit` table is append-only: `UpdateItem` and `DeleteItem` are denied to all application roles, and entries stream to the object-locked `audit-archive` bucket (see [docs/threat-model.md](docs/threat-model.md) → Audit integrity). A CloudWatch alarm fires on any **denied** mutation attempt against the table.

1. A denied `UpdateItem`/`DeleteItem` is **expected to never happen** in normal operation — every legitimate write is a conditional `PutItem`. Treat a fired alarm as a potential integrity event, not noise.
2. From CloudTrail (management events), identify the principal that attempted the mutation, the time, and the source. Cross-check against the object-locked `audit-archive` copy: the archived stream is the tamper-evident source of truth and must still match.
3. If the principal is an app role, this indicates a code path attempting a forbidden write (bug or compromise) — capture it and treat as a security incident; do not "fix" by widening the table's IAM policy.
4. If the principal is a human/break-glass role, confirm it was an authorized investigation and record the justification in `audit`.

Never grant `UpdateItem`/`DeleteItem` on the `audit` table to resolve an alarm. The denial is the control working.

### CI build or promotion failed

CI (CodeBuild or equivalent) shows the failure in its console with build/test/scan logs. A failed CI run **does not** change production — prod keeps serving its currently pinned digest. Common causes:

- Test or security-scan failure → fix on a branch, PR, merge; CI re-runs.
- Image signing failure → no signed digest is published, so there is nothing to promote; investigate the signing step before retrying.
- Dockerfile build error → fix on a branch, PR, merge.

If a **promotion** fails (the `cdk deploy --context imageDigest=...` step), the digest may be unsigned/tampered or App Runner could not start the new image. App Runner keeps the previous digest running. Re-promote the last-known-good digest (see "Rolling back a code deploy") to be certain, then diagnose the bad image. Missing env vars or IAM gaps are still fixed in CDK and applied with `cdk deploy --context env=<dev|prod>`.

### Total outage / emergency procedure

If the service is down and no admin is available:

1. Anyone with AWS console access can pause the App Runner service to prevent further damage.
2. Reach the on-call engineer via `legal-eng@company.com` (owned by the legal admin (General Counsel); backup: your IT operations contact on-call). For after-hours P0 outages, send a direct message to the GC and to your IT on-call lead.
3. If no admin can sign in (lost seed admin, non-active account, Cognito problem), use the **break-glass procedure** below. Do not hand-edit the `users` table with ad-hoc credentials.

### Break-glass: restoring admin access

There is **no dedicated CDK-managed break-glass IAM role for v1** (issue #229). An earlier `AuthStack` revision created one whose trust policy used a managed-policy ARN (`arn:aws:iam::aws:policy/AdministratorAccess`) as its `FederatedPrincipal` — an invalid IAM principal that would have failed `CreateRole` at deploy time, so that path had never actually been exercisable. There is also no real IAM Identity Center permission-set ARN or SAML-provider ARN available yet to wire a proper dedicated role, so break-glass instead uses the **`AdministratorAccess` SSO permission set already granted for this account** (the access-request fulfilment record that grants it is kept with the operator's own records, not in this repository) — MFA-enforced by the SSO identity provider on every sign-in, used narrowly for this procedure only.

1. Sign in via the SSO portal using the `AdministratorAccess` permission set (MFA is enforced by the SSO identity provider). Note the reason/ticket you are acting under.
2. Set `is_admin=true` on the relevant `users` row (by `cognito_sub`, or reconcile by `email` if the user has signed in at least once) via the DynamoDB console or CLI.
3. **Manually** record an `audit` entry with `reason=emergency-override`, actor, target, session reason/ticket, and timestamp — there is **no** automated CloudTrail → `audit` mirror for this path (every AWS API call under the session is still logged as a CloudTrail management event automatically, unconditionally, but that is not the same as an application `audit` row). Treat a missing `audit` row as an incident; do not continue broad break-glass work silently.
4. Sign back in through the app as that admin and confirm normal admin access; then sign out of the SSO session.

This is the only sanctioned path to admin outside the in-app Users screen. `AdministratorAccess` is dev-account convenience, not least-privilege — before promoting to prod, replace it with a dedicated least-privilege Identity Center permission set (or SAML-federated role) scoped to break-glass only, and run one live drill of the path (recorded per this runbook's bootstrap-acceptance philosophy).

## Backups and recovery

- **DynamoDB.** Point-in-time recovery enabled on all tables; restore any table to any second within the last 35 days via console or CLI.
- **S3.** Versioning enabled on `corpus` and `audit-archive`. Object lock in **governance** mode on `corpus` and `audit-archive` (a holder of `s3:BypassGovernanceRetention` can override only through MFA break-glass). Held objects also carry an S3 Object Lock legal hold or protected hold tag. `uploads` and `outputs` are intentionally not versioned; their lifetime is the admin-configured document-retention window (0–3yr, default 90), enforced by the retention purge worker — not a fixed bucket lifecycle rule. Per-review **non-substantive metadata** in `reviews` is retained indefinitely regardless of document retention; confidential substance is retention-governed.
- **Playbooks.** Every version is preserved indefinitely in `playbook_versions`. Reverting is a UI action, not a backup-restore.
- **Container images.** Every signed image CI publishes is retained in ECR per the repository's lifecycle policy (set in CDK). Rollback is re-promotion of a prior **digest** (see "Rolling back a code deploy"), so keep enough history that the last several known-good digests are always present; do not prune aggressively.

There is no separate "backup" job; the configured retention is the backup.

## Observability

**What ships today** (`infra/lib/nested/observability-stack.ts`): the dashboard `contract-toaster-<env>` with real App Runner, Bedrock and Step Functions graphs, and three alarms — `contract-toaster-<env>-apprunner-5xx-rate`, `contract-toaster-<env>-bedrock-invocation-errors` and `contract-toaster-<env>-bedrock-throttles` — publishing to the SNS topic `contract-toaster-alarms-<env>`. The other tiles and alarms below are the target design; the dashboard renders them as placeholder text until the custom metrics behind them exist (**PLANNED**, see [docs/implementation-status.md](docs/implementation-status.md)). The Docker Compose target has none of this; see "Coolify deployments and autopull" for its heartbeat.

- **CloudWatch dashboard.** `contract-toaster-prod` and `contract-toaster-dev`. Tiles: deployed version, request rate, error rate (4xx and 5xx separately), p99 latency, Bedrock invocations per day, cost-to-date, Step Functions stage failures, stale `PENDING`/`RUNNING` reviews, semaphore saturation, abandoned spend reservations, purge deleted/skipped counts, audit-archive stream lag, and **count of failed (`ERROR`) reviews by `reason`** (issue #133 retired the two manual-review states those tiles used to count). The admin **failures queue** (`GET /api/admin/manual-review`) lists every failed review, by reason, so the legal admin can triage them without querying DynamoDB directly.
- **Alarms.** Configured to email `legal-eng@company.com` (owner: the legal admin (General Counsel); subscribers: legal-eng team; cadence: immediate SNS → email on alarm state change) on: App Runner 5xx > 5% for 5 min; Bedrock errors > 0; Cognito sign-in failures spike; cost-to-date exceeds budget threshold; stale review status (PENDING/RUNNING beyond threshold); **any failed (`ERROR`) review that remains unacknowledged for more than 24 hours** (the **PLANNED** `contract-toaster-manual-review-stale` alarm, named for the manual-review statuses issue #133 retired — fires if the failures-queue count is > 0 and the oldest unacknowledged entry exceeds 24 hours, so a 4:55 PM failure does not silently wait overnight); failed/timed-out pipeline stage; abandoned reservation; purge worker error; audit stream lag; denied audit-table mutation; break-glass role assumption; governance retention bypass attempt.

### Bootstrap alarm acceptance test

Bootstrap step 11 (see "Day-one bootstrap" above) is the **required** one-time proof that alarm delivery is live. It must be completed — and its outcome recorded — before the environment is declared prod-operable. The test covers two failure modes that configuration alone cannot rule out:

1. **Unconfirmed SNS subscription** — AWS does not deliver alarm mail to a `PendingConfirmation` subscription; the alarm fires silently. Confirming the subscription in the AWS Console (SNS → Topics → `contract-toaster-alarms-<env>` → Subscriptions) closes this gap.
2. **End-to-end delivery failure** — SMTP relay, spam filter, or alias misconfiguration can silently drop messages after the subscription is confirmed. Forcing a test alarm state via `aws cloudwatch set-alarm-state` and waiting for the notification email at `legal-eng@company.com` proves the full delivery path.

The test is documented here so operators who stand up a new environment know it is mandatory, not optional hygiene. The bootstrap log (or deployment PR/issue) must record: the date, the alarm name tested, and the name of the person who confirmed receipt at `legal-eng@company.com`. Absence of that record means the environment has not satisfied acceptance criterion 2 ("Alarm alias real, tested, with named owner").

### Failures queue: owner and SLA

Issue #133 (owner decision 2026-09-16): a review never concludes as "manual review required" — a run that does not complete is `ERROR`, and its `reason` token says why. The queue that used to list the two retired manual-review statuses (`GET /api/admin/manual-review`, which keeps its path) now lists every failed review, filterable and counted by `reason` (`?reason=<token>`); a row stored with a retired status before that change is listed and reported as `ERROR`.

**Owner.** The legal admin (General Counsel or their delegate) is responsible for checking the failures queue **daily** — ideally first thing each morning. For each entry the legal admin determines whether the review needs to be re-run (after the underlying cause is fixed), escalated to engineering, or simply acknowledged and the uploader notified.

**SLA.** The target is acknowledgement within one business day of the review failing. The **PLANNED** `contract-toaster-manual-review-stale` alarm would provide the backstop (it is not deployed yet, so until it is, the daily check is the only control): it fires if any failed review remains without acknowledgement for more than 24 hours, alerting `legal-eng@company.com` (engineering can then ping the legal admin if the queue has not been checked). The 24-hour window is intentionally longer than a single working session to accommodate end-of-day submissions.
- **CloudTrail.** All **management** API calls logged to `audit-archive` bucket. Console queryable via Athena. Note that AWS currently logs Bedrock `InvokeModel`, `InvokeModelWithResponseStream`, `Converse`, and `ConverseStream` as **management** events — so these give us a control-plane audit signal (who invoked the model, when) without enabling data events. That signal does **not** capture prompt or output content, by design; the per-review facts come from the application `audit` table, and raw prompts/outputs are never written to CloudWatch (see [docs/threat-model.md](docs/threat-model.md) → Logging). Per-object **S3 data events** remain off by default for cost; to enable them for a specific bucket during an investigation, update the trail's event selectors in CDK and `cdk deploy`, then disable again when the investigation closes.
- **Step Functions console inspection — what you will and will not see (issue #19).** When you open an execution in the Step Functions console to diagnose a stuck or failed review, execution-history event inputs and outputs will contain **S3 object references, content hashes, review identifiers, status values, and token/cost facts — not document text, prompts, or model output**. This is intentional and enforced by the pointer-only payload rule (see [docs/threat-model.md](docs/threat-model.md) → Step Functions execution history and [docs/data-handling.md](docs/data-handling.md) → Step Functions execution-history classification). Substantive content travels via the encrypted `uploads`/`outputs` S3 buckets; you must retrieve the relevant S3 object directly (with appropriate authorization) if you need to inspect the document or model output for a specific review. Do not expect to recover document text from execution history — if a payload looks sparse, that is the correct behavior, not a missing-field bug.
