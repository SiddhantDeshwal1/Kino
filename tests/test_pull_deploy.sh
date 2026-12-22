#!/usr/bin/env bash
# ==============================================================================
# Mocked integration test suite for scripts/pull-deploy.sh
# Modeled on WikiMe's mocked pull-deploy tests (no live registry required).
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
PULL_DEPLOY_SCRIPT="${PULL_DEPLOY_SCRIPT:-${REPO_ROOT}/scripts/pull-deploy.sh}"

TEST_DIR=""

cleanup() {
  if [[ -n "$TEST_DIR" && -d "$TEST_DIR" ]]; then
    rm -rf "$TEST_DIR"
  fi
}
trap cleanup EXIT

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

pass() {
  printf 'PASS: %s\n' "$*"
}

assert_eq() {
  local label="$1" expected="$2" actual="$3"
  if [[ "$expected" != "$actual" ]]; then
    fail "${label}: expected '${expected}', got '${actual}'"
  fi
}

read_kv() {
  local file="$1" key="$2" line=""
  [[ -f "$file" ]] || return 0
  line="$(grep -E "^${key}=" "$file" | tail -n 1 || true)"
  [[ -n "$line" ]] && printf '%s' "${line#*=}"
}

create_mocks() {
  local bin_dir="$1"

  cat > "${bin_dir}/podman" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
STATE="${MOCK_STATE_DIR:?}"
printf '%s\n' "$*" >> "${STATE}/podman.log"
cmd="${1:-}"; shift || true
if [[ "$cmd" == "image" || "$cmd" == "container" ]]; then
  sub="${1:-}"; shift || true
  cmd="${cmd}_${sub}"
fi
case "$cmd" in
  pull|image_pull)
    if [[ "$(cat "${STATE}/pull_fail" 2>/dev/null || echo false)" == "true" ]]; then
      printf 'mock podman: registry unavailable\n' >&2
      exit 1
    fi
    exit 0
    ;;
  inspect|image_inspect|container_inspect)
    fmt=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -f|--format) fmt="${2:-}"; shift 2 ;;
        -f=*|--format=*) fmt="${1#*=}"; shift ;;
        *) shift ;;
      esac
    done
    if [[ "$fmt" == *"State.Running"* ]]; then
      cat "${STATE}/container_running" 2>/dev/null || echo "false"
    elif [[ "$fmt" == *"org.opencontainers.image.revision"* ]]; then
      cat "${STATE}/revision" 2>/dev/null || echo ""
    else
      cat "${STATE}/digest" 2>/dev/null || echo ""
    fi
    ;;
  *) exit 0 ;;
esac
EOF

  cat > "${bin_dir}/systemctl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
STATE="${MOCK_STATE_DIR:?}"
printf '%s\n' "$*" >> "${STATE}/systemctl.log"
if [[ "$*" == *"restart "* ]]; then
  # Record what Image= was in the quadlet at restart time
  img="$(grep -E '^Image=' "${WORKER_QUADLET:?}" | head -n 1 | cut -d= -f2-)"
  printf '%s\n' "$img" >> "${STATE}/restarted_images.log"
  printf '%s\n' "$img" > "${STATE}/active_image"
  printf 'true\n' > "${STATE}/container_running"
fi
exit 0
EOF

  cat > "${bin_dir}/curl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
STATE="${MOCK_STATE_DIR:?}"
url="${*: -1}"
active_img="$(cat "${STATE}/active_image" 2>/dev/null || echo "")"
broken_img="$(cat "${STATE}/broken_image" 2>/dev/null || echo "")"
if [[ -n "$broken_img" && "$active_img" == "$broken_img" ]]; then
  exit 22
fi
if [[ "$(cat "${STATE}/jellyfin_down" 2>/dev/null || echo false)" == "true" && "$url" == *":8096"* ]]; then
  exit 7
fi
exit 0
EOF

  chmod +x "${bin_dir}/podman" "${bin_dir}/systemctl" "${bin_dir}/curl"
}

main() {
  [[ -x "$PULL_DEPLOY_SCRIPT" ]] || fail "pull-deploy.sh not executable at $PULL_DEPLOY_SCRIPT"

  TEST_DIR="$(mktemp -d)"
  local bin_dir="${TEST_DIR}/bin"
  local state_dir="${TEST_DIR}/state"
  local releases_dir="${TEST_DIR}/releases"
  local quadlet_dir="${TEST_DIR}/quadlets"
  local worker_quadlet="${quadlet_dir}/alpha-orbit-worker.container"

  mkdir -p "$bin_dir" "$state_dir" "$releases_dir" "$quadlet_dir"
  create_mocks "$bin_dir"

  cat > "$worker_quadlet" <<'EOF'
[Unit]
Description=Alpha Orbit Worker
[Container]
ContainerName=alpha-orbit-worker
Image=ghcr.io/testowner/alpha-orbit-worker:production
EOF

  export MOCK_STATE_DIR="$state_dir"
  export RELEASES_DIR="$releases_dir"
  export QUADLET_DIR="$quadlet_dir"
  export WORKER_QUADLET="$worker_quadlet"
  export GHCR_OWNER="testowner"
  export IMAGE_TAG="production"
  export PODMAN_BIN="${bin_dir}/podman"
  export SYSTEMCTL_BIN="${bin_dir}/systemctl"
  export CURL_BIN="${bin_dir}/curl"
  export HEALTH_RETRIES=2
  export HEALTH_DELAY_SECONDS=0

  local d1="ghcr.io/testowner/alpha-orbit-worker@sha256:1111111111111111111111111111111111111111111111111111111111111111"
  local r1="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  local d2="ghcr.io/testowner/alpha-orbit-worker@sha256:2222222222222222222222222222222222222222222222222222222222222222"
  local r2="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
  local d_bad="ghcr.io/testowner/alpha-orbit-worker@sha256:3333333333333333333333333333333333333333333333333333333333333333"
  local r_bad="cccccccccccccccccccccccccccccccccccccccc"
  local d3="ghcr.io/testowner/alpha-orbit-worker@sha256:4444444444444444444444444444444444444444444444444444444444444444"
  local r3="dddddddddddddddddddddddddddddddddddddddd"

  # Scenario 1: Initial deploy pins immutable digest in worker Quadlet
  printf '%s\n' "$d1" > "${state_dir}/digest"
  printf '%s\n' "$r1" > "${state_dir}/revision"
  printf 'false\n' > "${state_dir}/container_running"
  "$PULL_DEPLOY_SCRIPT"
  assert_eq "S1 current digest" "$d1" "$(read_kv "${releases_dir}/current" IMAGE_DIGEST)"
  assert_eq "S1 quadlet Image=" "$d1" "$(read_kv "$worker_quadlet" Image)"
  assert_eq "S1 restarts" "1" "$(wc -l < "${state_dir}/restarted_images.log" | tr -d ' ')"
  pass "Scenario 1: initial deploy pins immutable @sha256 digest and restarts worker"

  # Scenario 2: No-op poll when digest unchanged and container running
  "$PULL_DEPLOY_SCRIPT"
  assert_eq "S2 restarts unchanged" "1" "$(wc -l < "${state_dir}/restarted_images.log" | tr -d ' ')"
  pass "Scenario 2: no-op poll skips restart when digest matches and container runs"

  # Scenario 3: Transient GHCR outage leaves running container untouched
  printf 'true\n' > "${state_dir}/pull_fail"
  "$PULL_DEPLOY_SCRIPT"
  assert_eq "S3 restarts unchanged" "1" "$(wc -l < "${state_dir}/restarted_images.log" | tr -d ' ')"
  assert_eq "S3 current unchanged" "$d1" "$(read_kv "${releases_dir}/current" IMAGE_DIGEST)"
  printf 'false\n' > "${state_dir}/pull_fail"
  pass "Scenario 3: transient GHCR outage exits cleanly and leaves running release untouched"

  # Scenario 4: Missing/invalid revision label refuses deployment
  printf '%s\n' "$d2" > "${state_dir}/digest"
  printf 'not-a-sha\n' > "${state_dir}/revision"
  if "$PULL_DEPLOY_SCRIPT" 2>/dev/null; then
    fail "S4 should have rejected invalid revision label"
  fi
  assert_eq "S4 restarts unchanged" "1" "$(wc -l < "${state_dir}/restarted_images.log" | tr -d ' ')"
  pass "Scenario 4: invalid org.opencontainers.image.revision label refuses deployment"

  # Scenario 5: Valid new digest updates current, saves previous, restarts ONLY worker
  printf '%s\n' "$d2" > "${state_dir}/digest"
  printf '%s\n' "$r2" > "${state_dir}/revision"
  "$PULL_DEPLOY_SCRIPT"
  assert_eq "S5 current digest" "$d2" "$(read_kv "${releases_dir}/current" IMAGE_DIGEST)"
  assert_eq "S5 previous digest" "$d1" "$(read_kv "${releases_dir}/previous" IMAGE_DIGEST)"
  assert_eq "S5 quadlet Image=" "$d2" "$(read_kv "$worker_quadlet" Image)"
  assert_eq "S5 restarts" "2" "$(wc -l < "${state_dir}/restarted_images.log" | tr -d ' ')"
  pass "Scenario 5: updated digest saves previous and activates new release"

  # Scenario 6: Broken release rolls back to previous, records failed, and is NOT retried
  printf '%s\n' "$d_bad" > "${state_dir}/digest"
  printf '%s\n' "$r_bad" > "${state_dir}/revision"
  printf '%s\n' "$d_bad" > "${state_dir}/broken_image"
  if "$PULL_DEPLOY_SCRIPT" 2>/dev/null; then
    fail "S6 broken release should exit non-zero after rollback"
  fi
  assert_eq "S6 rolled back current" "$d2" "$(read_kv "${releases_dir}/current" IMAGE_DIGEST)"
  assert_eq "S6 rolled back quadlet" "$d2" "$(read_kv "$worker_quadlet" Image)"
  assert_eq "S6 recorded failed digest" "$d_bad" "$(read_kv "${releases_dir}/failed" IMAGE_DIGEST)"
  assert_eq "S6 restarts (bad + rollback)" "4" "$(wc -l < "${state_dir}/restarted_images.log" | tr -d ' ')"

  # Repeat poll with same failed digest -> MUST NOT retry
  "$PULL_DEPLOY_SCRIPT"
  assert_eq "S6b failed release not retried" "4" "$(wc -l < "${state_dir}/restarted_images.log" | tr -d ' ')"
  pass "Scenario 6: broken release rolls back to previous and blocks retry loops"

  # Scenario 7: Newer valid revision clears failed record and activates cleanly
  printf '%s\n' "$d3" > "${state_dir}/digest"
  printf '%s\n' "$r3" > "${state_dir}/revision"
  rm -f "${state_dir}/broken_image"
  "$PULL_DEPLOY_SCRIPT"
  assert_eq "S7 current digest" "$d3" "$(read_kv "${releases_dir}/current" IMAGE_DIGEST)"
  assert_eq "S7 previous digest" "$d2" "$(read_kv "${releases_dir}/previous" IMAGE_DIGEST)"
  [[ ! -f "${releases_dir}/failed" ]] || fail "S7 failed record should be cleared after healthy deploy"
  pass "Scenario 7: newer revision clears failed record and deploys cleanly"

  # Scenario 8: Held flock exits cleanly without overlapping deploy
  (
    exec 9>"${releases_dir}/pull.lock"
    flock -x 9
    printf '%s\n' "$d1" > "${state_dir}/digest"
    printf '%s\n' "$r1" > "${state_dir}/revision"
    "$PULL_DEPLOY_SCRIPT"
  )
  assert_eq "S8 lock prevented deploy" "$d3" "$(read_kv "${releases_dir}/current" IMAGE_DIGEST)"
  pass "Scenario 8: non-blocking flock prevents overlapping deploys"

  # Scenario 9: Verify pull-deploy never restarts tailscaled, jellyfin, seerr, or Caddy
  if grep -qE 'tailscale|caddy|jellyfin|seerr' "${state_dir}/systemctl.log"; then
    fail "S9 pull-deploy must never restart shared host or other app services"
  fi
  pass "Scenario 9: pull-deploy touches only alpha-orbit-worker.service (never tailscaled/Caddy/other apps)"
}

main "$@"
