# Contributing — start here

Written to be read cold. Everything below was run from a clean clone on
2026-09-09; where a command has a trap, the trap is named.

## What this is

A contract-review tool. A lawyer uploads a counterparty's edited draft; the
tool compares it against a **playbook** — an organisation's negotiating
positions, written as machine-readable data — and returns either an ACCEPT
decision or a Word document with tracked changes and footnoted reasons. It
never gives a legal verdict; every output is framed as a recommendation for an
attorney to approve.

This repository is the **development trunk**, and it is public. It became the
trunk on 2026-09-09; before that it was a periodic sanitised copy of a private
repository. A private overlay still exists and holds what cannot be published,
but you do not need it and nothing here should require it.

## Setup

```bash
git clone https://github.com/contract-opf/contract-toaster.git
cd contract-toaster
```

**Use Python 3.13.** This is not a preference: it is what the root
`.python-version` and `pyproject.toml` declare, what every workflow's
`python-version:` pins, and what `deploy/dts/backend.Dockerfile` ships
(`tests/test_python_version_parity_63.py` fails if those four drift apart).
Do not reach for the newest interpreter instead — on 3.14 `pip install` fails
outright building `pydantic-core`.

```bash
python3.13 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt -r backend/requirements.txt
cd frontend && npm ci && cd ..
bash scripts/setup-hooks.sh            # opt in to .githooks/ (see "Landing a change")
```

`setup-hooks.sh` points `core.hooksPath` at `.githooks/`, whose `pre-push`
refuses a direct push to `main`. It is deliberately opt-in — no gate and no
npm lifecycle script installs it, so a clean checkout keeps git's default
hooks. Undo with `bash scripts/setup-hooks.sh --uninstall`.

The same `pre-push` also runs the tracked, name-free confidentiality scanner,
`scripts/pre-push-confidentiality.py`, over **every commit being pushed**
(message, author identities, paths and added lines, matched case-, separator-
and Unicode-insensitively, so a hyphen or underscore slug is caught). This
repository is public: a push is a publication. The terms it blocks are private
and never tracked: one per line in any `*.txt` under
`<git-common-dir>/confidentiality/` (or `$PLAYBOOK_CONFIDENTIAL_NAMES_DIR`).
With no list on your machine the hook prints a notice and skips (fail-open, like
the counterparty-name gate, so a contributor without the list is not blocked);
with a list a hit blocks the push and names the commit and the kind of place,
never the term (`git push --no-verify` for a verified false positive). The
server-side backstop is `.github/workflows/confidential-terms-gate.yml`: it
scans the pull-request range against the repository secret `CONFIDENTIAL_TERMS`
and skips with a notice while that secret is unset. The scanner is vendored
byte-for-byte from playbook-engine; `tests/test_pre_push_confidentiality.py`
covers it, the hook wiring and the workflow with invented terms only.

Verified on Node 26.7 / npm 11.19. `frontend/package.json`'s `engines` block
(`node ^20.19.0 || ^22.13.0 || >=24.0.0` — the intersection the dependency
tree itself requires, not a round `>=20`; `npm >=10.8.2`) plus
`frontend/.npmrc`'s `engine-strict=true` make that floor a hard error on a
local or CI `npm ci`, not a warning (issue #112). The shipping Docker build
(`deploy/dts/frontend.Dockerfile`) copies only `package.json` and
`package-lock.json` before its `npm ci`, so `.npmrc` — and engine-strict —
does not apply there; that build's `node:20-slim` floor is enforced only by
whatever Node patch the image resolves to, not by this mechanism.

## The gates

```bash
SKIP_INFRA=1 bash scripts/check.sh   # Python suite, docs-lint, detectors
bash scripts/check-frontend.sh       # tsc + build + vitest + design-system audits
```

Both pass from a clean clone. Drop `SKIP_INFRA=1` when you touch `infra/` — it
skips 24 CDK-synth tests that take much longer and need `cd infra && npm ci`.

Individual gates worth knowing:

```bash
python3 tests/lint-brand-free.py          # no private-org reference in a pull path
python3 tests/lint-counterparty-names.py  # no counterparty identity, ever
python3 tests/lint-publication-markers.py # no internal-only marker or private local path
python3 tools/docs_sync.py audit          # docs/INDEX.md still true
ruff check backend scripts tests infra/lambda   # lint  (issue #65)
ruff format --check backend scripts tests infra/lambda   # format (issue #90)
mypy                                      # types (issue #65)
cd frontend && npm run lint && npm run format:check && npm run typecheck
```

### Lint and types are baseline-then-ratchet (issue #65)

`ruff`, `mypy` and `eslint` all run green on this tree, and that green means
**no NEW violations** — not *no violations*. Before #65 nothing linted this
repository at all, and fixing ~2,150 findings in one pull request is a change
nobody can review. So a baseline was annotated in place instead:

| tool | how the existing debt is marked | where |
| --- | --- | --- |
| ruff | `# noqa: <rule>` comments (`ruff check --add-noqa`) | in the code |
| eslint | `eslint-disable-next-line <rule>` comments (`frontend/scripts/eslint-baseline.mjs`) | in the code |
| mypy | `[[tool.mypy.overrides]] ignore_errors = true` per module | `pyproject.toml` + `mypy-baseline.txt` |

`tests/test_lint_gates_65.py` is the ratchet. It re-runs mypy with the
overrides stripped out and fails if `mypy-baseline.txt` has grown, or if it
still names a module mypy now passes. **Pay debt down by deleting an
annotation; never add one to new code** — an annotation on a line you just
wrote is a finding a reviewer should ask about.

Every annotation is **per line**, and blanket ones are refused by name: a
file-wide `/* eslint-disable <rule> */` header
(`frontend/src/__tests__/lint-baseline-65.test.tsx`) or a blanket `# noqa` with
no rule after it (`tests/test_lint_gates_65.py`, check 8). Both would exempt
code that does not exist yet, in a one-line diff no gate could see afterwards.

**Scope, stated plainly.** `ruff` lints `backend scripts tests infra/lambda`;
`tools/`, `deploy/` and `docs/assets/` are outside #65's baseline and still
carry findings, so nothing lints them yet. `mypy` covers `backend/src` and
`scripts`. `eslint` covers `frontend/src` and `frontend/scripts`, never
`frontend/vendor/orbit-diner/` — that is the designer's source of record and
must not be edited, so findings there could not be fixed.

`ruff` and `mypy` are pinned in `requirements-dev.txt`; the eslint toolchain is
in `frontend/package.json`. Both run in `.github/workflows/lint.yml`, as a fast
pre-step in `scripts/check.sh` and `scripts/check-frontend.sh`, and as
`scripts/land.sh`'s first gate.

The FORMATTERS are enforced (issue #90), as checks, never rewrites:
`ruff format --check` over the same four roots (in `lint.yml`,
`scripts/check.sh` and `scripts/land.sh`) and `prettier --check .`, run as
`npm run format:check` in `frontend/` (in `lint.yml` and
`scripts/check-frontend.sh`). Fix a red run with `ruff format <paths>` or `npm run format -- <paths>`.

Two things bite once. **A reformat can strand a `# noqa`.** Reflowing a line
moves its trailing directive onto whichever line the comment ended up on, so a
suppressed finding can reappear and the old directive turn up as an unused
`RUF100`; after `ruff format`, run `ruff check` and move the directive onto the
line ruff now reports. **`git blame` and the reformat.** The one commit that
reformatted the tree is listed in `.git-blame-ignore-revs`, which GitHub
honours automatically; locally run
`git config blame.ignoreRevsFile .git-blame-ignore-revs` once.

What the formatters skip is short and named. `ruff` skips
`scripts/pre-push-confidentiality.py` (byte-identical to the engine copy it is
vendored from) and Markdown; `prettier` skips what `frontend/.prettierignore` lists:
`vendor/orbit-diner`, `src/orbit-diner` (our copy of that kit, merged against
the supplier's by diff, so a reformat would bury our local edits), build
output, and the `src/aws-exports.ts` stub the deploy-time generator overwrites. `frontend/vitest.config.ts` still runs jsdom
with `css: false`, so no gate here can see a stylesheet: read the diff of any
`.css` change yourself, formatted or not.

Optional git hooks for both live in `.pre-commit-config.yaml` (`pre-commit
install`). They are pre-commit hooks, not husky: husky would claim git's
`core.hooksPath`, which `.githooks/` already holds for the pre-push main guard.

### Running one file, or a few (`--only`)

The Python suite is 300+ scripts run one process at a time, so a full run is
minutes. `--only <glob>` narrows it to the files you are working on, through
the same loop, with the same retry pass and the same exit codes:

```bash
SKIP_INFRA=1 bash scripts/check.sh --only 'tests/test_review_api_84.py'
SKIP_INFRA=1 bash scripts/check.sh --only 'test_review_api_84.py'   # bare name
SKIP_INFRA=1 bash scripts/check.sh --only 'tests/lint-*.py'
```

Quote the glob — unquoted, your shell expands it first. A glob that matches
nothing exits **4** and says so rather than printing `CHECK: ALL GREEN` over
zero tests. `--only` is for the edit loop; only a full run is the landing
signal, and `land.sh` runs one.

For the frontend, `npm test -- <path>` is the equivalent:

```bash
cd frontend && npm test -- src/__tests__/review-history.test.tsx
```

### An unexpected `console.error` fails the vitest test that logged it

`src/setupTests.ts` swallows the errors the suite provokes on purpose — a
non-OK fetch (`… returned HTTP 4xx/5xx`), the `/version` probe, the stubs'
simulated dropped connection — and fails the test on anything else, so a React
warning or a swallowed rejection is a red test instead of one more line in a
wall of expected noise (issue #68). If a test of yours provokes a log on
purpose, say so in that test:

```ts
import { allowConsoleErrorsInThisTest } from './support/consoleErrorGuard';
// inside the it(...) that provokes it:
allowConsoleErrorsInThisTest(/DYNAMODB_TABLE_NAME not configured/);
```

That keeps the guard live for everything else that test logs, which a blanket
`vi.spyOn(console, 'error')` would not. Widening the suite-wide allowlist in
`src/__tests__/support/consoleErrorGuard.ts` is a different, deliberate
decision — the guard is worth exactly what it still refuses.

**What the guard cannot reach.** A full `npm test` still prints a handful of
jsdom-forwarded lines — today five `Not implemented: navigation to another
Document`, one from each of five component tests whose rendered tree asks the
browser to navigate. Those do not pass through `console.error` at all: jsdom
emits them on a `VirtualConsole` that was wired to `console` when the
environment was built, before vitest installed its own `globalThis.console`,
so this guard by construction can neither see nor suppress them. An uncaught exception arrives the same way, and
is only silenceable where a test can cancel the `error` event jsdom dispatches
first — which is what `src/__tests__/error-boundary-and-session.test.tsx` does,
by message, for the render throws it makes on purpose.

## Four things that will bite you

**1 · A push is a publication.** There is no scrub step between your commit and
the world. Never write a real counterparty name into code, a document, a commit
message, or an issue.

**2 · The counterparty gate is fail-open, on purpose.** Its denylist is itself
sensitive and lives in the private overlay, so on your machine
`lint-counterparty-names.py` will report `SKIPPED (no token list)` and exit 0.
That is correct — a contributor without the overlay must still be able to run
the checks. It is a backstop, not a substitute for rule 1. A scheduled job that
does hold the list scans this tree daily.

**3 · Both gates scan `git ls-files`, so an unstaged file is invisible to
them.** Stage first, then run the gate. A new file passing locally and failing
in CI is the single most common surprise here — it happened twice during the
cutover, once to the counterparty scanner's own documentation.

**4 · `main` is not protected.** The plan this organisation is on does not offer
branch protection (the API returns 403), so nothing stops a direct push. Work on
a branch and open a pull request anyway; CI runs on both. Issue #64 tracks the
interim guard.

## Where to start

67 open issues. They are not a flat pile — two of them are ordered series that
carry their own sequencing and their own recorded owner decisions.

**Security first, regardless of order** — #20, #35, #57, #61, #66.

**Then the two ordered series.** Work them in the order their epics list, not by
number:

- **#60** — the 2026-09-05 audit and hardening pass, 10 steps: #50 → #59.
  Rationale, evidence and owner decisions:
  `docs/reports/2026-09-05-audit-hardening-diagnostic.md`.
- **#76** — the 2026-09-05 stability, maintainability and QoL series, 15 steps:
  #61 → #75. Rationale:
  `docs/reports/2026-09-05-stability-maintainability-qol-diagnostic.md`.

Each step names the file, often the line, and the intended change. Several
depend on an earlier step landing — the epics say which.

The remaining ~37 are ordinary feature, bug and chore work with no imposed
order.

## Landing a change

```bash
git checkout -b phase-N/short-description
# ... commit ...
bash scripts/land.sh
```

`scripts/land.sh` is the whole flow: it refuses to run on `main`, runs
`ruff check … && ruff format --check … && mypy` (first, because it is the cheapest),
`cd frontend && npm test`, `bash scripts/check.sh` (with `SKIP_INFRA=1` unless
the branch touches `infra/`) and `python3 tests/lint-brand-free.py`, and on the
first red gate prints that gate's name and exits 1 **without pushing**. All
green, it pushes the branch and runs `gh pr create --fill`, so CI gets its own
say before anything reaches `main`.

`main` is not protected — the plan does not offer it — so `.githooks/pre-push`
is the local backstop (`bash scripts/setup-hooks.sh` to opt in). A deliberate
direct push needs `LAND_TO_MAIN=1 git push origin main`.

- Branch, then pull request. Conventional commits: `feat:`, `fix:`, `chore:`,
  `docs:`, `refactor:`, `test:`.
- Run both gates before you push. `land.sh` runs `check.sh` for you, but its
  frontend gate is `npm test` (vitest) — not `check-frontend.sh` — so run
  `bash scripts/check-frontend.sh` yourself for anything touching `frontend/`,
  or CI's broader frontend job will find it. Stage first (see trap 3).
- **Update the docs in the same commit.** `docs/INDEX.md` is a projection: one
  line per document, with its scope, section anchors and the code it covers.
  `python3 tools/docs_sync.py update --staged` prints which documents your
  change affects; `audit` must exit 0 before you are done.
- No co-author trailers.

## Reading the history

Documents under `docs/plans/` and `docs/reports/` include planning history
published from the private repository. Each carries a note saying so. **Issue
numbers in them predate a tracker migration on 2026-09-08** — the backlog moved
here and was renumbered, so an old `#NNN` is history, not a link. Repository
paths and commands in those documents may name the private origin for the same
reason.

`AGENTS.md` is the full working contract, and applies to humans as much as to
coding agents. `docs/INDEX.md` tells you where everything else is.

## What you cannot do here

Deploy the maintainer's AWS environment. That needs the private overlay's real
account values. Everything else — the whole engine, both deployment targets'
code, every test and gate — is here.

Note the two deployment targets differ today: the Docker Compose target runs the
real review pipeline; the AWS target runs the same chain in a container-image
Lambda against Bedrock but is untested live and not at spend parity. That gap is
deliberate and tracked by its own milestone. `docs/REVIEW-GUIDE.md` has the
detail.
