"""Automatic, verified backups of the SQLite database.

The uploaded files are content-addressed and never modified, so the database is the only thing that
changes; a consistent copy of it (plus the ``store`` folder) is a complete backup. Backups are written
next to the data (``<data dir>/backups``), rotated, and skipped if the live database fails its integrity
check, so a damaged database can never push the last good backup out of the rotation.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

from .db import Database

log = logging.getLogger(__name__)
PREFIX = "hwbot-"
SUFFIX = ".sqlite3"


def list_backups(directory: Path) -> list[Path]:
    """Existing backups, oldest first."""
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.name.startswith(PREFIX) and p.name.endswith(SUFFIX))


def make_backup(db: Database, directory: Path, keep: int, now: datetime | None = None) -> Path | None:
    """Write one backup and delete the oldest beyond ``keep``. Returns its path, or ``None`` if skipped."""
    if keep <= 0:
        return None
    problems = db.integrity_check()
    if problems:
        log.error("the database failed its integrity check, backup skipped (restore the latest backup): %s", problems[:3])
        return None
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    dest = directory / f"{PREFIX}{stamp}{SUFFIX}"
    db.backup_to(dest)
    check = Database.__new__(Database)  # verify without mutating the backup into WAL mode
    check.path = dest
    if check.integrity_check():
        dest.unlink(missing_ok=True)
        log.error("the new backup failed verification and was discarded")
        return None
    for old in list_backups(directory)[:-keep]:
        old.unlink(missing_ok=True)
        for extra in ("-wal", "-shm"):
            Path(str(old) + extra).unlink(missing_ok=True)
    log.info("database backup written: %s", dest.name)
    return dest


class BackupWorker:
    """Backs up once at start-up and then every ``interval_hours``, on a daemon thread."""

    def __init__(self, db: Database, directory: Path, keep: int, interval_hours: int) -> None:
        self.db, self.directory, self.keep = db, directory, keep
        self.interval = interval_hours * 3600
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        try:
            make_backup(self.db, self.directory, self.keep)
        except Exception:  # noqa: BLE001 - a failed backup must never take the bot down
            log.exception("database backup failed")

    def _loop(self) -> None:
        self.run_once()
        while not self._stop.wait(self.interval):
            self.run_once()

    def start(self) -> None:
        if self.keep <= 0 or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="hwbot-backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
