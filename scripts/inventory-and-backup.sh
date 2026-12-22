#!/usr/bin/env bash
# ==============================================================================
# Alpha Orbit: Migration Step 1 - Host Inventory & Application Backup
# Non-destructive: records Quadlets, image digests, Tailscale state, Arr/Seerr/
# Prowlarr/qBit settings, library roots, and disk usage; backs up app configs.
# ==============================================================================

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/alpha-orbit}"
DATA_DIR="${ORBIT_DATA_DIR:-${APP_DIR}/data}"
BACKUP_BASE="${BACKUP_BASE:-${DATA_DIR}/backups}"
TIMESTAMP="$(date -u '+%Y%m%dT%H%M%SZ')"
OUT_DIR="${BACKUP_BASE}/inventory-${TIMESTAMP}"
REPORT_FILE="${OUT_DIR}/inventory.txt"

mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"

log() {
  printf '[%s] [inventory-backup] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"
}

{
  echo "=== ALPHA ORBIT HOST INVENTORY (${TIMESTAMP}) ==="
  echo "Host: $(hostname) ($(uname -m))"
  echo "App Dir: ${APP_DIR}"
  echo "Data Dir: ${DATA_DIR}"
  echo ""

  echo "--- DISK SPACE ---"
  df -h
  echo ""

  echo "--- SYSTEMD USER UNITS ---"
  systemctl --user list-units --all --no-pager 'alpha-*' 2>/dev/null || true
  echo ""

  echo "--- INSTALLED QUADLETS ---"
  ls -la "${HOME}/.config/containers/systemd/" 2>/dev/null || true
  echo ""

  echo "--- PODMAN CONTAINERS ---"
  podman ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' 2>/dev/null || true
  echo ""

  echo "--- PODMAN IMAGE DIGESTS ---"
  podman images --digests --format 'table {{.Repository}}:{{.Tag}}\t{{.Digest}}\t{{.ID}}' 2>/dev/null || true
  echo ""

  echo "--- PODMAN NETWORKS ---"
  podman network ls 2>/dev/null || true
  echo ""

  echo "--- HOST TAILSCALE & SERVE STATE ---"
  if command -v tailscale >/dev/null 2>&1; then
    tailscale status 2>&1 || true
    echo "[serve status]"
    tailscale serve status --json 2>&1 || true
  fi
  if podman container exists alpha-prod-tailscale 2>/dev/null; then
    echo "[legacy sidecar tailscale]"
    podman exec alpha-prod-tailscale tailscale status 2>&1 || true
  fi
  echo ""

  echo "--- LIBRARY & DOWNLOAD ROOTS ---"
  for p in \
    "${DATA_DIR}/media" \
    "${DATA_DIR}/downloads" \
    "${DATA_DIR}/jellyfin/media" \
    "${DATA_DIR}/seerr/media"; do
    if [[ -d "$p" ]]; then
      echo "[dir] $p"
      find "$p" -maxdepth 3 2>/dev/null | head -n 100 || true
    fi
  done
  echo ""

  echo "--- LIVE SERVICE API INVENTORY (SANITIZED) ---"
  ENV_PATH="${APP_DIR}/.env" python3 - <<'PYEOF'
import http.cookiejar
import json
import os
import urllib.parse
import urllib.request

env = {}
env_path = os.environ.get("ENV_PATH", "")
if os.path.isfile(env_path):
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")

def get_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))

for name, port, key_name, eps in [
    ("Radarr", 7878, "RADARR_API_KEY", ["/api/v3/system/status", "/api/v3/rootfolder", "/api/v3/qualityprofile", "/api/v3/downloadclient"]),
    ("Sonarr", 8989, "SONARR_API_KEY", ["/api/v3/system/status", "/api/v3/rootfolder", "/api/v3/qualityprofile", "/api/v3/downloadclient"]),
    ("Prowlarr", 9696, "PROWLARR_API_KEY", ["/api/v1/system/status", "/api/v1/indexer"]),
    ("Seerr", 5055, "SEERR_API_KEY", ["/api/v1/status", "/api/v1/user?take=50"]),
]:
    print(f"[{name}]")
    key = env.get(key_name, "")
    for ep in eps:
        try:
            data = get_json(f"http://127.0.0.1:{port}{ep}", {"X-Api-Key": key})
            if ep.endswith("status"):
                print(f"  version={data.get('version')}")
            elif ep.endswith("rootfolder"):
                print(f"  rootfolders={[(r.get('id'), r.get('path')) for r in data]}")
            elif ep.endswith("qualityprofile"):
                print(f"  qualityprofiles={[(p.get('id'), p.get('name'), p.get('upgradeAllowed')) for p in data]}")
            elif ep.endswith("downloadclient"):
                print(f"  downloadclients={[(c.get('id'), c.get('name'), c.get('enable')) for c in data]}")
            elif ep.endswith("indexer"):
                print(f"  indexers={[(i.get('id'), i.get('name'), i.get('enable')) for i in data]}")
            elif "/user" in ep:
                users = data.get("results", []) if isinstance(data, dict) else []
                print(f"  users={[(u.get('id'), u.get('userType'), bool(u.get('jellyfinUserId'))) for u in users]}")
        except Exception as exc:
            print(f"  {ep}: unavailable ({exc})")

print("[qBittorrent]")
try:
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    form = urllib.parse.urlencode({"username": env.get("QBIT_USER", "admin"), "password": env.get("QBIT_PASS", "")}).encode()
    opener.open(urllib.request.Request("http://127.0.0.1:8081/api/v2/auth/login", data=form), timeout=5)
    cats = json.loads(opener.open("http://127.0.0.1:8081/api/v2/torrents/categories", timeout=5).read().decode())
    torrents = json.loads(opener.open("http://127.0.0.1:8081/api/v2/torrents/info", timeout=5).read().decode())
    print(f"  categories={list(cats.keys())}")
    print(f"  active_torrents={len(torrents)}")
    for t in torrents[:20]:
        print(f"    {str(t.get('hash',''))[:8]} state={t.get('state')} cat={t.get('category')} save_path={t.get('save_path')}")
except Exception as exc:
    print(f"  unavailable ({exc})")
PYEOF
} > "$REPORT_FILE"

log "Inventory written to $REPORT_FILE"

# Back up application configurations and databases (read-only tar archives)
backup_path() {
  local label="$1"
  local src="$2"
  if [[ -d "$src" ]]; then
    local archive="${OUT_DIR}/${label}.tar.gz"
    tar -czf "$archive" -C "$(dirname "$src")" "$(basename "$src")" 2>/dev/null || {
      log "WARN: partial tar warning while archiving $src (live DB files may have changed)"
    }
    chmod 600 "$archive" 2>/dev/null || true
    log "Backed up ${label} -> ${archive}"
  fi
}

# Support both legacy (/opt/alpha-orbit/sandbox/*) and new (/data/appdata/*) layouts
backup_path "quadlets-config" "${HOME}/.config/containers/systemd"
backup_path "systemd-user-units" "${HOME}/.config/systemd/user"
backup_path "jellyfin-config" "${DATA_DIR}/appdata/jellyfin"
backup_path "jellyfin-legacy-config" "${DATA_DIR}/jellyfin/config"
backup_path "seerr-config" "${DATA_DIR}/appdata/seerr"
backup_path "seerr-legacy-config" "${APP_DIR}/seerr"
backup_path "radarr-config" "${DATA_DIR}/appdata/radarr"
backup_path "radarr-legacy-config" "${APP_DIR}/sandbox/radarr"
backup_path "sonarr-config" "${DATA_DIR}/appdata/sonarr"
backup_path "sonarr-legacy-config" "${APP_DIR}/sandbox/sonarr"
backup_path "prowlarr-config" "${DATA_DIR}/appdata/prowlarr"
backup_path "prowlarr-legacy-config" "${APP_DIR}/sandbox/prowlarr"
backup_path "qbittorrent-config" "${DATA_DIR}/appdata/qbittorrent"
backup_path "qbittorrent-legacy-config" "${APP_DIR}/sandbox/qbittorrent"
backup_path "tailscale-state" "${DATA_DIR}/appdata/tailscale"
backup_path "tailscale-legacy-state" "${DATA_DIR}/tailscale"
backup_path "orbit-worker-state" "${DATA_DIR}/appdata/orbit-worker"

log "Inventory and backup complete: ${OUT_DIR}"
