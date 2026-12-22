#!/usr/bin/env bash
# Stop Alpha Orbit lean Quadlet services cleanly via systemd --user.
set -euo pipefail

UNITS=(
  alpha-orbit-pull-deploy.timer
  alpha-orbit-worker.service
  alpha-prod-sonarr.service
  alpha-prod-radarr.service
  alpha-prod-prowlarr.service
  alpha-prod-qbittorrent.service
  alpha-prod-gluetun.service
  alpha-prod-seerr.service
  alpha-prod-jellyfin.service
)

for unit in "${UNITS[@]}"; do
  systemctl --user stop "$unit" 2>/dev/null || true
done

printf 'Alpha Orbit services stopped.\n'
