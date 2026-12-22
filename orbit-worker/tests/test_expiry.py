from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from typing import Any, Dict, List

from orbit_worker.config import WorkerConfig
from orbit_worker.db import StateStore
from orbit_worker.expiry import RequestExpiryManager


class FakeSeerr:
    def __init__(self, requests: List[Dict[str, Any]]) -> None:
        self.requests = requests
        self.deleted_ids: List[int] = []

    def list_requests(self, take: int = 100, filter_status: str = "approved") -> List[Dict[str, Any]]:
        return list(self.requests)

    def delete_request(self, request_id: int) -> None:
        self.deleted_ids.append(request_id)


class FakeArrExpiry:
    def __init__(self, movies=None, series=None, queue=None) -> None:
        self.movies = movies or []
        self.series = series or []
        self.queue = queue or []
        self.deleted_movies: List[int] = []
        self.deleted_series: List[int] = []

    def list_movies(self) -> List[Dict[str, Any]]:
        return list(self.movies)

    def get_movie(self, movie_id: int) -> Dict[str, Any]:
        for m in self.movies:
            if m["id"] == movie_id:
                return m
        raise KeyError(movie_id)

    def delete_movie(self, movie_id: int, delete_files: bool = False) -> None:
        self.deleted_movies.append(movie_id)

    def list_series(self) -> List[Dict[str, Any]]:
        return list(self.series)

    def get_series(self, series_id: int) -> Dict[str, Any]:
        for s in self.series:
            if s["id"] == series_id:
                return s
        raise KeyError(series_id)

    def delete_series(self, series_id: int, delete_files: bool = False) -> None:
        self.deleted_series.append(series_id)

    def get_queue(self) -> List[Dict[str, Any]]:
        return list(self.queue)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class ExpiryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = 1_700_050_000.0
        self.config = WorkerConfig(
            data_dir=self.root,
            appdata_dir=self.root / "appdata",
            state_db_path=self.root / "appdata" / "state.sqlite",
            no_result_hours=6,
            stall_threshold_minutes=30,
        )
        self.store = StateStore(self.config.state_db_path)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_cancels_expired_movie_request_and_records_no_release_event(self) -> None:
        seven_hours_ago = self.now - 7 * 3600
        seerr = FakeSeerr(
            [
                {
                    "id": 101,
                    "type": "movie",
                    "updatedAt": _iso(seven_hours_ago),
                    "requestedBy": {"id": 9, "jellyfinUserId": "jf-user-9"},
                    "media": {"tmdbId": 555, "mediaType": "movie"},
                }
            ]
        )
        radarr = FakeArrExpiry(
            movies=[{"id": 12, "tmdbId": 555, "title": "Ghost Movie", "hasFile": False}]
        )
        mgr = RequestExpiryManager(
            self.config, self.store, seerr, radarr, FakeArrExpiry(), clock=lambda: self.now
        )
        mgr.process_requests([])

        self.assertEqual(seerr.deleted_ids, [101])
        self.assertEqual(radarr.deleted_movies, [12])
        events = self.store.list_events("no_release")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["requester_id"], "9")
        self.assertEqual(events[0]["media_id"], "555")
        self.assertEqual(events[0]["request_id"], 101)

    def test_never_cancels_already_imported_or_active_download(self) -> None:
        eight_hours_ago = self.now - 8 * 3600
        seerr = FakeSeerr(
            [
                {
                    "id": 201,
                    "type": "movie",
                    "updatedAt": _iso(eight_hours_ago),
                    "requestedBy": {"id": 1},
                    "media": {"tmdbId": 1001, "mediaType": "movie"},
                },
                {
                    "id": 202,
                    "type": "movie",
                    "updatedAt": _iso(eight_hours_ago),
                    "requestedBy": {"id": 2},
                    "media": {"tmdbId": 1002, "mediaType": "movie"},
                },
                {
                    "id": 203,
                    "type": "tv",
                    "updatedAt": _iso(eight_hours_ago),
                    "requestedBy": {"id": 3},
                    "media": {"tmdbId": 2001, "tvdbId": 3001, "mediaType": "tv"},
                },
            ]
        )
        radarr = FakeArrExpiry(
            movies=[
                {"id": 1, "tmdbId": 1001, "title": "Already Imported", "hasFile": True},
                {"id": 2, "tmdbId": 1002, "title": "Downloading Now", "hasFile": False},
            ],
            queue=[{"movieId": 2, "downloadId": "AAAA"}],
        )
        sonarr = FakeArrExpiry(
            series=[
                {
                    "id": 5,
                    "tmdbId": 2001,
                    "tvdbId": 3001,
                    "title": "Imported Series",
                    "statistics": {"episodeFileCount": 4},
                }
            ]
        )
        mgr = RequestExpiryManager(
            self.config, self.store, seerr, radarr, sonarr, clock=lambda: self.now
        )
        mgr.process_requests([])

        self.assertEqual(seerr.deleted_ids, [])
        self.assertEqual(radarr.deleted_movies, [])
        self.assertEqual(sonarr.deleted_series, [])
        self.assertEqual(self.store.list_events("no_release"), [])

    def test_stalled_download_reported_separately_without_cancelling(self) -> None:
        torrents = [
            {
                "hash": "f" * 40,
                "name": "Stalled.Movie.2024",
                "category": "movies",
                "state": "stalledDL",
                "dlspeed": 0,
                "progress": 0.42,
                "last_activity": self.now - 45 * 60,
            }
        ]
        mgr = RequestExpiryManager(
            self.config, self.store, None, None, None, clock=lambda: self.now
        )
        reported = mgr.check_stalled_downloads(torrents)
        self.assertEqual(reported, ["f" * 40])
        events = self.store.list_events("download_stalled")
        self.assertEqual(len(events), 1)
        self.assertIn("stalled", events[0]["reason"].lower())


if __name__ == "__main__":
    unittest.main()
