from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional

from .clients import ApiError, ArrClient, JellyfinClient, SeerrClient
from .config import WorkerConfig
from .db import StateStore
from .observability import (
    SEERR_MEDIA_STATUS,
    SEERR_PERMISSION_BITS,
    SEERR_REQUEST_STATUS,
    decode_seerr_permissions,
)

logger = logging.getLogger("orbit_worker.user_admin")

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{2,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SEERR_BIT_BY_NAME: Dict[str, int] = {name: bit for bit, name in SEERR_PERMISSION_BITS}

EDITABLE_SEERR_FLAGS: List[Dict[str, Any]] = [
    {"flag": "REQUEST", "label": "Request Media", "description": "Can submit movie & TV requests"},
    {"flag": "AUTO_APPROVE", "label": "Auto-Approve", "description": "Requests start downloading automatically"},
    {"flag": "REQUEST_4K", "label": "Request 4K", "description": "Allow requesting 4K HDR releases"},
    {"flag": "REQUEST_ADVANCED", "label": "Advanced Profiles", "description": "Choose quality profile per request"},
    {"flag": "REQUEST_VIEW", "label": "View All Requests", "description": "See requests from other users"},
    {"flag": "MANAGE_REQUESTS", "label": "Manage Requests", "description": "Approve, decline, or remove requests"},
    {"flag": "AUTO_APPROVE_4K", "label": "Auto-Approve 4K", "description": "Auto-approve 4K requests"},
    {"flag": "ADMIN", "label": "Seerr Admin", "description": "Full Seerr administrative privileges"},
]

ROLE_PRESETS: Dict[str, Dict[str, Any]] = {
    "standard": {
        "id": "standard",
        "label": "Standard Viewer",
        "description": "Stream, Streamyfin offline downloads, request & auto-approve 720p/1080p",
        "jellyfin": {
            "is_admin": False,
            "enable_content_downloading": True,
            "enable_media_playback": True,
            "is_disabled": False,
        },
        "seerr_flags": [
            "REQUEST",
            "AUTO_APPROVE",
            "REQUEST_ADVANCED",
            "REQUEST_VIEW",
            "REQUEST_MOVIE",
            "REQUEST_TV",
        ],
    },
    "power_4k": {
        "id": "power_4k",
        "label": "Power User (4K)",
        "description": "Standard Viewer plus 4K HDR requests and auto-approve",
        "jellyfin": {
            "is_admin": False,
            "enable_content_downloading": True,
            "enable_media_playback": True,
            "is_disabled": False,
        },
        "seerr_flags": [
            "REQUEST",
            "AUTO_APPROVE",
            "REQUEST_4K",
            "AUTO_APPROVE_4K",
            "REQUEST_ADVANCED",
            "REQUEST_VIEW",
            "REQUEST_MOVIE",
            "REQUEST_TV",
        ],
    },
    "approval_required": {
        "id": "approval_required",
        "label": "Guest (Needs Approval)",
        "description": "Can stream and submit requests; admin must approve before download",
        "jellyfin": {
            "is_admin": False,
            "enable_content_downloading": False,
            "enable_media_playback": True,
            "is_disabled": False,
        },
        "seerr_flags": [
            "REQUEST",
            "REQUEST_MOVIE",
            "REQUEST_TV",
        ],
    },
    "admin": {
        "id": "admin",
        "label": "Administrator",
        "description": "Full Jellyfin & Seerr admin permissions",
        "jellyfin": {
            "is_admin": True,
            "enable_content_downloading": True,
            "enable_media_playback": True,
            "is_disabled": False,
        },
        "seerr_flags": ["ADMIN"],
    },
}


class UserAdminError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _norm_guid(raw: Optional[str]) -> str:
    return str(raw or "").replace("-", "").strip().lower()


def encode_seerr_permissions(flags: List[str]) -> int:
    mask = 0
    for f in flags:
        name = str(f or "").strip().upper()
        if not name:
            continue
        if name not in SEERR_BIT_BY_NAME:
            raise UserAdminError(400, f"Unknown Seerr permission flag: {name}")
        mask |= SEERR_BIT_BY_NAME[name]
    return mask


def merge_accounts(
    jellyfin_users: List[Dict[str, Any]], seerr_users: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Merge Jellyfin and Seerr user projections into unified account records."""
    seerr_by_jf: Dict[str, Dict[str, Any]] = {}
    seerr_by_name: Dict[str, Dict[str, Any]] = {}
    matched_seerr_ids: set[int] = set()

    for su in seerr_users:
        jf_uid = _norm_guid(su.get("jellyfin_user_id"))
        if jf_uid:
            seerr_by_jf[jf_uid] = su
        uname = str(su.get("username") or su.get("display_name") or "").strip().lower()
        if uname:
            seerr_by_name[uname] = su

    accounts: List[Dict[str, Any]] = []
    for jf in jellyfin_users:
        jf_id = str(jf.get("id") or "")
        jf_norm = _norm_guid(jf_id)
        name = str(jf.get("name") or "unknown")
        su = seerr_by_jf.get(jf_norm) or seerr_by_name.get(name.lower())
        if su and su.get("id") is not None:
            matched_seerr_ids.add(int(su["id"]))

        seerr_id = int(su["id"]) if su and su.get("id") is not None else None
        is_protected = (seerr_id == 1) or (name.lower() == "root")
        key = f"jf:{jf_id}" if jf_id else f"seerr:{seerr_id}"
        accounts.append(
            {
                "key": key,
                "username": name,
                "email": (su or {}).get("email") or None,
                "jellyfin_id": jf_id or None,
                "seerr_id": seerr_id,
                "linked": bool(jf_id and seerr_id is not None),
                "protected": is_protected,
                "jellyfin_policy": {
                    "is_admin": bool(jf.get("is_admin")),
                    "enable_content_downloading": bool(jf.get("enable_content_downloading")),
                    "enable_media_playback": bool(jf.get("enable_media_playback", True)),
                    "is_disabled": bool(jf.get("is_disabled")),
                },
                "seerr_permissions_mask": int((su or {}).get("permissions_mask") or 0),
                "seerr_permissions": list((su or {}).get("permissions") or []),
                "request_count": int((su or {}).get("request_count") or 0),
                "last_activity_date": jf.get("last_activity_date"),
                "last_login_date": jf.get("last_login_date"),
            }
        )

    for su in seerr_users:
        sid = su.get("id")
        if sid is not None and int(sid) in matched_seerr_ids:
            continue
        seerr_id = int(sid) if sid is not None else None
        uname = str(su.get("username") or su.get("display_name") or f"user-{seerr_id}")
        accounts.append(
            {
                "key": f"seerr:{seerr_id}",
                "username": uname,
                "email": su.get("email") or None,
                "jellyfin_id": None,
                "seerr_id": seerr_id,
                "linked": False,
                "protected": (seerr_id == 1) or (uname.lower() == "root"),
                "jellyfin_policy": None,
                "seerr_permissions_mask": int(su.get("permissions_mask") or 0),
                "seerr_permissions": list(su.get("permissions") or []),
                "request_count": int(su.get("request_count") or 0),
                "last_activity_date": None,
                "last_login_date": None,
            }
        )

    accounts.sort(key=lambda a: (not a["protected"], a["username"].lower()))
    return accounts


class UserAdminManager:
    """Scoped dual-provisioning user management across Jellyfin and Seerr."""

    def __init__(
        self,
        config: WorkerConfig,
        store: StateStore,
        jellyfin: Optional[JellyfinClient],
        seerr: Optional[SeerrClient],
        radarr: Optional[ArrClient] = None,
        sonarr: Optional[ArrClient] = None,
        *,
        on_mutate: Optional[Callable[[], None]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.jellyfin = jellyfin
        self.seerr = seerr
        self.radarr = radarr
        self.sonarr = sonarr
        self.on_mutate = on_mutate
        self.clock = clock

    def _require_clients(self) -> tuple[JellyfinClient, SeerrClient]:
        if self.jellyfin is None or not self.config.jellyfin_api_key:
            raise UserAdminError(503, "Jellyfin client is not configured")
        if self.seerr is None or not self.config.seerr_api_key:
            raise UserAdminError(503, "Seerr client is not configured")
        return self.jellyfin, self.seerr

    def _notify_mutation(self) -> None:
        if self.on_mutate is not None:
            try:
                self.on_mutate()
            except Exception:  # noqa: BLE001
                pass

    def list_accounts(self) -> List[Dict[str, Any]]:
        jf_client, seerr_client = self._require_clients()
        try:
            raw_jf = jf_client.list_users()
            raw_seerr = seerr_client.list_users(take=200)
        except ApiError as exc:
            raise UserAdminError(502, f"Failed to fetch users: {exc}") from exc

        jf_proj = []
        for u in raw_jf:
            pol = u.get("Policy") or {}
            jf_proj.append(
                {
                    "id": str(u.get("Id") or ""),
                    "name": str(u.get("Name") or "unknown"),
                    "is_admin": bool(pol.get("IsAdministrator")),
                    "enable_content_downloading": bool(pol.get("EnableContentDownloading")),
                    "enable_media_playback": bool(pol.get("EnableMediaPlayback", True)),
                    "is_disabled": bool(pol.get("IsDisabled")),
                    "last_activity_date": u.get("LastActivityDate"),
                    "last_login_date": u.get("LastLoginDate"),
                }
            )

        seerr_proj = []
        for u in raw_seerr:
            mask = int(u.get("permissions") or 0)
            seerr_proj.append(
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
                    "jellyfin_user_id": u.get("jellyfinUserId"),
                    "permissions_mask": mask,
                    "permissions": decode_seerr_permissions(mask),
                    "request_count": int(u.get("requestCount") or 0),
                }
            )

        return merge_accounts(jf_proj, seerr_proj)

    def _find_account(self, key: str) -> Dict[str, Any]:
        norm_key = str(key or "").strip()
        accounts = self.list_accounts()
        for acc in accounts:
            if (
                acc["key"] == norm_key
                or (acc["jellyfin_id"] and _norm_guid(acc["jellyfin_id"]) == _norm_guid(norm_key))
                or (acc["seerr_id"] is not None and str(acc["seerr_id"]) == norm_key)
                or acc["username"].lower() == norm_key.lower()
            ):
                return acc
        raise UserAdminError(404, f"User not found: {key}")

    def create_user(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        jf_client, seerr_client = self._require_clients()

        username = str(payload.get("username") or "").strip()
        email = str(payload.get("email") or "").strip()
        password = str(payload.get("password") or "")
        preset_id = str(payload.get("preset") or "").strip().lower()

        if not USERNAME_RE.match(username):
            raise UserAdminError(
                400,
                "Username must be 2-32 characters (letters, numbers, '.', '_', '-').",
            )
        if email and not EMAIL_RE.match(email):
            raise UserAdminError(400, "Invalid email address format.")
        if len(password) < 8:
            raise UserAdminError(400, "Password must be at least 8 characters long.")

        existing = self.list_accounts()
        for acc in existing:
            if acc["username"].lower() == username.lower():
                raise UserAdminError(409, f"Username '{username}' already exists.")
            if email and acc.get("email") and str(acc["email"]).lower() == email.lower():
                raise UserAdminError(409, f"Email '{email}' is already used by another user.")

        preset = ROLE_PRESETS.get(preset_id) if preset_id else ROLE_PRESETS["standard"]
        if preset is None:
            raise UserAdminError(400, f"Unknown role preset: {preset_id}")

        jf_opts = dict(preset["jellyfin"])
        if isinstance(payload.get("jellyfin_policy"), dict):
            for field in (
                "is_admin",
                "enable_content_downloading",
                "enable_media_playback",
                "is_disabled",
            ):
                if field in payload["jellyfin_policy"]:
                    jf_opts[field] = bool(payload["jellyfin_policy"][field])

        if isinstance(payload.get("seerr_permissions"), list):
            seerr_mask = encode_seerr_permissions(payload["seerr_permissions"])
        elif isinstance(payload.get("seerr_permissions_mask"), int):
            seerr_mask = int(payload["seerr_permissions_mask"])
        else:
            seerr_mask = encode_seerr_permissions(preset["seerr_flags"])

        # Step 1: Create user in Jellyfin
        try:
            jf_user = jf_client.create_user(username, password)
        except ApiError as exc:
            raise UserAdminError(502, f"Jellyfin user creation failed: {exc}") from exc

        jf_id = str(jf_user["Id"])

        # Step 2: Apply Jellyfin policy (preserving defaults from newly created user)
        try:
            policy = dict(jf_user.get("Policy") or {})
            policy["IsAdministrator"] = bool(jf_opts["is_admin"])
            policy["EnableContentDownloading"] = bool(jf_opts["enable_content_downloading"])
            policy["EnableMediaPlayback"] = bool(jf_opts["enable_media_playback"])
            policy["IsDisabled"] = bool(jf_opts["is_disabled"])
            policy["EnableAllFolders"] = True
            jf_client.update_user_policy(jf_id, policy)
        except ApiError as exc:
            try:
                jf_client.delete_user(jf_id)
            except ApiError:
                pass
            raise UserAdminError(502, f"Jellyfin policy update failed (rolled back): {exc}") from exc

        # Step 3: Import Jellyfin user into Seerr (rollback Jellyfin user on failure)
        seerr_id: Optional[int] = None
        try:
            imported = seerr_client.import_from_jellyfin([jf_id])
            if imported and imported[0].get("id") is not None:
                seerr_id = int(imported[0]["id"])
            else:
                # Fallback lookup in case Seerr returned empty array
                for su in seerr_client.list_users(take=200):
                    if _norm_guid(su.get("jellyfinUserId")) == _norm_guid(jf_id):
                        seerr_id = int(su["id"])
                        break
            if seerr_id is None:
                raise ApiError("Seerr import-from-jellyfin did not return a user ID")
        except ApiError as exc:
            try:
                jf_client.delete_user(jf_id)
            except ApiError:
                pass
            raise UserAdminError(502, f"Seerr user import failed (rolled back Jellyfin user): {exc}") from exc

        # Step 4: Set email / username & permissions in Seerr
        try:
            if email:
                seerr_client.update_user_main_settings(
                    seerr_id, {"email": email, "username": username}
                )
            seerr_client.update_user_permissions(seerr_id, seerr_mask)
        except ApiError as exc:
            logger.warning("Created user '%s' (seerr=%d) but failed setting email/permissions: %s", username, seerr_id, exc)
            raise UserAdminError(
                502,
                f"User created in Jellyfin & Seerr, but applying Seerr email/permissions failed: {exc}",
            ) from exc

        now = self.clock()
        self.store.record_event(
            event_type="admin_user_created",
            requester_id="admin",
            media_id=jf_id,
            media_type="user",
            reason=f"Created Kino user '{username}' (Seerr #{seerr_id}, offline_dl={jf_opts['enable_content_downloading']})",
            details={
                "username": username,
                "email": email or None,
                "jellyfin_id": jf_id,
                "seerr_id": seerr_id,
                "seerr_permissions": decode_seerr_permissions(seerr_mask),
                "jellyfin_policy": jf_opts,
            },
            now=now,
        )
        self._notify_mutation()
        logger.info("Admin created Kino user '%s' (jf=%s, seerr=%d)", username, jf_id, seerr_id)
        return self._find_account(f"jf:{jf_id}")

    def update_user(self, key: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        jf_client, seerr_client = self._require_clients()
        acc = self._find_account(key)

        jf_policy_updates = payload.get("jellyfin_policy")
        if isinstance(jf_policy_updates, dict) and acc["jellyfin_id"]:
            if acc["protected"]:
                if jf_policy_updates.get("is_disabled") is True:
                    raise UserAdminError(403, "Cannot disable the primary owner account.")
                if jf_policy_updates.get("is_admin") is False:
                    raise UserAdminError(403, "Cannot remove administrator rights from the primary owner.")
            try:
                live_jf = jf_client.get_user(acc["jellyfin_id"])
                policy = dict(live_jf.get("Policy") or {})
                if "is_admin" in jf_policy_updates:
                    policy["IsAdministrator"] = bool(jf_policy_updates["is_admin"])
                if "enable_content_downloading" in jf_policy_updates:
                    policy["EnableContentDownloading"] = bool(
                        jf_policy_updates["enable_content_downloading"]
                    )
                if "enable_media_playback" in jf_policy_updates:
                    policy["EnableMediaPlayback"] = bool(jf_policy_updates["enable_media_playback"])
                if "is_disabled" in jf_policy_updates:
                    policy["IsDisabled"] = bool(jf_policy_updates["is_disabled"])
                jf_client.update_user_policy(acc["jellyfin_id"], policy)
            except ApiError as exc:
                raise UserAdminError(502, f"Jellyfin policy update failed: {exc}") from exc

        new_password = payload.get("password")
        password_changed = False
        if new_password is not None and str(new_password) != "":
            if len(str(new_password)) < 8:
                raise UserAdminError(400, "New password must be at least 8 characters long.")
            if not acc["jellyfin_id"]:
                raise UserAdminError(400, "Cannot reset password: user has no linked Jellyfin account.")
            try:
                jf_client.set_user_password(acc["jellyfin_id"], str(new_password))
                password_changed = True
            except ApiError as exc:
                raise UserAdminError(502, f"Jellyfin password update failed: {exc}") from exc

        if acc["seerr_id"] is not None:
            if "email" in payload:
                email = str(payload.get("email") or "").strip()
                if email and not EMAIL_RE.match(email):
                    raise UserAdminError(400, "Invalid email address format.")
                if email and not acc["protected"]:
                    try:
                        seerr_client.update_user_main_settings(
                            acc["seerr_id"], {"email": email, "username": acc["username"]}
                        )
                    except ApiError as exc:
                        raise UserAdminError(502, f"Seerr email update failed: {exc}") from exc

            if "seerr_permissions" in payload or "seerr_permissions_mask" in payload:
                if acc["protected"]:
                    raise UserAdminError(403, "Cannot modify Seerr permissions on the primary owner account.")
                if isinstance(payload.get("seerr_permissions"), list):
                    mask = encode_seerr_permissions(payload["seerr_permissions"])
                else:
                    mask = int(payload["seerr_permissions_mask"])
                try:
                    seerr_client.update_user_permissions(acc["seerr_id"], mask)
                except ApiError as exc:
                    raise UserAdminError(502, f"Seerr permissions update failed: {exc}") from exc

        now = self.clock()
        self.store.record_event(
            event_type="admin_user_updated",
            requester_id="admin",
            media_id=acc["jellyfin_id"] or str(acc["seerr_id"]),
            media_type="user",
            reason=f"Updated Kino user '{acc['username']}'"
            + (" (password reset)" if password_changed else ""),
            details={
                "username": acc["username"],
                "password_changed": password_changed,
                "jellyfin_id": acc["jellyfin_id"],
                "seerr_id": acc["seerr_id"],
            },
            now=now,
        )
        self._notify_mutation()
        return self._find_account(acc["key"])

    def remove_user(self, key: str, mode: str = "delete") -> Dict[str, Any]:
        if mode not in {"delete", "disable"}:
            raise UserAdminError(400, f"Invalid removal mode '{mode}'; expected 'delete' or 'disable'.")

        jf_client, seerr_client = self._require_clients()
        accounts = self.list_accounts()
        acc = self._find_account(key)

        if acc["protected"]:
            raise UserAdminError(403, "Primary owner/root account cannot be disabled or removed.")

        # Prevent removing/disabling the last active Jellyfin administrator
        if acc.get("jellyfin_policy") and acc["jellyfin_policy"].get("is_admin"):
            other_admins = [
                a
                for a in accounts
                if a["key"] != acc["key"]
                and a.get("jellyfin_policy")
                and a["jellyfin_policy"].get("is_admin")
                and not a["jellyfin_policy"].get("is_disabled")
            ]
            if not other_admins:
                raise UserAdminError(403, "Cannot remove or disable the last active administrator.")

        if mode == "disable":
            if acc["jellyfin_id"]:
                try:
                    live_jf = jf_client.get_user(acc["jellyfin_id"])
                    policy = dict(live_jf.get("Policy") or {})
                    policy["IsDisabled"] = True
                    policy["EnableContentDownloading"] = False
                    jf_client.update_user_policy(acc["jellyfin_id"], policy)
                except ApiError as exc:
                    raise UserAdminError(502, f"Jellyfin disable failed: {exc}") from exc
            if acc["seerr_id"] is not None:
                try:
                    seerr_client.update_user_permissions(acc["seerr_id"], 0)
                except ApiError as exc:
                    raise UserAdminError(502, f"Seerr permission revoke failed: {exc}") from exc
            event_type = "admin_user_disabled"
            reason = f"Disabled Kino user '{acc['username']}' across Jellyfin & Seerr"
        else:
            if acc["seerr_id"] is not None:
                try:
                    seerr_client.delete_user(acc["seerr_id"])
                except ApiError as exc:
                    raise UserAdminError(502, f"Seerr user deletion failed: {exc}") from exc
            if acc["jellyfin_id"]:
                try:
                    jf_client.delete_user(acc["jellyfin_id"])
                except ApiError as exc:
                    raise UserAdminError(502, f"Jellyfin user deletion failed: {exc}") from exc
            event_type = "admin_user_deleted"
            reason = f"Deleted Kino user '{acc['username']}' from Jellyfin & Seerr"

        self.store.record_event(
            event_type=event_type,
            requester_id="admin",
            media_id=acc["jellyfin_id"] or str(acc["seerr_id"]),
            media_type="user",
            reason=reason,
            details={"username": acc["username"], "mode": mode},
            now=self.clock(),
        )
        self._notify_mutation()
        return {"ok": True, "username": acc["username"], "mode": mode}

    def list_user_requests(self, seerr_user_id: int) -> List[Dict[str, Any]]:
        _, seerr_client = self._require_clients()
        try:
            raw_reqs = seerr_client.list_user_requests(int(seerr_user_id), take=100)
        except ApiError as exc:
            raise UserAdminError(502, f"Failed to fetch user requests: {exc}") from exc

        movies_by_tmdb: Dict[int, Dict[str, Any]] = {}
        radarr_profiles: Dict[int, str] = {}
        if self.radarr is not None:
            try:
                for p in self.radarr.list_quality_profiles():
                    if p.get("id") is not None:
                        radarr_profiles[int(p["id"])] = str(p.get("name") or f"Profile {p['id']}")
                for m in self.radarr.list_movies():
                    if m.get("tmdbId") is not None:
                        movies_by_tmdb[int(m["tmdbId"])] = m
            except ApiError:
                pass

        series_by_tmdb: Dict[int, Dict[str, Any]] = {}
        series_by_tvdb: Dict[int, Dict[str, Any]] = {}
        sonarr_profiles: Dict[int, str] = {}
        if self.sonarr is not None:
            try:
                for p in self.sonarr.list_quality_profiles():
                    if p.get("id") is not None:
                        sonarr_profiles[int(p["id"])] = str(p.get("name") or f"Profile {p['id']}")
                for s in self.sonarr.list_series():
                    if s.get("tmdbId") is not None:
                        series_by_tmdb[int(s["tmdbId"])] = s
                    if s.get("tvdbId") is not None:
                        series_by_tvdb[int(s["tvdbId"])] = s
            except ApiError:
                pass

        items: List[Dict[str, Any]] = []
        for req in raw_reqs:
            media = req.get("media") or {}
            mtype = str(req.get("type") or media.get("mediaType") or "unknown").lower()
            tmdb_id = int(media["tmdbId"]) if media.get("tmdbId") is not None else None
            tvdb_id = int(media["tvdbId"]) if media.get("tvdbId") is not None else None

            arr_info = None
            if mtype == "movie" and tmdb_id is not None:
                arr_info = movies_by_tmdb.get(tmdb_id)
            elif mtype == "tv":
                arr_info = (series_by_tvdb.get(tvdb_id) if tvdb_id is not None else None) or (
                    series_by_tmdb.get(tmdb_id) if tmdb_id is not None else None
                )

            title = (arr_info or {}).get("title") or f"{mtype.upper()} #{tmdb_id or tvdb_id or req.get('id')}"
            profile_id = req.get("profileId") or (arr_info or {}).get("qualityProfileId")
            profile_map = radarr_profiles if mtype == "movie" else sonarr_profiles
            profile_name = profile_map.get(int(profile_id)) if profile_id is not None else None

            status_num = int(req.get("status") or 0)
            media_status_num = int(media.get("status") or 0)
            items.append(
                {
                    "id": req.get("id"),
                    "media_type": mtype,
                    "title": title,
                    "year": (arr_info or {}).get("year"),
                    "tmdb_id": tmdb_id,
                    "tvdb_id": tvdb_id,
                    "status_label": SEERR_REQUEST_STATUS.get(status_num, str(status_num)),
                    "media_status_label": SEERR_MEDIA_STATUS.get(
                        media_status_num, str(media_status_num)
                    ),
                    "profile_id": profile_id,
                    "profile_name": profile_name,
                    "created_at": req.get("createdAt"),
                    "updated_at": req.get("updatedAt"),
                }
            )
        return items
