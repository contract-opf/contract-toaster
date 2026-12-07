# Docker Compose deployment

A parallel, non-AWS deployment target for contract-toaster, from the **same
codebase** as the AWS App Runner deployment. Adapters are selected by
environment variables at process start (see `backend/src/config.py`); the AWS
path is unchanged when these are unset.

| Concern | AWS target | Docker Compose target |
|---|---|---|
| Object store | S3 | **MinIO** (`S3_ENDPOINT_URL`) |
| Key-value store | DynamoDB | **DynamoDB-Local** (`DYNAMODB_ENDPOINT_URL`) |
| Auth | Cognito | **username/password** (`AUTH_MODE=password`) |
| Pipeline | Step Functions | **in-process worker** (`PIPELINE_RUNNER=inprocess`) |
| Model | Bedrock | **OpenRouter** (`MODEL_PROVIDER=openrouter`) |

## Phase status

Both phases have landed — this stack runs the **real** review chain.

- **Phase 1** (#256): the mock pipeline in-process end-to-end (upload →
  PENDING→RUNNING→DONE → download), proving the deployment abstraction.
- **Phase 2** (#259): the in-process runner's body is the real `scripts/`
  chain driven by `OpenRouterModelClient`. `MODEL_PROVIDER=openrouter` in
  `docker-compose.yml` selects it, so **the OpenRouter key is now required**.

`run_mock_pipeline` still exists and is still what you get with
`MODEL_PROVIDER` unset or set to anything else — but nothing in `deploy/dts/`
selects it, and **there is no automatic fallback to it**. Without a reachable
key every review terminates in `ERROR` at `stage=build_model_client`; with a
wrong one, at `stage=run_review`.

## The OpenRouter key

Supply it from **either** source — the admin-set key wins when both exist:

| Source | Where | Rotate without restart? |
|---|---|---|
| Admin UI (preferred) | "Model & API key" tab, admin sign-in | Yes |
| `OPENROUTER_API_KEY` | `deploy/dts/.env` | No — needs a restart |

The key is instance-wide: one key, every user's reviews, one OpenRouter bill.
The admin-set key is stored in `MODEL_SETTINGS_TABLE` and is **write-only** —
no endpoint returns it, masked or otherwise. The UI shows only a
non-reversible fingerprint (`3f9a2c71`, the first eight hex of a salted
SHA-256), enough to tell two keys apart and to confirm a rotation took
effect. A lost key is regenerated at
[openrouter.ai/keys](https://openrouter.ai/keys), not recovered here.
Clearing it in the UI reverts the instance to `OPENROUTER_API_KEY`.

## Run it

```bash
cp deploy/dts/.env.example deploy/dts/.env
# edit deploy/dts/.env: set DEMO_TOKEN_SECRET to the output of `openssl rand -hex 32`
# optionally set OPENROUTER_API_KEY, or leave it blank and use the admin tab

docker compose -f deploy/dts/docker-compose.yml --env-file deploy/dts/.env up --build
```

- SPA: <http://localhost:8081> (sign in with **admin/admin** or **user/user**
  on a fresh deployment; see [Demo users](#demo-users-seeded-once))
- API: <http://localhost:8080>
- MinIO console: <http://localhost:9001> (local / localsecret)

Durable across restarts (named volumes `ddb-data`, `minio-data`); `docker
compose down` keeps data, `down -v` wipes it.

### Downloads (presigned URLs) — no host setup required

Output downloads use S3 presigned URLs, which are host-bound (the signature
commits to the endpoint host used when the URL was generated). The backend's
other S3 calls use the compose-internal `S3_ENDPOINT_URL=http://minio:9000`,
which a browser on the host cannot resolve — so downloads are presigned
against a *separate* host-reachable endpoint instead:
`S3_PUBLIC_ENDPOINT_URL=http://localhost:9000` (set in `docker-compose.yml`;
MinIO's port 9000 is published to the host). Every other S3 call is
unaffected. No `/etc/hosts` edit is needed.

Tradeoff: this assumes the browser reaches the compose host at `localhost`
(true for local `docker compose up`). A remote/non-localhost deployment would
need `S3_PUBLIC_ENDPOINT_URL` set to that host's externally-reachable address
instead (e.g. behind an nginx path-route or a real DNS name) — not needed for
the local Phase 1 quickstart this README covers.

### MinIO on a public domain: credentials and an edge rule

In `docker-compose.coolify.yml`, MinIO sits on its own public domain, because
the browser follows presigned download URLs straight to it. Two consequences:

**Its login must be secret.** The local compose uses `local` / `localsecret`
(fine on a laptop). The Coolify compose names Coolify magic variables
instead, `${SERVICE_USER_MINIO}` and `${SERVICE_PASSWORD_64_MINIO}`. Coolify
generates them on first save, and MinIO's root login and the backend's
`AWS_*` pair both read them, so they always match. Changing the pair on an
existing deployment keeps every stored object. Links presigned before the
restart stop working, and new ones work. On any other host, set both
variables yourself. `tests/test_dts_minio_credentials.py` fails if a literal
value comes back.

**Only presigned downloads need the public domain.** The backend reaches MinIO
on the internal network, and presigns only `GetObject`. Its links carry
`Signature=` and `Expires=` (or `X-Amz-Signature=` and `X-Amz-Expires=` with
SigV4). If the domain is behind Cloudflare, a custom WAF rule (action:
**Block**) can refuse everything else. That covers uploads, deletes, listings,
admin calls and any request signed with a header:

```
(http.host eq "<minio-domain>" and not (
  http.request.method in {"GET" "HEAD"}
  and http.request.uri.query contains "Signature="
  and http.request.uri.query contains "Expires="
  and not ends_with(http.request.uri.path, "/")
))
```

This is defence in depth, not a replacement for the secret login. Someone
holding the login could still presign a GET for themselves.

## The session secret (`DEMO_TOKEN_SECRET`)

`DEMO_TOKEN_SECRET` signs every sign-in session. With `AUTH_MODE` set to
`password` or `both` (both compose files set `password`), the backend refuses
to start if it is unset, shorter than 32 bytes, a known placeholder (such as
the value `.env.example` used to ship), or one repeated character. The error
says which, never the value.

- **Local compose:** set it in `deploy/dts/.env`. `.env.example` ships it
  blank; generate one with `openssl rand -hex 32`.
- **Coolify compose:** it is the Coolify magic variable
  `${SERVICE_PASSWORD_64_DEMOTOKEN}`, generated on first save like the MinIO
  pair above. Nobody types or sees it. On any other host, set it yourself.

**Rotation:** a deployment that kept the placeholder will now refuse to boot.
That is intended. Set a generated secret (`openssl rand -hex 32`, or let
Coolify generate it) and redeploy. Changing the secret signs everyone out;
they sign in again.

Sessions can also be ended without touching the secret. Each user row carries
a token version, checked on every request: changing your own password,
signing out, or deleting a user (and re-creating the username) ends that
user's earlier sessions. Signing out ends the user's sessions on every
device, not just the current browser.

## What the bootstrap does

`bootstrap.py` (a one-shot compose service the backend waits on) creates the
DynamoDB tables (+ the `reviews.owner_sub-index`, `reviews.status-index` and
`reviews.playbook_hash-index` GSIs) and the uploads/outputs
buckets, seeds any registry-declared mock-pipeline redline fixture into MinIO,
seeds the demo users (first bootstrap only, below), and installs + activates
the playbook the image ships with — **Synthetic NDA Sample**, the only
contract type a fresh deployment serves. Last, it rebuilds the playbook
catalog record that `GET /api/playbooks` reads in one `GetItem` (issue #118),
so a deployment that already held playbooks when that change shipped lists
them without anyone re-saving each one; it is idempotent and runs every start.

### Demo users, seeded once

The bootstrap runs on every rollout, but it seeds the demo users `admin/admin`
and `user/user` only on a deployment's **first** bootstrap. It records a
`bootstrap:seeded` row in `AUTH_SETTINGS_TABLE` afterwards and never seeds
again. A deployment that already has any user when this runs for the first
time is marked without seeding. The admin-toggleable auth-mode row is written
only when absent, so a redeploy no longer resets an admin's sign-in choice.

Both demo accounts must change their password before they can do anything
else (issue #586). **On a public deployment, remove them:** sign in as
`admin`, change its password, add your own admin on the *Users* tab, sign
in as that admin, and delete `admin` and `user` there. They do not come back
on the next rollout.

It seeds no other playbook row. Issue #515 removed a hardcoded, tenant-named
orphan row that every fresh deployment used to write: the catalog is
registry-filtered so it was never served, but it sat in `PLAYBOOKS_TABLE` of
the one path a public adopter copies and runs, and this README used to promise
it as a contract type that was not actually there.

Any other playbook — including a tenant's own — arrives through the ordinary
install/upload path in the admin UI, never through a bootstrap seed.

## Retention purge cadence

The backend runs the retention purge sweep on a timer on this target (issue
#509, `backend/src/purge_scheduler.py`). It calls the same
`retention.run_purge_sweep_now` the admin API drives — no separate purge logic
— so each review's own snapshotted window and its legal hold are honoured
exactly as they are everywhere else.

| Variable | Default | Meaning |
|---|---|---|
| `PURGE_SWEEP_INTERVAL_SECONDS` | `3600` | How often to sweep. Retention windows are measured in days, so an hour is fine enough that "purged on schedule" is true to within a rounding error; sweeping more often just re-scans the table. |
| `PURGE_SWEEP_ENABLED` | `1` | Set to `0` to stop the cadence without editing code. |
| `RETENTION_ALERT_URL` | *(empty)* | Optional. The General Counsel alarm for a retroactive retention reduction (data-handling.md purge invariant 5). Set it to an Uptime Kuma *Push* monitor URL, as for `AUTOPULL_HEARTBEAT_URL`; each time an admin parks a reduction the backend sends one `status=down&msg=Retention reduction requested: ...` push, so the monitor goes red and notifies whoever it notifies (point it at Legal). Ids, window values and the apply-at time only -- never the reason. Empty sends nothing; the backend still writes the `RETENTION_REDUCTION_REQUESTED` log line. A failed push never fails the request. Use a separate push monitor from the autopull heartbeat: the autopull's next healthy run would turn a shared monitor green again. |

It does **not** run on the AWS target, where
`infra/lambda/purge_worker/handler.py` owns the cadence — starting both would
double-sweep the same rows.

Before this landed, nothing on this target ever invoked the sweep, so an
operator who set a retention window saw the *preview* work and reasonably
concluded data was being purged. It was not.

## The backend refuses to start with an incomplete environment

At startup the backend asserts that every environment variable the code
dereferences with `os.environ[...]` — i.e. required, no default — is set. If
any is missing it logs **every** missing name in one line and exits non-zero,
so the container restart-loops instead of serving:

```
STARTUP: refusing to start — required environment variable(s) not set: USER_PREFERENCES_TABLE. …
```

Only **names** are ever logged, never values. The required set is derived
from the source by an AST pass at boot (`backend/src/startup_checks.py`), not
from a list, so it cannot drift away from the code.

Fix it by setting the named variables in the deployment's environment. The
compose files in this directory already carry all of them; a Coolify-managed
compose is edited in Coolify's UI, and a variable dropped there is exactly
the failure this check exists to make loud (issue #654: `USER_PREFERENCES_TABLE`
was missing from the live compose, the container started anyway, and
`GET /api/me/preferences` 500'd on every request while the Review tab just
showed `Internal (unavailable)` — indistinguishable from an unbuilt feature).

## Spend, concurrency and sign-in variables

Three settings the compose files leave at their defaults. Set them in the
backend service's environment (`.env` locally, Coolify's environment
variables there) when the default does not fit.

| Variable | Default | Meaning |
|---|---|---|
| `DAILY_SPEND_CAP_USD_CENTS` | `2000` ($20/day) | The daily spend ceiling every review reserves against before it starts. An admin can override it without a restart on the **Settings** tab (`POST /api/admin/spend-cap`); clearing that override falls back to this value. Each review reserves its worst case, so at the default only about one review is in flight at a time (RUNBOOK.md, "Adjusting the daily spend ceiling"). |
| `PIPELINE_MAX_CONCURRENCY` | `5` | How many reviews the in-process runner works on at once; more wait in its queue. `GET /api/admin/health` reports occupancy against it. The spend reservation usually binds first. |
| `ALLOWED_EMAIL_DOMAINS` | unset | Comma-separated email domains a **Cognito** sign-in may come from (the email and Google `hd` claims are both checked). Not used for password sign-in, so this target does not need it unless `AUTH_MODE` is `sso` or `both`; unset there, every Cognito request is refused with `503`. On AWS it is required; the CDK stack sets it from the `allowedEmailDomains` context and refuses to synthesize without it. |

## Our own legal entities (`ENTITY_ROSTER_TABLE`, issue #678)

The Settings tab holds the deployment's roster of OUR legal entity names —
the ~25 entities any of which can be the contracting party on a document we
review. At review time the roster is unioned with the governing playbook's
own `perspective.party` into one flat set, so a document naming a
subsidiary, a former name or a d/b/a is still recognised as us.

It is **optional configuration and degrades quietly**: with
`ENTITY_ROSTER_TABLE` unset the Settings panel says the deployment has no
roster store, writes are refused with a 400, and every review recognises the
playbook's own party alone — the behaviour that existed before #678. That is
deliberately not a startup refusal (the variable is read with `.get`, so the
AST pass above does not classify it as required), but a Coolify-managed
compose that omits it silently loses the feature: add
`ENTITY_ROSTER_TABLE: contract-toaster-entity-roster-dts` in Coolify's UI to
match the compose files here, then restart the backend — `bootstrap` creates
the table, and since issue #59 the backend creates it at **startup** too if
bootstrap has not (`backend/src/startup_checks.py::ensure_entity_roster_table`,
called from the ASGI lifespan: one `describe_table`, and a `create_table`
only when it is genuinely missing AND `DEPLOY_TARGET=dts`).

That startup helper replaced a `create_table` the backend used to issue on
**every roster read** (issue #59, audit finding F9) — a write-class DynamoDB
call on `GET /api/admin/entity-roster` and on every review's prompt assembly,
which under throttling was pure log noise on a read path. Nothing in
`backend/src/entity_roster.py` provisions anything any more. On the AWS
target, where the table is CDK-managed, the same helper **refuses the boot**
rather than creating one; here it just creates it, tolerating the race with
`bootstrap` if both run at once.

## Which commit is this image? (issue #42)

Both images end in a small metadata block that takes the source revision as
a direct input, after every install and `COPY` step. A warm-cache rebuild for
a new commit therefore reuses the dependency layers but cannot reuse the
revision layer. Before #42, an image could keep an older `GET /version`
stamp even though the right `--build-arg` was passed.

- **Artifact revision.** `COMMIT_SHA` is the full commit SHA. The publish
  workflow passes the `TARGET_SHA` that passed CI. It is recorded in three
  places: the `org.opencontainers.image.revision` label, the file
  `/etc/image-revision`, and (on the backend) the `ENV` that
  `GET /version` serves as `commit`. Read it from an image with
  `docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' <image>`.
- **Release/build identifier.** `VERSION` is `<short-sha>-<UTC build time>`.
  It is a separate field: the `org.opencontainers.image.version` label and
  `GET /version`'s `version`.
- **Image digest.** This is the digest of the pushed manifest, so the build
  cannot know it. The publish job prints it, and the deployment supplies it as
  `IMAGE_DIGEST` when it is wanted.
- **Deployment identity.** Which deployment started a container is never baked
  into an image. It is a runtime fact.

When building by hand, pass `COMMIT_SHA=$(git rev-parse HEAD)`.

The MinIO image below carries the same block, with `VERSION` set to the MinIO
release instead.

## MinIO image

MinIO stopped publishing community images. Both `quay.io/minio/minio` and
`docker.io/minio/minio` answer 401 for the release this target pinned, so
`minio/minio:RELEASE.2025-04-08T15-41-24Z` can no longer be pulled.
`minio/Dockerfile` rebuilds that **same release** from upstream source:

- It clones the tag `RELEASE.2025-04-08T15-41-24Z` and checks that it still
  points at commit `d0cada583fce88f60cb276ddfb06f5cb16820069`.
- It builds with upstream's own release ldflags, so `minio --version` reports
  that release and commit, exactly as the official binary did. The build fails
  if it doesn't.
- The runtime base is `alpine`, and the container runs as root, as the
  upstream image did.

The release is the same, so the on-disk format is the same. An existing
`minio-data` volume needs no migration. The build doesn't use dl.min.io
binaries, which could be withdrawn the same way.

**Licence.** MinIO is AGPL-3.0-or-later. This image redistributes it
unmodified, in its own container. The corresponding source is
<https://github.com/minio/minio/tree/RELEASE.2025-04-08T15-41-24Z>. The
upstream `LICENSE` and `CREDITS` ship in the image under `/licenses`.

**Where each compose file gets it.**

| File | MinIO image |
|---|---|
| `docker-compose.yml` | Built locally from `minio/Dockerfile` on `up --build`, tagged `contract-toaster-dts-minio:<release>`. The first build compiles MinIO (a few minutes). |
| `docker-compose.coolify.yml` | `ghcr.io/${GHCR_OWNER}/contract-toaster-dts-minio:<release>`, published by `.github/workflows/dts-image-publish.yml`. |

**The tag is the release, and it is immutable.** The publish workflow reads
`ARG MINIO_TAG` from the Dockerfile and pushes that tag only, with no
`:latest`. It publishes the tag when it is absent. It skips the tag when the
published image was built from this exact Dockerfile, which it records in the
`contract-toaster.dockerfile.sha256` label. It fails when the Dockerfile
changed under an existing tag.

To move to another MinIO release:

1. Change `MINIO_TAG` and `MINIO_COMMIT` together. Get the commit with
   `git ls-remote https://github.com/minio/minio 'refs/tags/<tag>^{}'`.
2. Update both compose files.

`tests/test_dts_minio_image.py` keeps the three files in step. Check MinIO's
release notes for format changes before upgrading a volume that holds data.

`amazon/dynamodb-local:2.5.2` is the only other third-party image here. AWS
still publishes it, both on Docker Hub and on
`public.ecr.aws/aws-dynamodb-local/aws-dynamodb-local`, so it stays as it is.

## Automatic roll-forward from the box

`.github/workflows/dts-image-publish.yml` publishes the backend and frontend
images on every green `main`: only when the `CI pipeline` run it follows
succeeded for a `push` to this repository's `main` (or on a manual dispatch).
Its `deploy` job then calls Coolify's API from a
GitHub-hosted runner. If the Coolify host is behind Cloudflare with **Bot
Fight Mode** on, that call never arrives: Cloudflare answers with a challenge
page (HTTP 403, "Just a moment..."). Neither an Access service token nor a WAF
skip rule gets past it on the free plan.

`autopull/` reverses the direction. A systemd timer on the box runs
`coolify-autopull` every five minutes. Each run:

1. Pulls the watched `:latest` images with the box's existing GHCR login.
2. Checks that the images agree on `org.opencontainers.image.revision`. If
   they don't, the publish run is half-way through, so it waits for the next
   run.
3. When the digests have changed since the last rollout, and
   `AUTOPULL_GITHUB_REPO` is set, asks the GitHub compare API whether the new
   revision is on that repository's `main` (`identical` or `behind`). If it is
   not, or the API cannot be reached, it **refuses**: it re-tags the watched
   refs back to the digests last rolled out, does not restart, and exits 1
   (so the heartbeat reports `down`). The next run asks again.
4. Checks the new digests' cosign signatures against the publish workflow
   (see [Signature verification](#signature-verification-cosign)). By default
   a missing or failing check only **warns**; `AUTOPULL_COSIGN=enforce` refuses
   the rollout exactly as step 3 does.
5. Then POSTs Coolify's
   `/api/v1/services/<uuid>/restart?latest=true` on `127.0.0.1:8000`.
6. Waits (`AUTOPULL_VERIFY_SECONDS`, default 420) until the service's backend
   and frontend containers run the new revision and report `healthy` (the
   compose healthchecks). Then it compares the image digest each of those
   containers actually runs with the digest it pulled (the
   container's image ID, looked up in the local image store's `RepoDigests`).
   Only when every one matches does it record the rollout.
7. If they never get there, or they are healthy but run a different digest
   (a same-commit republish, or Coolify's own "Restart (pull latest)" picking up
   an image this script never verified; the journal says `not on the digest that
   was pulled`), **rolls back**: it re-tags the watched refs to the
   digests last rolled out, which are still in the box's image store, and
   restarts with `latest=false`, so Coolify recreates the containers from them
   without pulling. The bad digests go in `deployed.bad`. Later runs hold at the
   previous revision until a newer image is published.

Nothing inbound is needed, and Cloudflare stays as it is. The first run only
records the current digests; it never restarts. A refused restart is retried
on the next run.

**Install (once, as root on the Coolify host):**

```bash
git clone --depth 1 https://github.com/<owner>/contract-toaster /tmp/ct
install -m 0755 /tmp/ct/deploy/dts/autopull/coolify-autopull.sh /usr/local/bin/coolify-autopull
install -m 0644 /tmp/ct/deploy/dts/autopull/coolify-autopull.service /tmp/ct/deploy/dts/autopull/coolify-autopull.timer /etc/systemd/system/
install -m 0600 /tmp/ct/deploy/dts/autopull/coolify-autopull.env.example /etc/coolify-autopull.env
# edit /etc/coolify-autopull.env: the two image refs, the service UUID, an API token,
# and AUTOPULL_GITHUB_REPO (<owner>/<repo>; left as the placeholder, every rollout is refused)
systemctl daemon-reload
systemctl start coolify-autopull.service   # first run: records digests, no restart
journalctl -u coolify-autopull -n 5         # expect "initialised at revision …"
systemctl enable --now coolify-autopull.timer
```

Then set the repository variable `DTS_DEPLOY_MODE=pull`. The workflow's
`deploy` job then skips instead of failing at the edge on every run.

**Operate it:**

- `journalctl -u coolify-autopull` shows each rollout ("rolled forward to
  <sha>"), each deferral, and each refusal.
- `systemctl list-timers coolify-autopull.timer` shows the next run.
- To force a rollout of what is already published, run
  `echo stale > /var/lib/coolify-autopull/deployed` and then
  `systemctl start coolify-autopull.service`. Deleting the file instead only
  re-initialises it, without a restart.
- After a rollback the journal says `holding at the previous revision`. Fix
  forward on `main`, and the next image rolls out on its own. To retry the
  same image, delete `/var/lib/coolify-autopull/deployed.bad`.
- **Roll back by hand** to any published commit: in the Coolify compose, change
  the backend and frontend `:latest` to `:<short-sha>` (every publish also
  pushes that tag), then click Restart. Put `:latest` back to resume auto-pull.
- **Alerting.** Set `AUTOPULL_HEARTBEAT_URL` to an Uptime Kuma *Push* monitor's
  URL (heartbeat interval about 15 minutes). Every run reports `up` or `down`
  with its last log line, so a failed rollout, a rollback and a stopped timer
  all raise an alert. A run with nothing to roll out still checks that the
  backend and frontend containers are running and healthy, so the same
  monitor is the service's liveness check. An HTTP monitor from outside would
  only see the edge's sign-in page.

**Upgrade the script** the same way you installed it: re-run the three
`install` lines from a fresh checkout, then `systemctl daemon-reload` (the unit
file changes between releases; the current one sets `HOME=/root`, which cosign
needs). Leave the env file and the state files as they are, except to add
`AUTOPULL_GITHUB_REPO=<owner>/<repo>` to an env file written before that
setting existed; without it the revision-on-`main` check is skipped. An older
script ignores `AUTOPULL_COSIGN` entirely, so upgrade before you set it.

**Coolify API access.** The script authenticates with a bearer token. If
Coolify's API is limited to listed IPs (Settings → API), allow the address
Coolify sees for a request from the host itself: the Docker bridge gateway,
usually `172.17.0.1`, or the `coolify` network's gateway. Otherwise the restart
is refused with a 403, which the journal shows.

`tests/test_dts_autopull.py` runs the script against fake `docker`, `curl` and
`cosign` binaries.

### Signature verification (cosign)

`dts-image-publish.yml` signs each pushed backend and frontend **digest** with
cosign, keyless: the signature is bound to that workflow's GitHub OIDC identity
(`.github/workflows/dts-image-publish.yml` on `refs/heads/main`), so there is no
signing key to hold or rotate. Only the `publish` job gets the `id-token: write`
permission. `:latest` and `:<short-sha>` are the same digest, so they share one
signature. MinIO is not signed: it is built from upstream source under an
immutable release tag and the box does not watch it.

On the box, a run that finds a **new** digest (never an unchanged one) asks
cosign to verify each watched `repo@digest` against that identity, after the
revision-on-`main` check and before the restart. `AUTOPULL_COSIGN` decides what a
failure means:

| Value | Not signed, signature does not match, cosign missing, or no identity to check against |
|---|---|
| `warn` (**default**) | The journal says `WARNING: cosign verification failed (…)` and the rollout continues. |
| `enforce` | The rollout is **refused**: the watched tags go back to the digests last rolled out, nothing restarts, the run exits 1 (heartbeat `down`). |
| `off` | cosign is never called. |

Any other value stops the run with an error, so a typo cannot leave the box on a
weaker setting than intended. The default exists so that this change cannot stop
an existing box from pulling: every image published before the workflow signed
anything has no signature, and a box that has not installed cosign cannot check
one.

**Turning enforcement on** (once, after a signed digest exists; nothing in this
repo does it for you):

1. Merge the change that adds the signing step and let one green `main` publish.
   The `Sign the pushed digest` step is **non-blocking** (`continue-on-error`)
   until a signed run has passed, so a green publish does not prove it signed:
   open that step's log and look for `Signed ...` (a failure shows only as a
   warning annotation). Then remove `continue-on-error` from the workflow so a
   later signing failure blocks, as a security control should. The step's log
   prints the exact `cosign verify` command for what it signed. The workflow
   pushes `:latest` only after that step, so the tag the box watches is never
   live and unsigned because of the ordering (a failed signing step still
   releases it). A publish from a branch other than `main` (a manual dispatch)
   is signed with a different identity and will not pass the default check.
2. **Upgrade the script and the unit on the box first** (see "Upgrade the
   script" above, including `systemctl daemon-reload`), then confirm it took:
   `systemctl show coolify-autopull.service -p Environment` must list
   `HOME=/root`. Install cosign `v2.4.1`, the release the workflow signs with
   (`cosign-release` in `dts-image-publish.yml`; a different major is not
   guaranteed to verify it): a release binary from
   <https://github.com/sigstore/cosign/releases>, on `PATH` for root, or point
   `AUTOPULL_COSIGN_BIN` at it. cosign reads the registry login the box already
   has (`/root/.docker/config.json`) and needs outbound HTTPS to the registry
   and to Sigstore's public services.
3. Verify by hand against the digest the box is running now, **under the unit's
   own environment, not from a root shell**:

   ```bash
   systemd-run --wait --pipe \
     -p EnvironmentFile=/etc/coolify-autopull.env -p Environment=HOME=/root \
     -p PrivateTmp=yes -p ProtectSystem=full -p NoNewPrivileges=yes \
     cosign verify \
       --certificate-oidc-issuer https://token.actions.githubusercontent.com \
       --certificate-identity-regexp '^https://github\.com/<owner>/<repo>/\.github/workflows/dts-image-publish\.yml@refs/heads/main$' \
       ghcr.io/<owner>/contract-toaster-dts-backend@sha256:<digest>
   ```

   Do the same for the frontend. Both must exit 0. The `HOME` injected above
   only mimics the unit, so it cannot show that the installed unit has it: that
   is what the `systemctl show` check in step 2 is for. Why not just run
   `cosign verify` in a shell: a root login shell has `HOME`, a writable home and root's
   docker login, and a systemd service has only what its unit gives it (the unit
   sets `HOME=/root`, and `PrivateTmp`/`ProtectSystem` apply). cosign's trust
   cache needs that `HOME`, so a check that passes in a shell can still fail
   under the timer, and the shell result would be a false all-clear. Check that
   `$HOME` is not the problem by reading the journal after the first real run
   (`journalctl -u coolify-autopull`): in `warn` the failure is a visible
   `WARNING: cosign verification failed (...)`.
4. Add `AUTOPULL_COSIGN=enforce` to `/etc/coolify-autopull.env`. The unit reads
   the file on every run, so no restart or `daemon-reload` is needed. The next
   new digest is then checked for real; the journal line
   `cosign: every watched digest carries a valid signature` confirms it.
5. To back out, set it to `warn` (or `off`), or delete the line.

`AUTOPULL_COSIGN_IDENTITY_REGEXP` and `AUTOPULL_COSIGN_OIDC_ISSUER` override the
signer to expect (for a fork that signs from another workflow);
`AUTOPULL_COSIGN_BIN` names the binary. **Anchor an override with `^` and `$`**:
an unanchored one such as `dts-image-publish\.yml` accepts a workflow of that
name from any repository (the script logs a warning when an override is not
anchored). See `coolify-autopull.env.example`.

**What `enforce` does and does not guarantee.** It gates the autopull path only,
and it is best-effort, not a proof of what runs:

- It verifies one digest (`repo@digest`, the one this box just pulled), but
  Coolify then pulls the **tag** itself. A republish of the same commit between
  the verify and Coolify's pull, or someone clicking Coolify's own "Restart
  (pull latest)", can start an image this script never verified. After the
  rollout reports healthy, the script therefore compares each running
  container's image digest with the one it pulled (verified, under `enforce`)
  and rolls back on a mismatch (#212). In `warn` and `off` the digest is only
  pulled, not verified. Limits: the check shares the `AUTOPULL_VERIFY_SECONDS`
  switch, so `AUTOPULL_VERIFY_SECONDS=0` skips it (with `enforce` the run logs
  a warning saying so); and it runs once per rollout, not every run. A
  container restarted onto an unverified image later by hand is only
  *detected*, when the next pull sees a changed digest: under `enforce` that
  run refuses (the digest fails cosign), re-tags, exits 1 so the heartbeat
  reports `down`, and does not restart anything, so the containers keep
  running what they run until someone acts. `enforce` therefore gates the
  autopull path rather than guaranteeing what runs at every moment.

Smaller things to know:

- `AUTOPULL_GITHUB_REPO` is matched **case-sensitively** in the default signer
  identity (cosign's regular expression); GitHub's compare call is not
  case-sensitive, so a wrong casing passes that check and then fails here. Use
  the repository's exact casing (`Owner/repo` as GitHub shows it).
- **The unverified digest is on the tag while it is checked.** The pull moves
  the watched tags before the signature is verified, and verification is up to
  two `cosign verify` calls, each bounded at 90 seconds (about three minutes at
  worst, against about twenty seconds for the revision check alone). Anything
  that recreates the containers from the tag in that window, a Coolify
  redeploy or a host reboot, runs the unverified image. A refusal puts the
  previous images back on the tags. Verifying before the tags move is what the
  follow-up issue for the post-rollout digest comparison is for.
- Under `enforce` a refusal writes no `deployed.bad` marker (that is for rollouts
  that came up unhealthy), so every five-minute run pulls again and repeats the
  verification: up to two `cosign verify` calls, each bounded at 90 seconds when
  `timeout` is installed. A persistent refusal therefore means a steady trickle
  of pulls and Sigstore calls until a signed digest is published or the mode is
  flipped back.

## Container CPU limits

Each long-running service in `docker-compose.yml` and `docker-compose.coolify.yml`
(`backend`, `frontend`, `dynamodb-local`, `minio`) has a CPU ceiling so one of
them cannot starve the others on a shared host. It is a CFS quota in
microseconds per 100000 µs period, so the quota divided by 100000 is the number
of CPUs:

| Service | Variable | Default | CPUs |
|---|---|---|---|
| `backend` (runs the review pipeline in-process) | `BACKEND_CPU_QUOTA` | `400000` | 4 |
| `frontend` (nginx) | `FRONTEND_CPU_QUOTA` | `200000` | 2 |
| `dynamodb-local` | `DYNAMODB_CPU_QUOTA` | `200000` | 2 |
| `minio` | `MINIO_CPU_QUOTA` | `200000` | 2 |

The one-shot `bootstrap` container is not capped: it runs once and exits.
Set a variable in `deploy/dts/.env`, or in the deploy host's environment for
Coolify, to change it; `0` removes that service's limit. The files set no
`cpu_period` (Docker's default is the 100000 µs the table assumes), so with a
quota at `0` a service carries no CPU key at all.

**Rootless Docker without cgroup CPU delegation** may ignore a CPU quota with a
warning or refuse the container, depending on the Docker version, so on such a
host the limits either do nothing or the stack does not start. Set all four
variables to `0` there (`docker info` warns when the limit is unsupported, and
`systemctl --user show` shows whether the `cpu` controller is delegated). A
quota above the host's core count is not the problem: it never throttles and
never fails a start.

**The unit is microseconds, not CPUs.** A value must be `0` or at least `1000`
(the daemon's minimum). `BACKEND_CPU_QUOTA=4` passes `docker compose config` but
is 4 µs, and the container will not start; four CPUs is `400000`.

The defaults are deliberately generous, and the mechanism is a quota rather than
`cpus:` on purpose: Docker refuses a `cpus` value above the host's core count,
which would stop the stack starting on a small host, while a quota above the core
count simply never throttles. (The one host class where a CPU limit can fail
outright is the rootless case above.) **Do not set the backend's quota tight.** The
review pipeline runs inside the backend process, so a quota near one CPU makes
reviews slow, and a starved backend answers its 4-second healthcheck late, which
the autopull script reads as a rollout that never came up healthy and rolls
back. Raise it first if the box is busy.

## Not yet included (follow-ups)

- **`Strict-Transport-Security` is yours to set at the TLS hop.**
  `nginx.conf` serves the SPA's security headers (CSP, `nosniff`,
  `Referrer-Policy`, `Permissions-Policy`, `Cross-Origin-Opener-Policy` —
  issues #387 and #57) but deliberately sets NO HSTS: its single server block
  is a plaintext `listen 8080;` listener and TLS terminates upstream
  (Coolify/Traefik). Browsers ignore HSTS on non-secure responses, so it has
  to be added by whatever terminates TLS in front of the container —
  `max-age=63072000; includeSubDomains; preload` is the value the managed
  target uses. `tests/test_infra_hardening_headers_57.py` flips to REQUIRING
  HSTS in `nginx.conf` if a `listen … ssl` block is ever added there.
