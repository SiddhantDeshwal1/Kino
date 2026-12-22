# Alpha Orbit — System Architecture & Design Specification

Alpha Orbit is a lean, rootless Podman Quadlet media streaming system built for Oracle Cloud Infrastructure (OCI) ARM64 (`aarch64`) hosts running Oracle Linux 9. Users discover and request movies or series with explicit quality profiles, stream imported media through Jellyfin, and download titles for offline playback inside Streamyfin (iOS/Android)—all over a private shared host Tailscale mesh with zero public media ports.

- **Shared Host Infrastructure**: [HOST_TAILSCALE_INFRA.md](HOST_TAILSCALE_INFRA.md)
- **OCI ARM64 Deployment Guide**: [OCI_DEPLOYMENT.md](OCI_DEPLOYMENT.md)
- **Operations, Cutover & Rollback Runbook**: [RUNBOOK.md](RUNBOOK.md)
- **Credentials & Environment Reference**: [CREDENTIALS.md](CREDENTIALS.md)

---

## 1. End-to-End Architecture

```mermaid
flowchart LR
    Phone["Phone / Laptop on Tailnet\n(Streamyfin / Browser)"] --> TS["Host tailscaled + Tailscale Serve"]
    TS -->|HTTPS 8443| J["127.0.0.1:8096\nJellyfin"]
    TS -->|HTTPS 8444| S["127.0.0.1:5055\nSeerr (trustProxy=true)"]
    TS -->|HTTPS 8445| I["127.0.0.1:2283\nFuture Immich"]
    Internet -->|HTTPS 443| C["Existing Caddy → WikiMe"]

    S -->|Podman DNS| R["Radarr (7878)"]
    S -->|Podman DNS| So["Sonarr (8989)"]
    R --> P["Prowlarr (9696)"]
    So --> P
    R --> Q["qBittorrent\n(Gluetun VPN netns)"]
    So --> Q
    Q --> DL["/data/downloads/complete"]
    DL --> W["orbit-worker\n(Python stdlib + SQLite + ffprobe)"]
    W -->|DownloadedMoviesScan\nimportMode=Copy| R
    W -->|DownloadedEpisodesScan\nimportMode=Copy| So
    R --> MM["/data/media/movies"]
    So --> MS["/data/media/series"]
    MM -->|:ro| J
    MS -->|:ro| J
    J -->|Stream or offline download| Phone
```

### Design Principles
- **Single Runtime Control Plane**: Rootless Podman Quadlets compiled by `systemd --user`. No Compose overlays, custom web dashboards, or polling shell supervisors.
- **Host vs. App Networking Separation**: One system `tailscaled.service` serves all private host apps via Tailscale Serve (`8443–8499`). Orbit deploys no Tailscale sidecar, stores no Tailscale credentials, and never restarts or reconfigures `tailscaled` or Caddy (`:443`).
- **Fault Isolation**: Only qBittorrent shares Gluetun's VPN network namespace and firewall kill-switch. A VPN failure stops torrenting without taking Jellyfin, Seerr, Radarr, Sonarr, Prowlarr, or host Tailscale offline.
- **Fail-Closed Automation**: `orbit-worker` never publishes media if `ffprobe` is unavailable and never deletes media if Jellyfin user/session data or Arr path mappings cannot be verified.
- **Immutable Releases**: Third-party containers pin tested ARM64 `@sha256:` digests; `orbit-worker` auto-deploys via 5-minute GHCR digest polling with automatic rollback on failed health checks.

---

## 2. Network & Process Boundaries

### Host Access Layer (Shared Infrastructure)
| Service | Host Loopback Backend | Tailscale Serve HTTPS Port | Exposure |
| --- | --- | ---: | --- |
| WikiMe (separate app) | Existing Caddy | `443` (Caddy) | Public Internet |
| Jellyfin | `127.0.0.1:8096` | `8443` | Private tailnet (`group:media-users`) |
| Seerr | `127.0.0.1:5055` | `8444` | Private tailnet (`group:media-users`) |
| Future Immich | `127.0.0.1:2283` | `8445` | Private tailnet (`group:immich-users`) |
| Future private services | `127.0.0.1:<port>` | `8446–8499` | Private tailnet |

Clients connect via `https://<host-magicdns-name>.<tailnet>.ts.net:<serve-port>` (obtained dynamically from `tailscale status --json`, never hard-coded). Seerr sets `trustProxy: true` so Express trusts `X-Forwarded-Proto: https` from Tailscale Serve and issues persistent session cookies for web and Streamyfin Quick Connect logins.

### Internal Container Bridges
1. **`alpha_prod_default` (`10.89.0.0/24`)**: Connects `alpha-prod-jellyfin`, `alpha-prod-seerr`, `alpha-prod-radarr`, `alpha-prod-sonarr`, and `alpha-orbit-worker`. Internal API calls use Podman DNS aliases (`http://alpha-prod-jellyfin:8096`, `http://alpha-prod-seerr:5055`, `http://alpha-prod-radarr:7878`, `http://alpha-prod-sonarr:8989`) and never traverse Tailscale Serve.
2. **`alpha_prod_internal` (`172.31.0.0/24`)**: Connects `alpha-prod-gluetun` (aliases: `alpha-prod-gluetun`, `alpha-prod-qbittorrent`), `alpha-prod-radarr`, `alpha-prod-sonarr`, `alpha-prod-prowlarr`, `alpha-orbit-worker`, and optional `alpha-prod-flaresolverr`.
3. **Gluetun VPN Namespace**: `alpha-prod-qbittorrent` uses `Network=alpha-prod-gluetun.container` (`BindsTo=alpha-prod-gluetun.service`), routing all torrent egress through WireGuard with `FIREWALL=on`, `FIREWALL_OUTBOUND_SUBNETS=172.31.0.0/24`, and `FIREWALL_INPUT_PORTS=8080`. On Oracle Linux 9 SELinux Enforcing hosts, Gluetun sets `SecurityLabelDisable=true` so rootless `/dev/net/tun` and WireGuard UAPI socket access succeed.
4. **qBittorrent Subnet Access**: qBittorrent's WebUI whitelists `172.31.0.0/24` (`AuthSubnetWhitelistEnabled=true`), and `orbit-worker` sends `Origin`/`Referer` headers to satisfy `CSRFProtection=true`.
5. **Admin Ports**: Radarr (`127.0.0.1:7878`), Sonarr (`127.0.0.1:8989`), Prowlarr (`127.0.0.1:9696`), qBittorrent (`127.0.0.1:8081`), and `orbit-worker` (`127.0.0.1:8099`) bind strictly to host loopback and are never exposed to the tailnet or public NIC.

---

## 3. Storage Layout & Rootless Permissions

```text
/opt/alpha-orbit/data/   (or /data/ — configured via ORBIT_DATA_DIR)
├── appdata/
│   ├── jellyfin/        -> /config (Jellyfin)
│   ├── seerr/           -> /app/config (Seerr)
│   ├── radarr/          -> /config (Radarr)
│   ├── sonarr/          -> /config (Sonarr)
│   ├── prowlarr/        -> /config (Prowlarr)
│   ├── qbittorrent/     -> /config (qBittorrent)
│   ├── gluetun/         -> /gluetun (Gluetun)
│   └── orbit-worker/    -> /config (orbit-worker SQLite state + retention report)
│       └── releases/    -> Host-owned pull-deploy release records (current, previous, failed)
├── downloads/
│   ├── incomplete/
│   ├── complete/{movies,series}/
│   └── invalid/         -> Quarantined releases rejected by orbit-worker
├── media/
│   ├── movies/          -> Radarr write, Jellyfin :ro, worker retention
│   └── series/          -> Sonarr write, Jellyfin :ro, worker retention
└── backups/             -> Timestamped inventory & config archives
```

- **Canonical Container Paths**: qBittorrent, Radarr, Sonarr, and `orbit-worker` all see `/data/downloads/...` and `/data/media/...` identically—eliminating remote path mappings.
- **Least-Privilege Mounts**:
  - Jellyfin mounts `/data/media` **read-only** (`:ro,Z`) and mounts no web overrides.
  - Radarr/Sonarr mount `/data/downloads` read-only (`:ro,z`) and write only their own library root (`/data/media/movies` or `/data/media/series`).
  - `orbit-worker` mounts only `/config` (`appdata/orbit-worker`), `/data/downloads`, and `/data/media`—never other applications' `appdata/` or `backups/`.
- **Rootless UID Harmonization**: `quadlets/install-quadlets.sh` runs `podman unshare chown -R 1000:1000` on `appdata/orbit-worker`, `downloads`, and `media` (matching container UID `1000` used by `orbit-worker`, Radarr, Sonarr, and qBittorrent) while keeping `appdata/orbit-worker/releases` owned by host UID `0` (mapped to the host user) so `scripts/pull-deploy.sh` can atomically update release records.

---

## 4. Request Profiles & Client Experience

### Quality Profiles (Radarr & Sonarr Native)
Managed via [scripts/configure-profiles.py](../scripts/configure-profiles.py) without hard-coded profile IDs:
- **`Medium`**: bounded 720p (`upgradeAllowed=false`)
- **`High`**: bounded 1080p (`upgradeAllowed=false`, default for one-tap requests)
- **`Ultra 4K HDR`**: bounded 2160p (`upgradeAllowed=false`)
- Custom Dolby/HDR/language profiles are defined natively via Radarr/Sonarr Custom Formats with automatic upgrades disabled (one stored copy per title).
- Arr **Completed Download Handling** is disabled (`enableCompletedDownloadHandling=false`) so all imports pass through `orbit-worker`.

### Mobile & Desktop Clients
- **Mobile (iOS / Android — Streamyfin)**: Single all-in-one client connecting to Jellyfin (`:8443`) for streaming and in-app offline downloads, plus Seerr (`:8444`, pre-configured via `Jellyfin.Plugin.Streamyfin.xml` and authenticated automatically via Jellyfin Quick Connect) for searching and requesting titles.
- **Desktop / Advanced Profile Selection**: Seerr web UI (`:8444`) provides full discovery and per-request **Advanced** quality profile selection; Jellyfin Web (`:8443`) or Jellyfin Media Player provides desktop playback.

---

## 5. `orbit-worker` Design

Headless ARM64 Python 3.12 container (`python:3.12-alpine` + `ffmpeg`/`ffprobe`, zero external Python packages, non-root `1000:1000`). Exposes only a minimal stdlib `/healthz` & `/readyz` JSON endpoint on `127.0.0.1:8099`.

### SQLite State Schema (`/config/state.sqlite`, WAL mode)
- **`jobs`**: Unique `torrent_hash`, `media_type`, `category`, `request_id`, `release_path`, `state` (`detected`, `validating`, `validated`, `importing`, `imported`, `failed`), `size_signature`, `stable_polls`, `attempt_count`, `next_retry_at`, `arr_command_id`, `arr_item_id`, `imported_files_json`, `invalid_path`, `last_error`.
- **`events`**: Monotonic `id`, `event_type` (`no_release`, `download_stalled`, `validation_failed`, `import_failed`, `imported`, `retention_deleted`), `requester_id`, `media_id`, `media_type`, `request_id`, `timestamp`, `reason`, `details_json` (enables adding outbound notifications later without rebuilding history).
- **`media_retention`**: Per-file tracking (`file_path`, `media_type`, `arr_item_id`, `arr_file_id`, `series_id`, `title`, `imported_at`, `last_activity_at`, `enrolled`, `deleted_at`). Pre-existing media not in this table is excluded from automatic deletion unless explicitly enrolled via `python3 -m orbit_worker enroll-media`.
- **`request_tracking`**: Tracks approved Seerr requests across the 6-hour no-result search window.
- **`worker_meta`**: Checkpoints (`last_poll_at`, `last_retention_run_at`, `last_reconcile_at`, stall cooldown timestamps).

### Core Pipelines
1. **Download Validation & Idempotent Import** (`importer.py`, `validator.py`):
   - Polls qBittorrent every 60s for completed torrents in configured categories (`movies,radarr` / `series,tv-sonarr`).
   - Requires file-size snapshot stability across 2 consecutive polls before validating.
   - Zero-remux validation: rejects symlinks, executable/script extensions, executable permission bits, zero/undersized video files (`< MIN_VIDEO_BYTES`), disguised ELF/MZ/shebang headers, unsupported extensions, and files `ffprobe` cannot parse with at least one video stream. Ignores harmless metadata (`.nfo`, `.txt`, images) and preserves subtitle sidecars (`.srt`, `.vtt`, `.ass`, `.ssa`, `.sub`, `.idx`).
   - Invalid releases are moved to `/data/downloads/invalid/` and marked `failed`. If `ffprobe` is unavailable, the worker fails closed without publishing.
   - Valid releases trigger Radarr `DownloadedMoviesScan` or Sonarr `DownloadedEpisodesScan` with `importMode: Copy` and `downloadClientId`. Import is marked `imported` only after the command completes **and** Arr history + item API confirm the file(s) exist (supporting movies, episodes, and season packs). Each imported movie/episode is individually enrolled in `media_retention`, and only then is `QBIT_POST_IMPORT_POLICY` applied.
   - On startup, `reconcile_on_startup()` inspects in-flight `validating`/`importing` jobs against Arr history/commands before retrying, guaranteeing exact-once import across restarts. Transient Arr failures retry with bounded exponential backoff.
2. **6-Hour No-Result Request Expiry & Stall Reporting** (`expiry.py`):
   - Approved Seerr requests with no active download and no imported file after `NO_RESULT_HOURS` (default `6`) are cancelled in Seerr, their pending Arr entry is removed (verified live `hasFile=false` / `episodeFileCount=0`), and a `no_release` event is recorded.
   - Active downloads never expire at 6 hours; stalled downloads (`stalledDL`/`metaDL` with 0 speed beyond `STALL_THRESHOLD_MINUTES`) emit separate `download_stalled` events.
3. **Daily 5-Day Inactivity Retention** (`retention.py`):
   - Queries Jellyfin `/Users`, `/Sessions`, and `/Users/{id}/Items` using `Authorization: MediaBrowser ... Token="..."` headers. Aborts fail-closed if Jellyfin is unreachable or any user fetch fails.
   - Updates `last_activity_at` to the latest server-reported `LastPlayedDate` across all users (offline plays reset the clock only after syncing to Jellyfin).
   - Files become eligible after 5 full 24-hour periods (`>= 432000s`) without playback, provided they are not in an active `/Sessions` stream and still match the expected Arr file path.
   - Runs in **report-only mode** (`RETENTION_DELETE_ENABLED=false`) by default, writing `/config/retention-report.json`. When enabled, deletes the eligible file and subtitle sidecars, unmonitors only that movie or episode (never the whole series), requests Jellyfin `/Library/Refresh`, and logs `retention_deleted`.

---

## 6. CI/CD & Host Auto-Deployment

- **GitHub Actions** ([.github/workflows/ci-cd.yml](../.github/workflows/ci-cd.yml)): Runs ShellCheck, Bash syntax, Python compile + Ruff lint, `orbit-worker` unit/HTTP integration tests, host Tailscale Serve reconciler tests, mocked `pull-deploy.sh` tests, and Quadlet template + `quadlet -dryrun` verification. On push to `main`, builds and publishes native `linux/arm64` `ghcr.io/<owner>/alpha-orbit-worker` tagged `:production`, `:latest`, and `:sha-<commit>` with `org.opencontainers.image.revision=${{ github.sha }}`.
- **Host Poller** ([scripts/pull-deploy.sh](../scripts/pull-deploy.sh) + `alpha-orbit-pull-deploy.timer`): Runs every 5 minutes under a non-blocking `flock`, pulls `:production`, verifies the 40-hex revision label and immutable `@sha256:` digest, updates **only** `alpha-orbit-worker.container`, restarts `alpha-orbit-worker.service`, and verifies `/readyz` + Jellyfin `/health` + Seerr `/api/v1/status`. On failure, rolls back to `releases/previous` and suppresses retries via `releases/failed` until a newer revision is published.

---

## 7. Retired Legacy Components

Removed in the lean redesign to eliminate overlapping control planes, excess RAM/CPU usage, and fragile overrides:
- Custom Node.js Cockpit Dashboard (`dashboard/`, port `3010`)
- Docker/Podman Compose manifests (`compose.yaml`, `compose.sandbox.yaml`)
- Jellyfin Web UI JavaScript/HTML overrides (`jellyfin/index.html`, `jellyfin/custom-*.js`)
- Orbit Tailscale sidecar container (`alpha-prod-tailscale`)
- Sandbox polling supervisor (`sandbox_supervisor.sh`), full-remux Gatekeeper (`gatekeeper.sh`), ClamAV (`alpha-prod-clamav`), VPN switcher (`vpn_switcher.py`), self-hosted `ntfy`, and Git-sync deployment script (`sync-host.sh`)
- Routine FlareSolverr deployment (kept only as an opt-in template under `quadlets/optional/` if a required indexer fails without it)
