"""SQLite access: schema, a per-call connection helper and typed row objects.

A fresh connection is opened for every operation and always closed, so threads never share
a connection and nothing leaks. Writes use ``BEGIN IMMEDIATE`` so version numbers and comment
indexes are allocated atomically even with concurrent handlers.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

log = logging.getLogger(__name__)

# Version 2 = a channel only works once an administrator enabled it (table ``channels``).
# Version 1 = every row carries its channel (channels are fully isolated from each other).
# Version 0 = the first release: only ``documents`` knew its channel.
SCHEMA_VERSION = 2

# The channels where the bot is switched on. The primary key is the only index the per-message check needs.
_CHANNELS_TABLE = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    enabled_by TEXT NOT NULL,
    enabled_at INTEGER NOT NULL
)
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY,
    channel_id  TEXT NOT NULL,
    name        TEXT NOT NULL,
    name_key    TEXT NOT NULL,
    owner_id    TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('word', 'ppt')),
    created_at  INTEGER NOT NULL,
    UNIQUE (channel_id, name_key)
);
CREATE TABLE IF NOT EXISTS versions (
    id                INTEGER PRIMARY KEY,
    doc_id            INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    version           INTEGER NOT NULL,
    sha256            TEXT NOT NULL,
    ext               TEXT NOT NULL,
    size              INTEGER NOT NULL,
    original_filename TEXT NOT NULL,
    submitted_by      TEXT NOT NULL,
    submitted_at      INTEGER NOT NULL,
    slack_file_id     TEXT,
    channel_id        TEXT NOT NULL,
    UNIQUE (doc_id, version)
);
CREATE TABLE IF NOT EXISTS comments (
    id                  INTEGER PRIMARY KEY,
    doc_id              INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    idx                 INTEGER NOT NULL,
    created_in_version  INTEGER NOT NULL,
    text                TEXT NOT NULL,
    author_id           TEXT NOT NULL,
    created_at          INTEGER NOT NULL,
    resolved_in_version INTEGER,
    resolved_by         TEXT,
    resolved_at         INTEGER,
    channel_id          TEXT NOT NULL,
    UNIQUE (doc_id, idx)
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    doc_id      INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    comment_idx INTEGER NOT NULL,
    action      TEXT NOT NULL CHECK (action IN ('create', 'resolve', 'reopen')),
    actor_id    TEXT NOT NULL,
    version_at  INTEGER NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    at          INTEGER NOT NULL,
    channel_id  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_comment ON events(doc_id, comment_idx, id);
""" + _CHANNELS_TABLE + ";"

# Indexes that need the channel_id columns (created after a fresh schema and after the v0 -> v1 upgrade).
# The Slack file id is unique per channel, not globally: the same file may be shared into several channels.
_CHANNEL_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_versions_channel_doc ON versions(channel_id, doc_id, version)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_versions_channel_slack_file"
    " ON versions(channel_id, slack_file_id) WHERE slack_file_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_comments_channel_doc ON comments(channel_id, doc_id, idx)",
    "CREATE INDEX IF NOT EXISTS idx_events_channel_doc ON events(channel_id, doc_id, comment_idx, id)",
)

# Version 0 -> 1, run inside one transaction (all of it or none of it). The new columns get a temporary
# default so ALTER TABLE is allowed; every row is then filled in from its document (a row without a document
# gets NULL, which the NOT NULL constraint rejects, so the whole upgrade is refused instead of guessing).
_MIGRATE_V0_TO_V1 = (
    "ALTER TABLE versions ADD COLUMN channel_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE comments ADD COLUMN channel_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE events ADD COLUMN channel_id TEXT NOT NULL DEFAULT ''",
    "UPDATE versions SET channel_id = (SELECT channel_id FROM documents WHERE documents.id = versions.doc_id)",
    "UPDATE comments SET channel_id = (SELECT channel_id FROM documents WHERE documents.id = comments.doc_id)",
    "UPDATE events SET channel_id = (SELECT channel_id FROM documents WHERE documents.id = events.doc_id)",
    "DROP INDEX IF EXISTS idx_versions_slack_file",
)

# Version 1 -> 2: create ``channels`` and switch on every channel that already has documents, so an upgrade never
# silences a channel that is in use (``?`` is the upgrade time). Channels without documents must be enabled by an admin.
_MIGRATE_V1_TO_V2 = (
    _CHANNELS_TABLE,
    "INSERT OR IGNORE INTO channels (channel_id, enabled_by, enabled_at)"
    " SELECT DISTINCT channel_id, 'migration', ? FROM documents",
)


@dataclass(frozen=True)
class Document:
    id: int
    channel_id: str
    name: str
    owner_id: str
    kind: str
    created_at: int


@dataclass(frozen=True)
class Version:
    id: int
    doc_id: int
    version: int
    sha256: str
    ext: str
    size: int
    original_filename: str
    submitted_by: str
    submitted_at: int
    slack_file_id: str | None
    channel_id: str = ""


@dataclass(frozen=True)
class Comment:
    id: int
    doc_id: int
    idx: int
    created_in_version: int
    text: str
    author_id: str
    created_at: int
    resolved_in_version: int | None
    resolved_by: str | None
    resolved_at: int | None
    channel_id: str = ""

    @property
    def is_open(self) -> bool:
        return self.resolved_in_version is None

    def open_after(self, version: int) -> bool:
        """Was this comment still open when ``version`` was the latest reviewed version?"""
        if self.created_in_version > version:
            return False
        return self.resolved_in_version is None or self.resolved_in_version > version


@dataclass(frozen=True)
class Event:
    id: int
    doc_id: int
    comment_idx: int
    action: str
    actor_id: str
    version_at: int
    note: str
    at: int
    channel_id: str = ""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = self._user_version(conn)
            if version < SCHEMA_VERSION and self._has_table(conn, "documents"):
                self._migrate(conn, version)
            conn.executescript(SCHEMA)
            for statement in _CHANNEL_INDEXES:
                conn.execute(statement)
            if self._user_version(conn) < SCHEMA_VERSION:  # a brand-new, empty database
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # -- schema upgrades -----------------------------------------------------------------
    @staticmethod
    def _user_version(conn: sqlite3.Connection) -> int:
        return conn.execute("PRAGMA user_version").fetchone()[0]

    @staticmethod
    def _has_table(conn: sqlite3.Connection, name: str) -> bool:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    def _migrate(self, conn: sqlite3.Connection, start: int) -> None:
        """Upgrade an older database to the current schema, step by step (v0 -> v1 -> v2) in ONE transaction.

        v1 adds ``channel_id`` to every table; v2 adds the ``channels`` switch and grandfathers every channel that
        already has documents. A verified copy of the old database (``backups/pre-migration-v<first step>-<UTC>``;
        never rotated away) is written first, but only if it holds any data. The upgrade is atomic, so a failure
        leaves the original untouched and the bot refuses to start.
        """
        has_data = conn.execute("SELECT EXISTS(SELECT 1 FROM documents)").fetchone()[0]
        safety = None
        if has_data:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            safety = self.path.parent / "backups" / f"pre-migration-v{start + 1}-{stamp}.sqlite3"
            self.backup_to(safety)
            log.warning("upgrading the database from schema v%d to v%d; a copy of the old one was saved to %s",
                        start, SCHEMA_VERSION, safety)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = self._user_version(conn)  # another process may have upgraded it while we waited for the lock
                if version == 0:
                    for statement in _MIGRATE_V0_TO_V1:
                        conn.execute(statement)
                    for statement in _CHANNEL_INDEXES:
                        conn.execute(statement)
                    version = 1
                if version == 1:
                    conn.execute(_MIGRATE_V1_TO_V2[0])
                    conn.execute(_MIGRATE_V1_TO_V2[1], (int(time.time()),))
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        except BaseException:
            log.error("upgrading the database failed; it was left unchanged%s",
                      f" (a copy is also at {safety})" if safety else "", exc_info=True)
            raise

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """A read connection (autocommit). Always closed on exit."""
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA synchronous=FULL")  # a committed comment/version survives a power cut
            yield conn
        finally:
            conn.close()

    def integrity_check(self) -> list[str]:
        """Problems found by SQLite's own consistency check (an empty list means the database is sound)."""
        try:
            with self.connect() as conn:
                rows = [r[0] for r in conn.execute("PRAGMA integrity_check")]
                rows += [f"foreign key violation in {r[0]}" for r in conn.execute("PRAGMA foreign_key_check")]
        except sqlite3.DatabaseError as exc:
            return [f"cannot read the database: {exc}"]
        return [] if rows == ["ok"] else [r for r in rows if r != "ok"]

    def backup_to(self, dest: Path) -> None:
        """A consistent copy of the live database (safe while the bot is running), written atomically."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        try:
            with self.connect() as src:
                target = sqlite3.connect(tmp)
                try:
                    src.backup(target)
                finally:
                    target.close()
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """A write transaction: commits on success, rolls back on any exception."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")


# -- row mappers ----------------------------------------------------------------------
def to_document(row: sqlite3.Row) -> Document:
    return Document(row["id"], row["channel_id"], row["name"], row["owner_id"], row["kind"], row["created_at"])


def to_version(row: sqlite3.Row) -> Version:
    return Version(
        row["id"], row["doc_id"], row["version"], row["sha256"], row["ext"], row["size"],
        row["original_filename"], row["submitted_by"], row["submitted_at"], row["slack_file_id"],
        row["channel_id"],
    )


def to_comment(row: sqlite3.Row) -> Comment:
    return Comment(
        row["id"], row["doc_id"], row["idx"], row["created_in_version"], row["text"],
        row["author_id"], row["created_at"], row["resolved_in_version"], row["resolved_by"],
        row["resolved_at"], row["channel_id"],
    )


def to_event(row: sqlite3.Row) -> Event:
    return Event(
        row["id"], row["doc_id"], row["comment_idx"], row["action"], row["actor_id"],
        row["version_at"], row["note"], row["at"], row["channel_id"],
    )
