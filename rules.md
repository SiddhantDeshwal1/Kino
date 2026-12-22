# Alpha Orbit Engineering Rules & Verification Checklist

## 1. Pre-Commit Verification Commands

All checks must exit with code 0 before pushing changes:

```bash
# 1. Shell script validation
shellcheck -S warning scripts/*.sh quadlets/*.sh tests/*.sh
bash -n scripts/*.sh quadlets/*.sh tests/*.sh

# 2. Python syntax, JSON validation & Ruff lint
python3 -m py_compile orbit-worker/orbit_worker/*.py orbit-worker/tests/*.py scripts/*.py host-infra/tailscale/*.py tests/*.py
python3 -m json.tool host-infra/tailscale/service-registry.json >/dev/null
python3 -m json.tool host-infra/tailscale/tailnet-grants.example.json >/dev/null
ruff check --select E9,F63,F7,F82 orbit-worker scripts host-infra tests

# 3. orbit-worker & shared Tailscale Serve reconciler tests
PYTHONPATH=orbit-worker python3 -m unittest discover -s orbit-worker/tests -v
python3 -m unittest discover -s tests -v

# 4. Mocked pull-deploy tests
bash tests/test_pull_deploy.sh

# 5. Quadlet template rendering & Podman dry-run validation
RENDER_DIR="$(mktemp -d)"
bash quadlets/install-quadlets.sh --render-only --render-dir "$RENDER_DIR"
QUADLET_UNIT_DIRS="$RENDER_DIR/containers/systemd" /usr/libexec/podman/quadlet -dryrun -user -no-kmsg-log >/dev/null
rm -rf "$RENDER_DIR"
```

## 2. Architectural Invariants

- **Single runtime control plane**: Rootless Podman Quadlets and `systemd --user` only for Orbit. Do not add Compose files, custom dashboards, or shell polling supervisors.
- **Shared system Tailscale (host infrastructure)**:
  - Never deploy a Tailscale sidecar container inside Orbit or store Tailscale auth keys in Orbit's `.env` or `appdata/`.
  - Orbit deployments and rollbacks (`scripts/pull-deploy.sh`, `quadlets/install-quadlets.sh`) must never restart or reconfigure `tailscaled.service`, Tailscale Serve mappings, Caddy (`:443`), or other apps.
  - Jellyfin (`127.0.0.1:8096`) and Seerr (`127.0.0.1:5055`) publish strictly to host loopback; internal container traffic uses Podman DNS names (`http://alpha-prod-jellyfin:8096`, `http://alpha-prod-seerr:5055`, etc.) and never routes through Tailscale Serve.
- **Zero external Python dependencies in `orbit-worker` and host reconciler**: Python standard library, SQLite, and `ffprobe` only. No UI.
- **VPN & network isolation**:
  - Confine qBittorrent strictly to Gluetun's VPN network namespace (`Network=alpha-prod-gluetun.container`).
  - Keep Radarr, Sonarr, and Prowlarr on the private bridge (`alpha_prod_internal`) with loopback-only host admin ports; a failed VPN must never take Jellyfin, Seerr, host Tailscale, or the Arr services offline.
- **Storage least privilege**:
  - Jellyfin mounts `/data/media` **read-only**.
  - `orbit-worker` mounts only its own `/config`, `/data/downloads`, and `/data/media`.
- **Fail-closed safety**:
  - Never publish unvalidated downloads if `ffprobe` is unavailable.
  - Never delete media during retention if Jellyfin is unreachable, returns incomplete user data, shows an active playback session, or Arr path verification fails.
  - Existing media is excluded from automatic retention unless explicitly enrolled.
- **Pinned images & immutable worker deployment**:
  - Third-party Quadlets pin tested `@sha256:` digests; new Orbit commits must not implicitly upgrade Jellyfin, Seerr, or Arr versions.
  - `scripts/pull-deploy.sh` updates only `alpha-orbit-worker.container` to an immutable `@sha256:` digest after verifying `org.opencontainers.image.revision`, and rolls back automatically on failure.
- **Jellyfin REST authentication**: Always send `Authorization: MediaBrowser Client="OrbitWorker", Device="Worker", DeviceId="orbit-worker", Version="1.0.0", Token="<JELLYFIN_API_KEY>"`.
