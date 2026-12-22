#!/usr/bin/env bash
# ==============================================================================
# Alpha Orbit: Lean Rootless Podman Quadlet & Systemd User Unit Renderer
# Renders pinned Quadlets and systemd units, generates alpha-orbit-mapped.env
# (mode 0600), initializes /data storage layout, and optionally reloads/starts.
# ==============================================================================

set -euo pipefail

REAL_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
QUADLETS_DIR="$(cd "$(dirname "$REAL_PATH")" && pwd)"
APP_DIR="$(dirname "$QUADLETS_DIR")"
ENV_FILE="$APP_DIR/.env"

MODE="install"
RENDER_DIR=""
ENABLE_FLARESOLVERR="${ENABLE_FLARESOLVERR:-false}"

log() {
    local level="$1"
    shift
    printf '[%s] [INSTALL-QUADLETS] [%s] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$level" "$*"
}

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  --render-only          Render Quadlet/systemd templates and mapped env file
                         without invoking systemctl or creating host runtime dirs.
  --render-dir <DIR>     Override target base config dir (default: \${XDG_CONFIG_HOME:-\$HOME/.config}).
  --env-file <FILE>      Override environment file path (default: <repo>/.env).
  --sync                 Render templates, ensure directories exist, and run
                         'systemctl --user daemon-reload' preserving running state.
  --enable-flaresolverr  Include optional FlareSolverr Quadlet (disabled by default).
  -h, --help             Show this help message and exit.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --render-only)
            if [[ "$MODE" == "sync" ]]; then
                log "ERROR" "--render-only and --sync are mutually exclusive."
                exit 1
            fi
            MODE="render-only"
            shift
            ;;
        --sync)
            if [[ "$MODE" == "render-only" ]]; then
                log "ERROR" "--render-only and --sync are mutually exclusive."
                exit 1
            fi
            MODE="sync"
            shift
            ;;
        --render-dir)
            [[ $# -ge 2 && -n "$2" ]] || { log "ERROR" "--render-dir requires a directory."; exit 1; }
            RENDER_DIR="$2"
            shift 2
            ;;
        --render-dir=*)
            RENDER_DIR="${1#--render-dir=}"
            [[ -n "$RENDER_DIR" ]] || { log "ERROR" "--render-dir requires a non-empty directory."; exit 1; }
            shift
            ;;
        --env-file)
            [[ $# -ge 2 && -n "$2" ]] || { log "ERROR" "--env-file requires a file path."; exit 1; }
            ENV_FILE="$2"
            shift 2
            ;;
        --env-file=*)
            ENV_FILE="${1#--env-file=}"
            [[ -n "$ENV_FILE" ]] || { log "ERROR" "--env-file requires a non-empty file path."; exit 1; }
            shift
            ;;
        --enable-flaresolverr)
            ENABLE_FLARESOLVERR="true"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            log "ERROR" "Unknown option: $1"
            usage >&2
            exit 1
            ;;
    esac
done

OVERRIDE_WORKER_IMAGE="${ORBIT_WORKER_IMAGE:-}"
OVERRIDE_FLARESOLVERR="${ENABLE_FLARESOLVERR}"

if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
elif [[ "$MODE" == "install" ]]; then
    log "WARN" "$ENV_FILE not found; using defaults for template rendering."
fi

if [[ "$OVERRIDE_FLARESOLVERR" == "true" ]]; then
    ENABLE_FLARESOLVERR="true"
fi
ENABLE_FLARESOLVERR="${ENABLE_FLARESOLVERR,,}"

resolve_path() {
    local raw_path="$1"
    local abs_input
    if [[ "$raw_path" == /* ]]; then
        abs_input="$raw_path"
    else
        abs_input="$APP_DIR/$raw_path"
    fi
    if command -v realpath >/dev/null 2>&1; then
        realpath -m "$abs_input"
    elif command -v readlink >/dev/null 2>&1; then
        readlink -m "$abs_input"
    else
        printf '%s' "$abs_input"
    fi
}

DATA_DIR="$(resolve_path "${ORBIT_DATA_DIR:-${SERVER_DATA_DIR:-/data}}")"
TZ="${TZ:-UTC}"
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
# Published external URL for Jellyfin (derived from host Tailscale Serve FQDN when provided; never guesses a tailnet suffix)
if [[ -z "${JELLYFIN_PUBLIC_URL:-}" ]]; then
    if [[ -n "${TAILSCALE_FQDN:-}" ]]; then
        JELLYFIN_PUBLIC_URL="https://${TAILSCALE_FQDN%.}:8443"
    else
        JELLYFIN_PUBLIC_URL="http://127.0.0.1:8096"
    fi
fi

# Pinned tested ARM64 third-party image digests (explicitly upgraded only when tested)
JELLYFIN_IMAGE="${JELLYFIN_IMAGE:-docker.io/jellyfin/jellyfin@sha256:c9f6c6d162f8eedc7344a7c66fb4a2f1fe5c871322794ba477a38ca04add9405}"
SEERR_IMAGE="${SEERR_IMAGE:-ghcr.io/seerr-team/seerr@sha256:1d675c282584c86039a4c883f9b2bbb408da8921994a301d0e1f1c4e87d3f123}"
GLUETUN_IMAGE="${GLUETUN_IMAGE:-docker.io/qmcgaw/gluetun@sha256:08f6770a4b157787690dcd2d4ddb3560ec28860102530b5cdc4f632f24bfae9e}"
QBITTORRENT_IMAGE="${QBITTORRENT_IMAGE:-lscr.io/linuxserver/qbittorrent@sha256:1fa2f9692501f27ce51c4fffd771d63ec38f1163cb648941c324344b7c5a3915}"
RADARR_IMAGE="${RADARR_IMAGE:-lscr.io/linuxserver/radarr@sha256:044788f5508b7f67a3e0368cdd142c77c4d4cd5aec2efaba53e1a68b6b6231e7}"
SONARR_IMAGE="${SONARR_IMAGE:-lscr.io/linuxserver/sonarr@sha256:339814bbf50599ac3b59077c252f29833d0138b59a062d0e82ce37bdc7f04f86}"
PROWLARR_IMAGE="${PROWLARR_IMAGE:-lscr.io/linuxserver/prowlarr@sha256:1cc3feabacb0a55273c5f0c4f82be47e7ce77e4101c5baa646ce547f9244de21}"
FLARESOLVERR_IMAGE="${FLARESOLVERR_IMAGE:-ghcr.io/flaresolverr/flaresolverr@sha256:91c0774e7d634f8b55a69d5027fa13a7fcad9b59b420efb286364fc8236634f1}"

GHCR_OWNER="${GHCR_OWNER:-siddhantdeshwal1}"
GHCR_OWNER="${GHCR_OWNER,,}"

# Preserve active immutable digest if already deployed via pull-deploy.sh
ACTIVE_RELEASE_FILE="$DATA_DIR/appdata/orbit-worker/releases/current"
if [[ -n "$OVERRIDE_WORKER_IMAGE" ]]; then
    ORBIT_WORKER_IMAGE="$OVERRIDE_WORKER_IMAGE"
elif [[ "$MODE" != "render-only" && -f "$ACTIVE_RELEASE_FILE" ]]; then
    active_digest="$(grep -E '^IMAGE_DIGEST=' "$ACTIVE_RELEASE_FILE" | tail -n 1 | cut -d= -f2- || true)"
    ORBIT_WORKER_IMAGE="${active_digest:-${ORBIT_WORKER_IMAGE:-ghcr.io/${GHCR_OWNER}/alpha-orbit-worker:production}}"
else
    ORBIT_WORKER_IMAGE="${ORBIT_WORKER_IMAGE:-ghcr.io/${GHCR_OWNER}/alpha-orbit-worker:production}"
fi

CONFIG_BASE="${RENDER_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}}"
QUADLET_DEST_DIR="$CONFIG_BASE/containers/systemd"
SYSTEMD_DEST_DIR="$CONFIG_BASE/systemd/user"
MAPPED_ENV_FILE="$QUADLET_DEST_DIR/alpha-orbit-mapped.env"

render_template() {
    local src="$1"
    local dest="$2"
    mkdir -p "$(dirname "$dest")"

    local tmp_dest
    tmp_dest="$(mktemp "$(dirname "$dest")/.tmp.XXXXXX")"

    SRC_PATH="$src" DEST_PATH="$tmp_dest" \
    R_APP_DIR="$APP_DIR" \
    R_DATA_DIR="$DATA_DIR" \
    R_TZ="$TZ" \
    R_PUID="$PUID" \
    R_PGID="$PGID" \
    R_JELLYFIN_PUBLIC_URL="$JELLYFIN_PUBLIC_URL" \
    R_JELLYFIN_IMAGE="$JELLYFIN_IMAGE" \
    R_SEERR_IMAGE="$SEERR_IMAGE" \
    R_GLUETUN_IMAGE="$GLUETUN_IMAGE" \
    R_QBITTORRENT_IMAGE="$QBITTORRENT_IMAGE" \
    R_RADARR_IMAGE="$RADARR_IMAGE" \
    R_SONARR_IMAGE="$SONARR_IMAGE" \
    R_PROWLARR_IMAGE="$PROWLARR_IMAGE" \
    R_FLARESOLVERR_IMAGE="$FLARESOLVERR_IMAGE" \
    R_ORBIT_WORKER_IMAGE="$ORBIT_WORKER_IMAGE" \
    python3 - <<'PYEOF'
import os

with open(os.environ["SRC_PATH"], "r", encoding="utf-8") as fh:
    content = fh.read()

replacements = (
    ("__APP_DIR__", os.environ["R_APP_DIR"]),
    ("__DATA_DIR__", os.environ["R_DATA_DIR"]),
    ("__TZ__", os.environ["R_TZ"]),
    ("__PUID__", os.environ["R_PUID"]),
    ("__PGID__", os.environ["R_PGID"]),
    ("__JELLYFIN_PUBLIC_URL__", os.environ["R_JELLYFIN_PUBLIC_URL"]),
    ("__JELLYFIN_IMAGE__", os.environ["R_JELLYFIN_IMAGE"]),
    ("__SEERR_IMAGE__", os.environ["R_SEERR_IMAGE"]),
    ("__GLUETUN_IMAGE__", os.environ["R_GLUETUN_IMAGE"]),
    ("__QBITTORRENT_IMAGE__", os.environ["R_QBITTORRENT_IMAGE"]),
    ("__RADARR_IMAGE__", os.environ["R_RADARR_IMAGE"]),
    ("__SONARR_IMAGE__", os.environ["R_SONARR_IMAGE"]),
    ("__PROWLARR_IMAGE__", os.environ["R_PROWLARR_IMAGE"]),
    ("__FLARESOLVERR_IMAGE__", os.environ["R_FLARESOLVERR_IMAGE"]),
    ("__ORBIT_WORKER_IMAGE__", os.environ["R_ORBIT_WORKER_IMAGE"]),
)
for placeholder, value in replacements:
    content = content.replace(placeholder, value)

with open(os.environ["DEST_PATH"], "w", encoding="utf-8") as fh:
    fh.write(content)
PYEOF

    chmod 644 "$tmp_dest"
    mv -f "$tmp_dest" "$dest"
}

generate_mapped_env() {
    mkdir -p "$QUADLET_DEST_DIR"
    local tmp_env
    tmp_env="$(umask 077 && mktemp "$QUADLET_DEST_DIR/.alpha-orbit-mapped.env.XXXXXX")"
    chmod 600 "$tmp_env"
    cat >"$tmp_env" <<EOF
# Auto-generated by quadlets/install-quadlets.sh — do not edit manually
VPN_SERVICE_PROVIDER=${GLUETUN_VPN_PROVIDER:-${VPN_SERVICE_PROVIDER:-custom}}
VPN_TYPE=${GLUETUN_VPN_TYPE:-${VPN_TYPE:-wireguard}}
WIREGUARD_PRIVATE_KEY=${WARP_PRIVATE_KEY:-${WIREGUARD_PRIVATE_KEY:-}}
WIREGUARD_ADDRESSES=${WARP_ADDRESS:-${WIREGUARD_ADDRESSES:-172.16.0.2/32}}
WIREGUARD_PUBLIC_KEY=${WARP_PUBLIC_KEY:-${WIREGUARD_PUBLIC_KEY:-bmXOC+F1FxEMF9dyiK2H5/1SUtzH0JuVo51h2wPfgyo=}}
WIREGUARD_ENDPOINT_IP=${WARP_ENDPOINT_IP:-${WIREGUARD_ENDPOINT_IP:-162.159.192.5}}
WIREGUARD_ENDPOINT_PORT=${WARP_ENDPOINT_PORT:-${WIREGUARD_ENDPOINT_PORT:-2408}}
VPN_ENDPOINT_IP=${WARP_ENDPOINT_IP:-${VPN_ENDPOINT_IP:-162.159.192.5}}
VPN_ENDPOINT_PORT=${WARP_ENDPOINT_PORT:-${VPN_ENDPOINT_PORT:-2408}}
OPENVPN_USER=${PROTON_USER:-${OPENVPN_USER:-}}
OPENVPN_PASSWORD=${PROTON_PASS:-${OPENVPN_PASSWORD:-}}
WINDSCRIBE_USERNAME=${WINDSCRIBE_USER:-${WINDSCRIBE_USERNAME:-}}
WINDSCRIBE_PASSWORD=${WINDSCRIBE_PASS:-${WINDSCRIBE_PASSWORD:-}}
MULLVAD_PRIVATE_KEY=${MULLVAD_PRIVATE_KEY:-}
MULLVAD_ADDRESSES=${MULLVAD_ADDRESSES:-}
AIRVPN_KEY=${AIRVPN_KEY:-}
EOF
    chmod 600 "$tmp_env"
    mv -f "$tmp_env" "$MAPPED_ENV_FILE"
    log "INFO" "Generated mapped VPN environment file: $MAPPED_ENV_FILE (mode 0600)"
}

RENDERED_QUADLETS=0
RENDERED_SYSTEMD=0

render_all_templates() {
    mkdir -p "$QUADLET_DEST_DIR" "$SYSTEMD_DEST_DIR"

    local subdirs=(networks core services)
    if [[ "$ENABLE_FLARESOLVERR" == "true" ]]; then
        subdirs+=(optional)
    fi

    local subdir src_root src_file rel_path dest_rel
    for subdir in "${subdirs[@]}"; do
        src_root="$QUADLETS_DIR/$subdir"
        [[ -d "$src_root" ]] || continue
        while IFS= read -r -d '' src_file; do
            rel_path="${src_file#"$src_root"/}"
            case "$rel_path" in
                *.container|*.container.tmpl|\
                *.network|*.network.tmpl|\
                *.volume|*.volume.tmpl|\
                *.pod|*.pod.tmpl|\
                *.conf|*.conf.tmpl)
                    dest_rel="${rel_path%.tmpl}"
                    render_template "$src_file" "$QUADLET_DEST_DIR/$dest_rel"
                    RENDERED_QUADLETS=$((RENDERED_QUADLETS + 1))
                    ;;
            esac
        done < <(find "$src_root" -type f -print0 | sort -z)
    done

    src_root="$QUADLETS_DIR/systemd"
    if [[ -d "$src_root" ]]; then
        while IFS= read -r -d '' src_file; do
            rel_path="${src_file#"$src_root"/}"
            case "$rel_path" in
                *.service|*.service.tmpl|\
                *.timer|*.timer.tmpl|\
                *.target|*.target.tmpl|\
                *.conf|*.conf.tmpl)
                    dest_rel="${rel_path%.tmpl}"
                    render_template "$src_file" "$SYSTEMD_DEST_DIR/$dest_rel"
                    RENDERED_SYSTEMD=$((RENDERED_SYSTEMD + 1))
                    ;;
            esac
        done < <(find "$src_root" -type f -print0 | sort -z)
    fi

    log "INFO" "Rendered $RENDERED_QUADLETS Quadlet file(s) -> $QUADLET_DEST_DIR"
    log "INFO" "Rendered $RENDERED_SYSTEMD systemd unit file(s) -> $SYSTEMD_DEST_DIR"
}

ensure_storage_layout() {
    mkdir -p \
        "$DATA_DIR/appdata/jellyfin" \
        "$DATA_DIR/appdata/seerr" \
        "$DATA_DIR/appdata/radarr" \
        "$DATA_DIR/appdata/sonarr" \
        "$DATA_DIR/appdata/prowlarr" \
        "$DATA_DIR/appdata/qbittorrent" \
        "$DATA_DIR/appdata/gluetun" \
        "$DATA_DIR/appdata/orbit-worker/releases" \
        "$DATA_DIR/downloads/incomplete" \
        "$DATA_DIR/downloads/complete/movies" \
        "$DATA_DIR/downloads/complete/series" \
        "$DATA_DIR/downloads/invalid" \
        "$DATA_DIR/media/movies" \
        "$DATA_DIR/media/series" \
        "$DATA_DIR/backups" \
        /var/tmp/jellyfin-cache/transcodes \
        /var/tmp/jellyfin-cache/trickplay

    if command -v podman >/dev/null 2>&1; then
        podman unshare chown -R "${PUID}:${PGID}" \
            "$DATA_DIR/appdata/orbit-worker" \
            "$DATA_DIR/downloads" \
            "$DATA_DIR/media" 2>/dev/null || true
        podman unshare chown -R 0:0 "$DATA_DIR/appdata/orbit-worker/releases" 2>/dev/null || true
    fi

    log "INFO" "Verified storage layout under $DATA_DIR"
}

start_services() {
    systemctl --user start alpha_prod_default-network.service alpha_prod_internal-network.service 2>/dev/null || true

    local units=(
        alpha-prod-jellyfin.service
        alpha-prod-seerr.service
        alpha-prod-gluetun.service
        alpha-prod-qbittorrent.service
        alpha-prod-prowlarr.service
        alpha-prod-radarr.service
        alpha-prod-sonarr.service
        alpha-orbit-worker.service
    )
    if [[ "$ENABLE_FLARESOLVERR" == "true" ]]; then
        units+=(alpha-prod-flaresolverr.service)
    fi

    local u
    for u in "${units[@]}"; do
        log "INFO" "Starting $u"
        systemctl --user start "$u"
    done
}

case "$MODE" in
    render-only)
        generate_mapped_env
        render_all_templates
        log "INFO" "Render-only dry-run complete (no systemctl/podman side effects)."
        ;;
    sync)
        ensure_storage_layout
        generate_mapped_env
        render_all_templates
        log "INFO" "Reloading systemd user daemon..."
        systemctl --user daemon-reload
        log "INFO" "Sync complete (running services preserved)."
        ;;
    install)
        ensure_storage_layout
        generate_mapped_env
        render_all_templates
        log "INFO" "Reloading systemd user daemon..."
        systemctl --user daemon-reload
        systemctl --user enable --now podman.socket
        systemctl --user disable --now podman-auto-update.timer 2>/dev/null || true
        systemctl --user enable --now alpha-orbit-pull-deploy.timer
        if command -v loginctl >/dev/null 2>&1; then
            if loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q "Linger=no"; then
                loginctl enable-linger "$USER" 2>/dev/null || \
                    log "WARN" "Could not enable lingering automatically; run: loginctl enable-linger $USER"
            fi
        fi
        start_services
        log "INFO" "Lean Quadlet installation complete."
        ;;
esac
