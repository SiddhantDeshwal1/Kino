from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any, Dict

from orbit_worker.clients import (
    ArrClient,
    GluetunClient,
    JellyfinClient,
    ProwlarrClient,
    QBitClient,
    SeerrClient,
)
from orbit_worker.config import WorkerConfig
from orbit_worker.db import StateStore
from orbit_worker.health import HealthServer
from orbit_worker.observability import ObservabilityCollector, decode_seerr_permissions


class ObservabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for sub in ("appdata/releases", "downloads/complete", "downloads/invalid", "media/movies", "media/series", "backups"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        (self.root / "downloads/invalid/bad.exe").write_bytes(b"MZ")
        (self.root / "appdata/releases/current").write_text(
            "IMAGE_DIGEST=ghcr.io/siddhantdeshwal1/alpha-orbit-worker@sha256:abc123\n"
            "REVISION=5a715b4480760ec8765977bf0478bbf18a09fd7b\n"
            "UPDATED_AT=2026-12-23T18:16:04Z\n",
            encoding="utf-8",
        )

        self.store = StateStore(self.root / "appdata/state.sqlite")
        now = 1_700_000_000.0
        self.now = now
        self.store.upsert_detected_job(
            torrent_hash="a" * 40,
            torrent_name="Test.Movie.2024",
            media_type="movie",
            category="movies",
            release_path="/data/downloads/complete/movies/Test.Movie.2024",
            size_signature="1234",
            now=now - 100,
        )
        self.store.update_job("a" * 40, state="failed", last_error="ffprobe rejected", now=now - 50)
        self.store.record_event(
            event_type="validation_failed",
            requester_id="user-2",
            media_id="a" * 40,
            media_type="movie",
            reason="Rejected executable file",
            now=now - 50,
        )
        self.store.upsert_tracked_request(
            request_id=101,
            media_type="movie",
            tmdb_id=555,
            tvdb_id=None,
            requester_id="2",
            dispatched_at=now - 3600,
            now=now - 3600,
        )
        self.store.enroll_media_item(
            file_path="/data/media/movies/Piku (2015)/Piku (2015).mkv",
            media_type="movie",
            arr_item_id=12,
            title="Piku",
            imported_at=now - 86400 * 2,
        )

        self.calls: Dict[str, int] = {"qbit": 0, "prowlarr": 0, "gluetun": 0}
        self.fail_gluetun = False
        outer = self

        class MockUpstream(BaseHTTPRequestHandler):
            def _send(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/api/v2/torrents/info"):
                    outer.calls["qbit"] += 1
                    self._send(
                        200,
                        [
                            {
                                "hash": "b" * 40,
                                "name": "Dune.2021.1080p",
                                "category": "movies",
                                "state": "downloading",
                                "progress": 0.42,
                                "size": 2_000_000_000,
                                "amount_left": 1_160_000_000,
                                "dlspeed": 5_000_000,
                                "upspeed": 100_000,
                                "eta": 230,
                                "ratio": 0.1,
                                "num_seeds": 15,
                                "num_leechs": 3,
                                "added_on": int(now - 600),
                            }
                        ],
                    )
                    return
                if self.path == "/api/v2/transfer/info":
                    self._send(
                        200,
                        {
                            "dl_info_speed": 5_000_000,
                            "up_info_speed": 100_000,
                            "connection_status": "connected",
                            "dht_nodes": 120,
                        },
                    )
                    return
                if self.path == "/api/v3/qualityprofile":
                    self._send(200, [{"id": 7, "name": "Medium"}, {"id": 8, "name": "High"}])
                    return
                if self.path == "/api/v3/movie":
                    self._send(200, [{"id": 12, "title": "Piku", "year": 2015, "tmdbId": 555, "hasFile": False, "monitored": True, "qualityProfileId": 8}])
                    return
                if self.path == "/api/v3/series":
                    self._send(200, [])
                    return
                if self.path.startswith("/api/v3/queue"):
                    self._send(200, {"records": [{"id": 1, "title": "Dune.2021.1080p", "protocol": "torrent", "indexer": "YTS", "status": "downloading", "quality": {"quality": {"name": "Bluray-1080p"}}}]})
                    return
                if self.path == "/api/v3/health":
                    self._send(200, [])
                    return
                if self.path == "/api/v1/indexer":
                    outer.calls["prowlarr"] += 1
                    self._send(
                        200,
                        [
                            {"id": 1, "name": "YTS", "enable": True, "protocol": "torrent", "priority": 25},
                            {"id": 2, "name": "The Pirate Bay", "enable": True, "protocol": "torrent", "priority": 25},
                        ],
                    )
                    return
                if self.path == "/api/v1/indexerstatus":
                    self._send(200, [{"indexerId": 2, "disabledTill": "2026-12-23T20:00:00Z", "mostRecentFailure": "2026-12-23T19:00:00Z"}])
                    return
                if self.path == "/api/v1/health":
                    self._send(200, [])
                    return
                if self.path.startswith("/api/v1/request"):
                    self._send(
                        200,
                        {
                            "results": [
                                {
                                    "id": 101,
                                    "type": "movie",
                                    "status": 2,
                                    "profileId": 8,
                                    "createdAt": "2026-12-23T18:00:00.000Z",
                                    "media": {"tmdbId": 555, "status": 3},
                                    "requestedBy": {"id": 2, "jellyfinUsername": "deshwalsiddhant", "password": "SUPER_SECRET_PASSWORD"},
                                }
                            ]
                        },
                    )
                    return
                if self.path.startswith("/api/v1/user"):
                    self._send(
                        200,
                        {
                            "results": [
                                {
                                    "id": 2,
                                    "jellyfinUsername": "deshwalsiddhant",
                                    "jellyfinUserId": "jf-u2",
                                    "permissions": 395424,
                                    "requestCount": 4,
                                    "jellyfinAuthToken": "SECRET_TOKEN_NEVER_LEAK",
                                }
                            ]
                        },
                    )
                    return
                if self.path == "/api/v1/status":
                    self._send(200, {"version": "3.5.2"})
                    return
                if self.path == "/Users":
                    self._send(
                        200,
                        [
                            {
                                "Id": "jf-u2",
                                "Name": "deshwalsiddhant",
                                "Policy": {
                                    "IsAdministrator": False,
                                    "EnableContentDownloading": True,
                                    "IsDisabled": False,
                                },
                                "LastActivityDate": "2026-12-23T18:30:00Z",
                            }
                        ],
                    )
                    return
                if self.path == "/Sessions":
                    self._send(
                        200,
                        [
                            {
                                "Id": "sess-1",
                                "UserName": "deshwalsiddhant",
                                "Client": "Streamyfin",
                                "DeviceName": "Pixel",
                                "NowPlayingItem": {
                                    "Name": "Piku",
                                    "Type": "Movie",
                                    "Path": "/data/media/movies/Piku (2015)/Piku (2015).mkv",
                                    "RunTimeTicks": 10000,
                                },
                                "PlayState": {"PlayMethod": "DirectPlay", "IsPaused": False, "PositionTicks": 2500},
                            }
                        ],
                    )
                    return
                if self.path == "/v1/vpn/status":
                    outer.calls["gluetun"] += 1
                    if outer.fail_gluetun:
                        self.send_response(503)
                        self.end_headers()
                        return
                    self._send(200, {"status": "running"})
                    return
                if self.path == "/v1/publicip/ip":
                    if outer.fail_gluetun:
                        self.send_response(503)
                        self.end_headers()
                        return
                    self._send(200, {"public_ip": "104.28.232.96", "country": "India", "organization": "Cloudflare"})
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()
        self.tmp.cleanup()

    def _make_collector(self, clock_box: list[float]) -> ObservabilityCollector:
        base = f"http://127.0.0.1:{self.port}"
        cfg = WorkerConfig(
            data_dir=self.root,
            appdata_dir=self.root / "appdata",
            state_db_path=self.root / "appdata/state.sqlite",
            retention_report_path=self.root / "appdata/retention-report.json",
            downloads_complete_dir=self.root / "downloads/complete",
            downloads_invalid_dir=self.root / "downloads/invalid",
            media_dir=self.root / "media",
            media_movies_dir=self.root / "media/movies",
            media_series_dir=self.root / "media/series",
            releases_dir=self.root / "appdata/releases",
            qbit_url=base,
            qbit_user="admin",
            qbit_pass="",
            radarr_url=base,
            radarr_api_key="RADARR_SECRET_KEY",
            sonarr_url=base,
            sonarr_api_key="SONARR_SECRET_KEY",
            prowlarr_url=base,
            prowlarr_api_key="PROWLARR_SECRET_KEY",
            seerr_url=base,
            seerr_api_key="SEERR_SECRET_KEY",
            jellyfin_url=base,
            jellyfin_api_key="JELLYFIN_SECRET_KEY",
            gluetun_control_url=base,
            observability_fast_ttl_seconds=5,
            observability_slow_ttl_seconds=30,
        )
        return ObservabilityCollector(
            cfg,
            self.store,
            QBitClient(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass),
            ArrClient("radarr", cfg.radarr_url, cfg.radarr_api_key),
            ArrClient("sonarr", cfg.sonarr_url, cfg.sonarr_api_key),
            ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key),
            SeerrClient(cfg.seerr_url, cfg.seerr_api_key),
            JellyfinClient(cfg.jellyfin_url, cfg.jellyfin_api_key),
            GluetunClient(cfg.gluetun_control_url),
            clock=lambda: clock_box[0],
        )

    def test_decode_seerr_permissions(self) -> None:
        # 32 (REQUEST) | 128 (AUTO_APPROVE) | 1024 (REQUEST_4K) | 8192 (REQUEST_ADVANCED) | 16384 (REQUEST_VIEW)
        flags = decode_seerr_permissions(32 | 128 | 1024 | 8192 | 16384)
        self.assertIn("REQUEST", flags)
        self.assertIn("AUTO_APPROVE", flags)
        self.assertIn("REQUEST_4K", flags)
        self.assertIn("REQUEST_ADVANCED", flags)
        self.assertIn("REQUEST_VIEW", flags)
        self.assertNotIn("ADMIN", flags)

    def test_snapshot_aggregation_caching_secret_redaction_and_http_read_only(self) -> None:
        clock_box = [self.now]
        collector = self._make_collector(clock_box)

        snap = collector.get_snapshot()
        raw = json.dumps(snap)

        # Zero secret leakage
        for secret in (
            "RADARR_SECRET_KEY",
            "SONARR_SECRET_KEY",
            "PROWLARR_SECRET_KEY",
            "SEERR_SECRET_KEY",
            "JELLYFIN_SECRET_KEY",
            "SUPER_SECRET_PASSWORD",
            "SECRET_TOKEN_NEVER_LEAK",
        ):
            self.assertNotIn(secret, raw)

        # Verify key sections
        self.assertEqual(snap["summary"]["active_downloads"], 1)
        self.assertEqual(snap["summary"]["jobs_failed"], 1)
        self.assertEqual(snap["summary"]["active_streams"], 1)
        self.assertEqual(snap["summary"]["indexers_enabled"], 2)
        self.assertEqual(snap["summary"]["indexers_healthy"], 1)
        self.assertEqual(snap["summary"]["indexers_failing"], 1)
        self.assertEqual(snap["vpn"]["public_ip"], "104.28.232.96")
        self.assertEqual(snap["vpn"]["connected"], True)
        self.assertEqual(snap["requests"]["items"][0]["profile_name"], "High")
        self.assertEqual(snap["requests"]["items"][0]["expiry_remaining_seconds"], 5 * 3600)
        self.assertEqual(snap["retention"]["items"][0]["status"], "protected_active_session")
        self.assertEqual(snap["storage"]["invalid_files_count"], 1)
        self.assertEqual(snap["release"]["revision"], "5a715b4480760ec8765977bf0478bbf18a09fd7b")

        # TTL caching: immediate second call does not re-hit upstreams
        qbit_calls_1 = self.calls["qbit"]
        prowlarr_calls_1 = self.calls["prowlarr"]
        collector.get_snapshot()
        self.assertEqual(self.calls["qbit"], qbit_calls_1)
        self.assertEqual(self.calls["prowlarr"], prowlarr_calls_1)

        # Advance 6s: fast tier refreshes, slow tier stays cached
        clock_box[0] += 6.0
        collector.get_snapshot()
        self.assertEqual(self.calls["qbit"], qbit_calls_1 + 1)
        self.assertEqual(self.calls["prowlarr"], prowlarr_calls_1)

        # HTTP server endpoint & 405 enforcement
        hs = HealthServer("127.0.0.1", 0, lambda: {"ok": True}, collector.get_snapshot)
        hs.start()
        try:
            hport = hs._httpd.server_address[1]  # type: ignore[union-attr]
            with urllib.request.urlopen(f"http://127.0.0.1:{hport}/api/v1/snapshot", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["vpn"]["public_ip"], "104.28.232.96")

            req = urllib.request.Request(
                f"http://127.0.0.1:{hport}/api/v1/snapshot", method="POST", data=b"{}"
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 405)
        finally:
            hs.stop()

    def test_fault_isolation_when_gluetun_fails(self) -> None:
        self.fail_gluetun = True
        clock_box = [self.now]
        collector = self._make_collector(clock_box)
        snap = collector.get_snapshot()
        self.assertFalse(snap["upstreams"]["gluetun"]["ok"])
        self.assertTrue(snap["upstreams"]["qbit"]["ok"])
        self.assertEqual(snap["summary"]["active_downloads"], 1)


if __name__ == "__main__":
    unittest.main()
