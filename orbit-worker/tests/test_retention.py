from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from typing import Any, Dict, List

from orbit_worker.clients import ApiError
from orbit_worker.config import WorkerConfig
from orbit_worker.db import StateStore
from orbit_worker.retention import RetentionManager, SECONDS_PER_DAY


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class FakeJellyfin:
    def __init__(self, users=None, sessions=None, items_by_user=None, fail_users=False) -> None:
        self.users = users if users is not None else [{"Id": "u1"}, {"Id": "u2"}]
        self.sessions = sessions if sessions is not None else []
        self.items_by_user = items_by_user if items_by_user is not None else {"u1": [], "u2": []}
        self.fail_users = fail_users
        self.refreshes = 0

    def list_users(self) -> List[Dict[str, Any]]:
        if self.fail_users:
            raise ApiError("Jellyfin down", status=503)
        return list(self.users)

    def list_sessions(self) -> List[Dict[str, Any]]:
        return list(self.sessions)

    def list_user_items(self, user_id: str) -> List[Dict[str, Any]]:
        if user_id not in self.items_by_user:
            raise ApiError(f"user {user_id} error", status=500)
        return list(self.items_by_user[user_id])

    def refresh_library(self) -> None:
        self.refreshes += 1


class FakeArrRetention:
    def __init__(self) -> None:
        self.movies: Dict[int, Dict[str, Any]] = {}
        self.episode_files: Dict[int, List[Dict[str, Any]]] = {}
        self.unmonitored_movies: List[int] = []
        self.deleted_movie_files: List[int] = []
        self.unmonitored_episodes: List[List[int]] = []
        self.deleted_episode_files: List[int] = []

    def get_movie(self, movie_id: int) -> Dict[str, Any]:
        return self.movies[movie_id]

    def unmonitor_movie(self, movie_id: int) -> None:
        self.unmonitored_movies.append(movie_id)

    def delete_movie_file(self, movie_file_id: int) -> None:
        self.deleted_movie_files.append(movie_file_id)

    def list_episode_files(self, series_id: int) -> List[Dict[str, Any]]:
        return self.episode_files.get(series_id, [])

    def unmonitor_episodes(self, episode_ids: List[int]) -> None:
        self.unmonitored_episodes.append(list(episode_ids))

    def delete_episode_file(self, episode_file_id: int) -> None:
        self.deleted_episode_files.append(episode_file_id)


class RetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.movies_dir = self.root / "media" / "movies"
        self.series_dir = self.root / "media" / "series"
        self.movies_dir.mkdir(parents=True)
        self.series_dir.mkdir(parents=True)
        self.now = 1_701_000_000.0
        self.config = WorkerConfig(
            data_dir=self.root,
            appdata_dir=self.root / "appdata",
            state_db_path=self.root / "appdata" / "state.sqlite",
            retention_report_path=self.root / "appdata" / "retention-report.json",
            media_dir=self.root / "media",
            media_movies_dir=self.movies_dir,
            media_series_dir=self.series_dir,
            jellyfin_api_key="jf-test-key",
            retention_inactive_days=5,
            retention_delete_enabled=False,
        )
        self.store = StateStore(self.config.state_db_path)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_report_only_exact_five_full_days_and_excludes_unenrolled(self) -> None:
        # Unenrolled existing media on disk must never be touched
        legacy = self.movies_dir / "Legacy (2010)" / "Legacy (2010).mkv"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"legacy")

        # Enrolled movie imported 4.99 days ago -> retained
        recent = self.movies_dir / "Recent (2024)" / "Recent.mkv"
        recent.parent.mkdir(parents=True)
        recent.write_bytes(b"recent")
        self.store.enroll_media_item(
            file_path=str(recent),
            media_type="movie",
            arr_item_id=1,
            arr_file_id=10,
            title="Recent",
            imported_at=self.now - (5 * SECONDS_PER_DAY - 60),
        )

        # Enrolled movie imported 10 days ago, watched by user 2 two days ago -> retained
        watched = self.movies_dir / "Watched (2024)" / "Watched.mkv"
        watched.parent.mkdir(parents=True)
        watched.write_bytes(b"watched")
        self.store.enroll_media_item(
            file_path=str(watched),
            media_type="movie",
            arr_item_id=2,
            arr_file_id=20,
            title="Watched",
            imported_at=self.now - 10 * SECONDS_PER_DAY,
        )

        # Enrolled movie imported 6 days ago, never watched -> eligible
        stale = self.movies_dir / "Stale (2024)" / "Stale.mkv"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"stale")
        self.store.enroll_media_item(
            file_path=str(stale),
            media_type="movie",
            arr_item_id=3,
            arr_file_id=30,
            title="Stale",
            imported_at=self.now - 6 * SECONDS_PER_DAY,
        )

        # Enrolled movie imported 6 days ago, currently playing in active session -> protected
        playing = self.movies_dir / "Playing (2024)" / "Playing.mkv"
        playing.parent.mkdir(parents=True)
        playing.write_bytes(b"playing")
        self.store.enroll_media_item(
            file_path=str(playing),
            media_type="movie",
            arr_item_id=4,
            arr_file_id=40,
            title="Playing",
            imported_at=self.now - 6 * SECONDS_PER_DAY,
        )

        jf = FakeJellyfin(
            sessions=[{"NowPlayingItem": {"Path": str(playing)}}],
            items_by_user={
                "u1": [],
                "u2": [{"Path": str(watched), "UserData": {"LastPlayedDate": _iso(self.now - 2 * SECONDS_PER_DAY)}}],
            },
        )
        radarr = FakeArrRetention()
        for mid, p in [(1, recent), (2, watched), (3, stale), (4, playing)]:
            radarr.movies[mid] = {"id": mid, "movieFile": {"id": mid * 10, "path": str(p)}}

        mgr = RetentionManager(self.config, self.store, jf, radarr, None, clock=lambda: self.now)
        report = mgr.run_once()

        self.assertEqual(report["mode"], "report_only")
        self.assertEqual(report["evaluated"], 4)
        self.assertEqual([e["file_path"] for e in report["eligible"]], [str(stale)])
        self.assertEqual([e["file_path"] for e in report["protected_active_session"]], [str(playing)])
        self.assertEqual(len(report["deleted"]), 0)
        self.assertTrue(stale.exists())
        self.assertTrue(legacy.exists())
        self.assertTrue(self.config.retention_report_path.exists())

    def test_delete_mode_removes_only_expired_episode_and_sidecars(self) -> None:
        show_dir = self.series_dir / "GreatShow" / "Season 01"
        show_dir.mkdir(parents=True)
        ep1 = show_dir / "GreatShow.S01E01.mkv"
        ep1_srt = show_dir / "GreatShow.S01E01.en.srt"
        ep2 = show_dir / "GreatShow.S01E02.mkv"
        ep1.write_bytes(b"ep1")
        ep1_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
        ep2.write_bytes(b"ep2")

        self.store.enroll_media_item(
            file_path=str(ep1),
            media_type="episode",
            arr_item_id=101,
            arr_file_id=1001,
            series_id=50,
            title="GreatShow S01E01",
            imported_at=self.now - 6 * SECONDS_PER_DAY,
        )
        self.store.enroll_media_item(
            file_path=str(ep2),
            media_type="episode",
            arr_item_id=102,
            arr_file_id=1002,
            series_id=50,
            title="GreatShow S01E02",
            imported_at=self.now - 2 * SECONDS_PER_DAY,
        )

        sonarr = FakeArrRetention()
        sonarr.episode_files[50] = [
            {"id": 1001, "path": str(ep1)},
            {"id": 1002, "path": str(ep2)},
        ]
        jf = FakeJellyfin()
        del_config = WorkerConfig(
            data_dir=self.root,
            appdata_dir=self.root / "appdata",
            state_db_path=self.root / "appdata" / "state.sqlite",
            retention_report_path=self.root / "appdata" / "retention-report.json",
            media_dir=self.root / "media",
            media_movies_dir=self.movies_dir,
            media_series_dir=self.series_dir,
            jellyfin_api_key="jf-test-key",
            retention_inactive_days=5,
            retention_delete_enabled=True,
        )

        mgr = RetentionManager(del_config, self.store, jf, None, sonarr, clock=lambda: self.now)
        report = mgr.run_once()

        self.assertEqual(len(report["deleted"]), 1)
        self.assertFalse(ep1.exists())
        self.assertFalse(ep1_srt.exists())
        # Episode 2 and series folder remain untouched!
        self.assertTrue(ep2.exists())
        self.assertEqual(sonarr.unmonitored_episodes, [[101]])
        self.assertEqual(sonarr.deleted_episode_files, [1001])
        self.assertEqual(jf.refreshes, 1)
        self.assertEqual(len(self.store.list_events("retention_deleted")), 1)

    def test_fail_closed_when_jellyfin_unavailable_or_incomplete(self) -> None:
        stale = self.movies_dir / "Safe (2024)" / "Safe.mkv"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"safe")
        self.store.enroll_media_item(
            file_path=str(stale),
            media_type="movie",
            arr_item_id=9,
            arr_file_id=90,
            title="Safe",
            imported_at=self.now - 10 * SECONDS_PER_DAY,
        )

        del_config = WorkerConfig(
            data_dir=self.root,
            appdata_dir=self.root / "appdata",
            state_db_path=self.root / "appdata" / "state.sqlite",
            retention_report_path=self.root / "appdata" / "retention-report.json",
            media_dir=self.root / "media",
            media_movies_dir=self.movies_dir,
            media_series_dir=self.series_dir,
            jellyfin_api_key="jf-test-key",
            retention_inactive_days=5,
            retention_delete_enabled=True,
        )
        jf_down = FakeJellyfin(fail_users=True)
        mgr = RetentionManager(del_config, self.store, jf_down, FakeArrRetention(), None, clock=lambda: self.now)
        report = mgr.run_once()
        self.assertEqual(report["status"], "aborted_fail_closed")
        self.assertTrue(stale.exists())

        # Incomplete user data (u2 missing from items_by_user -> raises ApiError)
        jf_partial = FakeJellyfin(users=[{"Id": "u1"}, {"Id": "u2"}], items_by_user={"u1": []})
        mgr2 = RetentionManager(del_config, self.store, jf_partial, FakeArrRetention(), None, clock=lambda: self.now)
        report2 = mgr2.run_once()
        self.assertEqual(report2["status"], "aborted_fail_closed")
        self.assertTrue(stale.exists())


if __name__ == "__main__":
    unittest.main()
