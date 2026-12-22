# Alpha Orbit — Lean System Architecture

This document summarizes the target Alpha Orbit architecture on Oracle Cloud ARM64 (`aarch64`) using rootless Podman Quadlets and shared host system Tailscale.

- **Shared Host Infrastructure**: [HOST_TAILSCALE_INFRA.md](HOST_TAILSCALE_INFRA.md)
- **Operations, Cutover & Maintenance**: [RUNBOOK.md](RUNBOOK.md)

---

## 1. Network & Process Topology

```mermaid
flowchart LR
    Phone["Phone on tailnet"] --> TS["Host tailscaled + Tailscale Serve"]
    TS -->|HTTPS 8443| J["127.0.0.1:8096 Jellyfin"]
    TS -->|HTTPS 8444| S["127.0.0.1:5055 Seerr"]
    TS -->|HTTPS 8445| I["127.0.0.1:2283 future Immich"]
    Internet -->|HTTPS 443| C["Existing Caddy → WikiMe"]

    S -->|Podman DNS| R["Radarr (7878)"]
    S -->|Podman DNS| So["Sonarr (8989)"]
    R --> P["Prowlarr (9696)"]
    So --> P
    R --> Q["qBittorrent (Gluetun VPN netns)"]
    So --> Q
    Q --> DL["/data/downloads/complete"]
    DL --> W["orbit-worker (validation + SQLite)"]
    W -->|DownloadedMoviesScan / DownloadedEpisodesScan| R
    W -->|DownloadedEpisodesScan| So
    R --> M["/data/media/movies"]
    So --> M2["/data/media/series"]
    M --> J
    M2 --> J
```

### Boundaries
1. **Shared Host Tailscale (`tailscaled.service`)**: Single host tailnet identity serving private HTTPS over ports `8443` (Jellyfin), `8444` (Seerr), `8445` (reserved for Immich), and `8446–8499` (future private apps). Public port `443` remains exclusively on Caddy for WikiMe.
2. **Orbit Private Bridges**:
   - `alpha_prod_default` (`10.89.0.0/24`): Jellyfin, Seerr, Radarr, Sonarr, `orbit-worker`.
   - `alpha_prod_internal` (`172.31.0.0/24`): Gluetun (with qBittorrent in its network namespace), Radarr, Sonarr, Prowlarr, `orbit-worker`, optional FlareSolverr.
3. **VPN Isolation**: Only qBittorrent shares Gluetun's VPN network namespace and firewall kill-switch. A Gluetun outage stops torrent traffic without affecting Jellyfin, Seerr, host Tailscale, or the Arr APIs.
4. **Loopback-Only Publishing**: Every container port binds strictly to `127.0.0.1`. Internal container-to-container requests use Podman DNS aliases and never route through Tailscale Serve.

---

## 2. Storage Layout

```text
/data/
  appdata/{jellyfin,seerr,radarr,sonarr,prowlarr,qbittorrent,gluetun,orbit-worker}/
  downloads/{incomplete,complete/{movies,series},invalid}/
  media/{movies,series}/
  backups/
```

- Jellyfin mounts `/data/media` **read-only**.
- qBittorrent writes `/data/downloads`.
- Radarr and Sonarr read `/data/downloads` (`:ro`) and write their respective `/data/media/{movies,series}` roots.
- `orbit-worker` mounts `/config` (`appdata/orbit-worker`), `/data/downloads`, and `/data/media` only.

---

## 3. `orbit-worker` State Machine

1. **Download Validation & Import**: Polls qBittorrent every 60s, waits for 2 stable file-size snapshots, validates files without remuxing (rejects symlinks, executable extensions/bits, undersized files, unsupported extensions, and non-video/unparseable files via `ffprobe`), moves invalid releases to `/data/downloads/invalid`, submits `DownloadedMoviesScan`/`DownloadedEpisodesScan` (`importMode: Copy`), confirms file acquisition in Arr before applying the qBittorrent removal policy, and reconciles in-flight jobs on startup.
2. **6-Hour Request Expiry**: Tracks approved Seerr requests; cancels the Seerr request and removes the pending Arr entry if no eligible release is found after 6 hours (never touching already-imported titles or active downloads); reports stalled downloads separately.
3. **Daily 5-Day Retention**: Tracks newly imported items from import time, updates `last_activity_at` from server-reported Jellyfin `LastPlayedDate` across all users (fail-closed), protects active `/Sessions`, verifies Arr path mappings, defaults to report-only mode (`RETENTION_DELETE_ENABLED=false`), and excludes unenrolled existing media.
4. **Immutable Digest Auto-Deployment**: `alpha-orbit-pull-deploy.timer` runs `scripts/pull-deploy.sh` every 5 minutes to pull `ghcr.io/<owner>/alpha-orbit-worker:production`, verify `org.opencontainers.image.revision` and `@sha256:` digest, update only `alpha-orbit-worker.container`, verify `/readyz` + Jellyfin + Seerr, and roll back automatically on failure without ever touching `tailscaled` or shared Serve mappings.
