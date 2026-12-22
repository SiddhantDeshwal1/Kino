# Alpha Orbit — Operations, Migration & Maintenance Runbook

This runbook covers **Alpha Orbit-owned** containers, storage, backups, auto-deployment, rollback, quality profiles, cutover, and future notifications.

Shared host Tailscale setup (`tailscaled.service`), private HTTPS Serve reconciliation, tailnet grants, and the host-wide port registry live separately in **[Shared Host Tailscale Infrastructure](HOST_TAILSCALE_INFRA.md)**.

---

## 1. Orbit Assigned Endpoints

Alpha Orbit binds its web backends strictly to host loopback (`127.0.0.1`). Shared host Tailscale Serve exposes Jellyfin and Seerr privately over HTTPS (`https://<host-magicdns-name>.<tailnet>.ts.net:<port>`):

| Service | Host Loopback Backend | Tailscale Serve HTTPS Port | Exposed to Tailnet Users? |
| --- | --- | ---: | --- |
| **Jellyfin** | `http://127.0.0.1:8096` | `8443` | Yes (media users) |
| **Seerr** | `http://127.0.0.1:5055` | `8444` | Yes (media users) |
| **`orbit-worker`** | `http://127.0.0.1:8099/readyz` | — | No (loopback only) |
| **Radarr** | `http://127.0.0.1:7878/ping` | — | No (loopback only) |
| **Sonarr** | `http://127.0.0.1:8989/ping` | — | No (loopback only) |
| **Prowlarr** | `http://127.0.0.1:9696/ping` | — | No (loopback only) |
| **qBittorrent** | `http://127.0.0.1:8081/` | — | No (loopback only; Gluetun netns) |

Internal container-to-container calls always use Podman DNS names (`http://alpha-prod-jellyfin:8096`, `http://alpha-prod-seerr:5055`, `http://alpha-prod-radarr:7878`, `http://alpha-prod-sonarr:8989`, `http://alpha-prod-prowlarr:9696`, `http://alpha-prod-gluetun:8080`) and never traverse Tailscale Serve.

---

## 2. Initial Setup

1. Ensure shared host `tailscaled.service` and `tailscale-serve-reconcile.service` are configured per [HOST_TAILSCALE_INFRA.md](HOST_TAILSCALE_INFRA.md), and read the actual host FQDN:
   ```bash
   tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'
   ```
2. Create Orbit's `.env` (mode `0600`) from `.env.example` — do **not** put Tailscale auth keys or state in `.env`:
   ```bash
   cp .env.example .env
   chmod 600 .env
   # Set TAILSCALE_FQDN=<actual-fqdn> (used only for JELLYFIN_PublishedServerUrl),
   # VPN settings for Gluetun, and API keys for Jellyfin/Seerr/Radarr/Sonarr/Prowlarr/qBit.
   ```
3. Render and validate Orbit Quadlets without starting services:
   ```bash
   RENDER_DIR="$(mktemp -d)"
   ./quadlets/install-quadlets.sh --render-only --env-file .env --render-dir "$RENDER_DIR"
   QUADLET_UNIT_DIRS="$RENDER_DIR/containers/systemd" /usr/libexec/podman/quadlet -dryrun -user -no-kmsg-log >/dev/null
   rm -rf "$RENDER_DIR"
   ```
4. Install Orbit Quadlets, storage directories (`/data/{appdata,downloads,media,backups}`), and enable the 5-minute `alpha-orbit-pull-deploy.timer`:
   ```bash
   ./quadlets/install-quadlets.sh
   ```
   Pass `--enable-flaresolverr` (or set `ENABLE_FLARESOLVERR=true`) **only** if testing proves a required indexer fails without FlareSolverr.
5. Link Seerr (`https://<fqdn>:8444`) to Jellyfin (`http://alpha-prod-jellyfin:8096`, external URL `https://<fqdn>:8443`), Radarr (`http://alpha-prod-radarr:7878`), and Sonarr (`http://alpha-prod-sonarr:8989`). Enable **`trustProxy: true`** and set `applicationUrl` to `https://<fqdn>:8444` in Seerr so session cookies persist behind Tailscale Serve HTTPS.
6. In Jellyfin (`https://<fqdn>:8443`) -> Dashboard -> Libraries, ensure `Movies` points to `/data/media/movies` and `Series` to `/data/media/series`. Under Dashboard -> Users, enable **Allow media downloading** for intended users so Streamyfin offline downloads work. In the Streamyfin Jellyfin plugin (`Jellyfin.Plugin.Streamyfin.xml`), set `jellyseerrServerUrl` to `https://<fqdn>:8444` so Streamyfin automatically connects to Seerr via Quick Connect.
7. Configure qBittorrent (`http://127.0.0.1:8081`):
   - Default save path: `/data/downloads/complete`
   - Incomplete downloads path: `/data/downloads/incomplete`
   - Categories: `movies` / `radarr` -> `/data/downloads/complete/movies`, `series` / `tv-sonarr` -> `/data/downloads/complete/series`
   - `AuthSubnetWhitelist` includes `172.31.0.0/24` (private `alpha_prod_internal` bridge) and `AutoRun` is disabled.

---

## 3. Service Status, Logs & Worker Inspection

```bash
# Orbit systemd user units and container status
systemctl --user list-units --all 'alpha-*' --no-pager
podman ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'

# Verify Gluetun VPN egress isolation (qBittorrent shares Gluetun's netns)
podman exec alpha-prod-qbittorrent curl -s https://ifconfig.me

# Worker logs & pull-deploy logs
journalctl --user -u alpha-orbit-worker.service -f
systemctl --user list-timers 'alpha-orbit-*'
journalctl --user -u alpha-orbit-pull-deploy.service -n 50 --no-pager

# Core media & VPN logs
journalctl --user -u alpha-prod-jellyfin.service -u alpha-prod-seerr.service -n 50 --no-pager
journalctl --user -u alpha-prod-gluetun.service -n 50 --no-pager

# Inspect latest daily retention report (report-only by default)
cat /data/appdata/orbit-worker/retention-report.json
podman exec alpha-orbit-worker python3 -m orbit_worker retention-report
```

Inspect SQLite worker state (`/data/appdata/orbit-worker/state.sqlite`):

```bash
podman exec alpha-orbit-worker python3 -c "
import sqlite3, json
c = sqlite3.connect('/config/state.sqlite')
c.row_factory = sqlite3.Row
print('JOBS:', json.dumps([dict(r) for r in c.execute('SELECT torrent_hash, torrent_name, state, attempt_count, last_error FROM jobs')], indent=2))
print('RECENT EVENTS:', json.dumps([dict(r) for r in c.execute('SELECT event_type, requester_id, media_id, reason, timestamp FROM events ORDER BY id DESC LIMIT 20')], indent=2))
"
```

---

## 4. Backup

Run the non-destructive inventory and backup script before upgrades or cutovers:

```bash
./scripts/inventory-and-backup.sh
```

Backups are written to `/data/backups/inventory-<UTC-TIMESTAMP>/` (mode `0700`) with `inventory.txt` (disk space, installed Quadlets, pinned digests, host Tailscale & Serve status, Arr/Seerr/Prowlarr/qBit inventory) plus compressed archives of all app configs.

---

## 5. Worker Auto-Deployment & Rollback

### How `alpha-orbit-pull-deploy.timer` works
- Polls GHCR every 5 minutes via [pull-deploy.sh](../scripts/pull-deploy.sh).
- Pulls `ghcr.io/<owner>/alpha-orbit-worker:production`, verifies the 40-hex `org.opencontainers.image.revision` label, and resolves the immutable `@sha256:` digest.
- Stores release records under `/data/appdata/orbit-worker/releases/{current,previous,failed}`.
- Updates **only** `~/.config/containers/systemd/alpha-orbit-worker.container`, reloads user systemd, restarts `alpha-orbit-worker.service`, and checks worker `/readyz`, Jellyfin `/health`, and Seerr `/api/v1/status`.
- **Never** alters host `tailscaled.service`, Tailscale Serve mappings, Caddy, Jellyfin/Seerr pinned versions, or other apps.

### Rollback
Automatic rollback restores `releases/previous` on failure and records `releases/failed` so a broken release is not retried until a newer revision is published. For manual rollback:

```bash
cat /data/appdata/orbit-worker/releases/previous
# Set Image= in ~/.config/containers/systemd/alpha-orbit-worker.container to the previous IMAGE_DIGEST
systemctl --user daemon-reload
systemctl --user restart alpha-orbit-worker.service
curl -fsS http://127.0.0.1:8099/readyz
```

---

## 6. Quality Profile Maintenance

Radarr and Sonarr define all resolution, HDR/Dolby, size, and language rules natively (no hard-coded profile IDs in custom code):

```bash
./scripts/configure-profiles.py --env-file .env
./scripts/configure-profiles.py --env-file .env --apply
```

- **Medium**: bounded 720p (`upgradeAllowed=false`)
- **High**: bounded 1080p (`upgradeAllowed=false`)
- **Ultra 4K HDR**: bounded 2160p (`upgradeAllowed=false`)

Add Dolby/HDR or language rules using Radarr/Sonarr Custom Formats with `Upgrades Allowed` unchecked (one stored copy per title), then sync services in Seerr.

---

## 7. Cutover & Acceptance Sequence

1. **Inventory & Backup**: Run `./scripts/inventory-and-backup.sh` to record the live sidecar identity, host Tailscale status, Quadlets, DBs, media paths, active torrents, profiles, and image digests.
2. **Host Tailscale & Serve First**: Enable `tailscaled.service` on boot and install `tailscale-serve-reconcile.service` per [HOST_TAILSCALE_INFRA.md](HOST_TAILSCALE_INFRA.md). Verify temporary Serve routes (`:8443` -> `127.0.0.1:8096`, `:8444` -> `127.0.0.1:5055`) from a second tailnet device while the old sidecar still exists.
3. **Cut Over Jellyfin & Seerr to Independent Loopback Containers**:
   - Pause new Seerr requests, wait for active downloads, and re-run `./scripts/inventory-and-backup.sh`.
   - Stop legacy units (`alpha-orbit-supervisor.service`, `alpha-orbit-git-sync.timer`, `alpha-prod-tailscale.service`, `alpha-prod-dashboard.service`, `alpha-prod-gatekeeper.service`, `alpha-prod-clamav.service`, `alpha-prod-retention.service`, `alpha-prod-ntfy.service`, `alpha-prod-vpn-switcher.service`).
   - Run `./quadlets/install-quadlets.sh` and `./scripts/configure-profiles.py --env-file .env --apply`.
   - Verify local health (`127.0.0.1:8096/health`, `127.0.0.1:5055/api/v1/status`, `127.0.0.1:8099/readyz`), private HTTPS URLs (`:8443`, `:8444`), user login, Seerr request, Jellyfin playback, and Streamyfin offline download.
   - Remove the legacy `alpha-prod-tailscale.container` unit and retire sidecar credentials after the rollback window.
4. **Worker Acceptance (Deletion Disabled)**:
   - Keep `RETENTION_DELETE_ENABLED=false` during validation.
   - Test a valid movie, single episode, season pack, invalid executable/corrupt file, 6-hour no-result expiry, worker restart reconciliation, and Gluetun VPN failure (confirming downloads block while Jellyfin, Seerr, and host Tailscale stay healthy).
   - Review `/data/appdata/orbit-worker/retention-report.json` against real Jellyfin play data before setting `RETENTION_DELETE_ENABLED=true`.
   - Enroll pre-existing media explicitly only when desired:
     ```bash
     podman exec alpha-orbit-worker python3 -m orbit_worker enroll-media \
       --file-path "/data/media/movies/Example (2024)/Example (2024).mkv" \
       --media-type movie --arr-item-id 1 --title "Example"
     ```
5. **Resilience & Boundary Checks**:
   - Test host reboot, individual app restart, `tailscaled` restart, GHCR outage, failed worker release, and rollback.
   - Confirm WikiMe remains publicly reachable on Caddy `:443` throughout.
   - Confirm a non-tailnet device cannot reach Jellyfin, Seerr, Immich, or any loopback port via the host's public IP.

---

## 8. Adding Requester Notifications Later

Outbound notifications are deferred while all structured history is persisted in `/data/appdata/orbit-worker/state.sqlite` (`events` table with `id`, `event_type`, `requester_id`, `media_id`, `media_type`, `request_id`, `timestamp`, `reason`, `details_json`). Add a dispatcher reading `events` where `id > last_notified_event_id` (stored in `worker_meta`) and resolving delivery channels via Seerr `/api/v1/user/{requester_id}` without modifying ingestion or reconstructing history.
