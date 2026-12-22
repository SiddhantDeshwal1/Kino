from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from typing import Any, Dict, List

from orbit_worker.clients import ApiError
from orbit_worker.config import WorkerConfig
from orbit_worker.db import StateStore
from orbit_worker.importer import DownloadImporter
from tests.test_validator import _make_fake_ffprobe


class FakeQBit:
    def __init__(self, torrents: List[Dict[str, Any]]) -> None:
        self.torrents = torrents
        self.policies_applied: List[tuple[str, str]] = []

    def list_torrents(self) -> List[Dict[str, Any]]:
        return list(self.torrents)

    def apply_post_import_policy(self, torrent_hash: str, policy: str) -> None:
        self.policies_applied.append((torrent_hash, policy))


class FakeArr:
    def __init__(self, app_type: str) -> None:
        self.app_type = app_type
        self.commands_submitted: List[Dict[str, Any]] = []
        self.command_status: Dict[int, Dict[str, Any]] = {}
        self.history_by_dl: Dict[str, List[Dict[str, Any]]] = {}
        self.movies: Dict[int, Dict[str, Any]] = {}
        self.series: Dict[int, Dict[str, Any]] = {}
        self.episode_files: Dict[int, List[Dict[str, Any]]] = {}
        self.fail_submit = False
        self._next_cmd_id = 100

    def submit_downloaded_scan(
        self, release_path: str, download_client_id: str, import_mode: str = "Copy"
    ) -> Dict[str, Any]:
        if self.fail_submit:
            raise ApiError("simulated Arr 500", status=500)
        cid = self._next_cmd_id
        self._next_cmd_id += 1
        entry = {
            "id": cid,
            "path": release_path,
            "downloadClientId": download_client_id,
            "importMode": import_mode,
        }
        self.commands_submitted.append(entry)
        self.command_status[cid] = {"id": cid, "status": "completed"}
        return {"id": cid, "status": "queued"}

    def get_command(self, command_id: int) -> Dict[str, Any]:
        return self.command_status.get(command_id, {"id": command_id, "status": "completed"})

    def get_history_by_download_id(self, download_id: str) -> List[Dict[str, Any]]:
        return self.history_by_dl.get(download_id.upper(), [])

    def get_movie(self, movie_id: int) -> Dict[str, Any]:
        return self.movies[movie_id]

    def get_series(self, series_id: int) -> Dict[str, Any]:
        return self.series[series_id]

    def list_episode_files(self, series_id: int) -> List[Dict[str, Any]]:
        return self.episode_files.get(series_id, [])


class ImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.complete = self.root / "downloads" / "complete"
        self.invalid = self.root / "downloads" / "invalid"
        self.movies_media = self.root / "media" / "movies"
        self.series_media = self.root / "media" / "series"
        for p in (self.complete / "movies", self.complete / "series", self.invalid, self.movies_media, self.series_media):
            p.mkdir(parents=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.ffprobe_ok = str(_make_fake_ffprobe(self.bin_dir, "valid"))
        self.now = 1_700_000_000.0
        self.config = WorkerConfig(
            data_dir=self.root,
            appdata_dir=self.root / "appdata",
            state_db_path=self.root / "appdata" / "state.sqlite",
            downloads_complete_dir=self.complete,
            downloads_invalid_dir=self.invalid,
            media_dir=self.root / "media",
            media_movies_dir=self.movies_media,
            media_series_dir=self.series_media,
            min_video_bytes=1024,
            stability_polls_required=2,
            max_import_attempts=3,
            import_backoff_base_seconds=60,
            ffprobe_bin=self.ffprobe_ok,
        )
        self.store = StateStore(self.config.state_db_path)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _clock(self) -> float:
        return self.now

    def test_movie_requires_two_stable_polls_and_imports_once(self) -> None:
        rel = self.complete / "movies" / "Dune.2021"
        rel.mkdir(parents=True)
        vid = rel / "Dune.2021.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        vid.chmod(0o644)

        thash = "a" * 40
        qbit = FakeQBit(
            [
                {
                    "hash": thash,
                    "name": "Dune.2021",
                    "category": "movies",
                    "state": "stoppedUP",
                    "progress": 1.0,
                    "amount_left": 0,
                    "content_path": str(rel),
                }
            ]
        )
        radarr = FakeArr("radarr")
        imported_file = str(self.movies_media / "Dune (2021)" / "Dune (2021).mkv")
        radarr.history_by_dl[thash.upper()] = [
            {
                "eventType": "downloadFolderImported",
                "movieId": 42,
                "sourceTitle": "Dune (2021)",
                "data": {"importedPath": imported_file},
            }
        ]
        radarr.movies[42] = {
            "id": 42,
            "title": "Dune",
            "hasFile": True,
            "movieFile": {"id": 900, "path": imported_file},
        }

        importer = DownloadImporter(self.config, self.store, qbit, radarr, None, clock=self._clock)

        # Poll 1: detected, stable_polls=1 -> NOT validated or imported yet
        importer.poll_once()
        job = self.store.get_job(thash)
        self.assertEqual(job["state"], "detected")
        self.assertEqual(job["stable_polls"], 1)
        self.assertEqual(len(radarr.commands_submitted), 0)
        self.assertEqual(len(qbit.policies_applied), 0)

        # Poll 2: stable_polls=2 -> validated -> imported -> qBit policy applied
        self.now += 60
        importer.poll_once()
        job = self.store.get_job(thash)
        self.assertEqual(job["state"], "imported")
        self.assertEqual(len(qbit.policies_applied), 1)
        self.assertEqual(qbit.policies_applied[0], (thash, "delete_files"))
        enrolled = self.store.list_enrolled_media()
        self.assertEqual(len(enrolled), 1)
        self.assertEqual(enrolled[0]["file_path"], imported_file)
        self.assertEqual(enrolled[0]["arr_item_id"], 42)

        # Poll 3: already imported -> idempotent no-op
        self.now += 60
        importer.poll_once()
        self.assertEqual(len(qbit.policies_applied), 1)

    def test_season_pack_enrolls_each_episode_individually(self) -> None:
        rel = self.complete / "series" / "Show.S01"
        rel.mkdir(parents=True)
        for ep in (1, 2, 3):
            f = rel / f"Show.S01E0{ep}.mkv"
            f.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
            f.chmod(0o644)

        thash = "b" * 40
        qbit = FakeQBit(
            [
                {
                    "hash": thash,
                    "name": "Show.S01",
                    "category": "series",
                    "state": "uploading",
                    "progress": 1.0,
                    "amount_left": 0,
                    "content_path": str(rel),
                }
            ]
        )
        sonarr = FakeArr("sonarr")
        sonarr.series[7] = {"id": 7, "title": "Show"}
        sonarr.episode_files[7] = [
            {"id": 500 + ep, "path": str(self.series_media / "Show" / f"S01E0{ep}.mkv")}
            for ep in (1, 2, 3)
        ]

        # History appears only after scan command is submitted
        importer = DownloadImporter(self.config, self.store, qbit, None, sonarr, clock=self._clock)
        importer.poll_once()
        self.now += 60
        # Populate history once command submits
        orig_submit = sonarr.submit_downloaded_scan

        def submit_and_populate(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            res = orig_submit(*args, **kwargs)
            sonarr.history_by_dl[thash.upper()] = [
                {
                    "eventType": "downloadFolderImported",
                    "seriesId": 7,
                    "episodeId": 700 + ep,
                    "data": {
                        "fileId": 500 + ep,
                        "importedPath": str(self.series_media / "Show" / f"S01E0{ep}.mkv"),
                    },
                }
                for ep in (1, 2, 3)
            ]
            return res

        sonarr.submit_downloaded_scan = submit_and_populate  # type: ignore[assignment]
        importer.poll_once()

        job = self.store.get_job(thash)
        self.assertEqual(job["state"], "imported")
        self.assertEqual(len(sonarr.commands_submitted), 1)
        enrolled = self.store.list_enrolled_media()
        self.assertEqual(len(enrolled), 3)
        self.assertEqual({e["arr_item_id"] for e in enrolled}, {701, 702, 703})
        self.assertTrue(all(e["series_id"] == 7 for e in enrolled))

    def test_invalid_release_moved_to_invalid_and_never_sent_to_arr(self) -> None:
        rel = self.complete / "movies" / "Malicious.2025"
        rel.mkdir(parents=True)
        bad = rel / "movie.exe"
        bad.write_bytes(b"MZbad")
        bad.chmod(0o644)

        thash = "c" * 40
        qbit = FakeQBit(
            [
                {
                    "hash": thash,
                    "name": "Malicious.2025",
                    "category": "movies",
                    "state": "stoppedUP",
                    "progress": 1.0,
                    "amount_left": 0,
                    "content_path": str(rel),
                }
            ]
        )
        radarr = FakeArr("radarr")
        importer = DownloadImporter(self.config, self.store, qbit, radarr, None, clock=self._clock)

        importer.poll_once()
        self.now += 60
        importer.poll_once()

        job = self.store.get_job(thash)
        self.assertEqual(job["state"], "failed")
        self.assertFalse(rel.exists())
        self.assertTrue(Path(job["invalid_path"]).exists())
        self.assertEqual(len(radarr.commands_submitted), 0)
        events = self.store.list_events("validation_failed")
        self.assertEqual(len(events), 1)

    def test_restart_reconciliation_prevents_duplicate_import(self) -> None:
        rel = self.complete / "movies" / "CrashMidImport.2024"
        rel.mkdir(parents=True)
        vid = rel / "CrashMidImport.2024.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        vid.chmod(0o644)

        thash = "d" * 40
        self.store.upsert_detected_job(
            torrent_hash=thash,
            torrent_name="CrashMidImport.2024",
            media_type="movie",
            category="movies",
            release_path=str(rel),
            size_signature="sig",
            now=self.now,
        )
        self.store.update_job(thash, state="importing", arr_command_id=555, now=self.now)

        radarr = FakeArr("radarr")
        imported_file = str(self.movies_media / "CrashMidImport (2024)" / "movie.mkv")
        radarr.history_by_dl[thash.upper()] = [
            {
                "eventType": "downloadFolderImported",
                "movieId": 99,
                "data": {"importedPath": imported_file},
            }
        ]
        radarr.movies[99] = {
            "id": 99,
            "title": "CrashMidImport",
            "hasFile": True,
            "movieFile": {"id": 990, "path": imported_file},
        }
        qbit = FakeQBit([])
        importer = DownloadImporter(self.config, self.store, qbit, radarr, None, clock=self._clock)
        importer.reconcile_on_startup()

        job = self.store.get_job(thash)
        self.assertEqual(job["state"], "imported")
        self.assertEqual(len(radarr.commands_submitted), 0)
        self.assertEqual(len(qbit.policies_applied), 1)

    def test_failed_arr_import_retries_with_backoff_then_fails(self) -> None:
        rel = self.complete / "movies" / "RetryMovie.2024"
        rel.mkdir(parents=True)
        vid = rel / "RetryMovie.2024.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        vid.chmod(0o644)

        thash = "e" * 40
        qbit = FakeQBit(
            [
                {
                    "hash": thash,
                    "name": "RetryMovie.2024",
                    "category": "movies",
                    "state": "stoppedUP",
                    "progress": 1.0,
                    "amount_left": 0,
                    "content_path": str(rel),
                }
            ]
        )
        radarr = FakeArr("radarr")
        radarr.fail_submit = True
        importer = DownloadImporter(self.config, self.store, qbit, radarr, None, clock=self._clock)

        importer.poll_once()
        self.now += 60
        importer.poll_once()  # attempt 1 -> backoff 60s
        job = self.store.get_job(thash)
        self.assertEqual(job["state"], "validated")
        self.assertEqual(job["attempt_count"], 1)

        # Too early: backoff prevents retry
        self.now += 30
        importer.poll_once()
        self.assertEqual(self.store.get_job(thash)["attempt_count"], 1)

        # Attempt 2 -> backoff 120s
        self.now += 40
        importer.poll_once()
        self.assertEqual(self.store.get_job(thash)["attempt_count"], 2)

        # Attempt 3 (max_import_attempts=3) -> permanently failed
        self.now += 130
        importer.poll_once()
        job = self.store.get_job(thash)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["attempt_count"], 3)
        self.assertEqual(len(self.store.list_events("import_failed")), 1)
        # Original torrent was NOT deleted on failure
        self.assertEqual(len(qbit.policies_applied), 0)


if __name__ == "__main__":
    unittest.main()
