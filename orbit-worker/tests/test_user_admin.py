from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any, Dict, List

from orbit_worker.clients import ArrClient, JellyfinClient, SeerrClient
from orbit_worker.config import WorkerConfig
from orbit_worker.db import StateStore
from orbit_worker.health import HealthServer
from orbit_worker.user_admin import UserAdminManager


class UserAdminTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.fail_seerr_import = False
        self.jf_users: Dict[str, Dict[str, Any]] = {
            "jf-root": {
                "Id": "jf-root",
                "Name": "root",
                "Policy": {
                    "IsAdministrator": True,
                    "EnableContentDownloading": True,
                    "EnableMediaPlayback": True,
                    "IsDisabled": False,
                },
            }
        }
        self.seerr_users: Dict[int, Dict[str, Any]] = {
            1: {
                "id": 1,
                "jellyfinUsername": "root",
                "jellyfinUserId": "jf-root",
                "email": "admin@example.com",
                "permissions": 2,
                "requestCount": 0,
            }
        }
        self.password_resets: List[str] = []
        self.next_jf_idx = 2
        self.next_seerr_id = 2
        outer = self

        class MockServer(BaseHTTPRequestHandler):
            def _send(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> Dict[str, Any]:
                ln = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/Users":
                    self._send(200, list(outer.jf_users.values()))
                    return
                if self.path.startswith("/Users/"):
                    uid = self.path.split("/")[2]
                    u = outer.jf_users.get(uid)
                    if u:
                        self._send(200, u)
                    else:
                        self.send_response(404)
                        self.end_headers()
                    return
                if self.path.startswith("/api/v1/user?"):
                    self._send(200, {"results": list(outer.seerr_users.values())})
                    return
                if self.path.startswith("/api/v1/user/") and "/requests" in self.path:
                    self._send(
                        200,
                        {
                            "results": [
                                {
                                    "id": 7,
                                    "type": "movie",
                                    "status": 2,
                                    "profileId": 8,
                                    "createdAt": "2026-12-23T18:00:00Z",
                                    "media": {"tmdbId": 332835, "status": 5},
                                }
                            ]
                        },
                    )
                    return
                if self.path == "/api/v3/qualityprofile":
                    self._send(200, [{"id": 8, "name": "High"}])
                    return
                if self.path == "/api/v3/movie":
                    self._send(200, [{"id": 5, "title": "Piku", "year": 2015, "tmdbId": 332835, "qualityProfileId": 8}])
                    return
                if self.path == "/api/v3/series":
                    self._send(200, [])
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                body = self._body()
                if self.path == "/Users/New":
                    uid = f"jf-u{outer.next_jf_idx}"
                    outer.next_jf_idx += 1
                    u = {
                        "Id": uid,
                        "Name": body["Name"],
                        "Policy": {
                            "IsAdministrator": False,
                            "EnableContentDownloading": False,
                            "EnableMediaPlayback": True,
                            "IsDisabled": False,
                        },
                    }
                    outer.jf_users[uid] = u
                    self._send(200, u)
                    return
                if self.path.startswith("/Users/") and self.path.endswith("/Policy"):
                    uid = self.path.split("/")[2]
                    outer.jf_users[uid]["Policy"] = body
                    self._send(204, {})
                    return
                if self.path.startswith("/Users/") and self.path.endswith("/Password"):
                    uid = self.path.split("/")[2]
                    outer.password_resets.append(uid)
                    self._send(204, {})
                    return
                if self.path == "/api/v1/user/import-from-jellyfin":
                    if outer.fail_seerr_import:
                        self.send_response(500)
                        self.end_headers()
                        return
                    created = []
                    for jfid in body.get("jellyfinUserIds", []):
                        jf_u = outer.jf_users[jfid]
                        sid = outer.next_seerr_id
                        outer.next_seerr_id += 1
                        su = {
                            "id": sid,
                            "jellyfinUsername": jf_u["Name"],
                            "jellyfinUserId": jfid,
                            "email": jf_u["Name"],
                            "permissions": 32,
                            "requestCount": 0,
                        }
                        outer.seerr_users[sid] = su
                        created.append(su)
                    self._send(201, created)
                    return
                if self.path.startswith("/api/v1/user/") and self.path.endswith("/settings/main"):
                    sid = int(self.path.split("/")[4])
                    outer.seerr_users[sid]["email"] = body.get("email")
                    self._send(200, outer.seerr_users[sid])
                    return
                if self.path.startswith("/api/v1/user/") and self.path.endswith("/settings/permissions"):
                    sid = int(self.path.split("/")[4])
                    outer.seerr_users[sid]["permissions"] = int(body.get("permissions", 0))
                    self._send(200, outer.seerr_users[sid])
                    return
                self.send_response(404)
                self.end_headers()

            def do_DELETE(self) -> None:  # noqa: N802
                if self.path.startswith("/Users/"):
                    uid = self.path.split("/")[2]
                    outer.jf_users.pop(uid, None)
                    self._send(204, {})
                    return
                if self.path.startswith("/api/v1/user/"):
                    sid = int(self.path.split("/")[4])
                    outer.seerr_users.pop(sid, None)
                    self._send(200, {})
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockServer)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        base = f"http://127.0.0.1:{self.port}"
        cfg = WorkerConfig(
            jellyfin_url=base,
            jellyfin_api_key="jf-key",
            seerr_url=base,
            seerr_api_key="seerr-key",
            radarr_url=base,
            radarr_api_key="radarr-key",
        )
        self.cache_invalidated = 0
        self.admin = UserAdminManager(
            cfg,
            self.store,
            JellyfinClient(base, "jf-key"),
            SeerrClient(base, "seerr-key"),
            ArrClient("radarr", base, "radarr-key"),
            on_mutate=self._mark_invalidated,
        )

    def _mark_invalidated(self) -> None:
        self.cache_invalidated += 1

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()
        self.tmp.cleanup()

    def _req(self, port: int, method: str, path: str, payload: Any = None) -> tuple[int, Dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_full_user_lifecycle_http_and_guardrails(self) -> None:
        hs = HealthServer("127.0.0.1", 0, lambda: {"ok": True}, None, self.admin)
        hs.start()
        try:
            hport = hs._httpd.server_address[1]  # type: ignore[union-attr]

            # Create user with email, password, custom permissions
            code, res = self._req(
                hport,
                "POST",
                "/api/v1/admin/users",
                {
                    "username": "alice",
                    "email": "alice@example.com",
                    "password": "MyStrongPassword123!",
                    "preset": "power_4k",
                },
            )
            self.assertEqual(code, 201)
            acc = res["account"]
            self.assertEqual(acc["username"], "alice")
            self.assertEqual(acc["email"], "alice@example.com")
            self.assertTrue(acc["linked"])
            self.assertTrue(acc["jellyfin_policy"]["enable_content_downloading"])
            self.assertIn("REQUEST_4K", acc["seerr_permissions"])
            self.assertGreaterEqual(self.cache_invalidated, 1)

            # Audit log must NEVER contain plaintext password
            events = self.store.list_events()
            self.assertNotIn("MyStrongPassword123!", json.dumps(events))

            # Per-user request history
            code, reqs = self._req(hport, "GET", f"/api/v1/admin/users/{acc['seerr_id']}/requests")
            self.assertEqual(code, 200)
            self.assertEqual(reqs["requests"][0]["title"], "Piku")
            self.assertEqual(reqs["requests"][0]["profile_name"], "High")

            # Edit permissions + password reset
            code, upd = self._req(
                hport,
                "PUT",
                f"/api/v1/admin/users/{acc['key']}",
                {
                    "email": "alice.new@example.com",
                    "password": "UpdatedPassword456!",
                    "jellyfin_policy": {"enable_content_downloading": False},
                    "seerr_permissions": ["REQUEST", "REQUEST_VIEW"],
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(upd["account"]["email"], "alice.new@example.com")
            self.assertFalse(upd["account"]["jellyfin_policy"]["enable_content_downloading"])
            self.assertEqual(set(upd["account"]["seerr_permissions"]), {"REQUEST", "REQUEST_VIEW"})
            self.assertIn(acc["jellyfin_id"], self.password_resets)
            self.assertNotIn("UpdatedPassword456!", json.dumps(self.store.list_events()))

            # Disable then delete user
            code, dis = self._req(hport, "DELETE", f"/api/v1/admin/users/{acc['key']}?mode=disable")
            self.assertEqual(code, 200)
            self.assertEqual(dis["mode"], "disable")
            self.assertTrue(self.jf_users[acc["jellyfin_id"]]["Policy"]["IsDisabled"])

            code, rem = self._req(hport, "DELETE", f"/api/v1/admin/users/{acc['key']}?mode=delete")
            self.assertEqual(code, 200)
            self.assertNotIn(acc["jellyfin_id"], self.jf_users)
            self.assertNotIn(acc["seerr_id"], self.seerr_users)

            # Owner/root protection returns 403
            code, err = self._req(hport, "DELETE", "/api/v1/admin/users/jf:jf-root")
            self.assertEqual(code, 403)
            self.assertIn("owner", err["error"].lower())

            # Unrelated mutating endpoints remain 405
            code, _ = self._req(hport, "POST", "/api/v1/snapshot", {})
            self.assertEqual(code, 405)
        finally:
            hs.stop()

    def test_rollback_jellyfin_user_when_seerr_import_fails(self) -> None:
        self.fail_seerr_import = True
        with self.assertRaises(Exception):
            self.admin.create_user(
                {
                    "username": "bob",
                    "email": "bob@example.com",
                    "password": "StrongPassword99!",
                    "preset": "standard",
                }
            )
        # Only root should remain in Jellyfin after rollback
        self.assertEqual(list(self.jf_users.keys()), ["jf-root"])


if __name__ == "__main__":
    unittest.main()
