#!/usr/bin/env bash
# Start all Alpha Orbit lean Quadlet services via systemd --user.
set -euo pipefail

UNITS=(
  alpha_prod_default-network.service
  alpha_prod_internal-network.service
  alpha-prod-jellyfin.service
  alpha-prod-seerr.service
  alpha-prod-gluetun.service
  alpha-prod-qbittorrent.service
  alpha-prod-prowlarr.service
  alpha-prod-radarr.service
  alpha-prod-sonarr.service
  alpha-orbit-worker.service
)

for unit in "${UNITS[@]}"; do
  systemctl --user start "$unit"
done

systemctl --user start alpha-orbit-pull-deploy.timer
printf 'Alpha Orbit services started.\n'
