# Credentials & Environment Reference (`CREDENTIALS.md`)

Complete reference of every secret, API key, and configuration variable used by **Alpha Orbit**.

> [!CAUTION]
> **This repository is public.** Never commit `.env`, real API keys, WireGuard private keys, passwords, or `appdata/` runtime databases. Keep `.env` local with mode `0600` (gitignored).
>
> **Tailscale credentials do NOT belong in Orbit.** Host `tailscaled.service` manages its own persistent enrollment state under `/var/lib/tailscale/tailscaled.state`. Never store `TS_AUTHKEY` in Orbit's `.env` or `appdata/`.

---

## 1. Quick Setup

```bash
cp .env.example .env
chmod 600 .env
# Populate secrets below, then install/sync Quadlets:
./quadlets/install-quadlets.sh
```

Verify no secrets are tracked before committing:

```bash
git ls-files | grep -E '\.env$|config\.xml$|state\.sqlite$' || echo "Clean"
```

---

## 2. Required Secrets & API Keys

| Variable | Required | Used By | Where to Get / How to Generate |
| --- | --- | --- | --- |
| `WARP_PRIVATE_KEY` | **Yes** (when `GLUETUN_VPN_PROVIDER=custom`) | `alpha-prod-gluetun` | WireGuard / Cloudflare WARP private key (`wgcf` or `wg genkey`). Gluetun cannot establish a tunnel without it. |
| `JELLYFIN_API_KEY` | **Yes** | `alpha-orbit-worker` | Jellyfin (`127.0.0.1:8096`) -> **Dashboard -> API Keys -> +** |
| `SEERR_API_KEY` | **Yes** | `alpha-orbit-worker` | Seerr (`127.0.0.1:5055`) -> **Settings -> General -> API Key** |
| `RADARR_API_KEY` | **Yes** | `alpha-orbit-worker`, `configure-profiles.py` | Radarr (`127.0.0.1:7878`) -> **Settings -> General -> API Key** |
| `SONARR_API_KEY` | **Yes** | `alpha-orbit-worker`, `configure-profiles.py` | Sonarr (`127.0.0.1:8989`) -> **Settings -> General -> API Key** |
| `PROWLARR_API_KEY` | Recommended | `inventory-and-backup.sh` | Prowlarr (`127.0.0.1:9696`) -> **Settings -> General -> API Key** |
| `QBIT_USER` / `QBIT_PASS` | Optional (when subnet whitelist is enabled) | `alpha-orbit-worker` | Set in qBittorrent WebUI (`127.0.0.1:8081`). When `QBIT_PASS` is empty and `172.31.0.0/24` is in qBittorrent `AuthSubnetWhitelist`, `orbit-worker` authenticates over the private bridge without password login. |

---

## 3. VPN Provider Credentials (Gluetun)

Only populate the section matching `GLUETUN_VPN_PROVIDER` (`custom` | `cloudflare` | `protonvpn` | `windscribe` | `mullvad` | `airvpn`) and `GLUETUN_VPN_TYPE` (`wireguard` | `openvpn`).

### Cloudflare WARP / Custom WireGuard (Default)

| Variable | Default / Example | Notes |
| --- | --- | --- |
| `GLUETUN_VPN_PROVIDER` | `custom` | Active Gluetun provider |
| `GLUETUN_VPN_TYPE` | `wireguard` | Tunnel protocol |
| `WARP_PRIVATE_KEY` | `<base64-wireguard-private-key>` | **Required** |
| `WARP_ADDRESS` | `172.16.0.2/32` | Assigned WireGuard interface address |
| `WARP_PUBLIC_KEY` | `bmXOC+F1FxEMF9dyiK2H5/1SUtzH0JuVo51h2wPfgyo=` | Cloudflare WARP public peer key (public constant) |
| `WARP_ENDPOINT_IP` | `162.159.192.5` | WireGuard endpoint IP |
| `WARP_ENDPOINT_PORT` | `2408` | WireGuard UDP port |

### Alternate Providers (Optional)

| Provider | Variables |
| --- | --- |
| ProtonVPN | `PROTON_USER`, `PROTON_PASS` |
| Windscribe | `WINDSCRIBE_USER`, `WINDSCRIBE_PASS` |
| Mullvad | `MULLVAD_PRIVATE_KEY`, `MULLVAD_ADDRESSES` |
| AirVPN | `AIRVPN_KEY` |

---

## 4. Non-Secret Configuration Variables

### Storage, Host Identity & Deployment

| Variable | Default | Purpose |
| --- | --- | --- |
| `ORBIT_DATA_DIR` | `/data` | Canonical host storage root containing `appdata/`, `downloads/`, `media/`, `backups/` (e.g., `/opt/alpha-orbit/data`) |
| `TZ` | `UTC` | Container timezone |
| `PUID` / `PGID` | `1000` / `1000` | Rootless container UID/GID for Arr, qBittorrent, and `orbit-worker` |
| `TAILSCALE_FQDN` | *(empty)* | Actual host MagicDNS FQDN from `tailscale status --json` (`Self.DNSName`); used to render `JELLYFIN_PublishedServerUrl=https://<fqdn>:8443` |
| `JELLYFIN_PUBLIC_URL` | *(derived)* | Optional explicit override for `JELLYFIN_PublishedServerUrl` |
| `GHCR_OWNER` | `siddhantdeshwal1` | Lowercase GitHub owner for `ghcr.io/<owner>/alpha-orbit-worker` |
| `WORKER_IMAGE_NAME` | `alpha-orbit-worker` | GHCR package name pulled by `scripts/pull-deploy.sh` |
| `IMAGE_TAG` | `production` | Release tag polled every 5 minutes by `alpha-orbit-pull-deploy.timer` |
| `ENABLE_FLARESOLVERR` | `false` | Set `true` only if a required Prowlarr indexer fails without FlareSolverr |

### `orbit-worker` Policy Controls

| Variable | Default | Purpose |
| --- | --- | --- |
| `QBIT_MOVIE_CATEGORIES` | `movies,radarr` | qBittorrent categories routed to Radarr |
| `QBIT_SERIES_CATEGORIES` | `series,tv-sonarr` | qBittorrent categories routed to Sonarr |
| `QBIT_POST_IMPORT_POLICY` | `delete_files` | Action applied **only after** Arr confirms import (`delete_files` \| `delete_torrent` \| `pause` \| `keep`) |
| `POLL_INTERVAL_SECONDS` | `60` | qBittorrent & request poll interval |
| `STABILITY_POLLS_REQUIRED` | `2` | Consecutive identical file-size snapshots required before validation |
| `MIN_VIDEO_BYTES` | `10485760` | Minimum accepted video size (10 MiB) |
| `MAX_IMPORT_ATTEMPTS` | `5` | Max Arr import retries before marking job `failed` |
| `IMPORT_BACKOFF_BASE_SECONDS` | `120` | Initial retry backoff delay |
| `IMPORT_BACKOFF_MAX_SECONDS` | `3600` | Upper bound for exponential backoff |
| `NO_RESULT_HOURS` | `6` | Window before cancelling unfulfilled approved Seerr requests |
| `STALL_THRESHOLD_MINUTES` | `30` | Minutes of zero-speed `stalledDL`/`metaDL` before recording a `download_stalled` event |
| `RETENTION_INACTIVE_DAYS` | `5` | Full 24-hour periods without server-reported Jellyfin playback |
| `RETENTION_INTERVAL_SECONDS` | `86400` | Daily retention cadence |
| `RETENTION_DELETE_ENABLED` | `false` | Report-only by default; enable only after reviewing `retention-report.json` |

---

## 5. Runtime Credential Files (Never Commit)

| Path | Contains |
| --- | --- |
| `/opt/alpha-orbit/.env` | Environment secrets (`chmod 600`) |
| `~/.config/containers/systemd/alpha-orbit-mapped.env` | Generated Gluetun VPN mapping (`chmod 600`) |
| `/var/lib/tailscale/tailscaled.state` | Shared host Tailscale node key (host infrastructure, outside Orbit) |
| `${ORBIT_DATA_DIR}/appdata/jellyfin/data/jellyfin.db` | Jellyfin users, hashes, API keys |
| `${ORBIT_DATA_DIR}/appdata/seerr/settings.json` & `db/db.sqlite3` | Seerr API key, Jellyfin/Arr integrations, users |
| `${ORBIT_DATA_DIR}/appdata/{radarr,sonarr,prowlarr}/config.xml` | Arr API keys & database configs |
| `${ORBIT_DATA_DIR}/appdata/qbittorrent/qBittorrent/qBittorrent.conf` | qBittorrent WebUI settings |
| `${ORBIT_DATA_DIR}/appdata/orbit-worker/state.sqlite` | Worker jobs, retention state, and event history |

---

## 6. Secret Rotation Checklist

1. **Gluetun / WARP**: Regenerate WireGuard private key -> update `WARP_PRIVATE_KEY` in `.env` -> `./quadlets/install-quadlets.sh --sync` -> `systemctl --user restart alpha-prod-gluetun.service`.
2. **Jellyfin / Seerr / Radarr / Sonarr / Prowlarr**: Regenerate each API key in its UI -> update `.env` and cross-app links (Seerr <-> Jellyfin/Radarr/Sonarr, Prowlarr <-> Radarr/Sonarr) -> `systemctl --user restart alpha-orbit-worker.service`.
3. **Host Tailscale**: Rotate/revoke node at <https://login.tailscale.com/admin/machines> (managed independently of Orbit).
