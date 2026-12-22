from __future__ import annotations

import logging
from pathlib import Path
import shutil
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .clients import ApiError, ArrClient, QBitClient
from .config import WorkerConfig
from .db import StateStore
from .validator import compute_size_signature, validate_release

logger = logging.getLogger("orbit_worker.importer")

COMPLETED_QBIT_STATES = frozenset(
    {
        "uploading",
        "stalledup",
        "pausedup",
        "stoppedup",
        "queuedup",
        "checkingup",
        "forcedup",
    }
)


def is_torrent_completed(torrent: Dict[str, Any]) -> bool:
    state = str(torrent.get("state") or "").strip().lower()
    progress = float(torrent.get("progress") or 0.0)
    amount_left = torrent.get("amount_left")
    if state in COMPLETED_QBIT_STATES and progress >= 0.9999:
        return True
    if amount_left is not None and int(amount_left) == 0 and progress >= 0.9999:
        return True
    return False


def resolve_torrent_release_path(torrent: Dict[str, Any]) -> Optional[Path]:
    content_path = str(torrent.get("content_path") or "").strip()
    if content_path:
        return Path(content_path)
    save_path = str(torrent.get("save_path") or "").strip()
    name = str(torrent.get("name") or "").strip()
    if save_path and name:
        return Path(save_path) / name
    return None


class DownloadImporter:
    """Polls qBittorrent, validates completed releases, triggers Arr imports, and reconciles restarts."""

    def __init__(
        self,
        config: WorkerConfig,
        store: StateStore,
        qbit: QBitClient,
        radarr: Optional[ArrClient],
        sonarr: Optional[ArrClient],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.qbit = qbit
        self.radarr = radarr
        self.sonarr = sonarr
        self.clock = clock

    def _classify_category(self, category: str) -> Optional[str]:
        cat = category.strip().lower()
        if cat in self.config.qbit_movie_categories:
            return "movie"
        if cat in self.config.qbit_series_categories:
            return "series"
        return None

    def _arr_for_type(self, media_type: str) -> Optional[ArrClient]:
        return self.radarr if media_type == "movie" else self.sonarr

    def _compute_backoff(self, attempts: int) -> float:
        delay = self.config.import_backoff_base_seconds * (2 ** max(0, attempts - 1))
        return float(min(delay, self.config.import_backoff_max_seconds))

    def _move_to_invalid(self, release_path: Path, torrent_hash: str) -> str:
        invalid_root = self.config.downloads_invalid_dir
        invalid_root.mkdir(parents=True, exist_ok=True)
        dest_name = f"{torrent_hash[:12]}_{release_path.name}"
        dest = invalid_root / dest_name
        counter = 1
        while dest.exists() or dest.is_symlink():
            dest = invalid_root / f"{torrent_hash[:12]}_{counter}_{release_path.name}"
            counter += 1
        if release_path.exists() or release_path.is_symlink():
            shutil.move(str(release_path), str(dest))
        return str(dest)

    def _confirm_arr_import(
        self, arr: ArrClient, media_type: str, torrent_hash: str
    ) -> Tuple[bool, Optional[int], List[Dict[str, Any]]]:
        """
        Confirm via Arr history + item API that the release acquired file(s).
        Returns (confirmed, primary_item_id, enrolled_entries).
        """
        history = arr.get_history_by_download_id(torrent_hash)
        imported_events = [
            rec
            for rec in history
            if str(rec.get("eventType") or "").lower() == "downloadfolderimported"
        ]
        if not imported_events:
            return False, None, []

        enrolled: List[Dict[str, Any]] = []
        primary_item_id: Optional[int] = None

        if media_type == "movie":
            for rec in imported_events:
                movie_id = rec.get("movieId")
                if not movie_id:
                    continue
                movie = arr.get_movie(int(movie_id))
                if not movie.get("hasFile"):
                    continue
                movie_file = movie.get("movieFile") or {}
                imported_path = (
                    movie_file.get("path")
                    or (rec.get("data") or {}).get("importedPath")
                    or ""
                )
                if not imported_path:
                    continue
                primary_item_id = int(movie_id)
                enrolled.append(
                    {
                        "file_path": str(imported_path),
                        "media_type": "movie",
                        "arr_item_id": int(movie_id),
                        "arr_file_id": movie_file.get("id"),
                        "series_id": None,
                        "title": str(movie.get("title") or rec.get("sourceTitle") or "Movie"),
                    }
                )
            return bool(enrolled), primary_item_id, enrolled

        # Series / Episode / Season pack
        series_cache: Dict[int, Dict[str, Any]] = {}
        epfile_cache: Dict[int, Dict[int, Dict[str, Any]]] = {}
        seen_paths = set()

        for rec in imported_events:
            series_id = rec.get("seriesId")
            episode_id = rec.get("episodeId")
            if not series_id or not episode_id:
                continue
            sid = int(series_id)
            eid = int(episode_id)
            if sid not in series_cache:
                series_cache[sid] = arr.get_series(sid)
                files = arr.list_episode_files(sid)
                epfile_cache[sid] = {int(f["id"]): f for f in files if "id" in f}

            rec_data = rec.get("data") or {}
            imported_path = str(rec_data.get("importedPath") or "").strip()
            ep_file_id = rec_data.get("fileId")
            matched_file = None
            if ep_file_id is not None and int(ep_file_id) in epfile_cache[sid]:
                matched_file = epfile_cache[sid][int(ep_file_id)]
                imported_path = str(matched_file.get("path") or imported_path)
            elif imported_path:
                for ef in epfile_cache[sid].values():
                    if str(ef.get("path") or "") == imported_path:
                        matched_file = ef
                        ep_file_id = ef.get("id")
                        break

            if not imported_path or matched_file is None:
                continue
            if imported_path in seen_paths:
                continue
            seen_paths.add(imported_path)
            primary_item_id = sid
            series_title = str(series_cache[sid].get("title") or "Series")
            enrolled.append(
                {
                    "file_path": imported_path,
                    "media_type": "episode",
                    "arr_item_id": eid,
                    "arr_file_id": int(ep_file_id) if ep_file_id is not None else None,
                    "series_id": sid,
                    "title": f"{series_title} (ep {eid})",
                }
            )

        return bool(enrolled), primary_item_id, enrolled

    def _finalize_import(
        self,
        job: Dict[str, Any],
        primary_item_id: Optional[int],
        enrolled_entries: List[Dict[str, Any]],
    ) -> None:
        now = self.clock()
        thash = job["torrent_hash"]

        for entry in enrolled_entries:
            self.store.enroll_media_item(
                file_path=entry["file_path"],
                media_type=entry["media_type"],
                arr_item_id=entry["arr_item_id"],
                arr_file_id=entry.get("arr_file_id"),
                series_id=entry.get("series_id"),
                title=entry["title"],
                imported_at=now,
                enrolled=True,
            )

        self.store.update_job(
            thash,
            state="imported",
            arr_item_id=primary_item_id,
            imported_files=[e["file_path"] for e in enrolled_entries],
            next_retry_at=None,
            last_error=None,
            now=now,
        )
        self.store.record_event(
            event_type="imported",
            media_id=str(primary_item_id) if primary_item_id is not None else None,
            media_type=job["media_type"],
            request_id=job.get("request_id"),
            reason=f"Imported {len(enrolled_entries)} file(s) for {job['torrent_name']}",
            details={"torrent_hash": thash, "files": [e["file_path"] for e in enrolled_entries]},
            now=now,
        )

        # Keep original torrent data until import confirmation; apply removal policy only now.
        try:
            self.qbit.apply_post_import_policy(thash, self.config.qbit_post_import_policy)
        except ApiError as exc:
            logger.warning(
                "Post-import qBittorrent policy '%s' failed for %s: %s",
                self.config.qbit_post_import_policy,
                thash[:12],
                exc,
            )

    def _schedule_import_retry(
        self, job: Dict[str, Any], error_message: str
    ) -> None:
        now = self.clock()
        thash = job["torrent_hash"]
        attempts = int(job["attempt_count"]) + 1
        if attempts >= self.config.max_import_attempts:
            self.store.update_job(
                thash,
                state="failed",
                attempt_count=attempts,
                next_retry_at=None,
                last_error=error_message,
                now=now,
            )
            self.store.record_event(
                event_type="import_failed",
                media_type=job["media_type"],
                request_id=job.get("request_id"),
                reason=f"Arr import exhausted {attempts} attempts: {error_message}",
                details={"torrent_hash": thash, "release_path": job["release_path"]},
                now=now,
            )
            logger.error("Job %s permanently failed after %d attempts: %s", thash[:12], attempts, error_message)
            return

        delay = self._compute_backoff(attempts)
        self.store.update_job(
            thash,
            state="validated",
            attempt_count=attempts,
            next_retry_at=now + delay,
            arr_command_id=None,
            last_error=error_message,
            now=now,
        )
        logger.warning(
            "Job %s import attempt %d/%d failed (%s); retrying in %.0fs",
            thash[:12],
            attempts,
            self.config.max_import_attempts,
            error_message,
            delay,
        )

    def reconcile_on_startup(self) -> None:
        """Reconcile in-flight SQLite jobs with qBittorrent and Arr before retrying."""
        now = self.clock()
        for job in self.store.list_jobs(["validating", "importing"]):
            thash = job["torrent_hash"]
            if job["state"] == "validating":
                logger.info("Reconciling interrupted validating job %s -> detected", thash[:12])
                self.store.update_job(thash, state="detected", now=now)
                continue

            # Job was in 'importing' when worker stopped: check Arr before re-submitting!
            arr = self._arr_for_type(job["media_type"])
            if arr is None:
                continue
            try:
                confirmed, item_id, enrolled = self._confirm_arr_import(
                    arr, job["media_type"], thash
                )
                if confirmed:
                    logger.info(
                        "Reconciled already-imported job %s (%d files) without re-submitting",
                        thash[:12],
                        len(enrolled),
                    )
                    self._finalize_import(job, item_id, enrolled)
                    continue

                cmd_id = job.get("arr_command_id")
                if cmd_id is not None:
                    cmd = arr.get_command(int(cmd_id))
                    cmd_status = str(cmd.get("status") or "").lower()
                    if cmd_status in {"queued", "started"}:
                        logger.info("Reconciled job %s: Arr command %s still %s", thash[:12], cmd_id, cmd_status)
                        continue
                    if cmd_status == "completed":
                        self._schedule_import_retry(
                            job, f"Arr command {cmd_id} completed without importing any files"
                        )
                    else:
                        self._schedule_import_retry(
                            job, f"Arr command {cmd_id} ended in status '{cmd_status}'"
                        )
                else:
                    self.store.update_job(thash, state="validated", next_retry_at=now, now=now)
            except ApiError as exc:
                logger.warning("Reconciliation API error for %s: %s", thash[:12], exc)

        self.store.set_meta("last_reconcile_at", str(now))

    def _poll_qbit_for_completed(self) -> List[Dict[str, Any]]:
        torrents = self.qbit.list_torrents()
        now = self.clock()
        for torrent in torrents:
            thash = str(torrent.get("hash") or "").strip().lower()
            if not thash:
                continue
            category = str(torrent.get("category") or "").strip()
            media_type = self._classify_category(category)
            if media_type is None:
                continue
            if not is_torrent_completed(torrent):
                continue

            existing = self.store.get_job(thash)
            if existing and existing["state"] in {"imported", "failed", "validating", "validated", "importing"}:
                continue

            release_path = resolve_torrent_release_path(torrent)
            if release_path is None:
                continue

            sig = compute_size_signature(release_path)
            if sig == "missing":
                continue

            self.store.upsert_detected_job(
                torrent_hash=thash,
                torrent_name=str(torrent.get("name") or thash),
                media_type=media_type,
                category=category,
                release_path=str(release_path),
                size_signature=sig,
                now=now,
            )
        return torrents

    def _process_detected_jobs(self) -> None:
        now = self.clock()
        for job in self.store.list_jobs(["detected"]):
            if int(job["stable_polls"]) < self.config.stability_polls_required:
                continue

            thash = job["torrent_hash"]
            release_path = Path(job["release_path"])
            self.store.update_job(thash, state="validating", now=now)

            result = validate_release(
                release_path,
                allowed_root=self.config.downloads_complete_dir,
                min_video_bytes=self.config.min_video_bytes,
                ffprobe_bin=self.config.ffprobe_bin,
            )

            if result.unavailable:
                err_msg = "; ".join(result.errors) or "validation tool unavailable"
                # Fail-closed: do NOT publish when validation is unavailable.
                self.store.update_job(
                    thash,
                    state="detected",
                    last_error=err_msg,
                    now=self.clock(),
                )
                logger.error("Validation unavailable for %s (fail-closed): %s", thash[:12], err_msg)
                continue

            if not result.ok:
                err_msg = "; ".join(result.errors) or "validation rejected release"
                invalid_dest = self._move_to_invalid(release_path, thash)
                self.store.update_job(
                    thash,
                    state="failed",
                    invalid_path=invalid_dest,
                    last_error=err_msg,
                    now=self.clock(),
                )
                self.store.record_event(
                    event_type="validation_failed",
                    media_type=job["media_type"],
                    request_id=job.get("request_id"),
                    reason=err_msg,
                    details={
                        "torrent_hash": thash,
                        "release_path": str(release_path),
                        "invalid_path": invalid_dest,
                    },
                    now=self.clock(),
                )
                logger.warning("Rejected invalid release %s -> %s (%s)", thash[:12], invalid_dest, err_msg)
                continue

            self.store.update_job(
                thash,
                state="validated",
                next_retry_at=self.clock(),
                last_error=None,
                now=self.clock(),
            )
            logger.info(
                "Validated release %s (%d video, %d subtitle)",
                thash[:12],
                len(result.video_files),
                len(result.subtitle_files),
            )

    def _process_validated_jobs(self) -> None:
        now = self.clock()
        for job in self.store.list_jobs(["validated"]):
            next_retry = job.get("next_retry_at")
            if next_retry is not None and float(next_retry) > now:
                continue

            thash = job["torrent_hash"]
            arr = self._arr_for_type(job["media_type"])
            if arr is None:
                logger.error("Arr client not configured for media_type=%s", job["media_type"])
                continue

            try:
                # Idempotency check before submitting a duplicate command
                confirmed, item_id, enrolled = self._confirm_arr_import(
                    arr, job["media_type"], thash
                )
                if confirmed:
                    self._finalize_import(job, item_id, enrolled)
                    continue

                cmd = arr.submit_downloaded_scan(
                    release_path=job["release_path"],
                    download_client_id=thash,
                    import_mode="Copy",
                )
                self.store.update_job(
                    thash,
                    state="importing",
                    arr_command_id=int(cmd["id"]),
                    last_error=None,
                    now=self.clock(),
                )
                logger.info(
                    "Submitted %s scan command id=%s for %s",
                    arr.app_type,
                    cmd["id"],
                    thash[:12],
                )
            except ApiError as exc:
                self._schedule_import_retry(job, f"Arr scan submission failed: {exc}")

    def _process_importing_jobs(self) -> None:
        for job in self.store.list_jobs(["importing"]):
            thash = job["torrent_hash"]
            arr = self._arr_for_type(job["media_type"])
            if arr is None:
                continue
            cmd_id = job.get("arr_command_id")
            try:
                if cmd_id is not None:
                    cmd = arr.get_command(int(cmd_id))
                    cmd_status = str(cmd.get("status") or "").lower()
                    if cmd_status in {"queued", "started"}:
                        continue
                    if cmd_status != "completed":
                        self._schedule_import_retry(
                            job,
                            f"Arr command {cmd_id} ended with status '{cmd_status}': {cmd.get('message') or ''}",
                        )
                        continue

                confirmed, item_id, enrolled = self._confirm_arr_import(
                    arr, job["media_type"], thash
                )
                if confirmed:
                    self._finalize_import(job, item_id, enrolled)
                else:
                    self._schedule_import_retry(
                        job,
                        f"Arr command {cmd_id} completed but no imported file confirmed for {thash[:12]}",
                    )
            except ApiError as exc:
                self._schedule_import_retry(job, f"Arr import confirmation error: {exc}")

    def poll_once(self) -> List[Dict[str, Any]]:
        torrents = self._poll_qbit_for_completed()
        self._process_detected_jobs()
        self._process_validated_jobs()
        self._process_importing_jobs()
        self.store.set_meta("last_poll_at", str(self.clock()))
        return torrents
