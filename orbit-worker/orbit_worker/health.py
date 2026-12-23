from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any, Callable, Dict, Optional
import urllib.parse


class HealthServer:
    """
    Minimal stdlib read-only HTTP server with no UI:
      - GET/HEAD /healthz, /readyz -> worker readiness probe
      - GET/HEAD /api/v1/snapshot -> cached, secret-redacted Kino operational snapshot
    All mutating HTTP methods are rejected with 405 Method Not Allowed.
    """

    def __init__(
        self,
        host: str,
        port: int,
        status_provider: Callable[[], Dict[str, Any]],
        snapshot_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.host = host
        self.port = port
        self.status_provider = status_provider
        self.snapshot_provider = snapshot_provider
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        provider = self.status_provider
        snap_provider = self.snapshot_provider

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

            def _handle_read(self, head_only: bool) -> None:
                path = urllib.parse.urlsplit(self.path).path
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

                self._send_json(404, {"error": "Not found"}, head_only=head_only)

            def do_GET(self) -> None:  # noqa: N802
                self._handle_read(head_only=False)

            def do_HEAD(self) -> None:  # noqa: N802
                self._handle_read(head_only=True)

            def _reject_mutation(self) -> None:
                self._send_json(405, {"error": "Method not allowed; read-only endpoint"})

            def do_POST(self) -> None:  # noqa: N802
                self._reject_mutation()

            def do_PUT(self) -> None:  # noqa: N802
                self._reject_mutation()

            def do_PATCH(self) -> None:  # noqa: N802
                self._reject_mutation()

            def do_DELETE(self) -> None:  # noqa: N802
                self._reject_mutation()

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
