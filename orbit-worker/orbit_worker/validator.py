from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import stat
import subprocess
from typing import List, Tuple


ALLOWED_VIDEO_EXTENSIONS = frozenset(
    {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".webm"}
)
ALLOWED_SUBTITLE_EXTENSIONS = frozenset(
    {".srt", ".vtt", ".ass", ".ssa", ".sub", ".idx"}
)
HARMLESS_METADATA_EXTENSIONS = frozenset(
    {
        ".nfo",
        ".txt",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".sfv",
        ".md5",
        ".sha1",
        ".diz",
        ".cue",
        ".m3u",
        ".srr",
        ".srs",
    }
)
BLOCKED_EXECUTABLE_EXTENSIONS = frozenset(
    {
        ".exe",
        ".sh",
        ".bash",
        ".zsh",
        ".bat",
        ".cmd",
        ".ps1",
        ".msi",
        ".scr",
        ".com",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".mjs",
        ".cjs",
        ".py",
        ".pyc",
        ".pl",
        ".rb",
        ".php",
        ".jar",
        ".dll",
        ".so",
        ".bin",
        ".elf",
        ".run",
        ".app",
        ".dmg",
        ".hta",
        ".pif",
        ".lnk",
        ".wsf",
        ".apk",
    }
)
BINARY_EXECUTABLE_PREFIXES = (
    b"\x7fELF",  # ELF
    b"MZ",  # PE/DOS
    b"#!",  # Script shebang
    b"\xca\xfe\xba\xbe",  # Mach-O / Java class
    b"\xce\xfa\xed\xfe",  # Mach-O
    b"\xcf\xfa\xed\xfe",  # Mach-O 64
    b"\xfe\xed\xfa\xce",  # Mach-O
    b"\xfe\xed\xfa\xcf",  # Mach-O 64
    b"PK\x03\x04",  # ZIP/JAR/APK disguised as subtitle
)


@dataclass
class ValidationResult:
    ok: bool
    video_files: List[Path] = field(default_factory=list)
    subtitle_files: List[Path] = field(default_factory=list)
    ignored_files: List[Path] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    unavailable: bool = False


def compute_size_signature(release_path: Path) -> str:
    """Return a deterministic snapshot of relative file paths and byte sizes."""
    if not release_path.exists() and not release_path.is_symlink():
        return "missing"
    if release_path.is_symlink():
        return "symlink"
    if release_path.is_file():
        st = release_path.lstat()
        return f"file:{release_path.name}:{st.st_size}"

    entries: List[Tuple[str, int]] = []
    for root, dirs, files in os.walk(release_path, followlinks=False):
        dirs.sort()
        files.sort()
        root_path = Path(root)
        for name in files:
            p = root_path / name
            try:
                st = p.lstat()
                size = st.st_size if not stat.S_ISLNK(st.st_mode) else -1
            except OSError:
                size = -2
            entries.append((str(p.relative_to(release_path)), size))
    return json.dumps(entries, separators=(",", ":"))


def _has_binary_executable_header(file_path: Path) -> bool:
    try:
        with file_path.open("rb") as fh:
            prefix = fh.read(16)
    except OSError:
        return True
    if prefix.startswith(b"\xef\xbb\xbf"):
        prefix = prefix[3:]
    return any(prefix.startswith(magic) for magic in BINARY_EXECUTABLE_PREFIXES)


def _probe_video(file_path: Path, ffprobe_bin: str) -> Tuple[bool, str, bool]:
    """
    Run ffprobe to confirm the file parses cleanly with at least one video stream.
    Returns (valid, error_message, unavailable).
    """
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        return False, f"ffprobe binary '{ffprobe_bin}' is not available", True
    except subprocess.TimeoutExpired:
        return False, f"ffprobe timed out inspecting {file_path.name}", False
    except OSError as exc:
        return False, f"ffprobe execution error: {exc}", True

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        return False, f"ffprobe failed on {file_path.name}: {detail or proc.returncode}", False

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False, f"ffprobe returned invalid JSON for {file_path.name}", False

    streams = payload.get("streams") or []
    has_video = any(
        isinstance(s, dict) and s.get("codec_type") == "video" for s in streams
    )
    if not has_video:
        return False, f"no video stream detected in {file_path.name}", False

    return True, "", False


def validate_release(
    release_path: Path,
    *,
    allowed_root: Path,
    min_video_bytes: int = 10 * 1024 * 1024,
    ffprobe_bin: str = "ffprobe",
) -> ValidationResult:
    """
    Validate a completed download release without remuxing or transcoding.
    Rejects symlinks, executable/script extensions, executable permission bits,
    zero/implausibly small video files, unsupported extensions, and files that
    ffprobe cannot parse with at least one video stream.
    """
    result = ValidationResult(ok=False)

    if not release_path.exists() and not release_path.is_symlink():
        result.errors.append(f"release path does not exist: {release_path}")
        return result

    if release_path.is_symlink():
        result.errors.append(f"symlink rejected: {release_path}")
        return result

    try:
        resolved_root = allowed_root.resolve(strict=False)
        resolved_release = release_path.resolve(strict=True)
        resolved_release.relative_to(resolved_root)
    except (OSError, ValueError):
        result.errors.append(
            f"release path {release_path} is outside allowed root {allowed_root}"
        )
        return result

    candidate_files: List[Path] = []
    if release_path.is_file():
        candidate_files.append(release_path)
    elif release_path.is_dir():
        for root, dirs, files in os.walk(release_path, followlinks=False):
            root_path = Path(root)
            for d in list(dirs):
                dp = root_path / d
                if dp.is_symlink():
                    result.errors.append(f"symlink directory rejected: {dp}")
            for name in sorted(files):
                fp = root_path / name
                if fp.is_symlink():
                    result.errors.append(f"symlink file rejected: {fp}")
                    continue
                candidate_files.append(fp)
    else:
        result.errors.append(f"unsupported non-regular release path: {release_path}")
        return result

    if result.errors:
        return result

    for fp in candidate_files:
        try:
            st = fp.lstat()
        except OSError as exc:
            result.errors.append(f"cannot stat {fp.name}: {exc}")
            continue

        if stat.S_ISLNK(st.st_mode):
            result.errors.append(f"symlink rejected: {fp.name}")
            continue

        if not stat.S_ISREG(st.st_mode):
            result.errors.append(f"non-regular file rejected: {fp.name}")
            continue

        ext = fp.suffix.lower()

        if ext in BLOCKED_EXECUTABLE_EXTENSIONS:
            result.errors.append(f"executable/script extension rejected: {fp.name}")
            continue

        if st.st_mode & 0o111:
            result.errors.append(f"executable permission bit rejected: {fp.name}")
            continue

        if ext in HARMLESS_METADATA_EXTENSIONS:
            result.ignored_files.append(fp)
            continue

        if ext in ALLOWED_SUBTITLE_EXTENSIONS:
            if st.st_size == 0:
                result.errors.append(f"empty subtitle rejected: {fp.name}")
                continue
            if _has_binary_executable_header(fp):
                result.errors.append(
                    f"binary executable header disguised as subtitle: {fp.name}"
                )
                continue
            result.subtitle_files.append(fp)
            continue

        if ext in ALLOWED_VIDEO_EXTENSIONS:
            if st.st_size < min_video_bytes:
                result.errors.append(
                    f"video file too small ({st.st_size} < {min_video_bytes} bytes): {fp.name}"
                )
                continue
            if _has_binary_executable_header(fp):
                result.errors.append(
                    f"executable header disguised as media file: {fp.name}"
                )
                continue
            valid, err_msg, unavailable = _probe_video(fp, ffprobe_bin)
            if unavailable:
                result.unavailable = True
            if not valid:
                result.errors.append(err_msg)
                continue
            result.video_files.append(fp)
            continue

        result.errors.append(f"unsupported file extension rejected: {fp.name}")

    if not result.video_files and not result.errors:
        result.errors.append("release contains no valid video files")

    result.ok = (not result.errors) and (not result.unavailable) and bool(result.video_files)
    return result
