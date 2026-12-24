from __future__ import annotations

import http.cookiejar
import json
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def _json_request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    payload: Any = None,
    timeout: int = 15,
) -> Any:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return None
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise ApiError(f"{method} {url} -> HTTP {exc.code}: {body}", status=exc.code) from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"{method} {url} -> network error: {exc.reason}") from exc
    except OSError as exc:
        raise ApiError(f"{method} {url} -> OS error: {exc}") from exc


class QBitClient:
    """Minimal qBittorrent WebUI v2 API client using stdlib urllib."""

    def __init__(
        self, base_url: str, username: str, password: str, timeout: int = 15
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar)
        )
        self._authenticated = False

    def login(self) -> None:
        url = f"{self.base_url}/api/v2/auth/login"
        form = urllib.parse.urlencode(
            {"username": self.username, "password": self.password}
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip()
                if resp.status != 200 or (body and body.lower() != "ok."):
                    raise ApiError(f"qBittorrent login rejected: {body}", status=resp.status)
                self._authenticated = True
        except urllib.error.HTTPError as exc:
            raise ApiError(f"qBittorrent login HTTP {exc.code}", status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise ApiError(f"qBittorrent login network error: {exc.reason}") from exc

    def _ensure_auth(self) -> None:
        if not self._authenticated:
            if not self.password:
                # Support subnet-whitelisted qBittorrent WebUI without password auth
                self._authenticated = True
                return
            self.login()

    def _request_with_reauth(
        self, method: str, path: str, *, form: Optional[Dict[str, str]] = None
    ) -> Any:
        self._ensure_auth()
        url = f"{self.base_url}{path}"
        for attempt in range(2):
            data = None
            headers: Dict[str, str] = {
                "Origin": self.base_url,
                "Referer": f"{self.base_url}/",
            }
            if form is not None:
                data = urllib.parse.urlencode(form).encode("utf-8")
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace").strip()
                    if not raw:
                        return None
                    try:
                        return json.loads(raw)
                    except json.JSONDecodeError:
                        return raw
            except urllib.error.HTTPError as exc:
                if exc.code == 403 and attempt == 0 and self.password:
                    self._authenticated = False
                    self.login()
                    continue
                raise ApiError(
                    f"qBittorrent {method} {path} -> HTTP {exc.code}", status=exc.code
                ) from exc
            except urllib.error.URLError as exc:
                raise ApiError(
                    f"qBittorrent {method} {path} -> network error: {exc.reason}"
                ) from exc

    def list_torrents(self, category: Optional[str] = None) -> List[Dict[str, Any]]:
        path = "/api/v2/torrents/info"
        if category:
            path += f"?category={urllib.parse.quote(category)}"
        res = self._request_with_reauth("GET", path)
        return res if isinstance(res, list) else []

    def get_transfer_info(self) -> Dict[str, Any]:
        res = self._request_with_reauth("GET", "/api/v2/transfer/info")
        return res if isinstance(res, dict) else {}

    def apply_post_import_policy(self, torrent_hash: str, policy: str) -> None:
        thash = torrent_hash.lower()
        if policy == "keep":
            return
        if policy == "pause":
            try:
                self._request_with_reauth("POST", "/api/v2/torrents/stop", form={"hashes": thash})
            except ApiError as exc:
                if exc.status == 404:
                    self._request_with_reauth(
                        "POST", "/api/v2/torrents/pause", form={"hashes": thash}
                    )
                else:
                    raise
            return
        if policy == "delete_torrent":
            self._request_with_reauth(
                "POST",
                "/api/v2/torrents/delete",
                form={"hashes": thash, "deleteFiles": "false"},
            )
            return
        if policy == "delete_files":
            self._request_with_reauth(
                "POST",
                "/api/v2/torrents/delete",
                form={"hashes": thash, "deleteFiles": "true"},
            )
            return
        raise ValueError(f"Unsupported post-import policy: {policy}")


class ArrClient:
    """Radarr / Sonarr v3 API client."""

    def __init__(
        self, app_type: str, base_url: str, api_key: str, timeout: int = 15
    ) -> None:
        if app_type not in {"radarr", "sonarr"}:
            raise ValueError(f"Unsupported Arr app_type: {app_type}")
        self.app_type = app_type
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._opener = urllib.request.build_opener()

    @property
    def _headers(self) -> Dict[str, str]:
        return {"X-Api-Key": self.api_key}

    def _req(self, method: str, path: str, payload: Any = None) -> Any:
        return _json_request(
            self._opener,
            method,
            f"{self.base_url}{path}",
            headers=self._headers,
            payload=payload,
            timeout=self.timeout,
        )

    def submit_downloaded_scan(
        self, release_path: str, download_client_id: str, import_mode: str = "Copy"
    ) -> Dict[str, Any]:
        cmd_name = (
            "DownloadedMoviesScan"
            if self.app_type == "radarr"
            else "DownloadedEpisodesScan"
        )
        payload = {
            "name": cmd_name,
            "path": release_path,
            "downloadClientId": download_client_id.upper(),
            "importMode": import_mode,
        }
        res = self._req("POST", "/api/v3/command", payload=payload)
        if not isinstance(res, dict) or "id" not in res:
            raise ApiError(f"{self.app_type} {cmd_name} returned invalid response: {res}")
        return res

    def get_command(self, command_id: int) -> Dict[str, Any]:
        res = self._req("GET", f"/api/v3/command/{command_id}")
        if not isinstance(res, dict):
            raise ApiError(f"{self.app_type} get_command({command_id}) invalid response")
        return res

    def get_history_by_download_id(self, download_id: str) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode({"downloadId": download_id.upper(), "pageSize": 100})
        res = self._req("GET", f"/api/v3/history?{q}")
        if isinstance(res, dict) and isinstance(res.get("records"), list):
            return res["records"]
        if isinstance(res, list):
            return res
        return []

    def get_queue(self) -> List[Dict[str, Any]]:
        res = self._req("GET", "/api/v3/queue?pageSize=200")
        if isinstance(res, dict) and isinstance(res.get("records"), list):
            return res["records"]
        if isinstance(res, list):
            return res
        return []

    def list_quality_profiles(self) -> List[Dict[str, Any]]:
        res = self._req("GET", "/api/v3/qualityprofile")
        return res if isinstance(res, list) else []

    def get_health(self) -> List[Dict[str, Any]]:
        res = self._req("GET", "/api/v3/health")
        return res if isinstance(res, list) else []

    # Radarr endpoints
    def list_movies(self) -> List[Dict[str, Any]]:
        res = self._req("GET", "/api/v3/movie")
        return res if isinstance(res, list) else []

    def get_movie(self, movie_id: int) -> Dict[str, Any]:
        res = self._req("GET", f"/api/v3/movie/{movie_id}")
        if not isinstance(res, dict):
            raise ApiError(f"radarr get_movie({movie_id}) invalid response")
        return res

    def delete_movie(self, movie_id: int, delete_files: bool = False) -> None:
        flag = "true" if delete_files else "false"
        self._req("DELETE", f"/api/v3/movie/{movie_id}?deleteFiles={flag}")

    def unmonitor_movie(self, movie_id: int) -> None:
        movie = self.get_movie(movie_id)
        movie["monitored"] = False
        self._req("PUT", f"/api/v3/movie/{movie_id}", payload=movie)

    def delete_movie_file(self, movie_file_id: int) -> None:
        self._req("DELETE", f"/api/v3/moviefile/{movie_file_id}")

    # Sonarr endpoints
    def list_series(self) -> List[Dict[str, Any]]:
        res = self._req("GET", "/api/v3/series")
        return res if isinstance(res, list) else []

    def get_series(self, series_id: int) -> Dict[str, Any]:
        res = self._req("GET", f"/api/v3/series/{series_id}")
        if not isinstance(res, dict):
            raise ApiError(f"sonarr get_series({series_id}) invalid response")
        return res

    def delete_series(self, series_id: int, delete_files: bool = False) -> None:
        flag = "true" if delete_files else "false"
        self._req("DELETE", f"/api/v3/series/{series_id}?deleteFiles={flag}")

    def list_episodes(self, series_id: int) -> List[Dict[str, Any]]:
        res = self._req("GET", f"/api/v3/episode?seriesId={series_id}")
        return res if isinstance(res, list) else []

    def list_episode_files(self, series_id: int) -> List[Dict[str, Any]]:
        res = self._req("GET", f"/api/v3/episodefile?seriesId={series_id}")
        return res if isinstance(res, list) else []

    def get_episode_file(self, episode_file_id: int) -> Dict[str, Any]:
        res = self._req("GET", f"/api/v3/episodefile/{episode_file_id}")
        if not isinstance(res, dict):
            raise ApiError(f"sonarr get_episode_file({episode_file_id}) invalid response")
        return res

    def unmonitor_episodes(self, episode_ids: List[int]) -> None:
        if not episode_ids:
            return
        self._req(
            "PUT",
            "/api/v3/episode/monitor",
            payload={"episodeIds": episode_ids, "monitored": False},
        )

    def delete_episode_file(self, episode_file_id: int) -> None:
        self._req("DELETE", f"/api/v3/episodefile/{episode_file_id}")


class SeerrClient:
    """Seerr (Jellyseerr) v1 API client."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._opener = urllib.request.build_opener()

    @property
    def _headers(self) -> Dict[str, str]:
        return {"X-Api-Key": self.api_key}

    def list_requests(self, take: int = 100, filter_status: str = "approved") -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode({"take": take, "filter": filter_status})
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/api/v1/request?{q}",
            headers=self._headers,
            timeout=self.timeout,
        )
        if isinstance(res, dict) and isinstance(res.get("results"), list):
            return res["results"]
        return []

    def list_recent_requests(self, take: int = 50) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode({"take": take, "sort": "added"})
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/api/v1/request?{q}",
            headers=self._headers,
            timeout=self.timeout,
        )
        if isinstance(res, dict) and isinstance(res.get("results"), list):
            return res["results"]
        return []

    def list_users(self, take: int = 100) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode({"take": take})
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/api/v1/user?{q}",
            headers=self._headers,
            timeout=self.timeout,
        )
        if isinstance(res, dict) and isinstance(res.get("results"), list):
            return res["results"]
        return []

    def get_status(self) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/api/v1/status",
            headers=self._headers,
            timeout=self.timeout,
        )
        return res if isinstance(res, dict) else {}

    def import_from_jellyfin(self, jellyfin_user_ids: List[str]) -> List[Dict[str, Any]]:
        res = _json_request(
            self._opener,
            "POST",
            f"{self.base_url}/api/v1/user/import-from-jellyfin",
            headers=self._headers,
            payload={"jellyfinUserIds": jellyfin_user_ids},
            timeout=self.timeout,
        )
        return res if isinstance(res, list) else []

    def get_user_main_settings(self, user_id: int) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/api/v1/user/{int(user_id)}/settings/main",
            headers=self._headers,
            timeout=self.timeout,
        )
        return res if isinstance(res, dict) else {}

    def update_user_main_settings(self, user_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "POST",
            f"{self.base_url}/api/v1/user/{int(user_id)}/settings/main",
            headers=self._headers,
            payload=payload,
            timeout=self.timeout,
        )
        return res if isinstance(res, dict) else {}

    def update_user_permissions(self, user_id: int, permissions: int) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "POST",
            f"{self.base_url}/api/v1/user/{int(user_id)}/settings/permissions",
            headers=self._headers,
            payload={"permissions": int(permissions)},
            timeout=self.timeout,
        )
        return res if isinstance(res, dict) else {}

    def delete_user(self, user_id: int) -> None:
        _json_request(
            self._opener,
            "DELETE",
            f"{self.base_url}/api/v1/user/{int(user_id)}",
            headers=self._headers,
            timeout=self.timeout,
        )

    def list_user_requests(self, user_id: int, take: int = 50) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode({"take": take, "skip": 0})
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/api/v1/user/{int(user_id)}/requests?{q}",
            headers=self._headers,
            timeout=self.timeout,
        )
        if isinstance(res, dict) and isinstance(res.get("results"), list):
            return res["results"]
        return []

    def delete_request(self, request_id: int) -> None:
        _json_request(
            self._opener,
            "DELETE",
            f"{self.base_url}/api/v1/request/{request_id}",
            headers=self._headers,
            timeout=self.timeout,
        )


class JellyfinClient:
    """Jellyfin REST API client using standard MediaBrowser Authorization header."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._opener = urllib.request.build_opener()

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": (
                'MediaBrowser Client="OrbitWorker", Device="Worker", '
                f'DeviceId="orbit-worker", Version="1.0.0", Token="{self.api_key}"'
            )
        }

    def list_users(self) -> List[Dict[str, Any]]:
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/Users",
            headers=self._headers,
            timeout=self.timeout,
        )
        if not isinstance(res, list):
            raise ApiError("Jellyfin /Users returned non-list payload")
        return res

    def list_sessions(self) -> List[Dict[str, Any]]:
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/Sessions",
            headers=self._headers,
            timeout=self.timeout,
        )
        if not isinstance(res, list):
            raise ApiError("Jellyfin /Sessions returned non-list payload")
        return res

    def list_user_items(self, user_id: str) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode(
            {
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Episode",
                "Fields": "Path,UserData",
            }
        )
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/Users/{urllib.parse.quote(user_id)}/Items?{q}",
            headers=self._headers,
            timeout=self.timeout,
        )
        if isinstance(res, dict) and isinstance(res.get("Items"), list):
            return res["Items"]
        if isinstance(res, list):
            return res
        raise ApiError(f"Jellyfin /Users/{user_id}/Items returned invalid payload")

    def refresh_library(self) -> None:
        _json_request(
            self._opener,
            "POST",
            f"{self.base_url}/Library/Refresh",
            headers=self._headers,
            timeout=self.timeout,
        )

    def get_user(self, user_id: str) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/Users/{urllib.parse.quote(user_id)}",
            headers=self._headers,
            timeout=self.timeout,
        )
        if not isinstance(res, dict):
            raise ApiError(f"Jellyfin GET /Users/{user_id} returned invalid payload")
        return res

    def create_user(self, name: str, password: str) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "POST",
            f"{self.base_url}/Users/New",
            headers=self._headers,
            payload={"Name": name, "Password": password},
            timeout=self.timeout,
        )
        if not isinstance(res, dict) or not res.get("Id"):
            raise ApiError("Jellyfin POST /Users/New returned invalid user payload")
        return res

    def update_user_policy(self, user_id: str, policy: Dict[str, Any]) -> None:
        _json_request(
            self._opener,
            "POST",
            f"{self.base_url}/Users/{urllib.parse.quote(user_id)}/Policy",
            headers=self._headers,
            payload=policy,
            timeout=self.timeout,
        )

    def set_user_password(self, user_id: str, new_password: str) -> None:
        _json_request(
            self._opener,
            "POST",
            f"{self.base_url}/Users/{urllib.parse.quote(user_id)}/Password",
            headers=self._headers,
            payload={"NewPw": new_password, "ResetPassword": False},
            timeout=self.timeout,
        )

    def delete_user(self, user_id: str) -> None:
        _json_request(
            self._opener,
            "DELETE",
            f"{self.base_url}/Users/{urllib.parse.quote(user_id)}",
            headers=self._headers,
            timeout=self.timeout,
        )


class ProwlarrClient:
    """Read-only Prowlarr v1 API client for indexer health observability."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._opener = urllib.request.build_opener()

    @property
    def _headers(self) -> Dict[str, str]:
        return {"X-Api-Key": self.api_key}

    def _req(self, path: str) -> Any:
        return _json_request(
            self._opener,
            "GET",
            f"{self.base_url}{path}",
            headers=self._headers,
            timeout=self.timeout,
        )

    def list_indexers(self) -> List[Dict[str, Any]]:
        res = self._req("/api/v1/indexer")
        return res if isinstance(res, list) else []

    def list_indexer_statuses(self) -> List[Dict[str, Any]]:
        res = self._req("/api/v1/indexerstatus")
        return res if isinstance(res, list) else []

    def get_health(self) -> List[Dict[str, Any]]:
        res = self._req("/api/v1/health")
        return res if isinstance(res, list) else []


class GluetunClient:
    """Read-only Gluetun internal HTTP control server client."""

    def __init__(self, base_url: str, timeout: int = 5) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._opener = urllib.request.build_opener()

    def get_vpn_status(self) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/v1/vpn/status",
            timeout=self.timeout,
        )
        return res if isinstance(res, dict) else {}

    def get_public_ip(self) -> Dict[str, Any]:
        res = _json_request(
            self._opener,
            "GET",
            f"{self.base_url}/v1/publicip/ip",
            timeout=self.timeout,
        )
        return res if isinstance(res, dict) else {}
