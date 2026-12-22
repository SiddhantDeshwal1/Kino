from __future__ import annotations

from datetime import datetime, timezone
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Set

from .clients import ApiError, ArrClient, SeerrClient
from .config import WorkerConfig
from .db import StateStore

logger = logging.getLogger("orbit_worker.expiry")

ACTIVE_QBIT_STATES = frozenset(
    {
        "downloading",
        "metadl",
        "forceddl",
        "queueddl",
        "checkingdl",
        "allocating",
        "checkingresumedata",
        "moving",
        "stalleddl",
        "uploading",
        "stalledup",
        "pausedup",
        "stoppedup",
        "queuedup",
        "checkingup",
        "forcedup",
    }
)
STALLED_QBIT_STATES = frozenset({"stalleddl", "metadl"})


def parse_iso_timestamp(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


class RequestExpiryManager:
    """
    Tracks approved Seerr requests over a 6-hour search window.
    - Cancels Seerr request + removes pending Arr entry ONLY when no eligible
      release is found within 6 hours AND the title is not already imported.
    - Never cancels an active download at 6 hours; reports download stalls separately.
    """

    def __init__(
        self,
        config: WorkerConfig,
        store: StateStore,
        seerr: Optional[SeerrClient],
        radarr: Optional[ArrClient],
        sonarr: Optional[ArrClient],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.seerr = seerr
        self.radarr = radarr
        self.sonarr = sonarr
        self.clock = clock

    def check_stalled_downloads(self, torrents: List[Dict[str, Any]]) -> List[str]:
        """Report stalled downloads as a separate worker error/event without cancelling requests."""
        now = self.clock()
        stall_threshold_sec = self.config.stall_threshold_minutes * 60
        reported_hashes: List[str] = []

        for torrent in torrents:
            thash = str(torrent.get("hash") or "").strip().lower()
            if not thash:
                continue
            state = str(torrent.get("state") or "").strip().lower()
            dlspeed = int(torrent.get("dlspeed") or 0)
            progress = float(torrent.get("progress") or 0.0)
            if state not in STALLED_QBIT_STATES or dlspeed > 0 or progress >= 0.9999:
                continue

            last_act = float(torrent.get("last_activity") or 0)
            added_on = float(torrent.get("added_on") or 0)
            ref_ts = last_act if last_act > 0 else added_on
            if ref_ts <= 0 or (now - ref_ts) < stall_threshold_sec:
                continue

            meta_key = f"stall_reported:{thash}"
            last_reported = float(self.store.get_meta(meta_key) or 0)
            if now - last_reported < stall_threshold_sec:
                continue

            stall_mins = int((now - ref_ts) // 60)
            name = str(torrent.get("name") or thash)
            self.store.record_event(
                event_type="download_stalled",
                media_id=thash,
                media_type=str(torrent.get("category") or "unknown"),
                reason=f"Download '{name}' stalled in state '{state}' for {stall_mins}m",
                details={"torrent_hash": thash, "state": state, "stalled_minutes": stall_mins},
                now=now,
            )
            self.store.set_meta(meta_key, str(now))
            reported_hashes.append(thash)
            logger.warning("Download stalled: %s (%s, %dm)", name, state, stall_mins)

        return reported_hashes

    def process_requests(self, torrents: List[Dict[str, Any]]) -> None:
        if self.seerr is None:
            return

        now = self.clock()
        window_seconds = self.config.no_result_hours * 3600

        try:
            approved_requests = self.seerr.list_requests(take=100, filter_status="approved")
        except ApiError as exc:
            logger.warning("Seerr request poll failed: %s", exc)
            return

        movies_by_tmdb: Dict[int, Dict[str, Any]] = {}
        radarr_queued_ids: Set[int] = set()
        if self.radarr is not None:
            try:
                for m in self.radarr.list_movies():
                    if m.get("tmdbId") is not None:
                        movies_by_tmdb[int(m["tmdbId"])] = m
                for q in self.radarr.get_queue():
                    if q.get("movieId") is not None:
                        radarr_queued_ids.add(int(q["movieId"]))
            except ApiError as exc:
                logger.warning("Radarr inventory/queue fetch failed during expiry check: %s", exc)
                return

        series_by_tmdb: Dict[int, Dict[str, Any]] = {}
        series_by_tvdb: Dict[int, Dict[str, Any]] = {}
        sonarr_queued_ids: Set[int] = set()
        if self.sonarr is not None:
            try:
                for s in self.sonarr.list_series():
                    if s.get("tmdbId") is not None:
                        series_by_tmdb[int(s["tmdbId"])] = s
                    if s.get("tvdbId") is not None:
                        series_by_tvdb[int(s["tvdbId"])] = s
                for q in self.sonarr.get_queue():
                    if q.get("seriesId") is not None:
                        sonarr_queued_ids.add(int(q["seriesId"]))
            except ApiError as exc:
                logger.warning("Sonarr inventory/queue fetch failed during expiry check: %s", exc)
                return

        active_qbit_hashes: Set[str] = {
            str(t.get("hash") or "").strip().lower()
            for t in torrents
            if str(t.get("state") or "").strip().lower() in ACTIVE_QBIT_STATES
        }
        in_flight_job_hashes: Set[str] = {
            j["torrent_hash"]
            for j in self.store.list_jobs(["detected", "validating", "validated", "importing"])
        }

        for req in approved_requests:
            req_id = req.get("id")
            if req_id is None:
                continue
            req_id = int(req_id)
            media = req.get("media") or {}
            media_type = str(req.get("type") or media.get("mediaType") or "").lower()
            if media_type not in {"movie", "tv"}:
                continue

            tmdb_id = int(media["tmdbId"]) if media.get("tmdbId") is not None else None
            tvdb_id = int(media["tvdbId"]) if media.get("tvdbId") is not None else None
            requested_by = req.get("requestedBy") or {}
            requester_id = str(
                requested_by.get("id")
                or requested_by.get("jellyfinUserId")
                or requested_by.get("username")
                or requested_by.get("email")
                or "unknown"
            )
            dispatched_at = (
                parse_iso_timestamp(req.get("updatedAt"))
                or parse_iso_timestamp(req.get("createdAt"))
                or now
            )

            tracked = self.store.upsert_tracked_request(
                request_id=req_id,
                media_type=media_type,
                tmdb_id=tmdb_id,
                tvdb_id=tvdb_id,
                requester_id=requester_id,
                dispatched_at=dispatched_at,
                now=now,
            )
            if tracked["state"] in {"expired", "cancelled", "imported"}:
                continue

            arr_item = None
            has_imported_file = False
            has_active_download = False

            if media_type == "movie" and tmdb_id is not None:
                arr_item = movies_by_tmdb.get(tmdb_id)
                if arr_item:
                    has_imported_file = bool(arr_item.get("hasFile"))
                    if int(arr_item["id"]) in radarr_queued_ids:
                        has_active_download = True
            elif media_type == "tv":
                if tvdb_id is not None:
                    arr_item = series_by_tvdb.get(tvdb_id)
                if arr_item is None and tmdb_id is not None:
                    arr_item = series_by_tmdb.get(tmdb_id)
                if arr_item:
                    stats = arr_item.get("statistics") or {}
                    has_imported_file = int(stats.get("episodeFileCount") or 0) > 0
                    if int(arr_item["id"]) in sonarr_queued_ids:
                        has_active_download = True

            # Check Arr queue downloadIds against active torrents / worker jobs
            if not has_active_download and arr_item is not None:
                arr_client = self.radarr if media_type == "movie" else self.sonarr
                if arr_client is not None:
                    try:
                        for q in arr_client.get_queue():
                            key = "movieId" if media_type == "movie" else "seriesId"
                            if q.get(key) == arr_item["id"]:
                                dl_id = str(q.get("downloadId") or "").strip().lower()
                                if dl_id in active_qbit_hashes or dl_id in in_flight_job_hashes:
                                    has_active_download = True
                                    break
                    except ApiError:
                        pass

            # Never cancel an already imported title!
            if has_imported_file:
                self.store.update_tracked_request(
                    req_id,
                    state="imported",
                    arr_item_id=arr_item["id"] if arr_item else None,
                    now=now,
                )
                continue

            # If a release was found or a download is active, do NOT expire at 6 hours.
            if has_active_download:
                self.store.update_tracked_request(
                    req_id,
                    state="downloading",
                    arr_item_id=arr_item["id"] if arr_item else None,
                    now=now,
                )
                continue

            elapsed = now - float(tracked["dispatched_at"])
            if elapsed < window_seconds:
                continue

            # 6-hour search window elapsed with no eligible release and no imported files.
            title = (arr_item or {}).get("title") or f"{media_type}:{tmdb_id or tvdb_id}"
            try:
                self.seerr.delete_request(req_id)
            except ApiError as exc:
                logger.error("Failed to cancel expired Seerr request #%d: %s", req_id, exc)
                self.store.update_tracked_request(req_id, last_error=str(exc), now=now)
                continue

            if arr_item is not None:
                try:
                    if media_type == "movie" and self.radarr is not None:
                        # Double-check hasFile live before removing pending entry
                        live_movie = self.radarr.get_movie(int(arr_item["id"]))
                        if not live_movie.get("hasFile"):
                            self.radarr.delete_movie(int(arr_item["id"]), delete_files=False)
                    elif media_type == "tv" and self.sonarr is not None:
                        live_series = self.sonarr.get_series(int(arr_item["id"]))
                        ep_count = int(
                            (live_series.get("statistics") or {}).get("episodeFileCount") or 0
                        )
                        if ep_count == 0:
                            self.sonarr.delete_series(int(arr_item["id"]), delete_files=False)
                except ApiError as exc:
                    logger.warning(
                        "Removed Seerr request #%d but failed removing pending Arr item %s: %s",
                        req_id,
                        arr_item["id"],
                        exc,
                    )

            self.store.update_tracked_request(
                req_id,
                state="expired",
                arr_item_id=arr_item["id"] if arr_item else None,
                last_error=None,
                now=now,
            )
            self.store.record_event(
                event_type="no_release",
                requester_id=requester_id,
                media_id=str(tmdb_id or tvdb_id or req_id),
                media_type=media_type,
                request_id=req_id,
                reason=f"No eligible release found for '{title}' within {self.config.no_result_hours}h",
                details={
                    "title": title,
                    "tmdb_id": tmdb_id,
                    "tvdb_id": tvdb_id,
                    "arr_item_id": arr_item["id"] if arr_item else None,
                    "elapsed_hours": round(elapsed / 3600.0, 2),
                },
                now=now,
            )
            logger.info(
                "Expired request #%d ('%s', requester=%s) after %.1fh with no release",
                req_id,
                title,
                requester_id,
                elapsed / 3600.0,
            )
