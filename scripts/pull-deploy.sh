#!/usr/bin/env bash
# ==============================================================================
# Alpha Orbit: Rootless Podman Worker Pull-Deploy Script
# Modeled on WikiMe's immutable-digest pull-deploy pattern:
#   1. Acquires a non-blocking flock lock.
#   2. Pulls the published alpha-orbit-worker release tag from GHCR.
#   3. Resolves its immutable @sha256 digest and verifies org.opencontainers.image.revision.
#   4. Compares against active/failed release records under RELEASES_DIR.
#   5. Updates ONLY alpha-orbit-worker.container, reloads systemd, restarts worker,
#      and verifies worker readiness + Jellyfin + Seerr endpoints.
#   6. Rolls back to the previous working digest on failure and blocks retry loops
#      until a newer revision is published or operator clears the failed record.
# ==============================================================================

set -euo pipefail

ORBIT_DATA_DIR="${ORBIT_DATA_DIR:-/data}"
RELEASES_DIR="${RELEASES_DIR:-${ORBIT_DATA_DIR}/appdata/orbit-worker/releases}"
QUADLET_DIR="${QUADLET_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd}"
WORKER_QUADLET="${WORKER_QUADLET:-${QUADLET_DIR}/alpha-orbit-worker.container}"
WORKER_SERVICE="${WORKER_SERVICE:-alpha-orbit-worker.service}"
WORKER_CONTAINER="${WORKER_CONTAINER:-alpha-orbit-worker}"

GHCR_OWNER="${GHCR_OWNER:-siddhantdeshwal1}"
GHCR_OWNER="${GHCR_OWNER,,}"
WORKER_IMAGE_NAME="${WORKER_IMAGE_NAME:-alpha-orbit-worker}"
IMAGE_TAG="${IMAGE_TAG:-production}"

PODMAN_BIN="${PODMAN_BIN:-podman}"
SYSTEMCTL_BIN="${SYSTEMCTL_BIN:-systemctl}"
CURL_BIN="${CURL_BIN:-curl}"

WORKER_READY_URL="${WORKER_READY_URL:-http://127.0.0.1:8099/readyz}"
JELLYFIN_HEALTH_URL="${JELLYFIN_HEALTH_URL:-http://127.0.0.1:8096/health}"
SEERR_HEALTH_URL="${SEERR_HEALTH_URL:-http://127.0.0.1:5055/api/v1/status}"
HEALTH_RETRIES="${HEALTH_RETRIES:-20}"
HEALTH_DELAY_SECONDS="${HEALTH_DELAY_SECONDS:-2}"

CURRENT_FILE="${RELEASES_DIR}/current"
PREVIOUS_FILE="${RELEASES_DIR}/previous"
FAILED_FILE="${RELEASES_DIR}/failed"
LOCK_FILE="${RELEASES_DIR}/pull.lock"

if [[ -z "${XDG_RUNTIME_DIR:-}" ]]; then
  current_uid="$(id -u)"
  if [[ -d "/run/user/${current_uid}" ]]; then
    export XDG_RUNTIME_DIR="/run/user/${current_uid}"
  fi
fi

log() {
  printf '[%s] [orbit-pull-deploy] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"
}

err() {
  printf '[%s] [orbit-pull-deploy] ERROR: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >&2
}

read_record_key() {
  local file="$1"
  local key="$2"
  local line=""
  [[ -f "$file" ]] || return 0
  line="$(grep -E "^${key}=" "$file" | tail -n 1 || true)"
  if [[ -n "$line" ]]; then
    printf '%s' "${line#*=}"
  fi
}

write_record() {
  local file="$1"
  local digest="$2"
  local revision="$3"
  local tmp_file
  mkdir -p "$(dirname "$file")"
  tmp_file="$(mktemp "$(dirname "$file")/.rec.XXXXXX")"
  {
    printf 'IMAGE_DIGEST=%s\n' "$digest"
    printf 'REVISION=%s\n' "$revision"
    printf 'UPDATED_AT=%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  } >"$tmp_file"
  mv -f "$tmp_file" "$file"
}

resolve_image_digest() {
  local repo="$1"
  local tag_ref="$2"
  local digest_ref=""
  local line=""

  while IFS= read -r line; do
    if [[ "$line" == "${repo}@sha256:"* ]] && [[ "$line" =~ ^[^[:space:]]+@sha256:[a-fA-F0-9]{64}$ ]]; then
      digest_ref="$line"
      break
    fi
  done < <("$PODMAN_BIN" image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$tag_ref" 2>/dev/null || true)

  if [[ -z "$digest_ref" ]]; then
    digest_ref="$("$PODMAN_BIN" image inspect --format '{{index .RepoDigests 0}}' "$tag_ref" 2>/dev/null || true)"
  fi

  if [[ ! "$digest_ref" =~ ^[^[:space:]]+@sha256:[a-fA-F0-9]{64}$ ]]; then
    err "Failed to resolve immutable @sha256 digest for '${tag_ref}' (got: '${digest_ref:-empty}')."
    return 1
  fi

  printf '%s' "$digest_ref"
}

container_is_running() {
  local cname="$1"
  local running
  running="$("$PODMAN_BIN" inspect -f '{{.State.Running}}' "$cname" 2>/dev/null || echo "false")"
  [[ "$running" == "true" ]]
}

update_worker_quadlet_image() {
  local quadlet_file="$1"
  local new_image="$2"
  local tmp_file
  [[ -f "$quadlet_file" ]] || {
    err "Worker Quadlet not found: $quadlet_file"
    return 1
  }
  tmp_file="$(mktemp "$(dirname "$quadlet_file")/.quadlet.XXXXXX")"
  awk -v img="$new_image" '
    BEGIN { replaced = 0 }
    /^Image=/ {
      print "Image=" img
      replaced = 1
      next
    }
    { print }
    END {
      if (replaced == 0) {
        exit 2
      }
    }
  ' "$quadlet_file" >"$tmp_file" || {
    rm -f "$tmp_file"
    err "Failed to update Image= directive in $quadlet_file"
    return 1
  }
  chmod 644 "$tmp_file"
  mv -f "$tmp_file" "$quadlet_file"
}

check_endpoint() {
  local label="$1"
  local url="$2"
  local attempt
  for ((attempt = 1; attempt <= HEALTH_RETRIES; attempt++)); do
    if "$CURL_BIN" --noproxy '*' --silent --fail --max-time 4 --output /dev/null "$url"; then
      return 0
    fi
    sleep "$HEALTH_DELAY_SECONDS"
  done
  err "Health check failed for ${label}: ${url}"
  return 1
}

verify_stack_health() {
  check_endpoint "orbit-worker" "$WORKER_READY_URL" || return 1
  check_endpoint "jellyfin" "$JELLYFIN_HEALTH_URL" || return 1
  check_endpoint "seerr" "$SEERR_HEALTH_URL" || return 1
  return 0
}

activate_worker_image() {
  local image_ref="$1"
  update_worker_quadlet_image "$WORKER_QUADLET" "$image_ref" || return 1
  "$SYSTEMCTL_BIN" --user daemon-reload || return 1
  "$SYSTEMCTL_BIN" --user restart "$WORKER_SERVICE" || return 1
  verify_stack_health || return 1
}

main() {
  mkdir -p "$RELEASES_DIR"

  # Step 1: Acquire non-blocking exclusive lock
  exec 8>"$LOCK_FILE"
  if ! flock -n 8; then
    log "Another pull-deploy check is already running (lock held on $LOCK_FILE); exiting cleanly."
    exit 0
  fi

  local repo tag_ref new_digest new_revision
  local cur_digest cur_revision failed_digest failed_revision

  repo="ghcr.io/${GHCR_OWNER}/${WORKER_IMAGE_NAME}"
  tag_ref="${repo}:${IMAGE_TAG}"

  # Step 2: Pull published worker tag (transient registry failure leaves running services untouched)
  log "Checking ${tag_ref}..."
  if ! "$PODMAN_BIN" pull --quiet "$tag_ref" >/dev/null 2>&1; then
    log "Registry pull failed for ${tag_ref}; leaving running containers untouched."
    exit 0
  fi

  # Step 3: Verify org.opencontainers.image.revision label & immutable @sha256 digest
  new_revision="$("$PODMAN_BIN" image inspect --format '{{index .Labels "org.opencontainers.image.revision"}}' "$tag_ref" 2>/dev/null || true)"
  if [[ ! "$new_revision" =~ ^[a-fA-F0-9]{40}$ ]]; then
    err "Refusing deployment: '${tag_ref}' lacks a valid 40-hex org.opencontainers.image.revision label (got: '${new_revision:-empty}')."
    exit 1
  fi
  new_digest="$(resolve_image_digest "$repo" "$tag_ref")"

  cur_digest="$(read_record_key "$CURRENT_FILE" "IMAGE_DIGEST")"
  cur_revision="$(read_record_key "$CURRENT_FILE" "REVISION")"
  failed_digest="$(read_record_key "$FAILED_FILE" "IMAGE_DIGEST")"
  failed_revision="$(read_record_key "$FAILED_FILE" "REVISION")"

  # Step 4: Never retry a previously failed release without a newer revision
  if [[ -n "$failed_digest" && "$new_digest" == "$failed_digest" ]] \
    || [[ -n "$failed_revision" && "$new_revision" == "$failed_revision" ]]; then
    log "Release ${new_revision:0:12} (${new_digest}) previously failed; waiting for a newer revision or operator action."
    exit 0
  fi

  # Step 5: Skip if digest is already active and worker is running
  if [[ -n "$cur_digest" && "$new_digest" == "$cur_digest" ]] && container_is_running "$WORKER_CONTAINER"; then
    log "No digest change (${cur_digest}) and ${WORKER_CONTAINER} is running; skipping deploy."
    exit 0
  fi

  # Step 6: Save current working release to previous, update ONLY worker Quadlet, restart & verify
  if [[ -n "$cur_digest" && "$cur_digest" != "$new_digest" ]]; then
    write_record "$PREVIOUS_FILE" "$cur_digest" "${cur_revision:-unknown}"
  fi

  log "Activating ${WORKER_CONTAINER} -> ${new_digest} (revision ${new_revision:0:12})"
  if activate_worker_image "$new_digest"; then
    write_record "$CURRENT_FILE" "$new_digest" "$new_revision"
    rm -f "$FAILED_FILE"
    log "Successfully activated ${new_digest} (revision ${new_revision:0:12})."
    exit 0
  fi

  # Step 7: Failure -> record failed release and roll back to previous working digest
  err "Activation failed for ${new_digest} (revision ${new_revision:0:12}); recording failure and rolling back."
  write_record "$FAILED_FILE" "$new_digest" "$new_revision"

  local rollback_digest rollback_revision
  rollback_digest="$(read_record_key "$PREVIOUS_FILE" "IMAGE_DIGEST")"
  rollback_revision="$(read_record_key "$PREVIOUS_FILE" "REVISION")"

  if [[ -n "$rollback_digest" ]]; then
    log "Rolling back ${WORKER_CONTAINER} -> ${rollback_digest} (revision ${rollback_revision:0:12})"
    if activate_worker_image "$rollback_digest"; then
      write_record "$CURRENT_FILE" "$rollback_digest" "${rollback_revision:-unknown}"
      log "Rollback succeeded; previous release ${rollback_digest} is active."
    else
      err "Rollback health verification failed; operator attention required."
    fi
  else
    err "No previous release recorded for rollback; operator attention required."
  fi

  exit 1
}

main "$@"
