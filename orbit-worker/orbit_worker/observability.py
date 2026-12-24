from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import __version__
from .clients import (
    ApiError,
    ArrClient,
    GluetunClient,
    JellyfinClient,
    ProwlarrClient,
    QBitClient,
    SeerrClient,
)
from .config import WorkerConfig
from .db import StateStore
from .expiry import STALLED_QBIT_STATES

SECONDS_PER_DAY = 86400

# Seerr / Jellyseerr bitmask permissions (verified against Seerr dist/lib/permissions.js)
SEERR_PERMISSION_BITS: Tuple[Tuple[int, str], ...] = (
    (2, "ADMIN"),
    (4, "MANAGE_SETTINGS"),
    (8, "MANAGE_USERS"),
    (16, "MANAGE_REQUESTS"),
    (32, "REQUEST"),
    (64, "VOTE"),
    (128, "AUTO_APPROVE"),
    (256, "AUTO_APPROVE_MOVIE"),
    (512, "AUTO_APPROVE_TV"),
    (1024, "REQUEST_4K"),
    (2048, "REQUEST_4K_MOVIE"),
    (4096, "REQUEST_4K_TV"),
    (8192, "REQUEST_ADVANCED"),
    (16384, "REQUEST_VIEW"),
    (32768, "AUTO_APPROVE_4K"),
    (65536, "AUTO_APPROVE_4K_MOVIE"),
    (131072, "AUTO_APPROVE_4K_TV"),
    (262144, "REQUEST_MOVIE"),
    (524288, "REQUEST_TV"),
    (1048576, "MANAGE_ISSUES"),
    (2097152, "VIEW_ISSUES"),
    (4194304, "CREATE_ISSUES"),
    (8388608, "AUTO_REQUEST"),
    (16777216, "AUTO_REQUEST_MOVIE"),
    (33554432, "AUTO_REQUEST_TV"),
    (67108864, "RECENT_VIEW"),
    (134217728, "WATCHLIST_VIEW"),
)

SEERR_REQUEST_STATUS = {
    1: "pending",
    2: "approved",
    3: "declined",
    4: "failed",
    5: "completed",
}

SEERR_MEDIA_STATUS = {
    1: "unknown",
    2: "pending",
    3: "processing",
    4: "partially_available",
    5: "available",
    6: "deleted",
}

FAILURE_EVENT_TYPES = frozenset(
    {"validation_failed", "import_failed", "no_release", "download_stalled"}
)


def decode_seerr_permissions(mask: int) -> List[str]:
    if not isinstance(mask, int) or mask <= 0:
        return []
    flags = [name for bit, name in SEERR_PERMISSION_BITS if (mask & bit) == bit]
    return flags


def _norm_path(raw: str) -> str:
    return raw.replace("\\", "/").strip().lower()


def _parse_kv_file(path: Path) -> Dict[str, str]:
    data: Dict[str, str] = {}
    if not path.is_file():
        return data
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
    except OSError:
        return {}
    return data


def _stat_mount(path: Path) -> Dict[str, Any]:
    target = path if path.exists() else path.parent
    try:
        st = os.statvfs(str(target))
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, total - (st.f_bfree * st.f_frsize))
        pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
        return {
            "path": str(path),
            "exists": path.exists(),
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "used_percent": pct,
        }
    except OSError as exc:
        return {
            "path": str(path),
            "exists": False,
            "error": str(exc),
        }


def _list_invalid_files(invalid_dir: Path, limit: int = 50) -> List[Dict[str, Any]]:
    if not invalid_dir.exists() or not invalid_dir.is_dir():
        return []
    items: List[Dict[str, Any]] = []
    try:
        for entry in sorted(invalid_dir.iterdir(), key=lambda p: p.name):
            try:
                st = entry.stat()
                items.append(
                    {
                        "name": entry.name,
                        "is_dir": entry.is_dir(),
                        "size_bytes": st.st_size if entry.is_file() else None,
                        "mtime": st.st_mtime,
                    }
                )
            except OSError:
                continue
            if len(items) >= limit:
                break
    except OSError:
        return []
    return items


class ObservabilityCollector:
    """
    Strictly read-only, secret-redacted, two-tier TTL-cached operational snapshot
    provider for the Kino Dashboard. Every upstream runs inside its own fault
    boundary so a single unavailable dependency never fails the snapshot.
    """

    def __init__(
        self,
        config: WorkerConfig,
        store: StateStore,
        qbit: Optional[QBitClient],
        radarr: Optional[ArrClient],
        sonarr: Optional[ArrClient],
        prowlarr: Optional[ProwlarrClient],
        seerr: Optional[SeerrClient],
        jellyfin: Optional[JellyfinClient],
        gluetun: Optional[GluetunClient],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.qbit = qbit
        self.radarr = radarr
        self.sonarr = sonarr
        self.prowlarr = prowlarr
        self.seerr = seerr
        self.jellyfin = jellyfin
        self.gluetun = gluetun
        self.clock = clock

        self._lock = threading.Lock()
        self._fast_cache: Optional[Dict[str, Any]] = None
        self._fast_fetched_at: float = 0.0
        self._slow_cache: Optional[Dict[str, Any]] = None
        self._slow_fetched_at: float = 0.0

    def _safe_call(
        self, name: str, fn: Callable[[], Any], now: float
    ) -> Tuple[Any, Dict[str, Any]]:
        try:
            data = fn()
            return data, {"ok": True, "error": None, "fetched_at": now}
        except (ApiError, OSError, ValueError, RuntimeError) as exc:
            return None, {"ok": False, "error": str(exc)[:300], "fetched_at": now}
        except Exception as exc:  # noqa: BLE001
            return None, {"ok": False, "error": str(exc)[:300], "fetched_at": now}

    def _collect_slow(self, now: float) -> Dict[str, Any]:
        upstreams: Dict[str, Dict[str, Any]] = {}

        # 1. Gluetun VPN status & public IP (read-only internal control server)
        vpn: Dict[str, Any] = {
            "status": "unknown",
            "connected": None,
            "public_ip": None,
            "country": None,
            "region": None,
            "city": None,
            "organization": None,
        }
        if self.gluetun is not None:
            vpn_status, st_meta = self._safe_call(
                "gluetun", self.gluetun.get_vpn_status, now
            )
            pub_ip, ip_meta = self._safe_call(
                "gluetun_ip", self.gluetun.get_public_ip, now
            )
            if st_meta["ok"] and isinstance(vpn_status, dict):
                raw_status = str(vpn_status.get("status") or "unknown").lower()
                vpn["status"] = raw_status
                vpn["connected"] = raw_status == "running"
            if ip_meta["ok"] and isinstance(pub_ip, dict):
                vpn["public_ip"] = pub_ip.get("public_ip") or pub_ip.get("ip")
                vpn["country"] = pub_ip.get("country")
                vpn["region"] = pub_ip.get("region")
                vpn["city"] = pub_ip.get("city")
                vpn["organization"] = pub_ip.get("organization")
                if vpn["connected"] is None and vpn["public_ip"]:
                    vpn["connected"] = True
                    vpn["status"] = "running"
            upstreams["gluetun"] = (
                st_meta if st_meta["ok"] else (ip_meta if ip_meta["ok"] else st_meta)
            )
        else:
            upstreams["gluetun"] = {
                "ok": False,
                "error": "Gluetun control URL not configured",
                "fetched_at": now,
            }

        # 2. Radarr / Sonarr inventory, quality profiles & health
        radarr_profiles: Dict[int, str] = {}
        radarr_movies_by_tmdb: Dict[int, Dict[str, Any]] = {}
        radarr_health: List[Dict[str, Any]] = []
        radarr_movie_count = 0
        if self.radarr is not None:
            raw_profiles, meta = self._safe_call(
                "radarr_profiles", self.radarr.list_quality_profiles, now
            )
            if isinstance(raw_profiles, list):
                for p in raw_profiles:
                    if p.get("id") is not None:
                        radarr_profiles[int(p["id"])] = str(p.get("name") or f"Profile {p['id']}")
            raw_movies, m_meta = self._safe_call(
                "radarr_movies", self.radarr.list_movies, now
            )
            if isinstance(raw_movies, list):
                radarr_movie_count = len(raw_movies)
                for m in raw_movies:
                    if m.get("tmdbId") is not None:
                        radarr_movies_by_tmdb[int(m["tmdbId"])] = {
                            "id": m.get("id"),
                            "title": m.get("title"),
                            "year": m.get("year"),
                            "has_file": bool(m.get("hasFile")),
                            "monitored": bool(m.get("monitored")),
                            "quality_profile_id": m.get("qualityProfileId"),
                        }
            raw_health, _ = self._safe_call("radarr_health", self.radarr.get_health, now)
            if isinstance(raw_health, list):
                radarr_health = [
                    {
                        "app": "radarr",
                        "source": h.get("source"),
                        "type": h.get("type"),
                        "message": h.get("message"),
                    }
                    for h in raw_health
                ]
            upstreams["radarr_meta"] = m_meta if not m_meta["ok"] else meta
        else:
            upstreams["radarr_meta"] = {"ok": False, "error": "Radarr not configured", "fetched_at": now}

        sonarr_profiles: Dict[int, str] = {}
        sonarr_series_by_tmdb: Dict[int, Dict[str, Any]] = {}
        sonarr_series_by_tvdb: Dict[int, Dict[str, Any]] = {}
        sonarr_health: List[Dict[str, Any]] = []
        sonarr_series_count = 0
        if self.sonarr is not None:
            raw_profiles, meta = self._safe_call(
                "sonarr_profiles", self.sonarr.list_quality_profiles, now
            )
            if isinstance(raw_profiles, list):
                for p in raw_profiles:
                    if p.get("id") is not None:
                        sonarr_profiles[int(p["id"])] = str(p.get("name") or f"Profile {p['id']}")
            raw_series, s_meta = self._safe_call(
                "sonarr_series", self.sonarr.list_series, now
            )
            if isinstance(raw_series, list):
                sonarr_series_count = len(raw_series)
                for s in raw_series:
                    stats = s.get("statistics") or {}
                    info = {
                        "id": s.get("id"),
                        "title": s.get("title"),
                        "year": s.get("year"),
                        "episode_file_count": int(stats.get("episodeFileCount") or 0),
                        "episode_count": int(stats.get("episodeCount") or 0),
                        "monitored": bool(s.get("monitored")),
                        "quality_profile_id": s.get("qualityProfileId"),
                    }
                    if s.get("tmdbId") is not None:
                        sonarr_series_by_tmdb[int(s["tmdbId"])] = info
                    if s.get("tvdbId") is not None:
                        sonarr_series_by_tvdb[int(s["tvdbId"])] = info
            raw_health, _ = self._safe_call("sonarr_health", self.sonarr.get_health, now)
            if isinstance(raw_health, list):
                sonarr_health = [
                    {
                        "app": "sonarr",
                        "source": h.get("source"),
                        "type": h.get("type"),
                        "message": h.get("message"),
                    }
                    for h in raw_health
                ]
            upstreams["sonarr_meta"] = s_meta if not s_meta["ok"] else meta
        else:
            upstreams["sonarr_meta"] = {"ok": False, "error": "Sonarr not configured", "fetched_at": now}

        # 3. Prowlarr indexers & failure backoff statuses
        indexers: List[Dict[str, Any]] = []
        prowlarr_health: List[Dict[str, Any]] = []
        if self.prowlarr is not None:
            raw_indexers, idx_meta = self._safe_call(
                "prowlarr", self.prowlarr.list_indexers, now
            )
            raw_statuses, _ = self._safe_call(
                "prowlarr_statuses", self.prowlarr.list_indexer_statuses, now
            )
            raw_phealth, _ = self._safe_call(
                "prowlarr_health", self.prowlarr.get_health, now
            )
            status_by_id: Dict[int, Dict[str, Any]] = {}
            if isinstance(raw_statuses, list):
                for st in raw_statuses:
                    if st.get("indexerId") is not None:
                        status_by_id[int(st["indexerId"])] = st
            if isinstance(raw_indexers, list):
                for idx in raw_indexers:
                    idx_id = idx.get("id")
                    st = status_by_id.get(int(idx_id), {}) if idx_id is not None else {}
                    disabled_till = st.get("disabledTill")
                    most_recent_failure = st.get("mostRecentFailure")
                    enabled = bool(idx.get("enable"))
                    healthy = enabled and not bool(disabled_till)
                    indexers.append(
                        {
                            "id": idx_id,
                            "name": idx.get("name"),
                            "enable": enabled,
                            "protocol": idx.get("protocol"),
                            "priority": idx.get("priority"),
                            "privacy": idx.get("privacy"),
                            "healthy": healthy,
                            "disabled_till": disabled_till,
                            "most_recent_failure": most_recent_failure,
                            "initial_failure": st.get("initialFailure"),
                        }
                    )
            if isinstance(raw_phealth, list):
                prowlarr_health = [
                    {
                        "app": "prowlarr",
                        "source": h.get("source"),
                        "type": h.get("type"),
                        "message": h.get("message"),
                    }
                    for h in raw_phealth
                ]
            upstreams["prowlarr"] = idx_meta
        else:
            upstreams["prowlarr"] = {
                "ok": False,
                "error": "Prowlarr API key not configured",
                "fetched_at": now,
            }

        # 4. Jellyfin users & permissions (strictly allow-listed fields)
        jellyfin_users: List[Dict[str, Any]] = []
        if self.jellyfin is not None:
            raw_users, jf_meta = self._safe_call(
                "jellyfin_users", self.jellyfin.list_users, now
            )
            if isinstance(raw_users, list):
                for u in raw_users:
                    policy = u.get("Policy") or {}
                    jellyfin_users.append(
                        {
                            "id": str(u.get("Id") or ""),
                            "name": str(u.get("Name") or "unknown"),
                            "is_admin": bool(policy.get("IsAdministrator")),
                            "enable_content_downloading": bool(
                                policy.get("EnableContentDownloading")
                            ),
                            "enable_media_playback": bool(
                                policy.get("EnableMediaPlayback", True)
                            ),
                            "is_disabled": bool(policy.get("IsDisabled")),
                            "last_activity_date": u.get("LastActivityDate"),
                            "last_login_date": u.get("LastLoginDate"),
                        }
                    )
            upstreams["jellyfin_users"] = jf_meta
        else:
            upstreams["jellyfin_users"] = {
                "ok": False,
                "error": "Jellyfin API key not configured",
                "fetched_at": now,
            }

        # 5. Seerr users & decoded permission bitmasks (strictly allow-listed fields)
        seerr_users: List[Dict[str, Any]] = []
        seerr_version: Optional[str] = None
        if self.seerr is not None:
            raw_susers, su_meta = self._safe_call(
                "seerr_users", self.seerr.list_users, now
            )
            raw_sstatus, _ = self._safe_call("seerr_status", self.seerr.get_status, now)
            if isinstance(raw_sstatus, dict):
                seerr_version = raw_sstatus.get("version")
            if isinstance(raw_susers, list):
                for u in raw_susers:
                    perm_mask = int(u.get("permissions") or 0)
                    seerr_users.append(
                        {
                            "id": u.get("id"),
                            "username": u.get("jellyfinUsername")
                            or u.get("username")
                            or u.get("displayName")
                            or f"user-{u.get('id')}",
                            "display_name": u.get("displayName")
                            or u.get("jellyfinUsername")
                            or u.get("username"),
                            "email": u.get("email"),
                            "user_type": u.get("userType"),
                            "jellyfin_user_id": u.get("jellyfinUserId"),
                            "jellyfin_linked": bool(u.get("jellyfinUserId")),
                            "permissions_mask": perm_mask,
                            "permissions": decode_seerr_permissions(perm_mask),
                            "request_count": int(u.get("requestCount") or 0),
                        }
                    )
            upstreams["seerr_users"] = su_meta
        else:
            upstreams["seerr_users"] = {
                "ok": False,
                "error": "Seerr API key not configured",
                "fetched_at": now,
            }

        # 6. Storage & release metadata
        invalid_files = _list_invalid_files(self.config.downloads_invalid_dir)
        storage = {
            "media": _stat_mount(self.config.media_dir),
            "downloads": _stat_mount(self.config.downloads_complete_dir.parent),
            "backups": _stat_mount(self.config.data_dir / "backups"),
            "invalid_files_count": len(invalid_files),
            "invalid_files": invalid_files,
            "radarr_movies_count": radarr_movie_count,
            "sonarr_series_count": sonarr_series_count,
        }

        cur_rel = _parse_kv_file(self.config.releases_dir / "current")
        prev_rel = _parse_kv_file(self.config.releases_dir / "previous")
        fail_rel = _parse_kv_file(self.config.releases_dir / "failed")
        release = {
            "worker_version": __version__,
            "seerr_version": seerr_version,
            "image_digest": cur_rel.get("IMAGE_DIGEST"),
            "revision": cur_rel.get("REVISION"),
            "updated_at": cur_rel.get("UPDATED_AT"),
            "previous_digest": prev_rel.get("IMAGE_DIGEST"),
            "failed_digest": fail_rel.get("IMAGE_DIGEST"),
            "failed_revision": fail_rel.get("REVISION"),
        }

        return {
            "vpn": vpn,
            "radarr_profiles": radarr_profiles,
            "sonarr_profiles": sonarr_profiles,
            "radarr_movies_by_tmdb": radarr_movies_by_tmdb,
            "sonarr_series_by_tmdb": sonarr_series_by_tmdb,
            "sonarr_series_by_tvdb": sonarr_series_by_tvdb,
            "arr_health": radarr_health + sonarr_health + prowlarr_health,
            "indexers": indexers,
            "jellyfin_users": jellyfin_users,
            "seerr_users": seerr_users,
            "storage": storage,
            "release": release,
            "upstreams": upstreams,
        }

    def _collect_fast(self, now: float, slow: Dict[str, Any]) -> Dict[str, Any]:
        upstreams: Dict[str, Dict[str, Any]] = {}

        # 1. qBittorrent live torrents & transfer speeds
        torrents: List[Dict[str, Any]] = []
        transfer: Dict[str, Any] = {
            "dl_info_speed": 0,
            "up_info_speed": 0,
            "connection_status": "unknown",
            "dht_nodes": 0,
        }
        if self.qbit is not None:
            raw_torrents, q_meta = self._safe_call("qbit", self.qbit.list_torrents, now)
            raw_xfer, _ = self._safe_call(
                "qbit_transfer", self.qbit.get_transfer_info, now
            )
            if isinstance(raw_xfer, dict):
                transfer = {
                    "dl_info_speed": int(raw_xfer.get("dl_info_speed") or 0),
                    "up_info_speed": int(raw_xfer.get("up_info_speed") or 0),
                    "dl_info_data": int(raw_xfer.get("dl_info_data") or 0),
                    "up_info_data": int(raw_xfer.get("up_info_data") or 0),
                    "connection_status": str(raw_xfer.get("connection_status") or "unknown"),
                    "dht_nodes": int(raw_xfer.get("dht_nodes") or 0),
                }
            if isinstance(raw_torrents, list):
                for t in raw_torrents:
                    torrents.append(
                        {
                            "hash": str(t.get("hash") or "").lower(),
                            "name": str(t.get("name") or ""),
                            "category": str(t.get("category") or ""),
                            "state": str(t.get("state") or ""),
                            "progress": round(float(t.get("progress") or 0.0), 4),
                            "size": int(t.get("size") or 0),
                            "amount_left": int(t.get("amount_left") or 0),
                            "dlspeed": int(t.get("dlspeed") or 0),
                            "upspeed": int(t.get("upspeed") or 0),
                            "eta": int(t.get("eta") or 0),
                            "ratio": round(float(t.get("ratio") or 0.0), 2),
                            "num_seeds": int(t.get("num_seeds") or 0),
                            "num_leechs": int(t.get("num_leechs") or 0),
                            "added_on": t.get("added_on"),
                            "completion_on": t.get("completion_on"),
                            "last_activity": t.get("last_activity"),
                        }
                    )
                torrents.sort(
                    key=lambda x: (x["progress"] >= 1.0, -(x["added_on"] or 0))
                )
            upstreams["qbit"] = q_meta
        else:
            upstreams["qbit"] = {"ok": False, "error": "qBittorrent not configured", "fetched_at": now}

        # 2. Radarr & Sonarr live queues
        queues: List[Dict[str, Any]] = []
        for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
            if client is None:
                upstreams[f"{app_name}_queue"] = {
                    "ok": False,
                    "error": f"{app_name} not configured",
                    "fetched_at": now,
                }
                continue
            raw_q, qm = self._safe_call(f"{app_name}_queue", client.get_queue, now)
            upstreams[f"{app_name}_queue"] = qm
            if isinstance(raw_q, list):
                for item in raw_q:
                    qual = (item.get("quality") or {}).get("quality") or {}
                    msgs: List[str] = []
                    for sm in item.get("statusMessages") or []:
                        if isinstance(sm, dict):
                            title = sm.get("title") or ""
                            sub = ", ".join(str(m) for m in (sm.get("messages") or []))
                            combined = f"{title}: {sub}".strip(": ")
                            if combined:
                                msgs.append(combined)
                    queues.append(
                        {
                            "app": app_name,
                            "id": item.get("id"),
                            "title": item.get("title"),
                            "quality": qual.get("name"),
                            "protocol": item.get("protocol"),
                            "indexer": item.get("indexer"),
                            "status": item.get("status"),
                            "tracked_download_state": item.get("trackedDownloadState"),
                            "tracked_download_status": item.get("trackedDownloadStatus"),
                            "size": item.get("size"),
                            "sizeleft": item.get("sizeleft"),
                            "timeleft": item.get("timeleft"),
                            "download_id": str(item.get("downloadId") or "").lower(),
                            "status_messages": msgs,
                        }
                    )

        # 3. SQLite state (jobs, events, request_tracking, media_retention)
        jobs_raw = self.store.list_jobs()
        jobs = sorted(jobs_raw, key=lambda j: float(j.get("updated_at") or 0), reverse=True)
        events_all = list(reversed(self.store.list_events()))[:200]
        events: List[Dict[str, Any]] = []
        for ev in events_all:
            details = None
            if ev.get("details_json"):
                try:
                    details = json.loads(ev["details_json"])
                except json.JSONDecodeError:
                    details = None
            events.append(
                {
                    "id": ev.get("id"),
                    "event_type": ev.get("event_type"),
                    "requester_id": ev.get("requester_id"),
                    "media_id": ev.get("media_id"),
                    "media_type": ev.get("media_type"),
                    "request_id": ev.get("request_id"),
                    "timestamp": ev.get("timestamp"),
                    "reason": ev.get("reason"),
                    "details": details,
                }
            )

        tracked_rows = self.store.conn.execute(
            "SELECT * FROM request_tracking ORDER BY updated_at DESC"
        ).fetchall()
        tracked_by_id = {int(r["request_id"]): dict(r) for r in tracked_rows}

        # 4. Seerr live requests enriched with titles, quality profile names & 6h expiry countdown
        seerr_requests: List[Dict[str, Any]] = []
        window_seconds = self.config.no_result_hours * 3600
        if self.seerr is not None:
            raw_reqs, sr_meta = self._safe_call(
                "seerr_requests", lambda: self.seerr.list_recent_requests(take=50), now
            )
            upstreams["seerr_requests"] = sr_meta
            if isinstance(raw_reqs, list):
                movies_by_tmdb = slow["radarr_movies_by_tmdb"]
                series_by_tmdb = slow["sonarr_series_by_tmdb"]
                series_by_tvdb = slow["sonarr_series_by_tvdb"]
                radarr_profiles = slow["radarr_profiles"]
                sonarr_profiles = slow["sonarr_profiles"]

                for req in raw_reqs:
                    req_id = req.get("id")
                    media = req.get("media") or {}
                    mtype = str(req.get("type") or media.get("mediaType") or "unknown").lower()
                    tmdb_id = int(media["tmdbId"]) if media.get("tmdbId") is not None else None
                    tvdb_id = int(media["tvdbId"]) if media.get("tvdbId") is not None else None

                    arr_info = None
                    if mtype == "movie" and tmdb_id is not None:
                        arr_info = movies_by_tmdb.get(tmdb_id)
                    elif mtype == "tv":
                        if tvdb_id is not None:
                            arr_info = series_by_tvdb.get(tvdb_id)
                        if arr_info is None and tmdb_id is not None:
                            arr_info = series_by_tmdb.get(tmdb_id)

                    title = (arr_info or {}).get("title") or f"{mtype.upper()} #{tmdb_id or tvdb_id or req_id}"
                    profile_id = req.get("profileId") or (arr_info or {}).get("quality_profile_id")
                    profile_map = radarr_profiles if mtype == "movie" else sonarr_profiles
                    profile_name = (
                        profile_map.get(int(profile_id))
                        if profile_id is not None
                        else None
                    )

                    req_by = req.get("requestedBy") or {}
                    requester_name = (
                        req_by.get("jellyfinUsername")
                        or req_by.get("displayName")
                        or req_by.get("username")
                        or f"user-{req_by.get('id', '?')}"
                    )

                    status_num = int(req.get("status") or 0)
                    media_status_num = int(media.get("status") or 0)
                    tracked = tracked_by_id.get(int(req_id)) if req_id is not None else None
                    tracking_state = tracked["state"] if tracked else None
                    expiry_remaining_seconds: Optional[int] = None
                    expiry_exempt_reason: Optional[str] = None

                    if tracked:
                        if tracking_state == "downloading":
                            expiry_exempt_reason = "active_download"
                        elif tracking_state == "imported":
                            expiry_exempt_reason = "imported"
                        elif tracking_state == "pending":
                            rem = int(window_seconds - (now - float(tracked["dispatched_at"])))
                            expiry_remaining_seconds = max(0, rem)

                    seerr_requests.append(
                        {
                            "id": req_id,
                            "media_type": mtype,
                            "title": title,
                            "year": (arr_info or {}).get("year"),
                            "tmdb_id": tmdb_id,
                            "tvdb_id": tvdb_id,
                            "status": status_num,
                            "status_label": SEERR_REQUEST_STATUS.get(status_num, str(status_num)),
                            "media_status": media_status_num,
                            "media_status_label": SEERR_MEDIA_STATUS.get(
                                media_status_num, str(media_status_num)
                            ),
                            "profile_id": profile_id,
                            "profile_name": profile_name,
                            "requester_id": req_by.get("id"),
                            "requester_name": requester_name,
                            "created_at": req.get("createdAt"),
                            "updated_at": req.get("updatedAt"),
                            "tracking_state": tracking_state,
                            "expiry_remaining_seconds": expiry_remaining_seconds,
                            "expiry_exempt_reason": expiry_exempt_reason,
                        }
                    )
        else:
            upstreams["seerr_requests"] = {
                "ok": False,
                "error": "Seerr not configured",
                "fetched_at": now,
            }

        # 5. Live Jellyfin active streaming sessions
        jellyfin_sessions: List[Dict[str, Any]] = []
        active_session_paths: Set[str] = set()
        if self.jellyfin is not None:
            raw_sess, js_meta = self._safe_call(
                "jellyfin_sessions", self.jellyfin.list_sessions, now
            )
            upstreams["jellyfin_sessions"] = js_meta
            if isinstance(raw_sess, list):
                for s in raw_sess:
                    npi = s.get("NowPlayingItem")
                    if not isinstance(npi, dict):
                        continue
                    if npi.get("Path"):
                        active_session_paths.add(_norm_path(str(npi["Path"])))
                    play_state = s.get("PlayState") or {}
                    title = str(npi.get("Name") or "Unknown")
                    if npi.get("SeriesName"):
                        title = f"{npi['SeriesName']} — {title}"
                    jellyfin_sessions.append(
                        {
                            "id": str(s.get("Id") or ""),
                            "user_name": str(s.get("UserName") or "unknown"),
                            "client": str(s.get("Client") or ""),
                            "device_name": str(s.get("DeviceName") or ""),
                            "now_playing_title": title,
                            "now_playing_type": str(npi.get("Type") or ""),
                            "play_method": str(play_state.get("PlayMethod") or ""),
                            "is_paused": bool(play_state.get("IsPaused")),
                            "position_ticks": play_state.get("PositionTicks"),
                            "runtime_ticks": npi.get("RunTimeTicks"),
                        }
                    )
        else:
            upstreams["jellyfin_sessions"] = {
                "ok": False,
                "error": "Jellyfin not configured",
                "fetched_at": now,
            }

        # 6. Retention tracking items + last report metadata
        last_report = None
        if self.config.retention_report_path.is_file():
            try:
                last_report = json.loads(
                    self.config.retention_report_path.read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                last_report = None

        threshold_sec = self.config.retention_inactive_days * SECONDS_PER_DAY
        retention_items: List[Dict[str, Any]] = []
        for rec in self.store.list_enrolled_media():
            last_act = float(rec["last_activity_at"])
            inactive_sec = max(0.0, now - last_act)
            inactive_days = round(inactive_sec / SECONDS_PER_DAY, 2)
            remaining_days = round(max(0.0, (threshold_sec - inactive_sec) / SECONDS_PER_DAY), 2)
            is_protected = _norm_path(rec["file_path"]) in active_session_paths
            is_eligible = inactive_sec >= threshold_sec and not is_protected
            status = (
                "protected_active_session"
                if is_protected
                else ("eligible" if is_eligible else "retained")
            )
            retention_items.append(
                {
                    "title": rec["title"],
                    "media_type": rec["media_type"],
                    "file_path": rec["file_path"],
                    "arr_item_id": rec["arr_item_id"],
                    "imported_at": rec["imported_at"],
                    "last_activity_at": last_act,
                    "inactive_days": inactive_days,
                    "remaining_days": remaining_days,
                    "status": status,
                }
            )

        retention = {
            "delete_enabled": self.config.retention_delete_enabled,
            "mode": "delete" if self.config.retention_delete_enabled else "report_only",
            "inactive_days_threshold": self.config.retention_inactive_days,
            "last_run_at": self.store.get_meta("last_retention_run_at"),
            "last_report_status": last_report.get("status") if isinstance(last_report, dict) else None,
            "enrolled_count": len(retention_items),
            "eligible_count": sum(1 for i in retention_items if i["status"] == "eligible"),
            "protected_count": sum(
                1 for i in retention_items if i["status"] == "protected_active_session"
            ),
            "items": retention_items,
        }

        return {
            "torrents": torrents,
            "transfer": transfer,
            "queues": queues,
            "jobs": jobs,
            "events": events,
            "seerr_requests": seerr_requests,
            "jellyfin_sessions": jellyfin_sessions,
            "retention": retention,
            "upstreams": upstreams,
        }

    def invalidate_cache(self) -> None:
        with self._lock:
            self._fast_cache = None
            self._slow_cache = None
            self._fast_fetched_at = 0.0
            self._slow_fetched_at = 0.0

    def get_snapshot(self, *, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            now = self.clock()
            if (
                force
                or self._slow_cache is None
                or (now - self._slow_fetched_at) >= self.config.observability_slow_ttl_seconds
            ):
                self._slow_cache = self._collect_slow(now)
                self._slow_fetched_at = now
            slow = self._slow_cache

            if (
                force
                or self._fast_cache is None
                or (now - self._fast_fetched_at) >= self.config.observability_fast_ttl_seconds
            ):
                self._fast_cache = self._collect_fast(now, slow)
                self._fast_fetched_at = now
            fast = self._fast_cache

        all_upstreams = {**slow["upstreams"], **fast["upstreams"]}
        torrents = fast["torrents"]
        jobs = fast["jobs"]
        events = fast["events"]
        indexers = slow["indexers"]
        seerr_requests = fast["seerr_requests"]

        active_downloads = [
            t for t in torrents if t["progress"] < 0.9999 and t["state"].lower() not in {"pauseddl", "stoppeddl", "missingfiles"}
        ]
        stalled_downloads = [
            t
            for t in torrents
            if t["state"].lower() in STALLED_QBIT_STATES and t["dlspeed"] == 0 and t["progress"] < 0.9999
        ]
        failed_jobs = [j for j in jobs if j.get("state") == "failed"]
        cutoff_24h = now - SECONDS_PER_DAY
        failure_events = [e for e in events if e.get("event_type") in FAILURE_EVENT_TYPES]
        recent_failures_24h = [
            e for e in failure_events if float(e.get("timestamp") or 0) >= cutoff_24h
        ]
        pending_requests = [
            r for r in seerr_requests if r["media_status_label"] not in {"available", "deleted"} and r["status_label"] in {"pending", "approved"}
        ]
        enabled_indexers = [i for i in indexers if i["enable"]]
        healthy_indexers = [i for i in enabled_indexers if i["healthy"]]

        vpn = slow["vpn"]
        summary = {
            "active_downloads": len(active_downloads),
            "stalled_downloads": len(stalled_downloads),
            "total_torrents": len(torrents),
            "dl_speed_bps": fast["transfer"]["dl_info_speed"],
            "ul_speed_bps": fast["transfer"]["up_info_speed"],
            "pending_requests": len(pending_requests),
            "total_requests": len(seerr_requests),
            "jobs_total": len(jobs),
            "jobs_in_flight": sum(
                1 for j in jobs if j.get("state") in {"detected", "validating", "validated", "importing"}
            ),
            "jobs_failed": len(failed_jobs),
            "failures_24h": len(recent_failures_24h),
            "active_streams": len(fast["jellyfin_sessions"]),
            "enrolled_media": fast["retention"]["enrolled_count"],
            "retention_eligible": fast["retention"]["eligible_count"],
            "retention_mode": fast["retention"]["mode"],
            "indexers_enabled": len(enabled_indexers),
            "indexers_healthy": len(healthy_indexers),
            "indexers_failing": len(enabled_indexers) - len(healthy_indexers),
            "vpn_connected": vpn["connected"],
            "vpn_status": vpn["status"],
            "vpn_ip": vpn["public_ip"],
            "vpn_country": vpn["country"],
        }

        from .user_admin import EDITABLE_SEERR_FLAGS, ROLE_PRESETS, merge_accounts

        accounts = merge_accounts(slow["jellyfin_users"], slow["seerr_users"])

        return {
            "ts": now,
            "worker": {
                "version": __version__,
                "last_poll_at": self.store.get_meta("last_poll_at"),
                "last_retention_run_at": self.store.get_meta("last_retention_run_at"),
                "poll_interval_seconds": self.config.poll_interval_seconds,
                "no_result_hours": self.config.no_result_hours,
                "retention_inactive_days": self.config.retention_inactive_days,
                "retention_delete_enabled": self.config.retention_delete_enabled,
                "qbit_post_import_policy": self.config.qbit_post_import_policy,
            },
            "summary": summary,
            "vpn": vpn,
            "downloads": {
                "transfer": fast["transfer"],
                "torrents": torrents,
                "jobs": jobs,
                "invalid_files": slow["storage"]["invalid_files"],
            },
            "requests": {
                "items": seerr_requests,
                "queues": fast["queues"],
                "profiles": {
                    "radarr": [
                        {"id": pid, "name": pname}
                        for pid, pname in sorted(slow["radarr_profiles"].items())
                    ],
                    "sonarr": [
                        {"id": pid, "name": pname}
                        for pid, pname in sorted(slow["sonarr_profiles"].items())
                    ],
                },
            },
            "failures": {
                "events": events,
                "failure_events": failure_events,
                "failed_jobs": failed_jobs,
                "indexers": indexers,
                "arr_health": slow["arr_health"],
            },
            "permissions": {
                "accounts": accounts,
                "presets": list(ROLE_PRESETS.values()),
                "editable_seerr_flags": EDITABLE_SEERR_FLAGS,
                "jellyfin_users": slow["jellyfin_users"],
                "jellyfin_sessions": fast["jellyfin_sessions"],
                "seerr_users": slow["seerr_users"],
            },
            "retention": fast["retention"],
            "storage": slow["storage"],
            "release": slow["release"],
            "upstreams": all_upstreams,
        }
