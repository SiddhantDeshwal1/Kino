#!/usr/bin/env bash
# Poll a complete GitHub release and activate it as one Podman deployment.
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${ORBIT_STATE_DIR:-$APP_DIR/data/deployment}"
mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/deploy.lock"
flock -n 9 || exit 0
log() { printf '[orbit-deploy] %s\n' "$*"; }
cd "$APP_DIR"
if [[ -n "$(git status --porcelain)" ]]; then
  log 'Production checkout has local changes; preserve and migrate them before deployment.'
  exit 1
fi
if ! git fetch --quiet origin main; then
  log 'GitHub unavailable; keeping the current release.'
  exit 0
fi
target="$(git rev-parse origin/main)"
current="$(git rev-parse HEAD)"
if [[ "$target" == "$current" && -f "$STATE_DIR/current-image" ]]; then exit 0; fi
if [[ -f "$STATE_DIR/failed-sha" && "$(cat "$STATE_DIR/failed-sha")" == "$target" ]]; then
  log "Revision $target failed previously; waiting for a newer revision."
  exit 0
fi
if ! git merge-base --is-ancestor "$current" "$target"; then
  log 'Upstream is not a fast-forward; refusing to overwrite production.'
  exit 1
fi
# The image must exist and identify the exact source commit before code changes.
if podman container exists alpha-prod-tailscale && ! podman exec alpha-prod-tailscale tailscale status >/dev/null 2>&1; then
  log "Tailscale needs authorization; postponing release activation."
  exit 0
fi
owner="${GHCR_OWNER:-siddhantdeshwal1}"
image="ghcr.io/${owner,,}/alpha-prod-dashboard:${target:0:7}"
if ! podman pull "$image"; then
  log "Dashboard image $image is not ready; retrying at the next poll."
  exit 0
fi
revision="$(podman image inspect --format '{{index .Labels "org.opencontainers.image.revision"}}' "$image")"
if [[ "$revision" != "$target" ]]; then
  log "Image revision does not match $target; refusing deployment."
  exit 1
fi
previous_image="$(cat "$STATE_DIR/current-image" 2>/dev/null || true)"
activate() {
  local ref="$1"
  export GHCR_DASHBOARD_IMAGE="$ref"
  "$APP_DIR/quadlets/install-quadlets.sh" --sync
  systemctl --user restart alpha-prod-tailscale.service
  for unit in alpha-prod-gluetun alpha-prod-flaresolverr alpha-orbit-supervisor; do
    systemctl --user restart "$unit.service"
  done
  for endpoint in http://127.0.0.1:3010/ http://127.0.0.1:8096/ http://127.0.0.1:5055/; do
    ok=0
    for _ in {1..30}; do
      if curl --noproxy '*' --silent --fail --max-time 4 --output /dev/null "$endpoint"; then ok=1; break; fi
      sleep 2
    done
    [[ "$ok" == 1 ]] || { log "Health check failed: $endpoint"; return 1; }
  done
  systemctl --user is-active --quiet alpha-prod-tailscale alpha-prod-dashboard alpha-prod-jellyfin alpha-prod-seerr alpha-prod-gluetun alpha-orbit-supervisor
}
log "Activating $target"
if [[ "$target" != "$current" ]]; then git merge --ff-only --quiet origin/main; fi
if activate "$image"; then
  printf '%s\n' "$image" > "$STATE_DIR/current-image"
  printf '%s\n' "$target" > "$STATE_DIR/current-sha"
  rm -f "$STATE_DIR/failed-sha"
  log "Activated $target"
else
  log "Release failed; restoring $current"
  printf '%s\n' "$target" > "$STATE_DIR/failed-sha"
  git reset --hard --quiet "$current"
  if [[ -n "$previous_image" ]] && activate "$previous_image"; then
    log "Restored $current"
  else
    log 'Rollback health check failed; operator attention required.'
  fi
  exit 1
fi
