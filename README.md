# Alpha Orbit — Lean Private Streaming Service

Alpha Orbit is a rootless Podman Quadlet media streaming service for ARM64 Linux hosts (Oracle Cloud Infrastructure). Users request movies and series through Seerr with explicit quality profiles, stream through Jellyfin over a **shared host Tailscale Serve** HTTPS endpoint, and download titles for offline playback in compatible Jellyfin clients such as Streamyfin.

## Architecture

```mermaid
flowchart LR
    Phone["Phone on tailnet"] --> TS["Host tailscaled + Tailscale Serve"]
    TS -->|HTTPS 8443| J["127.0.0.1:8096 Jellyfin"]
    TS -->|HTTPS 8444| S["127.0.0.1:5055 Seerr"]
    TS -->|HTTPS 8445| I["127.0.0.1:2283 future Immich"]
    Internet -->|HTTPS 443| C["Existing Caddy → WikiMe"]

    S --> Arr["Radarr / Sonarr"]
    Arr --> P["Prowlarr"]
    Arr --> Q["qBittorrent → Gluetun VPN"]
    Q --> W["orbit-worker validation"]
    W --> Arr
    Arr --> J
```

### Separation of Host vs Orbit Services

- **Shared Host Infrastructure** (managed outside Orbit, see [HOST_TAILSCALE_INFRA.md](docs/HOST_TAILSCALE_INFRA.md)):
  - System `tailscaled.service` + `tailscale-serve-reconcile.service` exposing private HTTPS ports (`8443` Jellyfin, `8444` Seerr, `8445` reserved for Immich, `8446–8499` reserved for future private apps).
  - Existing Caddy on public `:443` (WikiMe).
- **Orbit Containers** (rootless Podman Quadlets):

| Service | Network Boundary | Loopback Port | Role |
| --- | --- | --- | --- |
| **Jellyfin** | `alpha_prod_default` | `127.0.0.1:8096` | Streams `/data/media` (**read-only**) & serves offline downloads (Streamyfin) |
| **Seerr** | `alpha_prod_default` | `127.0.0.1:5055` | User-linked requests, requester identity, and quality profile selection |
| **Gluetun** | `alpha_prod_internal` | `127.0.0.1:8081` (qBit UI) | VPN gateway with firewall kill-switch and tunnel health check |
| **qBittorrent** | Gluetun netns | (via Gluetun `8081`) | BitTorrent client strictly confined to Gluetun's VPN namespace |
| **Radarr / Sonarr** | `alpha_prod_internal` + `alpha_prod_default` | `127.0.0.1:7878`, `8989` | Movie & series automation, quality profiles (`Medium`, `High`, custom) |
| **Prowlarr** | `alpha_prod_internal` | `127.0.0.1:9696` | Indexer management |
| **`orbit-worker`** | `alpha_prod_internal` + `alpha_prod_default` | `127.0.0.1:8099` | Headless Python stdlib + SQLite + FFprobe validation, Arr import confirmation, 6h request expiry, and 5-day inactivity retention |

Optional: `alpha-prod-flaresolverr` is disabled by default and rendered only if `--enable-flaresolverr` / `ENABLE_FLARESOLVERR=true` is set for an indexer that requires it.

## Storage Layout

```text
/data/
  appdata/{jellyfin,seerr,radarr,sonarr,prowlarr,qbittorrent,gluetun,orbit-worker}/
  downloads/{incomplete,complete/{movies,series},invalid}/
  media/{movies,series}/
  backups/
```

## Quick Commands

```bash
# 1. Host inventory and non-destructive backup
./scripts/inventory-and-backup.sh

# 2. Preview shared host Tailscale Serve reconciliation (dry-run)
python3 host-infra/tailscale/reconcile-serve.py --registry host-infra/tailscale/service-registry.json --dry-run

# 3. Render & validate Orbit Quadlets (dry-run)
./quadlets/install-quadlets.sh --render-only --render-dir /tmp/orbit-quadlets

# 4. Run unit, integration, Serve reconciler, and mocked pull-deploy tests
PYTHONPATH=orbit-worker python3 -m unittest discover -s orbit-worker/tests -v
python3 -m unittest discover -s tests -v
bash tests/test_pull_deploy.sh

# 5. Run containerized ARM64 shadow test (real ffprobe, deletion disabled)
./scripts/shadow-test.sh

# 6. Configure Radarr/Sonarr quality profiles (dry-run first, then --apply)
./scripts/configure-profiles.py --env-file .env
./scripts/configure-profiles.py --env-file .env --apply
```

## Documentation

- **[Shared Host Tailscale Infrastructure](docs/HOST_TAILSCALE_INFRA.md)**: system `tailscaled.service`, Serve reconciliation unit, private port registry (`8443–8499`), tailnet grants, and firewall rules.
- **[Alpha Orbit Operations & Cutover Runbook](docs/RUNBOOK.md)**: Orbit setup, logs, backups, auto-deploy, rollback, profile maintenance, cutover sequence, and adding requester notifications later.
- **[Engineering & CI Rules](rules.md)**: pre-commit checks and architectural invariants.
