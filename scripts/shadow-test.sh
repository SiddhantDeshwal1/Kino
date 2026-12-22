#!/usr/bin/env bash
# ==============================================================================
# Alpha Orbit: Migration Step 3 - Containerized Shadow Test
# Builds the ARM64 orbit-worker image locally, generates real valid & invalid
# media fixtures with ffmpeg inside the container, and runs orbit-worker in
# shadow mode (RETENTION_DELETE_ENABLED=false) verifying real ffprobe validation
# and retention report output.
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
IMAGE_TAG="${IMAGE_TAG:-localhost/alpha-orbit-worker:shadow}"
REVISION="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo '0000000000000000000000000000000000000000')"

log() {
  printf '[%s] [shadow-test] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"
}

log "Building ${IMAGE_TAG} (revision=${REVISION})..."
podman build \
  --label "org.opencontainers.image.revision=${REVISION}" \
  -t "$IMAGE_TAG" \
  -f "${REPO_ROOT}/orbit-worker/Dockerfile" \
  "${REPO_ROOT}/orbit-worker"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

mkdir -p \
  "${WORK_DIR}/appdata" \
  "${WORK_DIR}/downloads/complete/movies/Valid.Test.2026" \
  "${WORK_DIR}/downloads/complete/movies/Bad.Exec.2026" \
  "${WORK_DIR}/downloads/invalid" \
  "${WORK_DIR}/media/movies" \
  "${WORK_DIR}/media/series"

# Generate a real H.264 Matroska test clip using ffmpeg inside the worker image
log "Generating real H.264 MKV test media and invalid fixtures..."
podman run --rm --userns=keep-id \
  -v "${WORK_DIR}:/data:Z" \
  --entrypoint ffmpeg \
  "$IMAGE_TAG" \
  -v error -y -f lavfi -i testsrc=duration=2:size=320x240:rate=15 \
  -f lavfi -i sine=frequency=440:duration=2 \
  -c:v libx264 -pix_fmt yuv420p -c:a aac \
  /data/downloads/complete/movies/Valid.Test.2026/Valid.Test.2026.mkv

printf '1\n00:00:00,000 --> 00:00:01,500\nShadow test subtitle\n' \
  > "${WORK_DIR}/downloads/complete/movies/Valid.Test.2026/Valid.Test.2026.en.srt"
printf 'Release NFO\n' \
  > "${WORK_DIR}/downloads/complete/movies/Valid.Test.2026/release.nfo"
chmod 644 "${WORK_DIR}/downloads/complete/movies/Valid.Test.2026/"*

printf 'MZfake-exe-payload' \
  > "${WORK_DIR}/downloads/complete/movies/Bad.Exec.2026/setup.exe"
chmod 644 "${WORK_DIR}/downloads/complete/movies/Bad.Exec.2026/setup.exe"

log "Running real ffprobe validation & unit suite inside the built container..."
podman run --rm -i --userns=keep-id \
  -v "${WORK_DIR}:/data:Z" \
  -v "${WORK_DIR}/appdata:/config:Z" \
  -v "${REPO_ROOT}/orbit-worker/tests:/app/tests:ro,Z" \
  -e RETENTION_DELETE_ENABLED=false \
  --entrypoint python3 \
  "$IMAGE_TAG" - <<'PYEOF'
from pathlib import Path
import unittest
from orbit_worker.validator import validate_release

valid_res = validate_release(
    Path("/data/downloads/complete/movies/Valid.Test.2026"),
    allowed_root=Path("/data/downloads/complete"),
    min_video_bytes=1024,
    ffprobe_bin="ffprobe",
)
assert valid_res.ok, f"Expected real MKV to pass ffprobe validation, got: {valid_res.errors}"
assert len(valid_res.video_files) == 1
assert len(valid_res.subtitle_files) == 1
assert len(valid_res.ignored_files) == 1
print("SHADOW VALIDATION PASS: real H.264 MKV + subtitle + nfo accepted")

bad_res = validate_release(
    Path("/data/downloads/complete/movies/Bad.Exec.2026"),
    allowed_root=Path("/data/downloads/complete"),
    min_video_bytes=1024,
    ffprobe_bin="ffprobe",
)
assert not bad_res.ok, "Expected executable payload to be rejected"
print("SHADOW VALIDATION PASS: executable release rejected:", bad_res.errors)

suite = unittest.defaultTestLoader.discover("/app/tests")
runner = unittest.TextTestRunner(verbosity=2)
result = runner.run(suite)
if not result.wasSuccessful():
    raise SystemExit(1)
PYEOF

log "Shadow test passed inside ${IMAGE_TAG}."
