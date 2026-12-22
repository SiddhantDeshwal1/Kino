# Oracle Linux 9 ARM64 Deployment Guide (`OCI_DEPLOYMENT.md`)

Deploy **Alpha Orbit** on an Oracle Cloud Infrastructure (OCI) **Ampere A1 (`aarch64` / ARM64)** VM running **Oracle Linux 9** using **rootless Podman Quadlets**, **shared host Tailscale Serve**, and **immutable GHCR digest auto-deployment (`alpha-orbit-pull-deploy.timer`)**.

> **Network Posture:** Public ports `80`/`443` remain exclusively on Caddy (WikiMe). Every Alpha Orbit container binds strictly to `127.0.0.1`; Jellyfin (`:8443`) and Seerr (`:8444`) are exposed only over private Tailscale HTTPS via the shared host `tailscaled.service`.

---

## 1. Host Prerequisites (Oracle Linux 9 ARM64)

SSH into your OCI ARM64 instance as your non-root user (e.g., `opc`):

### 1.1 Install Required Packages
```bash
sudo dnf install -y podman git python3 curl container-selinux
podman --version
/usr/libexec/podman/quadlet --version
```

### 1.2 Enable User Lingering (Required for Rootless Quadlets at Boot)
```bash
sudo loginctl enable-linger "$USER"
loginctl show-user "$USER" -p Linger
```

### 1.3 Enable Kernel `tun` Module & Network Tuning
Gluetun requires `/dev/net/tun` inside a rootless container (its Quadlet also sets `SecurityLabelDisable=true` so OL9 SELinux permits rootless TUN and WireGuard UAPI sockets):

```bash
echo "tun" | sudo tee /etc/modules-load.d/tun.conf
sudo modprobe tun
sudo setsebool -P container_use_devices=on

sudo cp /opt/alpha-orbit/scripts/99-orbit-network.conf /etc/sysctl.d/99-orbit-network.conf
echo "tcp_bbr" | sudo tee /etc/modules-load.d/bbr.conf
sudo modprobe tcp_bbr
sudo sysctl --system
```

### 1.4 Shared Host Tailscale & Private HTTPS Serve
Configure `tailscaled.service` and the boot-time Serve reconciler once at the host level per **[HOST_TAILSCALE_INFRA.md](HOST_TAILSCALE_INFRA.md)**:

```bash
sudo systemctl enable --now tailscaled.service
sudo install -d -m 0755 /etc/tailscale-serve
sudo install -m 0644 host-infra/tailscale/service-registry.json /etc/tailscale-serve/service-registry.json
sudo install -m 0755 host-infra/tailscale/reconcile-serve.py /usr/local/sbin/tailscale-reconcile-serve.py
sudo install -m 0644 host-infra/tailscale/tailscale-serve-reconcile.service /etc/systemd/system/tailscale-serve-reconcile.service

sudo systemctl daemon-reload
sudo systemctl enable --now tailscale-serve-reconcile.service
tailscale serve status
```

Keep OCI VCN Security Lists and `firewalld` closed for ports `8443–8499`, `8096`, `5055`, `8099`, `7878`, `8989`, `9696`, and `8081`.

---

## 2. Clone Repository & Configure `.env`

```bash
sudo mkdir -p /opt/alpha-orbit
sudo chown "$USER:$USER" /opt/alpha-orbit
git clone https://github.com/<your-github-username>/alpha-orbit.git /opt/alpha-orbit
cd /opt/alpha-orbit

cp .env.example .env
chmod 600 .env
```

Discover the host's actual Tailscale MagicDNS FQDN (never guess the tailnet suffix):

```bash
tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'
```

Set core values in `/opt/alpha-orbit/.env` (see [CREDENTIALS.md](CREDENTIALS.md) for the full variable list):
- `ORBIT_DATA_DIR=/opt/alpha-orbit/data` (or `/data` on a dedicated volume)
- `TAILSCALE_FQDN=<host-magicdns-name>.<tailnet>.ts.net`
- `GHCR_OWNER=<lowercase-github-owner>` and `IMAGE_TAG=production`
- Gluetun VPN credentials (`GLUETUN_VPN_PROVIDER`, `GLUETUN_VPN_TYPE`, `WARP_PRIVATE_KEY`, etc.)
- Service API keys (`JELLYFIN_API_KEY`, `SEERR_API_KEY`, `RADARR_API_KEY`, `SONARR_API_KEY`, `PROWLARR_API_KEY`)
- `RETENTION_DELETE_ENABLED=false` (keep report-only until verified against real playback data)

> Do **not** put Tailscale auth keys or state inside Orbit's `.env`.

---

## 3. Install Quadlets & Pin Immutable Worker Digest

```bash
cd /opt/alpha-orbit

# Dry-run validate rendered Quadlets before installing
RENDER_DIR="$(mktemp -d)"
./quadlets/install-quadlets.sh --render-only --env-file .env --render-dir "$RENDER_DIR"
QUADLET_UNIT_DIRS="$RENDER_DIR/containers/systemd" /usr/libexec/podman/quadlet -dryrun -user -no-kmsg-log >/dev/null
rm -rf "$RENDER_DIR"

# Install Quadlets, initialize /data layout & rootless UID 1000 ownership,
# enable alpha-orbit-pull-deploy.timer, and start all 8 containers
./quadlets/install-quadlets.sh

# Pull and pin the immutable GHCR @sha256 digest for alpha-orbit-worker immediately
ORBIT_DATA_DIR=/opt/alpha-orbit/data ./scripts/pull-deploy.sh
```

> Make sure the GitHub Container Registry package `ghcr.io/<owner>/alpha-orbit-worker` is set to **Public** (or log in once with `podman login ghcr.io`) so the 5-minute timer can pull without interactive auth.

---

## 4. Configure Profiles, Indexers, Seerr & Mobile Client

1. **Radarr & Sonarr quality profiles + worker-gated imports:**
   ```bash
   ./scripts/configure-profiles.py --env-file /opt/alpha-orbit/.env --apply
   ```
   Creates `Medium` (720p), `High` (1080p), and `Ultra 4K HDR` (2160p) with `upgradeAllowed=false`, and disables Arr Completed Download Handling.
2. **Arr & Prowlarr internal links:**
   - Radarr root folder: `/data/media/movies`; download client: `alpha-prod-gluetun:8080`.
   - Sonarr root folder: `/data/media/series`; download client: `alpha-prod-gluetun:8080`.
   - Prowlarr apps: `prowlarrUrl=http://alpha-prod-prowlarr:9696`, Radarr `http://alpha-prod-radarr:7878`, Sonarr `http://alpha-prod-sonarr:8989`.
   - Only enable optional FlareSolverr (`./quadlets/install-quadlets.sh --enable-flaresolverr --sync`) if testing proves a required indexer fails without it.
3. **qBittorrent (`127.0.0.1:8081`):**
   - Default save path `/data/downloads/complete`, temp path `/data/downloads/incomplete`, Automatic Torrent Management enabled, AutoRun disabled.
   - Categories: `movies` / `radarr` -> `/data/downloads/complete/movies`; `series` / `tv-sonarr` -> `/data/downloads/complete/series`.
   - `AuthSubnetWhitelist` includes `172.31.0.0/24` so Radarr, Sonarr, and `orbit-worker` authenticate cleanly over `alpha_prod_internal`.
4. **Seerr (`https://<fqdn>:8444`):**
   - Enable **`trustProxy: true`** (Settings -> General) and set `applicationUrl` to `https://<fqdn>:8444` so session cookies persist behind Tailscale Serve HTTPS.
   - Link Jellyfin (`alpha-prod-jellyfin:8096`, external URL `https://<fqdn>:8443`), Radarr (`alpha-prod-radarr:7878`), and Sonarr (`alpha-prod-sonarr:8989`).
   - Grant intended users `REQUEST`, `AUTO_APPROVE`, and `REQUEST_ADVANCED` (for quality profile selection).
5. **Jellyfin (`https://<fqdn>:8443`) & Streamyfin (iOS / Android):**
   - Libraries: `Movies` -> `/data/media/movies`, `Series` -> `/data/media/series`.
   - Enable **Allow media downloading** per user for offline Streamyfin downloads.
   - Optional: set `<jellyseerrServerUrl>https://<fqdn>:8444</jellyseerrServerUrl>` in the Streamyfin Jellyfin plugin so mobile users get one-app discovery, requests, streaming, and offline downloads automatically via Quick Connect.

---

## 5. Verification Checklist

```bash
tailscale serve status
podman ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}' | grep -E 'NAMES|alpha-'
systemctl --user list-timers 'alpha-orbit-*' --no-pager

curl -fsS http://127.0.0.1:8096/health && echo " <- Jellyfin OK"
curl -fsS http://127.0.0.1:5055/api/v1/status | head -c 120 && echo " <- Seerr OK"
curl -fsS http://127.0.0.1:8099/readyz && echo " <- Worker OK"
podman exec alpha-prod-qbittorrent curl -fsS https://ifconfig.me && echo " <- VPN exit IP"
cat /opt/alpha-orbit/data/appdata/orbit-worker/releases/current
```

Day-2 lifecycle commands, backup procedures, automatic/manual rollback, and retention cutover are documented in **[RUNBOOK.md](RUNBOOK.md)**.
