from __future__ import annotations

import argparse
import json
import logging
import shutil
import signal
import sys
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional

from . import __version__
from .clients import (
    ApiError,
    ArrClient,
    GluetunClient,
    JellyfinClient,
    ProwlarrClient,
    QBitClient,
    SeerrClient,
)
from .config import WorkerConfig
from .db import StateStore
from .expiry import RequestExpiryManager
from .health import HealthServer
from .importer import DownloadImporter
from .observability import ObservabilityCollector
from .retention import RetentionManager
from .user_admin import UserAdminManager

logger = logging.getLogger("orbit_worker")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    logging.Formatter.converter = time.gmtime


class OrbitWorker:
    def __init__(self, config: WorkerConfig) -> None:
        self.config = config
        self.store = StateStore(config.state_db_path)
        self.qbit = QBitClient(
            config.qbit_url,
            config.qbit_user,
            config.qbit_pass,
            timeout=config.http_timeout_seconds,
        )
        self.radarr = (
            ArrClient("radarr", config.radarr_url, config.radarr_api_key, timeout=config.http_timeout_seconds)
            if config.radarr_api_key
            else None
        )
        self.sonarr = (
            ArrClient("sonarr", config.sonarr_url, config.sonarr_api_key, timeout=config.http_timeout_seconds)
            if config.sonarr_api_key
            else None
        )
        self.seerr = (
            SeerrClient(config.seerr_url, config.seerr_api_key, timeout=config.http_timeout_seconds)
            if config.seerr_api_key
            else None
        )
        self.jellyfin = (
            JellyfinClient(config.jellyfin_url, config.jellyfin_api_key, timeout=config.http_timeout_seconds)
            if config.jellyfin_api_key
            else None
        )
        self.prowlarr = (
            ProwlarrClient(config.prowlarr_url, config.prowlarr_api_key, timeout=config.http_timeout_seconds)
            if config.prowlarr_api_key
            else None
        )
        self.gluetun = (
            GluetunClient(config.gluetun_control_url, timeout=min(5, config.http_timeout_seconds))
            if config.gluetun_control_url
            else None
        )

        self.importer = DownloadImporter(
            config, self.store, self.qbit, self.radarr, self.sonarr
        )
        self.expiry = RequestExpiryManager(
            config, self.store, self.seerr, self.radarr, self.sonarr
        )
        self.retention = RetentionManager(
            config, self.store, self.jellyfin, self.radarr, self.sonarr
        )
        self.observability = ObservabilityCollector(
            config,
            self.store,
            self.qbit,
            self.radarr,
            self.sonarr,
            self.prowlarr,
            self.seerr,
            self.jellyfin,
            self.gluetun,
        )
        self.user_admin = UserAdminManager(
            config,
            self.store,
            self.jellyfin,
            self.seerr,
            self.radarr,
            self.sonarr,
            on_mutate=self.observability.invalidate_cache,
        )
        self._ready = False
        self._stop_event = threading.Event()

    def close(self) -> None:
        self.store.close()

    def health_status(self) -> Dict[str, Any]:
        ffprobe_ok = shutil.which(self.config.ffprobe_bin) is not None
        db_ok = True
        try:
            self.store.get_meta("last_poll_at")
        except Exception:
            db_ok = False
        return {
            "ok": self._ready and ffprobe_ok and db_ok,
            "version": __version__,
            "ffprobe": ffprobe_ok,
            "db": db_ok,
            "retention_delete_enabled": self.config.retention_delete_enabled,
            "last_poll_at": self.store.get_meta("last_poll_at"),
            "last_retention_run_at": self.store.get_meta("last_retention_run_at"),
        }

    def run_cycle(self) -> None:
        torrents: List[Dict[str, Any]] = []
        try:
            torrents = self.importer.poll_once()
        except ApiError as exc:
            logger.warning("Download poll cycle failed (will retry next minute): %s", exc)
        except Exception:
            logger.exception("Unexpected error in download poll cycle")

        try:
            self.expiry.check_stalled_downloads(torrents)
            self.expiry.process_requests(torrents)
        except Exception:
            logger.exception("Unexpected error in request expiry cycle")

        now = time.time()
        last_ret = float(self.store.get_meta("last_retention_run_at") or 0)
        if now - last_ret >= self.config.retention_interval_seconds:
            try:
                self.retention.run_once()
            except Exception:
                logger.exception("Unexpected error in daily retention cycle")

    def run_forever(self) -> None:
        def _handle_signal(signum: int, _frame: Any) -> None:
            logger.info("Received signal %d; shutting down gracefully.", signum)
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

        health = HealthServer(
            self.config.health_host,
            self.config.health_port,
            self.health_status,
            self.observability.get_snapshot,
            self.user_admin,
        )
        health.start()
        try:
            self.importer.reconcile_on_startup()
            self._ready = True
            logger.info(
                "orbit-worker v%s ready (poll=%ds, retention_delete=%s)",
                __version__,
                self.config.poll_interval_seconds,
                self.config.retention_delete_enabled,
            )
            while not self._stop_event.is_set():
                self.run_cycle()
                self._stop_event.wait(self.config.poll_interval_seconds)
        finally:
            self._ready = False
            health.stop()
            self.close()


def _cmd_healthcheck(config: WorkerConfig) -> int:
    url = f"http://127.0.0.1:{config.health_port}/readyz"
    try:
        with urllib.request.urlopen(url, timeout=4) as resp:
            if resp.status == 200:
                return 0
    except Exception:
        return 1
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(prog="orbit-worker")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Run the continuous worker daemon")
    sub.add_parser("once", help="Run a single reconcile + poll + expiry cycle")
    sub.add_parser(
        "retention-report",
        help="Run retention check in report-only mode and print JSON report",
    )
    sub.add_parser("healthcheck", help="Check local worker /readyz endpoint")
    enroll = sub.add_parser(
        "enroll-media", help="Explicitly enroll an existing media file into retention"
    )
    enroll.add_argument("--file-path", required=True)
    enroll.add_argument("--media-type", choices=("movie", "episode"), required=True)
    enroll.add_argument("--arr-item-id", type=int, required=True)
    enroll.add_argument("--arr-file-id", type=int, default=None)
    enroll.add_argument("--series-id", type=int, default=None)
    enroll.add_argument("--title", required=True)

    args = parser.parse_args(argv)
    config = WorkerConfig.from_env()

    if args.command == "healthcheck":
        return _cmd_healthcheck(config)

    worker = OrbitWorker(config)
    if args.command == "run":
        worker.run_forever()
        return 0
    if args.command == "once":
        try:
            worker.importer.reconcile_on_startup()
            worker.run_cycle()
        finally:
            worker.close()
        return 0
    if args.command == "retention-report":
        try:
            report = worker.retention.run_once(force_report_only=True)
            print(json.dumps(report, indent=2, sort_keys=True))
        finally:
            worker.close()
        return 0
    if args.command == "enroll-media":
        try:
            worker.store.enroll_media_item(
                file_path=args.file_path,
                media_type=args.media_type,
                arr_item_id=args.arr_item_id,
                arr_file_id=args.arr_file_id,
                series_id=args.series_id,
                title=args.title,
                enrolled=True,
            )
        finally:
            worker.close()
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
