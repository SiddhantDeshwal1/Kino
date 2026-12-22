from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request
from typing import Any, Dict

from orbit_worker.config import WorkerConfig
from orbit_worker.health import HealthServer
from orbit_worker.main import OrbitWorker
from tests.test_validator import _make_fake_ffprobe


class IntegrationHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.complete = self.root / "downloads" / "complete"
        self.invalid = self.root / "downloads" / "invalid"
        self.media_movies = self.root / "media" / "movies"
        self.media_series = self.root / "media" / "series"
        for p in (self.complete / "movies", self.complete / "series", self.invalid, self.media_movies, self.media_series):
            p.mkdir(parents=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.ffprobe_ok = str(_make_fake_ffprobe(self.bin_dir, "valid"))

        self.rel_dir = self.complete / "movies" / "Arrival.2016"
        self.rel_dir.mkdir(parents=True)
        vid = self.rel_dir / "Arrival.2016.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 4096)
        vid.chmod(0o644)

        self.imported_movie_path = self.media_movies / "Arrival (2016)" / "Arrival (2016).mkv"
        self.imported_movie_path.parent.mkdir(parents=True)
        self.imported_movie_path.write_bytes(b"imported")

        self.thash = "1" * 40
        state: Dict[str, Any] = {
            "logged_in": False,
            "scan_submitted": False,
            "qbit_deleted": False,
            "jf_auth_header": "",
        }
        self.mock_state = state
        rel_dir_str = str(self.rel_dir)
        imported_str = str(self.imported_movie_path)
        thash = self.thash

        class MockHandler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length) if length else b""
                if self.path == "/api/v2/auth/login":
                    state["logged_in"] = True
                    self.send_response(200)
                    self.send_header("Set-Cookie", "SID=testcookie; Path=/")
                    self.end_headers()
                    self.wfile.write(b"Ok.")
                    return
                if self.path == "/api/v2/torrents/delete":
                    state["qbit_deleted"] = True
                    self.send_response(200)
                    self.end_headers()
                    return
                if self.path == "/api/v3/command":
                    state["scan_submitted"] = True
                    self._send_json(201, {"id": 77, "status": "queued"})
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/api/v2/torrents/info"):
                    self._send_json(
                        200,
                        [
                            {
                                "hash": thash,
                                "name": "Arrival.2016",
                                "category": "movies",
                                "state": "stoppedUP",
                                "progress": 1.0,
                                "amount_left": 0,
                                "content_path": rel_dir_str,
                            }
                        ],
                    )
                    return
                if self.path == "/api/v3/command/77":
                    self._send_json(200, {"id": 77, "status": "completed"})
                    return
                if self.path.startswith("/api/v3/history"):
                    records = (
                        [
                            {
                                "eventType": "downloadFolderImported",
                                "movieId": 10,
                                "data": {"importedPath": imported_str},
                            }
                        ]
                        if state["scan_submitted"]
                        else []
                    )
                    self._send_json(200, {"records": records})
                    return
                if self.path == "/api/v3/movie/10":
                    self._send_json(
                        200,
                        {
                            "id": 10,
                            "title": "Arrival",
                            "tmdbId": 329865,
                            "hasFile": True,
                            "movieFile": {"id": 100, "path": imported_str},
                        },
                    )
                    return
                if self.path == "/api/v3/movie":
                    self._send_json(200, [])
                    return
                if self.path.startswith("/api/v3/queue"):
                    self._send_json(200, {"records": []})
                    return
                if self.path.startswith("/api/v1/request"):
                    self._send_json(200, {"results": []})
                    return
                if self.path == "/Users":
                    state["jf_auth_header"] = self.headers.get("Authorization", "")
                    self._send_json(200, [{"Id": "u1"}])
                    return
                if self.path == "/Sessions":
                    self._send_json(200, [])
                    return
                if self.path.startswith("/Users/u1/Items"):
                    self._send_json(200, {"Items": []})
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def test_end_to_end_http_cycle_and_health_endpoint(self) -> None:
        base = f"http://127.0.0.1:{self.port}"
        config = WorkerConfig(
            data_dir=self.root,
            appdata_dir=self.root / "appdata",
            state_db_path=self.root / "appdata" / "state.sqlite",
            retention_report_path=self.root / "appdata" / "retention-report.json",
            downloads_complete_dir=self.complete,
            downloads_invalid_dir=self.invalid,
            media_dir=self.root / "media",
            media_movies_dir=self.media_movies,
            media_series_dir=self.media_series,
            qbit_url=base,
            qbit_user="admin",
            qbit_pass="secret",
            radarr_url=base,
            radarr_api_key="radarr-key",
            seerr_url=base,
            seerr_api_key="seerr-key",
            jellyfin_url=base,
            jellyfin_api_key="jf-key",
            min_video_bytes=1024,
            stability_polls_required=2,
            ffprobe_bin=self.ffprobe_ok,
        )
        worker = OrbitWorker(config)
        try:
            # First cycle detects release (stable_polls=1) + runs daily retention report
            worker.run_cycle()
            self.assertTrue(self.mock_state["logged_in"])
            self.assertFalse(self.mock_state["scan_submitted"])
            self.assertIn('Token="jf-key"', self.mock_state["jf_auth_header"])

            # Second cycle stabilizes, validates, submits scan, confirms import, cleans torrent
            worker.run_cycle()
            self.assertTrue(self.mock_state["scan_submitted"])
            self.assertTrue(self.mock_state["qbit_deleted"])
            job = worker.store.get_job(self.thash)
            self.assertEqual(job["state"], "imported")
            self.assertEqual(len(worker.store.list_enrolled_media()), 1)

            # Health endpoint test
            worker._ready = True
            hs = HealthServer("127.0.0.1", 0, worker.health_status)
            hs.start()
            try:
                hport = hs._httpd.server_address[1]  # type: ignore[union-attr]
                with urllib.request.urlopen(f"http://127.0.0.1:{hport}/readyz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
            finally:
                hs.stop()
        finally:
            worker.close()


if __name__ == "__main__":
    unittest.main()
