# Shared Host Infrastructure: System Tailscale & Private Port Registry

This document covers **shared host-level networking infrastructure** (`tailscaled.service`, Tailscale Serve HTTPS routing, tailnet grants, and firewall boundaries) used by Alpha Orbit, future Immich, and other private host services.

> **Separation of responsibility:** `tailscaled.service` and Tailscale Serve are host infrastructure. Individual applications (Alpha Orbit, Immich, WikiMe) **must never** deploy their own Tailscale sidecar, store Tailscale enrollment keys in app `.env` files, or restart/reconfigure `tailscaled.service` during app deployments or rollbacks.

---

## 1. Host Tailscale Setup (One-Time)

1. Ensure `tailscaled.service` is installed, enabled at boot, and joined once to the tailnet with its standard persistent state (`/var/lib/tailscale/tailscaled.state`):
   ```bash
   sudo systemctl enable --now tailscaled.service
   # If not yet enrolled:
   sudo tailscale up --hostname=<stable-host-name>
   ```
2. Verify MagicDNS and HTTPS certificates are enabled in the Tailscale admin console and obtain the host's actual fully qualified MagicDNS name (never guess or hard-code the tailnet suffix):
   ```bash
   tailscale status --json | python3 -c 'import json,sys; d=json.load(sys.stdin); print("FQDN:", d["Self"]["DNSName"].rstrip(".")); print("CertDomains:", d.get("CertDomains"))'
   ```
3. Clients access private services at:
   ```text
   https://<host-magicdns-name>.<tailnet>.ts.net:<serve-port>
   ```

---

## 2. Shared Private Port Registry

Port `443` remains exclusively bound to **Caddy** for public HTTPS (WikiMe). Private tailnet services use Tailscale Serve HTTPS ports starting at **`8443`**, proxying strictly to loopback-bound containers (`127.0.0.1:<port>`):

| Service | Owner | Host Loopback Backend | Tailscale Serve HTTPS Port | Status |
| --- | --- | --- | ---: | --- |
| **WikiMe (public)** | Caddy | Public HTTPS | `443` (Caddy, NOT Serve) | Active |
| **Jellyfin** | Alpha Orbit | `http://127.0.0.1:8096` | `8443` | Active |
| **Seerr** | Alpha Orbit | `http://127.0.0.1:5055` | `8444` | Active |
| **Immich** | Immich | `http://127.0.0.1:2283` | `8445` | Reserved (enable when deployed) |
| **Pulse Central Hub & Kino Ops** | Host Infra | `http://127.0.0.1:3000` | `8446` | Active (admin-only: `group:orbit-admins`) |
| **Future private apps** | Host | `127.0.0.1:<app-port>` | `8447–8499` | Reserved |

Source of truth: [service-registry.json](../host-infra/tailscale/service-registry.json).

---

## 3. Idempotent Serve Reconciliation Unit

The host systemd oneshot service runs after `tailscaled.service` on every boot (and on demand), checks `tailscale serve status --json`, applies **only** enabled ports in `service-registry.json`, and leaves unrelated Serve mappings untouched (never runs `tailscale serve reset`).

### Install on host

```bash
sudo install -d -m 0755 /etc/tailscale-serve
sudo install -m 0644 host-infra/tailscale/service-registry.json /etc/tailscale-serve/service-registry.json
sudo install -m 0755 host-infra/tailscale/reconcile-serve.py /usr/local/sbin/tailscale-reconcile-serve.py
sudo install -m 0644 host-infra/tailscale/tailscale-serve-reconcile.service /etc/systemd/system/tailscale-serve-reconcile.service

sudo systemctl daemon-reload
sudo systemctl enable --now tailscale-serve-reconcile.service
```

### Dry-run / verification

```bash
# Preview changes without modifying Serve
python3 /usr/local/sbin/tailscale-reconcile-serve.py --registry /etc/tailscale-serve/service-registry.json --dry-run

# Inspect live Serve routes
tailscale serve status
tailscale serve status --json
systemctl status tailscale-serve-reconcile.service --no-pager
```

### Adding Immich (or a future app) later

1. Deploy Immich bound strictly to `127.0.0.1:2283`.
2. Set `"enabled": true` for `immich` (`8445`) in `/etc/tailscale-serve/service-registry.json`.
3. Re-run reconciliation:
   ```bash
   sudo systemctl start tailscale-serve-reconcile.service
   ```

---

## 4. Tailnet Access Control (Grants) & Host Firewall

- **Tailscale Grants** (see [tailnet-grants.example.json](../host-infra/tailscale/tailnet-grants.example.json)):
  - `group:media-users`: grant `tcp:8443`, `tcp:8444` (Jellyfin & Seerr).
  - `group:immich-users`: grant `tcp:8445` once Immich is deployed.
  - **Never** grant qBittorrent (`8081`), Radarr (`7878`), Sonarr (`8989`), Prowlarr (`9696`), or `orbit-worker` (`8099`) to ordinary users — those remain strictly host-loopback admin ports.
  - Tailnet membership is a network boundary; each application still authenticates its own users.
- **OCI Security List / Host Firewall**:
  - Keep ports `8443–8499`, `8096`, `5055`, `2283`, `7878`, `8989`, `9696`, `8081`, and `8099` **closed** on public interfaces.
  - Keep public `80`/`443` exclusively on Caddy for WikiMe.
