#!/usr/bin/env bash
# Restart Alpha Orbit lean Quadlet services via systemd --user.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"${SCRIPT_DIR}/stop.sh"
"${SCRIPT_DIR}/start.sh"
