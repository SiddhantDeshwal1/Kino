from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any, Callable, Dict, Optional
import urllib.parse

from .user_admin import EDITABLE_SEERR_FLAGS, ROLE_PRESETS, UserAdminError, UserAdminManager

MAX_JSON_BODY_BYTES = 16 * 1024


class HealthServer:
    """
    Minimal stdlib headless HTTP server (no UI) bound strictly to 127.0.0.1:8099:
      - GET/HEAD /healthz, /readyz -> worker readiness probe
      - GET/HEAD /api/v1/snapshot -> cached, secret-redacted Kino operational snapshot
      - Scoped user admin API (Jellyfin + Seerr user management only):
          GET    /api/v1/admin/users
          POST   /api/v1/admin/users
          GET    /api/v1/admin/users/<seerr_id>/requests
          PUT    /api/v1/admin/users/<key>
          DELETE /api/v1/admin/users/<key>[?mode=delete|disable]
    All other mutating requests are rejected with 405 Method Not Allowed.
    """

    def __init__(
        self,
        host: str,
        port: int,
        status_provider: Callable[[], Dict[str, Any]],
        snapshot_provider: Optional[Callable[[], Dict[str, Any]]] = None,
        user_admin: Optional[UserAdminManager] = None,
    ) -> None:
        self.host = host
        self.port = port
        self.status_provider = status_provider
        self.snapshot_provider = snapshot_provider
        self.user_admin = user_admin
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        provider = self.status_provider
        snap_provider = self.snapshot_provider
        admin_mgr = self.user_admin

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, payload: Dict[str, Any], head_only: bool = False) -> None:
                body = json.dumps(payload, sort_keys=True).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)

            def _read_json_body(self) -> Dict[str, Any]:
                raw_len = self.headers.get("Content-Length")
                try:
                    length = int(raw_len or 0)
                except ValueError as exc:
                    raise UserAdminError(400, "Invalid Content-Length header") from exc
                if length <= 0:
                    return {}
                if length > MAX_JSON_BODY_BYTES:
                    raise UserAdminError(413, "Request payload too large")
                raw = self.rfile.read(length)
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise UserAdminError(400, "Invalid JSON request body") from exc
                if not isinstance(parsed, dict):
                    raise UserAdminError(400, "JSON body must be an object")
                return parsed

            def _handle_read(self, head_only: bool) -> None:
                parsed_url = urllib.parse.urlsplit(self.path)
                path = parsed_url.path

                if path in {"/healthz", "/readyz"}:
                    status = provider()
                    code = 200 if bool(status.get("ok", False)) else 503
                    self._send_json(code, status, head_only=head_only)
                    return

                if path == "/api/v1/snapshot":
                    if snap_provider is None:
                        self._send_json(
                            503,
                            {"error": "Snapshot provider unavailable"},
                            head_only=head_only,
                        )
                        return
                    try:
                        payload = snap_provider()
                    except Exception as exc:  # noqa: BLE001
                        self._send_json(
                            500,
                            {"error": f"Snapshot collection failed: {exc}"},
                            head_only=head_only,
                        )
                        return
                    self._send_json(200, payload, head_only=head_only)
                    return

                if path == "/api/v1/admin/users":
                    if admin_mgr is None:
                        self._send_json(503, {"error": "User admin unavailable"}, head_only=head_only)
                        return
                    try:
                        accounts = admin_mgr.list_accounts()
                        self._send_json(
                            200,
                            {
                                "accounts": accounts,
                                "presets": list(ROLE_PRESETS.values()),
                                "editable_seerr_flags": EDITABLE_SEERR_FLAGS,
                            },
                            head_only=head_only,
                        )
                    except UserAdminError as exc:
                        self._send_json(exc.status, {"error": str(exc)}, head_only=head_only)
                    return

                if path.startswith("/api/v1/admin/users/") and path.endswith("/requests"):
                    if admin_mgr is None:
                        self._send_json(503, {"error": "User admin unavailable"}, head_only=head_only)
                        return
                    raw_id = path[len("/api/v1/admin/users/") : -len("/requests")].strip("/")
                    try:
                        seerr_uid = int(urllib.parse.unquote(raw_id))
                    except ValueError:
                        self._send_json(400, {"error": "Invalid Seerr user ID"}, head_only=head_only)
                        return
                    try:
                        reqs = admin_mgr.list_user_requests(seerr_uid)
                        self._send_json(
                            200,
                            {"seerr_user_id": seerr_uid, "requests": reqs},
                            head_only=head_only,
                        )
                    except UserAdminError as exc:
                        self._send_json(exc.status, {"error": str(exc)}, head_only=head_only)
                    return

                self._send_json(404, {"error": "Not found"}, head_only=head_only)

            def do_GET(self) -> None:  # noqa: N802
                self._handle_read(head_only=False)

            def do_HEAD(self) -> None:  # noqa: N802
                self._handle_read(head_only=True)

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                if path != "/api/v1/admin/users":
                    self._send_json(405, {"error": "Method not allowed; read-only endpoint"})
                    return
                if admin_mgr is None:
                    self._send_json(503, {"error": "User admin unavailable"})
                    return
                try:
                    body = self._read_json_body()
                    account = admin_mgr.create_user(body)
                    self._send_json(201, {"ok": True, "account": account})
                except UserAdminError as exc:
                    self._send_json(exc.status, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"error": f"User creation failed: {exc}"})

            def do_PUT(self) -> None:  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                if not path.startswith("/api/v1/admin/users/"):
                    self._send_json(405, {"error": "Method not allowed; read-only endpoint"})
                    return
                raw_key = path[len("/api/v1/admin/users/") :].strip("/")
                if not raw_key or "/" in raw_key:
                    self._send_json(404, {"error": "User key missing"})
                    return
                if admin_mgr is None:
                    self._send_json(503, {"error": "User admin unavailable"})
                    return
                try:
                    body = self._read_json_body()
                    account = admin_mgr.update_user(urllib.parse.unquote(raw_key), body)
                    self._send_json(200, {"ok": True, "account": account})
                except UserAdminError as exc:
                    self._send_json(exc.status, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"error": f"User update failed: {exc}"})

            def do_DELETE(self) -> None:  # noqa: N802
                parsed_url = urllib.parse.urlsplit(self.path)
                path = parsed_url.path
                if not path.startswith("/api/v1/admin/users/"):
                    self._send_json(405, {"error": "Method not allowed; read-only endpoint"})
                    return
                raw_key = path[len("/api/v1/admin/users/") :].strip("/")
                if not raw_key or "/" in raw_key:
                    self._send_json(404, {"error": "User key missing"})
                    return
                if admin_mgr is None:
                    self._send_json(503, {"error": "User admin unavailable"})
                    return
                qs = urllib.parse.parse_qs(parsed_url.query)
                mode = (qs.get("mode") or ["delete"])[0].strip().lower()
                try:
                    result = admin_mgr.remove_user(urllib.parse.unquote(raw_key), mode=mode)
                    self._send_json(200, result)
                except UserAdminError as exc:
                    self._send_json(exc.status, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"error": f"User removal failed: {exc}"})

            def do_PATCH(self) -> None:  # noqa: N802
                self._send_json(405, {"error": "Method not allowed"})

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="orbit-health", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
