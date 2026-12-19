# Credentials & Secrets Reference (`CREDENTIALS.md`)

Complete reference of every credential, API key, token, and required environment variable used by **Alpha Prod Orbit**.

> [!CAUTION]
> **This repository is public.** Never commit your `.env` file, real API keys, WireGuard private keys, Tailscale auth keys, passwords, or `config/` runtime databases. Store all live values exclusively in your local `.env` (mode `600`, gitignored).

---

## 1. Quick Setup

```bash
cp .env.example .env
chmod 600 .env
# Populate required values below, then start the stack:
./scripts/start.sh
```

Verify no secrets are tracked before pushing:

```bash
git ls-files | grep -E '\.env$|supervisor\.pid|config\.xml$' || echo "Clean"
```

---

## 2. Required Credentials Matrix

| Variable | Required | Used By | Where to Get / How to Generate |
| --- | --- | --- | --- |
| `WARP_PRIVATE_KEY` | **Yes** (if `GLUETUN_VPN_PROVIDER=custom`) | `gluetun` | Generate a WireGuard / Cloudflare WARP keypair (e.g. via `wgcf` or `wg genkey`). Required for Gluetun to start. |
| `SWITCHER_API_KEY` | **Yes** | `vpn-switcher`, `dashboard` | `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'` |
| `JELLYFIN_API_KEY` | **Yes** | `dashboard`, `gatekeeper`, `retention` | `http://localhost:8096` → **Dashboard → API Keys → +** |
| `SEERR_API_KEY` | **Yes** | `dashboard`, `sandbox_supervisor.sh`, `retention` | `http://localhost:5055` → **Settings → General → API Key** |
| `RADARR_API_KEY` | **Yes** | `dashboard`, `sandbox_supervisor.sh`, `gatekeeper`, `retention`, `unreleased_request_cleaner.py` | `http://localhost:7878` → **Settings → General → API Key** |
| `SONARR_API_KEY` | **Yes** | `dashboard`, `sandbox_supervisor.sh`, `gatekeeper`, `retention` | `http://localhost:8989` → **Settings → General → API Key** |
| `PROWLARR_API_KEY` | Recommended | `dashboard`, `start_sandbox.sh` | `http://localhost:9696` → **Settings → General → API Key** |
| `TMDB_API_KEY` | Optional | `dashboard` (server-side TMDb proxy) | TMDb v3 API key from <https://www.themoviedb.org/settings/api> |
| `DASHBOARD_ENC_SECRET` | Recommended | `dashboard` (encrypts stored user credentials/tokens) | `openssl rand -hex 32` |
| `TS_AUTHKEY` | Optional (headless only) | `tailscale` | Reusable/ephemeral key from <https://login.tailscale.com/admin/settings/keys>. If blank, authenticate via browser approval URL on first launch. |
| `QBIT_USER` / `QBIT_PASS` | Recommended | `qbittorrent`, `sandbox_supervisor.sh`, `stall_detector.py` | Set in qBittorrent WebUI (`http://localhost:8081` → **Tools → Options → Web UI**). If unset, qBittorrent prints a temporary session password in `podman logs alpha-prod-qbittorrent`. |
| `NTFY_TOKEN` | Optional | `dashboard`, `ntfy` | Access token if using an authenticated `ntfy.sh` or self-hosted ntfy topic. |

---

## 3. VPN Provider Credentials (Gluetun)

Only fill the section matching your chosen `GLUETUN_VPN_PROVIDER` (`custom` | `cloudflare` | `protonvpn` | `windscribe` | `mullvad` | `airvpn`) and `GLUETUN_VPN_TYPE` (`wireguard` | `openvpn`).

### Cloudflare WARP / Custom WireGuard (Default)

| Variable | Default / Example | Notes |
| --- | --- | --- |
| `GLUETUN_VPN_PROVIDER` | `custom` | Active Gluetun provider |
| `GLUETUN_VPN_TYPE` | `wireguard` | Tunnel protocol |
| `WARP_PRIVATE_KEY` | `<base64-wireguard-private-key>` | **Required**; Gluetun crash-loops without it |
| `WARP_ADDRESS` | `172.16.0.2/32` | Assigned WireGuard interface address |
| `WARP_PUBLIC_KEY` | `bmXOC+F1FxEMF9dyiK2H5/1SUtzH0JuVo51h2wPfgyo=` | Cloudflare WARP public peer key (public constant) |
| `WARP_ENDPOINT_IP` | `162.159.192.5` | Auto-tuned hourly by `fast_server_scanner.py` |
| `WARP_ENDPOINT_PORT` | `2408` | WireGuard UDP port |

### Alternate Providers (Optional)

| Provider | Variables | Source |
| --- | --- | --- |
| ProtonVPN | `PROTON_USER`, `PROTON_PASS` | <https://protonvpn.com> (OpenVPN / WireGuard credentials) |
| Windscribe | `WINDSCRIBE_USER`, `WINDSCRIBE_PASS` | <https://windscribe.com> (control panel) |
| Mullvad | `MULLVAD_PRIVATE_KEY`, `MULLVAD_ADDRESSES` | <https://mullvad.net> (WireGuard config generator) |
| AirVPN | `AIRVPN_KEY` | <https://airvpn.org/generator/> |

---

## 4. Non-Secret Configuration Variables

### Storage & Directory Layout

| Variable | Default / Example | Purpose |
| --- | --- | --- |
| `SERVER_CONFIG_DIR` | `./config` | Per-app configs, SQLite DBs, runtime state, and `logs/` (gitignored) |
| `SERVER_MEDIA_DIR` | `./media` | Per-app media (`jellyfin/`, `downloads/`, `clamav/`) (gitignored) |
| `SERVER_DATA_DIR` | `./media` | Legacy fallback alias for scripts referencing `SERVER_DATA_DIR` |
| `ALPHA_MOUNT_POINT` | `/run/media/<user>/Alpha` | Storage drive mount point verified by startup scripts & dashboard |

### Tailscale & Networking

| Variable | Default | Purpose |
| --- | --- | --- |
| `TS_HOSTNAME` | `alpha-prod-orbit` | Tailscale MagicDNS node name (prev. server used `alpha-home-server`) |
| `TS_USERSPACE` | `true` | Tailscale userspace networking mode |
| `TS_EXTRA_ARGS` | *(empty)* | Extra flags passed to `tailscale up` |

### Internal Service URLs

| Variable | Default | Purpose |
| --- | --- | --- |
| `DASHBOARD_URL` | `http://127.0.0.1:3000` | Central Cockpit Dashboard URL |
| `JELLYFIN_URL` | `http://127.0.0.1:8096` | Host/loopback Jellyfin URL |
| `JELLYFIN_INTERNAL_URL` | `http://alpha-prod-tailscale:8096` | Container-internal Jellyfin URL over `alpha_prod_default` |
| `SEERR_URL` | `http://127.0.0.1:5055` | Seerr API base URL |
| `PODMAN_SOCKET` | `/run/podman/podman.sock` | Container-internal Podman API socket path |

### Push Notifications (`ntfy`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `NTFY_URL` | `https://ntfy.sh` | Push server base URL (or `http://127.0.0.1:8003` for self-hosted) |
| `NTFY_TOPIC` | `alpha-prod-alerts` | Notification topic name |

### Lifecycle & Retention Tuning

| Variable | Default | Purpose |
| --- | --- | --- |
| `SANDBOX_COOLDOWN_MINUTES` | `30` | Idle minutes before ingestion workers park |
| `STALL_THRESHOLD_SECONDS` | `900` | Seconds before a torrent is flagged stalled |
| `STALL_THRESHOLD_MINUTES` | `15` | Minutes counterpart for stall detector |
| `NO_RESULT_HOURS` | `6` | Delay before retrying empty searches |
| `SEARCH_TIMEOUT_SECONDS` | `30` | Indexer search timeout |
| `DISCOVERY_TIMEOUT_SECONDS` | `45` | Discovery request timeout |
| `DISCOVERY_TTL_MINUTES` | `30` | Discovery cache TTL |
| `MAX_SEARCH_RETRIES` | `3` | Retry count per failed search |
| `RETRY_BACKOFF_BASE_MINUTES` | `5` | Exponential backoff base |
| `INACTIVE_MAX_AGE_DAYS` | `7` | Retention threshold for inactive media |
| `UNWATCHED_MAX_AGE_DAYS` | `7` | Retention threshold for unwatched media |
| `UNMONITOR_ON_DELETE` | `true` | Unmonitor deleted items in Radarr/Sonarr |

### Container Image Overrides (Optional / ARM64)

| Variable | Default |
| --- | --- |
| `GHCR_DASHBOARD_IMAGE` | `ghcr.io/<your-github-username>/alpha-prod-dashboard:latest` |
| `FLARESOLVERR_IMAGE` | `ghcr.io/flaresolverr/flaresolverr:latest` |

---

## 5. Runtime Credential Files (Never Commit)

In addition to `.env`, these gitignored files under `config/` contain live credentials or session state and must be backed up securely offline:

| Path | Contains |
| --- | --- |
| `.env` | All environment secrets listed above (`chmod 600`) |
| `config/tailscale/tailscaled.state` | Tailscale node identity & private WireGuard key |
| `config/jellyfin/data/jellyfin.db` | Jellyfin users, password hashes, and API keys |
| `config/seerr/settings.json` & `config/seerr/db/db.sqlite3` | Seerr API key, Jellyfin/Radarr/Sonarr integration keys, users |
| `config/radarr/config.xml` & `config/radarr/radarr.db` | Radarr API key, indexer & download client credentials |
| `config/sonarr/config.xml` & `config/sonarr/sonarr.db` | Sonarr API key, indexer & download client credentials |
| `config/prowlarr/config.xml` & `config/prowlarr/prowlarr.db` | Prowlarr API key & tracker credentials |
| `config/qbittorrent/qBittorrent/qBittorrent.conf` | qBittorrent WebUI credentials hash |

---

## 6. Secret Rotation Checklist

If any credential is ever exposed:

1. **Gluetun / WARP:** Regenerate WireGuard private key and update `WARP_PRIVATE_KEY` in `.env`, then restart `alpha-prod-gluetun`.
2. **VPN Switcher:** Generate a new token for `SWITCHER_API_KEY` and restart `alpha-prod-vpn-switcher` and `alpha-prod-dashboard`.
3. **Jellyfin / Seerr / Radarr / Sonarr / Prowlarr:** Revoke and regenerate each API key in its web UI, update `.env` and cross-app integrations (Seerr, JellyBridge, Radarr/Sonarr/Prowlarr).
4. **Tailscale:** Revoke compromised auth keys and/or nodes at <https://login.tailscale.com/admin/machines>.
5. **TMDb / ntfy:** Rotate keys/tokens in their respective dashboards and update `.env`.
6. **Dashboard:** Rotate `DASHBOARD_ENC_SECRET` and restart `alpha-prod-dashboard`.
