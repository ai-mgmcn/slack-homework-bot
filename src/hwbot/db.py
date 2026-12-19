"""SQLite access: schema, a per-call connection helper and typed row objects.

A fresh connection is opened for every operation and always closed, so threads never share
a connection and nothing leaks. Writes use ``BEGIN IMMEDIATE`` so version numbers and comment
indexes are allocated atomically even with concurrent handlers.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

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
    UNIQUE (doc_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_versions_slack_file
    ON versions(slack_file_id) WHERE slack_file_id IS NOT NULL;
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
    at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_comment ON events(doc_id, comment_idx, id);
"""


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


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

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
    )


def to_comment(row: sqlite3.Row) -> Comment:
    return Comment(
        row["id"], row["doc_id"], row["idx"], row["created_in_version"], row["text"],
        row["author_id"], row["created_at"], row["resolved_in_version"], row["resolved_by"],
        row["resolved_at"],
    )


def to_event(row: sqlite3.Row) -> Event:
    return Event(
        row["id"], row["doc_id"], row["comment_idx"], row["action"], row["actor_id"],
        row["version_at"], row["note"], row["at"],
    )
