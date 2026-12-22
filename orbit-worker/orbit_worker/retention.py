from __future__ import annotations

import json
import logging
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Set

from .clients import ApiError, ArrClient, JellyfinClient
from .config import WorkerConfig
from .db import StateStore
from .expiry import parse_iso_timestamp

logger = logging.getLogger("orbit_worker.retention")

SUBTITLE_SIDECAR_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub", ".idx")
SECONDS_PER_DAY = 86400


def _norm_path(raw: str) -> str:
    return raw.replace("\\", "/").strip().lower()


def _find_subtitle_sidecars(media_file: Path) -> List[Path]:
    if not media_file.parent.exists():
        return []
    stem = media_file.stem
    sidecars: List[Path] = []
    for entry in sorted(media_file.parent.iterdir()):
        if not entry.is_file() or entry == media_file:
            continue
        ext = entry.suffix.lower()
        if ext not in SUBTITLE_SIDECAR_EXTS:
            continue
        name = entry.name
        if name == f"{stem}{ext}" or name.startswith(f"{stem}."):
            sidecars.append(entry)
    return sidecars


def _cleanup_empty_dirs(start_dir: Path, stop_roots: List[Path]) -> None:
    resolved_stops = {r.resolve(strict=False) for r in stop_roots}
    cur = start_dir.resolve(strict=False)
    while cur not in resolved_stops and cur.parent != cur:
        try:
            if any(cur.iterdir()):
                break
            cur.rmdir()
            cur = cur.parent
        except OSError:
            break


class RetentionManager:
    """
    Daily 5-day inactivity retention manager.
    - Only operates on explicitly enrolled / newly imported media tracked in SQLite.
    - Existing media on disk not enrolled in SQLite is never touched.
    - Queries Jellyfin across ALL users; fail-closed if Jellyfin is unavailable or incomplete.
    - Protects active Jellyfin sessions.
    - Verifies path still maps to expected Arr item before deletion.
    - Runs in report-only mode by default (RETENTION_DELETE_ENABLED=false).
    """

    def __init__(
        self,
        config: WorkerConfig,
        store: StateStore,
        jellyfin: Optional[JellyfinClient],
        radarr: Optional[ArrClient],
        sonarr: Optional[ArrClient],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.jellyfin = jellyfin
        self.radarr = radarr
        self.sonarr = sonarr
        self.clock = clock

    def _fetch_jellyfin_state(
        self,
    ) -> Optional[tuple[Dict[str, float], Set[str]]]:
        """
        Return (latest_play_by_path, active_session_paths) or None on fail-closed error.
        """
        if self.jellyfin is None or not self.config.jellyfin_api_key:
            logger.error("Retention fail-closed: Jellyfin client or API key not configured.")
            return None

        try:
            users = self.jellyfin.list_users()
            if not users:
                logger.error("Retention fail-closed: Jellyfin returned 0 users.")
                return None

            sessions = self.jellyfin.list_sessions()
            active_paths: Set[str] = set()
            for sess in sessions:
                npi = sess.get("NowPlayingItem")
                if isinstance(npi, dict) and npi.get("Path"):
                    active_paths.add(_norm_path(str(npi["Path"])))

            latest_play_by_path: Dict[str, float] = {}
            for user in users:
                uid = str(user.get("Id") or "").strip()
                if not uid:
                    logger.error("Retention fail-closed: incomplete user object missing Id.")
                    return None
                items = self.jellyfin.list_user_items(uid)
                for item in items:
                    item_path = str(item.get("Path") or "").strip()
                    if not item_path:
                        continue
                    user_data = item.get("UserData") or {}
                    last_played = parse_iso_timestamp(user_data.get("LastPlayedDate"))
                    if last_played is None:
                        continue
                    key = _norm_path(item_path)
                    prev = latest_play_by_path.get(key, 0.0)
                    if last_played > prev:
                        latest_play_by_path[key] = last_played

            return latest_play_by_path, active_paths
        except ApiError as exc:
            logger.error("Retention fail-closed: Jellyfin API error: %s", exc)
            return None

    def _verify_arr_mapping(self, record: Dict[str, Any]) -> bool:
        expected_path = _norm_path(record["file_path"])
        media_type = record["media_type"]

        try:
            if media_type == "movie":
                if self.radarr is None:
                    return False
                movie = self.radarr.get_movie(int(record["arr_item_id"]))
                movie_file = movie.get("movieFile") or {}
                actual_path = _norm_path(str(movie_file.get("path") or ""))
                return bool(actual_path) and actual_path == expected_path

            if media_type == "episode":
                if self.sonarr is None:
                    return False
                series_id = record.get("series_id")
                if series_id is None:
                    return False
                files = self.sonarr.list_episode_files(int(series_id))
                for ef in files:
                    if _norm_path(str(ef.get("path") or "")) == expected_path:
                        return True
                return False
        except ApiError as exc:
            logger.warning(
                "Arr mapping verification failed for %s: %s", record["file_path"], exc
            )
            return False

        return False

    def _delete_and_sync(self, record: Dict[str, Any], now: float) -> bool:
        media_path = Path(record["file_path"])
        sidecars = _find_subtitle_sidecars(media_path)

        try:
            if media_path.exists():
                media_path.unlink()
            for sc in sidecars:
                if sc.exists():
                    sc.unlink()
            _cleanup_empty_dirs(
                media_path.parent,
                [self.config.media_dir, self.config.media_movies_dir, self.config.media_series_dir],
            )
        except OSError as exc:
            logger.error("Failed to delete media file %s: %s", media_path, exc)
            return False

        # Unmonitor in Radarr (movie) or Sonarr (specific episode ONLY — never the whole series)
        try:
            if record["media_type"] == "movie" and self.radarr is not None:
                self.radarr.unmonitor_movie(int(record["arr_item_id"]))
                if record.get("arr_file_id"):
                    try:
                        self.radarr.delete_movie_file(int(record["arr_file_id"]))
                    except ApiError:
                        pass
            elif record["media_type"] == "episode" and self.sonarr is not None:
                self.sonarr.unmonitor_episodes([int(record["arr_item_id"])])
                if record.get("arr_file_id"):
                    try:
                        self.sonarr.delete_episode_file(int(record["arr_file_id"]))
                    except ApiError:
                        pass
        except ApiError as exc:
            logger.warning("Arr unmonitor failed for %s: %s", record["file_path"], exc)

        self.store.mark_media_deleted(record["file_path"], now=now)
        self.store.record_event(
            event_type="retention_deleted",
            media_id=str(record["arr_item_id"]),
            media_type=record["media_type"],
            reason=(
                f"Deleted '{record['title']}' after >= {self.config.retention_inactive_days} "
                "full inactive days without server-reported playback"
            ),
            details={
                "file_path": record["file_path"],
                "sidecars_deleted": [str(s) for s in sidecars],
                "series_id": record.get("series_id"),
            },
            now=now,
        )
        return True

    def run_once(self, *, force_report_only: bool = False) -> Dict[str, Any]:
        now = self.clock()
        delete_enabled = self.config.retention_delete_enabled and not force_report_only
        threshold_seconds = self.config.retention_inactive_days * SECONDS_PER_DAY

        report: Dict[str, Any] = {
            "timestamp": now,
            "mode": "delete" if delete_enabled else "report_only",
            "inactive_days_threshold": self.config.retention_inactive_days,
            "status": "ok",
            "evaluated": 0,
            "eligible": [],
            "protected_active_session": [],
            "skipped_arr_mismatch": [],
            "deleted": [],
            "retained": [],
        }

        jf_state = self._fetch_jellyfin_state()
        if jf_state is None:
            report["status"] = "aborted_fail_closed"
            self._write_report(report)
            return report

        latest_play_by_path, active_session_paths = jf_state
        enrolled_items = self.store.list_enrolled_media()
        report["evaluated"] = len(enrolled_items)

        any_deleted = False
        for rec in enrolled_items:
            file_path = rec["file_path"]
            norm = _norm_path(file_path)

            jf_last_played = latest_play_by_path.get(norm)
            last_activity = float(rec["last_activity_at"])
            if jf_last_played is not None and jf_last_played > last_activity:
                self.store.update_media_last_activity(file_path, jf_last_played)
                last_activity = jf_last_played

            inactive_seconds = now - last_activity
            entry_summary = {
                "file_path": file_path,
                "media_type": rec["media_type"],
                "arr_item_id": rec["arr_item_id"],
                "series_id": rec.get("series_id"),
                "title": rec["title"],
                "imported_at": rec["imported_at"],
                "last_activity_at": last_activity,
                "inactive_days": round(inactive_seconds / SECONDS_PER_DAY, 3),
            }

            if inactive_seconds < threshold_seconds:
                report["retained"].append(entry_summary)
                continue

            if norm in active_session_paths:
                report["protected_active_session"].append(entry_summary)
                logger.info("Retention protected active session: %s", file_path)
                continue

            if not self._verify_arr_mapping(rec):
                report["skipped_arr_mismatch"].append(entry_summary)
                logger.warning("Retention skipped (Arr path mapping mismatch): %s", file_path)
                continue

            report["eligible"].append(entry_summary)

            if delete_enabled:
                if self._delete_and_sync(rec, now):
                    report["deleted"].append(entry_summary)
                    any_deleted = True

        if any_deleted and self.jellyfin is not None:
            try:
                self.jellyfin.refresh_library()
            except ApiError as exc:
                logger.warning("Jellyfin /Library/Refresh failed after retention delete: %s", exc)

        self.store.set_meta("last_retention_run_at", str(now))
        self._write_report(report)
        logger.info(
            "Retention run (%s): evaluated=%d eligible=%d deleted=%d active_protected=%d",
            report["mode"],
            report["evaluated"],
            len(report["eligible"]),
            len(report["deleted"]),
            len(report["protected_active_session"]),
        )
        return report

    def _write_report(self, report: Dict[str, Any]) -> None:
        try:
            self.config.retention_report_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config.retention_report_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            tmp.replace(self.config.retention_report_path)
        except OSError as exc:
            logger.warning("Could not write retention report: %s", exc)
