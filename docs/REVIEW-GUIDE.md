# Reviewing this repository

A short orientation for someone invited to review this codebase — what it is,
what actually works today, how to see it running, and what the next steps are.
It is deliberately honest about the gap between the design docs (written "docs
as spec", ahead of the code) and what is reachable now.

## What this is

An open-source tool that reviews counterparty-modified contract drafts against
a codified playbook (the one it ships with is a fictional, brand-free NDA
playbook; any agreement type is a playbook plus a registry entry) and returns either an **ACCEPT** decision or a redlined `.docx` with tracked changes
and footnoted rationales. Nothing in the tool enforces, requires, gates on, or
records attorney approval; approval happens outside this tool, in your
organization's own review process. It produces drafts and analysis, not legal
advice.

## Current state — read this first

- **The two deployment targets differ, and this is the single most important
  thing to understand before judging the app.**

  | Target | Review pipeline |
  |---|---|
  | Docker Compose | **Real.** `scripts/review_spine.py::run_review` driven by a live model client. |
  | AWS | **Real, not yet run live.** A container-image Lambda stage runs the same chain with a Bedrock client (`LiveBedrockModelClient`); verified offline against a fake model, never against a deployed stack. |

- **Docker Compose runs the real review.** `backend/src/pipeline_runner.py`
  selects `run_real_pipeline` when `MODEL_PROVIDER=openrouter`, running the full
  chain — extract → primary pass → adversarial critic → reconcile →
  redline → leakage-scan — against the activated playbook (the deterministic
  standard-form diff stage was deleted in issue #631). It needs an OpenRouter
  key: with none, every review ends in `ERROR` (see
  [The OpenRouter key](../deploy/dts/README.md#the-openrouter-key)). With `MODEL_PROVIDER`
  unset it falls back to `run_mock_pipeline`, which is the escape hatch for
  tests and for callers that do not want a live model call.
- **AWS now has the same review stage in code, but it is unproven live.**
  `infra/lib/nested/pipeline-stack.ts` wires `ReviewStageFunction`, a
  container-image Lambda (`infra/lambda/review_stage/`) that runs
  `scripts/review_spine.py::run_review` with `LiveBedrockModelClient` (#29, the
  old #243 in pre-migration docs; it replaced the mock review Lambda). It is
  tested offline (`tests/test_real_review_lambda.py`: the real chain over a fake
  model and a fake S3) and `cdk synth` stages it, but it has never run against
  a deployed stack or real Bedrock, and it is **not at spend parity**: it holds
  no DynamoDB access, so it reserves no Floor-judge top-up and persist still
  keeps the whole reservation as the charge for any review that made a model
  call instead of settling actual cost. It also has no runtime
  active-bundle re-verification (it checks the submission's bundle hash against
  the registry file it carries and fails closed on a mismatch) and cannot see
  an admin-uploaded OPF bundle (only the checked-in registry bundle). It uses
  the **Bedrock model policy's** model ids, not the ones a bundle names, so the
  sample bundle's Sonnet critic runs as Opus 4.8 on AWS (the IAM grant covers
  exactly the policy's models); the ids used are recorded in `analysis.json`. The AWS target follows the Docker Compose / Coolify target after launch (owner
  decision 2026-12-02); the AWS-only issues carry the `post-launch` label, so
  Docker Compose being production-first is not cross-deployment parity.
- **A review completes end-to-end on both.** PENDING → RUNNING → DONE with a
  downloadable `.docx`. The reviewer UI shows the result behind the required
  pre-download trust-calibration gate (confidence band + critic-delta indicator).
- **While a review runs, the progress bar answers two different questions.**
  The step ("Step 2 of 4, adversarial critic") is reported by the pipeline
  itself and never guessed from elapsed time. Beside it, issue #71 adds a
  measured time-remaining line: `GET /api/review-duration-estimate` returns the
  p50/p90 of the last 50 **finished** reviews of the selected playbook plus
  that sample's median word count, and the panel scales them by the preflight
  word count into "About N minutes". Two things are worth knowing before you
  judge it. It is **measurement, not a model** — under five finished reviews
  for that playbook the route answers nulls and the line does not render at
  all, so a fresh deployment shows nothing rather than a guess. And past the
  scaled p90 it stops estimating and says "Taking longer than usual", which is
  **not** a failure report: the burnt-toast panel owns failure, and a review
  one second past p90 is running normally. One asymmetry between the targets
  is deliberate: `pipeline_runner._write_terminal` — the Compose fallback that
  returns a canned fixture when `MODEL_PROVIDER` is unset — stamps no
  `completed_at`, so those rows are never samples and cannot drag a real
  deployment's estimate toward zero. The AWS persist stage does stamp it, and
  should: it is the moment the row reached `DONE` on either target.
- **"Run again" restores settings, never the document.** A burnt review and
  every History row offer a *Run again* control (issue #70) that puts the
  playbook, markup dial, footnote audience and per-review instructions back the
  way that review had them, and then asks for the file again. That last half is
  a deliberate owner decision (2026-09-13), not an unfinished feature: the input
  route hands back a presigned URL on a different origin, and the SPA's
  `connect-src` forbids reading it on **both** targets
  (`infra/lib/nested/frontend-stack.ts`, `deploy/dts/nginx.conf`) — today's
  input download works only because it is an anchor navigation, which that
  directive does not govern. There is no bucket CORS either, and every presign
  spends a slot of the caller's daily download quota and writes a
  `review_input_downloaded` audit row. Fetching the bytes would therefore have
  cost a reviewer's quota and logged a read nobody performed, to work around a
  policy this deployment sets on purpose. The reviewer-facing walkthrough is
  [RUNBOOK.md → Reviewer workflow guidance](../RUNBOOK.md#reviewer-workflow-guidance).
- **What ships vs. what's stubbed/planned** for the admin-UI and observability
  surfaces is tracked plainly in
  [docs/implementation-status.md](implementation-status.md) (a lint-enforced
  SHIPPED / STUBBED / PLANNED ledger). Treat any RUNBOOK/ARCHITECTURE procedure
  marked PLANNED there as a design spec, not an operating procedure.
- **Production runs on the Docker Compose / Coolify target first; the AWS path
  is not deployable from a clone yet.** See #28 (`post-launch`). The AWS production bootstrap and go-live gates (production account
  bootstrap, readiness review, pilot parallel-run and go-live decision) are
  tracked in the private overlay repository, not here.

## Two deployment targets, one codebase

The app runs against two targets, selected by environment variables at process
start (`backend/src/config.py`). The AWS path is byte-identical when the Docker Compose
variables are unset — every AWS-asserting test runs with AWS values.

| Concern | AWS (App Runner) | Docker Compose |
|---|---|---|
| Object store | S3 | MinIO (`S3_ENDPOINT_URL`) |
| Key-value store | DynamoDB | DynamoDB-Local (`DYNAMODB_ENDPOINT_URL`) |
| Auth | Cognito (Google SSO) | username/password (`AUTH_MODE=password`) |
| Pipeline | Step Functions | in-process worker (`PIPELINE_RUNNER=inprocess`) |
| Model | Bedrock | OpenRouter, direct API key (`MODEL_PROVIDER=openrouter`) |

The Docker Compose target (`deploy/dts/`) is the easiest way to see the whole app running
without any AWS account — see below.

## How to see it running (Docker Compose, self-contained)

```bash
cp deploy/dts/.env.example deploy/dts/.env
# set DEMO_TOKEN_SECRET (openssl rand -hex 32) and, optionally, OPENROUTER_API_KEY
docker compose -f deploy/dts/docker-compose.yml --env-file deploy/dts/.env up --build
```

- SPA: <http://localhost:8081> — sign in with **admin/admin** or **user/user**
  (each must change its password first). These demo logins are seeded once,
  on a deployment's first boot; delete them on anything others can reach.
- API: <http://localhost:8080>
- The bootstrap installs and activates the shipped playbook, so the first
  upload reviews end to end once an OpenRouter key is set (in `.env`, or on
  the admin **Models** tab).

Full instructions are in [deploy/dts/README.md](../deploy/dts/README.md).
Presigned downloads need no host setup.

> **Verification status:** the Docker Compose stack is verified against local emulators
> (config routing, login → token, in-process pipeline PENDING→DONE + redline
> copy + spend settle, presigned download of a valid `.docx`). The literal
> `docker compose up` has not been run in CI (it needs an environment that can
> pull base images), so a first real bring-up is a sensible early check.

## Suggested reading order

1. [README.md](../README.md) — what it does / does not do, and the "docs as
   spec" caveat.
2. This guide, then [docs/implementation-status.md](implementation-status.md)
   — what is actually reachable today.
3. [ARCHITECTURE.md](../ARCHITECTURE.md) — the target design (data flow, model
   policy, least-privilege, retention).
4. [docs/output-contract.md](output-contract.md) and
   [docs/threat-model.md](threat-model.md) — the output/redline contract and
   the security model (both load-bearing for a legal tool).
5. Code entry points: `backend/src/main.py` (API), `backend/src/review_routes.py`
   (the review flow), `backend/src/pipeline_runner.py` (Docker Compose in-process pipeline),
   `scripts/` (the real, offline-tested review chain), `infra/lib/` (the AWS CDK).

## Running the checks

- Backend + infra gate: `bash scripts/check.sh` (ruff, mypy, docs-lint and
  the docs-index audit first, then the suite; Python 3.13 venv, the version
  the root `.python-version` declares; the script prints the interpreter it
  actually activated and warns on a mismatch — see the
  script header). `SKIP_INFRA=1 bash scripts/check.sh` runs the ~20s Python-only
  subset. Each `tests/*.py` is a self-contained script-style runner.
- Frontend: `cd frontend && npm test` (vitest), `npm run typecheck`,
  `npm run build`.

### Reading the gate's answer

**The exit code is the answer, not the last line of output.** `scripts/check.sh`
exits:

| Code | Meaning | Final line |
| --- | --- | --- |
| 0 | every test file passed | `CHECK: ALL GREEN` |
| 1 | a file failed its first run *and* its isolated re-run | `CHECK: FAILURES:<list>` |
| 2 | a file failed and then passed alone, and `ALLOW_FLAKY` was not set | `CHECK: FLAKY-UNRESOLVED:<list>` |
| 3 | another full gate run holds the repo-wide lock; **no tests ran** | `CHECK: LOCK BUSY` |
| 4 | nothing ran and it was not the lock: a bad argument, or an `--only` glob that matched nothing (or matched only what `SKIP_INFRA` excluded) | `CHECK: ONLY-MATCHED-NOTHING` / `CHECK: ONLY-ALL-SKIPPED` |

A *pipeline* reports its last command's status, so `bash scripts/check.sh | tee
gate.log` exits 0 whatever the gate found. Capture the code directly
(`bash scripts/check.sh; rc=$?`) or use `set -o pipefail`. Grepping for
`CHECK: ALL GREEN` is a safe cross-check — that line is printed on exit 0 and
never on 1, 2, 3, or 4.

**A flaky test fails the gate.** The loop re-runs each failing file once, alone.
A file that then passes lands in the FLAKY bucket, and that is red (exit 2), not
green. Pass-on-re-run is not evidence the code is healthy: it is equally
consistent with a genuine intermittent regression. Read the logs (the loop
prints its log directory), re-run, and if you conclude it was noise, say so
explicitly:

```bash
ALLOW_FLAKY=1 bash scripts/check.sh
```

That restores the lenient behaviour and names the files it waved through. CI
never sets it.

**Full runs are serialised across worktrees.** Infra tests shell out to `npx cdk
synth`; git worktrees have no local `infra/node_modules`, so `npx` falls back to
the `~/.npm/_npx` cache — which is shared by every worktree on the machine. Two
concurrent full runs corrupt each other's synth. So a full run takes a lock
anchored at the shared `git rev-parse --git-common-dir`, waits for it
(`CHECK_LOCK_WAIT`, default 1800s), and exits 3 rather than running alongside
another holder. `SKIP_INFRA=1` runs take no lock and stay fully parallel.
`CHECK_NO_LOCK=1` bypasses it if you are certain nothing else is running.

This is the concrete mechanism behind "a green gate is not evidence": on
2026-08-20 two parallel worktree runs each produced `CHECK: ALL GREEN` / exit 0
with real infra failures hidden in the FLAKY bucket.

## Next steps (roadmap for a reviewer)

**To bring the AWS target to parity with Docker Compose:**
1. **Prove the AWS review stage live, and give it spend parity.** The mock
   stage is replaced (#29): `infra/lambda/review_stage/` runs the same tested
   `scripts/` chain the Docker Compose target runs, driven by
   `LiveBedrockModelClient`. What remains is to deploy it and run a review
   against real Bedrock, and to close the gaps the Lambda leaves on purpose —
   Floor-judge reservation and actual-cost settlement, the verdict summary on
   the reviews row (it is written to `outputs/<review_id>/analysis.json`, not
   Step Functions state), runtime active-bundle verification and admin-uploaded
   OPF bundles (post-launch).
   (The spend model already prices OpenRouter reviews per model, from the
   rates in `model-policy/openrouter.json`, so the daily cap covers the
   Docker Compose target today.)

**To make the Docker Compose target production-usable:**
2. This is the production-first target (decision 2026-12-02). CI does not run
   the literal `docker compose up` (see the verification note above), so a first
   bring-up on a new host is still a sensible check.
   The retention purge cadence already runs on this target
   (`deploy/dts/README.md`, "Retention purge cadence").

**To make AWS production-deployable (after launch):**
3. Close #28 (deployability) and pass the go-live gates tracked in the private
   overlay (production account bootstrap, readiness review, pilot + go-live
   decision).

**Product completeness:**
4. The reviewer result view, with per-issue provenance and the disposition
   capture flow, ships (#23), as do the precedent basis shown beside each
   recommendation, the counterparty shown on the preflight card and per-review
   cost on the owner's rows. What remains is every-status copy polish and the
   `post-launch` backlog; see the open issues.
5. Admin surfaces currently STUBBED/PLANNED in
   [docs/implementation-status.md](implementation-status.md) (bundle
   deactivation and rollback quarantine, audit viewer, corpus upload UI,
   cost-ledger reconcile). The playbook lifecycle UI itself ships.

For the roadmap, see the open issues labelled
[`post-launch`](https://github.com/contract-opf/contract-toaster/issues?q=is%3Aissue%20state%3Aopen%20label%3Apost-launch).
