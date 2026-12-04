#!/usr/bin/env bash
# coolify-autopull: roll the DTS Coolify service forward FROM THE BOX ITSELF.
#
# WHY. .github/workflows/dts-image-publish.yml publishes the app images on
# every green main, but its `deploy` job has to reach Coolify's API from a
# GitHub-hosted runner. When the Coolify host sits behind Cloudflare with Bot
# Fight Mode on, that call is answered by a challenge page (HTTP 403 "Just a
# moment..."), which no Access service token gets past and no WAF rule can
# skip on the free plan. This script inverts the direction: the box polls
# GHCR, and when a new image appears it calls Coolify's API on localhost. No
# inbound request, nothing crosses Cloudflare.
#
# WHAT ONE RUN DOES (a systemd timer runs it every few minutes):
#   1. `docker pull` each image in AUTOPULL_IMAGES, using the box's existing
#      GHCR login, and read its registry digest and its
#      org.opencontainers.image.revision label.
#   2. If the images disagree on that revision, the publish workflow is
#      half-way through (its backend and frontend legs push separately), so
#      wait for the next run rather than restart onto a mixed pair.
#   3. Compare the digests with the ones last rolled out (the state file). No
#      state yet: record them and do NOT restart, so installing this never
#      causes a surprise restart. Unchanged: only check that the service's
#      containers are running and healthy, and report it (exit 1 if not).
#   4. Changed, and AUTOPULL_GITHUB_REPO is set: confirm the new revision is
#      on that repository's main (GitHub compare API). If it is not, or that
#      cannot be confirmed, refuse: re-tag the watched refs back to the
#      digests last rolled out and exit 1 without restarting.
#      Then verify the keyless cosign signature that dts-image-publish.yml puts
#      on each watched digest (AUTOPULL_COSIGN: `warn` by default, which
#      reports a missing or failing verification and carries on; `enforce`
#      refuses exactly like the main check above; `off` skips it).
#      Then POST Coolify's services restart endpoint with `latest=true`
#      (the API twin of "Restart (pull latest)"). A refused call is retried on
#      the next run.
#   5. Accepted is not the same as up. Wait (AUTOPULL_VERIFY_SECONDS) until
#      every watched image runs in this service's containers at the new
#      revision, and each container is healthy (or has no healthcheck).
#      Then compare the image digest each of those containers actually runs
#      with the digest this run pulled (and, under AUTOPULL_COSIGN=enforce,
#      cosign-verified): Coolify pulls the TAG itself, so a same-revision
#      republish, or a click on Coolify's own "Restart (pull latest)", could
#      otherwise run an image nobody verified. Only when every digest matches, record the new digests.
#   6. Not up in time, or running a different digest: ROLL BACK. Re-tag the
#      watched refs to the digests last rolled out (still in the local image
#      store) and restart WITHOUT pulling, so Coolify recreates the containers
#      from them. The pulled digests go in "${STATE_FILE}.bad": later runs
#      hold at the previous revision (re-tagging after each pull, so a manual
#      Coolify restart does not pick the bad image up again) until a newer
#      image is published. Delete that file to retry the same image.
#
# Configuration comes from the environment (the systemd unit reads
# /etc/coolify-autopull.env; see coolify-autopull.env.example):
#   AUTOPULL_IMAGES          space-separated image refs to watch (required)
#   COOLIFY_SERVICE_UUID     last path segment of the service's Coolify page (required)
#   COOLIFY_API_TOKEN        Coolify -> Keys & Tokens -> API tokens (required)
#   COOLIFY_URL              default http://127.0.0.1:8000 (Coolify's own port)
#   AUTOPULL_STATE_FILE      default /var/lib/coolify-autopull/deployed
#   AUTOPULL_VERIFY_SECONDS  default 420; how long a rollout may take to come
#                            up healthy before it is rolled back. 0 turns
#                            verification and rollback off, and with them the
#                            running-digest check of step 5 (under
#                            AUTOPULL_COSIGN=enforce the run warns about it).
#   AUTOPULL_VERIFY_INTERVAL default 10; seconds between checks
#   AUTOPULL_GITHUB_REPO     optional; <owner>/<repo> whose main every new
#                            revision must be on before it rolls out
#   AUTOPULL_GITHUB_TOKEN    optional; a read-only token for that check (a
#                            private repository, or the API's rate limit)
#   AUTOPULL_COSIGN          warn (default) | enforce | off; what to do with
#                            the cosign signature check of each NEW digest.
#                            warn: say so in the journal and roll forward
#                            anyway, whether cosign is missing, the digest is
#                            unsigned, or the signature does not match.
#                            enforce: refuse the rollout (re-tag, exit 1), as
#                            the main check does. off: do not check. Anything
#                            else is an error. Flip warn -> enforce only once
#                            a signed digest is deployed: see
#                            deploy/dts/README.md#signature-verification-cosign
#   AUTOPULL_COSIGN_IDENTITY_REGEXP
#                            optional; the signer identity a signature must
#                            carry. Default, derived from AUTOPULL_GITHUB_REPO:
#                            that repository's dts-image-publish.yml on main.
#   AUTOPULL_COSIGN_OIDC_ISSUER
#                            default https://token.actions.githubusercontent.com
#   AUTOPULL_COSIGN_BIN      default cosign (a name on PATH, or a full path)
#   AUTOPULL_HEARTBEAT_URL   optional; an Uptime Kuma push URL (or anything
#                            that takes ?status=up|down&msg=). Every run
#                            reports up or down, so a stopped timer shows as
#                            a missed heartbeat too.
#
# Exit status: 0 when there was nothing to do, a rollout came up, or the run
# was deferred; 1 when a pull, a restart call or a rollout failed, a new
# revision could not be confirmed on main, or the service is being held at
# the previous revision.
#
# Install and operate: deploy/dts/README.md#automatic-roll-forward-from-the-box

set -euo pipefail

: "${AUTOPULL_IMAGES:?set AUTOPULL_IMAGES to the image refs to watch}"
: "${COOLIFY_SERVICE_UUID:?set COOLIFY_SERVICE_UUID}"
: "${COOLIFY_API_TOKEN:?set COOLIFY_API_TOKEN}"
COOLIFY_URL="${COOLIFY_URL:-http://127.0.0.1:8000}"
STATE_FILE="${AUTOPULL_STATE_FILE:-/var/lib/coolify-autopull/deployed}"
BAD_FILE="${STATE_FILE}.bad"
VERIFY_SECONDS="${AUTOPULL_VERIFY_SECONDS:-420}"
VERIFY_INTERVAL="${AUTOPULL_VERIFY_INTERVAL:-10}"
HEARTBEAT_URL="${AUTOPULL_HEARTBEAT_URL:-}"
GITHUB_REPO="${AUTOPULL_GITHUB_REPO:-}"
GITHUB_TOKEN="${AUTOPULL_GITHUB_TOKEN:-}"
COSIGN_MODE="${AUTOPULL_COSIGN:-warn}"
COSIGN_BIN="${AUTOPULL_COSIGN_BIN:-cosign}"
COSIGN_ISSUER="${AUTOPULL_COSIGN_OIDC_ISSUER:-https://token.actions.githubusercontent.com}"
COSIGN_IDENTITY_REGEXP="${AUTOPULL_COSIGN_IDENTITY_REGEXP:-}"
REVISION_LABEL="org.opencontainers.image.revision"

last_msg="ok"
log() { last_msg="$*"; printf 'coolify-autopull: %s\n' "$*"; }

# Report every run's outcome, so the monitor also notices when runs stop.
body=""
on_exit() {
  local status=$?
  [ -n "${body}" ] && rm -f "${body}"
  if [ -n "${HEARTBEAT_URL}" ]; then
    local up=up
    [ "${status}" -eq 0 ] || up=down
    curl -fsS --max-time 10 -o /dev/null -G \
      --data-urlencode "status=${up}" --data-urlencode "msg=${last_msg}" \
      "${HEARTBEAT_URL}" || printf 'coolify-autopull: heartbeat failed\n'
  fi
}
trap on_exit EXIT

# The digest check shares the verification switch: with it off, enforce gates
# only what is chosen for rollout, not what the containers end up running.
if [ "${COSIGN_MODE}" = enforce ] && [ "${VERIFY_SECONDS}" -eq 0 ]; then
  log "WARNING: AUTOPULL_COSIGN=enforce with AUTOPULL_VERIFY_SECONDS=0: running image digests are not checked"
fi

# A typo here must not quietly leave the box on a weaker setting than the
# operator meant, so an unknown value stops the run (and the heartbeat says so).
case "${COSIGN_MODE}" in
  warn|enforce|off) ;;
  *) log "AUTOPULL_COSIGN must be warn, enforce or off (got '${COSIGN_MODE}')"; exit 1 ;;
esac

mkdir -p "$(dirname "${STATE_FILE}")"

# One run at a time. flock is util-linux, so it is there on any Linux box;
# without it (e.g. a developer's Mac running the tests) just carry on.
if command -v flock >/dev/null 2>&1; then
  exec 9>"${STATE_FILE}.lock"
  flock -n 9 || { log "another run is in progress; skipping"; exit 0; }
fi

# The repository part of a ref: everything before the tag, where the tag is a
# ':' in the last path segment (a registry port is not a tag).
repo_of() {
  local ref="$1" last="${1##*/}"
  if [[ "${last}" == *:* ]]; then printf '%s' "${ref%:*}"; else printf '%s' "${ref}"; fi
}

current=""
revision=""
for image in ${AUTOPULL_IMAGES}; do
  if ! docker pull -q "${image}" >/dev/null; then
    log "could not pull ${image}; will retry on the next run"
    exit 1
  fi
  repo="$(repo_of "${image}")"
  digest="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "${image}" \
            | awk -v p="${repo}@" 'index($0, p) == 1 { print substr($0, length(p) + 1); exit }')"
  if [ -z "${digest}" ]; then
    log "no registry digest for ${image}; will retry on the next run"
    exit 1
  fi
  rev="$(docker image inspect --format "{{index .Config.Labels \"${REVISION_LABEL}\"}}" "${image}")"
  if [ -z "${revision}" ]; then
    revision="${rev}"
  elif [ "${rev}" != "${revision}" ]; then
    log "images disagree on ${REVISION_LABEL} (${revision:-none} vs ${rev:-none}); publish still in progress, waiting"
    exit 0
  fi
  current+="${image} ${digest}"$'\n'
done

if [ ! -f "${STATE_FILE}" ]; then
  printf '%s' "${current}" > "${STATE_FILE}"
  log "initialised at revision ${revision:-unknown}; not restarting (the next new image will roll out)"
  exit 0
fi

# Point each watched ref back at the digests last rolled out. They are in the
# local store: this box pulled them when they rolled out.
retag_previous() {
  local image digest
  while read -r image digest; do
    [ -n "${image}" ] || continue
    docker tag "$(repo_of "${image}")@${digest}" "${image}" || return 1
  done < "${STATE_FILE}"
}

if [ -f "${BAD_FILE}" ] && [ "$(cat "${BAD_FILE}")" = "$(printf '%s' "${current}")" ]; then
  # The pull above moved the tags onto the bad image again; move them back.
  retag_previous || log "could not re-tag the previous images"
  log "holding at the previous revision: ${revision:-unknown} failed its rollout (delete ${BAD_FILE} to retry it)"
  exit 1
fi

body="$(mktemp)"
# POST Coolify's restart. The token goes in through a header file, never on
# the command line, where any local user could read it from the process list.
coolify_restart() {
  curl -sS --max-time 60 -o "${body}" -w '%{http_code}' -X POST \
    -H @<(printf 'Authorization: Bearer %s\n' "${COOLIFY_API_TOKEN}") \
    -H 'Accept: application/json' \
    "${COOLIFY_URL%/}/api/v1/services/${COOLIFY_SERVICE_UUID}/restart?latest=$1" || true
}

# True once every watched image runs in this service's containers at the new
# revision and none of them is unhealthy or still starting. Containers made
# from an older image no longer show the watched tag (it moved), so they are
# not counted.
rollout_is_up() {
  local image name ref rev health state seen
  for image in ${AUTOPULL_IMAGES}; do
    seen=0
    while IFS=$'\t' read -r name ref; do
      [ "${ref}" = "${image}" ] || continue
      [[ "${name}" == *"-${COOLIFY_SERVICE_UUID}" ]] || continue
      IFS='|' read -r rev health state < <(docker inspect --format \
        "{{index .Config.Labels \"${REVISION_LABEL}\"}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.Status}}" \
        "${name}")
      # A one-shot job (the bootstrap) that already exited is not a server.
      [ "${state}" = "running" ] || continue
      [ "${rev}" = "${revision}" ] || return 1
      case "${health}" in healthy|none) ;; *) return 1 ;; esac
      seen=1
    done < <(docker ps --format '{{.Names}}{{"\t"}}{{.Image}}')
    [ "${seen}" -eq 1 ] || return 1
  done
}

# Both sides through $(...), which strips trailing newlines from each alike.
if [ "$(cat "${STATE_FILE}")" = "$(printf '%s' "${current}")" ]; then
  # Nothing to roll out, but still say whether the service is up, so the
  # heartbeat doubles as a liveness check (an HTTP monitor from outside only
  # sees the edge's sign-in page). Report only; never restart from here.
  if [ "${VERIFY_SECONDS}" -ne 0 ] && ! rollout_is_up; then
    log "revision ${revision:-unknown} is deployed but a container is not running and healthy"
    exit 1
  fi
  last_msg="up to date and healthy at revision ${revision:-unknown}"
  exit 0
fi

# Defence in depth: roll forward only onto a commit on GITHUB_REPO's main.
# The publish workflow already publishes only what passed CI on main; this
# re-checks it from the box, so an image that got onto the watched tag any
# other way is never rolled out. The compare API answers `identical` or
# `behind` exactly when the revision is reachable from main.
revision_is_on_main() {
  local answer status url
  if ! [[ "${revision}" =~ ^[0-9a-f]{40}$ ]]; then
    log "refusing to roll forward: ${REVISION_LABEL} is '${revision}', not a full commit SHA"
    return 1
  fi
  url="https://api.github.com/repos/${GITHUB_REPO}/compare/main...${revision}"
  if [ -n "${GITHUB_TOKEN}" ]; then
    answer="$(curl -fsS --max-time 20 -H 'Accept: application/vnd.github+json' \
      -H @<(printf 'Authorization: Bearer %s\n' "${GITHUB_TOKEN}") "${url}")" || answer=""
  else
    answer="$(curl -fsS --max-time 20 -H 'Accept: application/vnd.github+json' "${url}")" || answer=""
  fi
  # The top-level status is the one immediately followed by ahead_by; the
  # per-file entries further down carry their own `status`.
  status="$(tr -d ' \t\r\n' <<<"${answer}" | grep -oE '"status":"[a-z]+","ahead_by"' | head -n 1 | cut -d'"' -f4)" || status=""
  case "${status}" in
    identical|behind) return 0 ;;
    "") log "refusing to roll forward: could not confirm ${revision} is on ${GITHUB_REPO} main (no answer from the GitHub compare API)" ;;
    *) log "refusing to roll forward: ${revision} is not on ${GITHUB_REPO} main (compare status: ${status})" ;;
  esac
  return 1
}

if [ -n "${GITHUB_REPO}" ] && ! revision_is_on_main; then
  # The pull moved the watched tags onto the unverified image; move them back
  # so a restart from anywhere else keeps running what was last rolled out.
  retag_previous || log "could not re-tag the previous images"
  exit 1
fi

# Defence in depth, part two: the keyless cosign signature that
# .github/workflows/dts-image-publish.yml puts on each pushed digest, made by
# that workflow on main. It is checked only here, on a NEW digest (once per
# rollout, not every run), against the exact digest this box just pulled.
#
# Rolling this out must not stop an existing box from pulling: an image
# published before the workflow signed anything has no signature, and a box
# without cosign cannot check one. So the default is `warn`: say so in the
# journal and carry on. `enforce` is the switch to flip once a signed digest is
# running (deploy/dts/README.md#signature-verification-cosign).
cosign_problem=""
with_timeout() {
  # `timeout` is coreutils: absent on a developer's Mac, present on the box.
  if command -v timeout >/dev/null 2>&1; then timeout 90 "$@"; else "$@"; fi
}
signatures_ok() {
  local image digest ref err regexp="${COSIGN_IDENTITY_REGEXP}"
  if ! command -v "${COSIGN_BIN}" >/dev/null 2>&1; then
    cosign_problem="${COSIGN_BIN} is not installed on this box"
    return 1
  fi
  if [ -n "${regexp}" ]; then
    case "${regexp}" in
      ^*'$') ;;
      *) log "WARNING: AUTOPULL_COSIGN_IDENTITY_REGEXP is not anchored with ^ and \$; it can match another repository's workflow of the same name" ;;
    esac
  fi
  if [ -z "${regexp}" ]; then
    if [ -z "${GITHUB_REPO}" ]; then
      cosign_problem="no signer identity to check against (set AUTOPULL_GITHUB_REPO or AUTOPULL_COSIGN_IDENTITY_REGEXP)"
      return 1
    fi
    regexp="^https://github\\.com/${GITHUB_REPO//./\\.}/\\.github/workflows/dts-image-publish\\.yml@refs/heads/main\$"
  fi
  while read -r image digest; do
    [ -n "${image}" ] || continue
    ref="$(repo_of "${image}")@${digest}"
    if ! err="$(with_timeout "${COSIGN_BIN}" verify \
          --certificate-identity-regexp "${regexp}" \
          --certificate-oidc-issuer "${COSIGN_ISSUER}" "${ref}" 2>&1 >/dev/null </dev/null)"; then
      cosign_problem="no valid signature from the publish workflow on ${ref}: $(head -c 200 <<<"${err}" | tr -s ' \n' ' ')"
      return 1
    fi
  done <<<"${current}"
  return 0
}

if [ "${COSIGN_MODE}" != off ]; then
  if signatures_ok; then
    log "cosign: every watched digest carries a valid signature from the publish workflow"
  elif [ "${COSIGN_MODE}" = enforce ]; then
    log "refusing to roll forward: cosign verification failed: ${cosign_problem}"
    retag_previous || log "could not re-tag the previous images"
    exit 1
  else
    log "WARNING: cosign verification failed (${cosign_problem}); rolling forward anyway because AUTOPULL_COSIGN=warn"
  fi
fi

log "new images at revision ${revision:-unknown}; asking Coolify to pull and restart"
code="$(coolify_restart true)"
case "${code}" in
  2??) log "Coolify accepted the restart (HTTP ${code})" ;;
  *)
    log "Coolify refused the restart (HTTP ${code:-none}): $(head -c 300 "${body}" | tr -s ' \n' ' ')"
    log "will retry on the next run"
    exit 1
    ;;
esac

record() {
  printf '%s' "${current}" > "${STATE_FILE}.tmp"
  mv "${STATE_FILE}.tmp" "${STATE_FILE}"
  rm -f "${BAD_FILE}"
}

# The running, non-exited containers of THIS service made from a watched ref
# (one name per line). Same selection rollout_is_up uses.
service_containers() {
  local name ref state
  while IFS=$'\t' read -r name ref; do
    [ "${ref}" = "$1" ] || continue
    [[ "${name}" == *"-${COOLIFY_SERVICE_UUID}" ]] || continue
    IFS='|' read -r _ _ state < <(docker inspect --format \
      "{{index .Config.Labels \"${REVISION_LABEL}\"}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.Status}}" \
      "${name}")
    [ "${state}" = "running" ] || continue
    printf '%s\n' "${name}"
  done < <(docker ps --format '{{.Names}}{{"\t"}}{{.Image}}')
}

# After the rollout reports up: does every running container run the digest
# this run pulled (and verified)? rollout_is_up compares only the revision
# label, which a republish of the same commit leaves unchanged. A container's
# `.Image` is its image ID; the local image with that ID lists the registry
# digests it was pulled as. Sets digest_problem and returns 1 on the first
# container that is unresolvable or running another digest, or when a watched
# image has no running container.
digest_problem=""
running_digests_match() {
  local image digest repo name id want found
  while read -r image digest; do
    [ -n "${image}" ] || continue
    repo="$(repo_of "${image}")"
    want="${repo}@${digest}"
    found=0
    while read -r name; do
      [ -n "${name}" ] || continue
      found=1
      id="$(docker inspect --format '{{.Image}}' "${name}")" || id=""
      if [ -z "${id}" ] || ! docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "${id}" \
            | grep -qxF -- "${want}"; then
        digest_problem="${name} is not running ${want}"
        return 1
      fi
    done < <(service_containers "${image}")
    if [ "${found}" -eq 0 ]; then
      digest_problem="no running container for ${image}"
      return 1
    fi
  done <<<"${current}"
}

# Not-up and wrong-digest rollouts end the same way: mark the pulled digests
# bad, re-tag the previous ones and restart WITHOUT pulling.
roll_back() {
  printf '%s' "${current}" > "${BAD_FILE}"
  if ! retag_previous; then
    log "ROLLBACK FAILED: the previous images are no longer on this box; ${revision:-unknown} is still running"
    exit 1
  fi
  code="$(coolify_restart false)"
  case "${code}" in
    2??) log "rolled back to the previous images (HTTP ${code}); ${revision:-unknown} is marked bad" ;;
    *) log "ROLLBACK FAILED: Coolify refused the restart (HTTP ${code:-none}); ${revision:-unknown} is still running" ;;
  esac
  exit 1
}

if [ "${VERIFY_SECONDS}" -eq 0 ]; then
  record
  log "rolled forward to ${revision:-unknown} (not verified: AUTOPULL_VERIFY_SECONDS=0)"
  exit 0
fi

deadline=$((SECONDS + VERIFY_SECONDS))
while :; do
  if rollout_is_up; then
    if ! running_digests_match; then
      log "revision ${revision:-unknown} is up but not on the digest that was pulled (${digest_problem}); rolling back"
      roll_back
    fi
    record
    log "rolled forward to ${revision:-unknown}; every watched container is up and healthy, on the pulled digest"
    exit 0
  fi
  [ "${SECONDS}" -lt "${deadline}" ] || break
  sleep "${VERIFY_INTERVAL}"
done

log "revision ${revision:-unknown} did not come up healthy within ${VERIFY_SECONDS}s; rolling back"
roll_back
