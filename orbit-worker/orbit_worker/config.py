from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Tuple


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(raw: str | None, default: int, minimum: int = 0) -> int:
    if raw is None or raw.strip() == "":
        return default
    val = int(raw.strip())
    if val < minimum:
        raise ValueError(f"Expected integer >= {minimum}, got {val}")
    return val


def _parse_csv(raw: str | None, default: Tuple[str, ...]) -> Tuple[str, ...]:
    if raw is None or raw.strip() == "":
        return default
    items = tuple(part.strip().lower() for part in raw.split(",") if part.strip())
    return items or default


@dataclass(frozen=True)
class WorkerConfig:
    data_dir: Path = Path("/data")
    appdata_dir: Path = Path("/config")
    state_db_path: Path = Path("/config/state.sqlite")
    retention_report_path: Path = Path("/config/retention-report.json")
    downloads_complete_dir: Path = Path("/data/downloads/complete")
    downloads_invalid_dir: Path = Path("/data/downloads/invalid")
    media_dir: Path = Path("/data/media")
    media_movies_dir: Path = Path("/data/media/movies")
    media_series_dir: Path = Path("/data/media/series")

    qbit_url: str = "http://alpha-prod-gluetun:8080"
    qbit_user: str = "admin"
    qbit_pass: str = ""
    qbit_movie_categories: Tuple[str, ...] = field(default=("movies", "radarr"))
    qbit_series_categories: Tuple[str, ...] = field(default=("series", "tv-sonarr"))
    qbit_post_import_policy: str = "delete_files"

    radarr_url: str = "http://alpha-prod-radarr:7878"
    radarr_api_key: str = ""
    sonarr_url: str = "http://alpha-prod-sonarr:8989"
    sonarr_api_key: str = ""
    seerr_url: str = "http://alpha-prod-seerr:5055"
    seerr_api_key: str = ""
    jellyfin_url: str = "http://alpha-prod-jellyfin:8096"
    jellyfin_api_key: str = ""
    prowlarr_url: str = "http://alpha-prod-prowlarr:9696"
    prowlarr_api_key: str = ""
    gluetun_control_url: str = "http://alpha-prod-gluetun:8000"
    releases_dir: Path = Path("/config/releases")

    observability_fast_ttl_seconds: int = 5
    observability_slow_ttl_seconds: int = 30

    poll_interval_seconds: int = 60
    stability_polls_required: int = 2
    min_video_bytes: int = 10 * 1024 * 1024
    max_import_attempts: int = 5
    import_backoff_base_seconds: int = 120
    import_backoff_max_seconds: int = 3600

    no_result_hours: int = 6
    stall_threshold_minutes: int = 30

    retention_inactive_days: int = 5
    retention_interval_seconds: int = 86400
    retention_delete_enabled: bool = False

    health_host: str = "0.0.0.0"
    health_port: int = 8099
    ffprobe_bin: str = "ffprobe"
    http_timeout_seconds: int = 15

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "WorkerConfig":
        src = os.environ if env is None else env
        data_dir = Path(src.get("ORBIT_DATA_DIR", "/data"))
        appdata_dir = Path(src.get("ORBIT_APPDATA_DIR", "/config"))
        state_db_path = Path(src.get("STATE_DB_PATH", str(appdata_dir / "state.sqlite")))
        retention_report_path = Path(
            src.get("RETENTION_REPORT_PATH", str(appdata_dir / "retention-report.json"))
        )
        downloads_complete_dir = Path(
            src.get("DOWNLOADS_COMPLETE_DIR", str(data_dir / "downloads" / "complete"))
        )
        downloads_invalid_dir = Path(
            src.get("DOWNLOADS_INVALID_DIR", str(data_dir / "downloads" / "invalid"))
        )
        media_dir = Path(src.get("MEDIA_DIR", str(data_dir / "media")))
        media_movies_dir = Path(src.get("MEDIA_MOVIES_DIR", str(media_dir / "movies")))
        media_series_dir = Path(src.get("MEDIA_SERIES_DIR", str(media_dir / "series")))

        policy = src.get("QBIT_POST_IMPORT_POLICY", "delete_files").strip().lower()
        if policy not in {"delete_files", "delete_torrent", "pause", "keep"}:
            raise ValueError(
                f"Invalid QBIT_POST_IMPORT_POLICY '{policy}'; expected one of delete_files, delete_torrent, pause, keep"
            )

        return cls(
            data_dir=data_dir,
            appdata_dir=appdata_dir,
            state_db_path=state_db_path,
            retention_report_path=retention_report_path,
            downloads_complete_dir=downloads_complete_dir,
            downloads_invalid_dir=downloads_invalid_dir,
            media_dir=media_dir,
            media_movies_dir=media_movies_dir,
            media_series_dir=media_series_dir,
            qbit_url=src.get("QBIT_URL", "http://alpha-prod-gluetun:8080").rstrip("/"),
            qbit_user=src.get("QBIT_USER", "admin"),
            qbit_pass=src.get("QBIT_PASS", ""),
            qbit_movie_categories=_parse_csv(
                src.get("QBIT_MOVIE_CATEGORIES"), ("movies", "radarr")
            ),
            qbit_series_categories=_parse_csv(
                src.get("QBIT_SERIES_CATEGORIES"), ("series", "tv-sonarr")
            ),
            qbit_post_import_policy=policy,
            radarr_url=src.get("RADARR_URL", "http://alpha-prod-radarr:7878").rstrip("/"),
            radarr_api_key=src.get("RADARR_API_KEY", "").strip(),
            sonarr_url=src.get("SONARR_URL", "http://alpha-prod-sonarr:8989").rstrip("/"),
            sonarr_api_key=src.get("SONARR_API_KEY", "").strip(),
            seerr_url=src.get("SEERR_URL", "http://alpha-prod-seerr:5055").rstrip("/"),
            seerr_api_key=src.get("SEERR_API_KEY", "").strip(),
            jellyfin_url=src.get(
                "JELLYFIN_INTERNAL_URL",
                src.get("JELLYFIN_URL", "http://alpha-prod-jellyfin:8096"),
            ).rstrip("/"),
            jellyfin_api_key=src.get("JELLYFIN_API_KEY", "").strip(),
            prowlarr_url=src.get("PROWLARR_URL", "http://alpha-prod-prowlarr:9696").rstrip("/"),
            prowlarr_api_key=src.get("PROWLARR_API_KEY", "").strip(),
            gluetun_control_url=src.get(
                "GLUETUN_CONTROL_URL", "http://alpha-prod-gluetun:8000"
            ).rstrip("/"),
            releases_dir=Path(src.get("RELEASES_DIR", str(appdata_dir / "releases"))),
            observability_fast_ttl_seconds=_parse_int(
                src.get("OBSERVABILITY_FAST_TTL_SECONDS"), 5, minimum=1
            ),
            observability_slow_ttl_seconds=_parse_int(
                src.get("OBSERVABILITY_SLOW_TTL_SECONDS"), 30, minimum=1
            ),
            poll_interval_seconds=_parse_int(src.get("POLL_INTERVAL_SECONDS"), 60, minimum=1),
            stability_polls_required=_parse_int(
                src.get("STABILITY_POLLS_REQUIRED"), 2, minimum=1
            ),
            min_video_bytes=_parse_int(src.get("MIN_VIDEO_BYTES"), 10 * 1024 * 1024, minimum=1),
            max_import_attempts=_parse_int(src.get("MAX_IMPORT_ATTEMPTS"), 5, minimum=1),
            import_backoff_base_seconds=_parse_int(
                src.get("IMPORT_BACKOFF_BASE_SECONDS"), 120, minimum=1
            ),
            import_backoff_max_seconds=_parse_int(
                src.get("IMPORT_BACKOFF_MAX_SECONDS"), 3600, minimum=1
            ),
            no_result_hours=_parse_int(src.get("NO_RESULT_HOURS"), 6, minimum=1),
            stall_threshold_minutes=_parse_int(
                src.get("STALL_THRESHOLD_MINUTES"), 30, minimum=1
            ),
            retention_inactive_days=_parse_int(
                src.get("RETENTION_INACTIVE_DAYS"), 5, minimum=1
            ),
            retention_interval_seconds=_parse_int(
                src.get("RETENTION_INTERVAL_SECONDS"), 86400, minimum=60
            ),
            retention_delete_enabled=_parse_bool(
                src.get("RETENTION_DELETE_ENABLED"), default=False
            ),
            health_host=src.get("HEALTH_HOST", "0.0.0.0"),
            health_port=_parse_int(src.get("HEALTH_PORT"), 8099, minimum=1),
            ffprobe_bin=src.get("FFPROBE_BIN", "ffprobe"),
            http_timeout_seconds=_parse_int(src.get("HTTP_TIMEOUT_SECONDS"), 15, minimum=1),
        )
