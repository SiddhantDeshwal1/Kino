from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Callable, Dict, Any


class HealthServer:
    """Minimal stdlib HTTP readiness endpoint (/healthz, /readyz) with no UI."""

    def __init__(
        self,
        host: str,
        port: int,
        status_provider: Callable[[], Dict[str, Any]],
    ) -> None:
        self.host = host
        self.port = port
        self.status_provider = status_provider
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        provider = self.status_provider

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path not in {"/healthz", "/readyz"}:
                    self.send_response(404)
                    self.end_headers()
                    return
                status = provider()
                ok = bool(status.get("ok", False))
                code = 200 if ok else 503
                body = json.dumps(status, sort_keys=True).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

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
