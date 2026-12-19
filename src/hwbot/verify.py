"""``hwbot --verify``: checks that the data on disk is complete and undamaged. Never contacts Slack."""

from __future__ import annotations

import hashlib
from typing import Callable

from .config import Config
from .db import Database
from .storage import BlobStore


def run_verify(cfg: Config, out: Callable[[str], None] = print) -> int:
    """Print a report; return 0 if the database is sound and every stored file is present and intact."""
    if not cfg.db_path.exists():
        out(f"nothing to verify: {cfg.db_path} does not exist yet")
        return 0
    db = Database(cfg.db_path)
    blobs = BlobStore(cfg.blob_dir, cfg.max_upload_bytes)
    problems = 0
    found = db.integrity_check()
    if found:
        problems += len(found)
        for line in found[:10]:
            out(f"FAILED  database: {line}")
    else:
        out("ok      database integrity check")
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT d.name, v.version, v.sha256, v.size FROM versions v JOIN documents d ON d.id = v.doc_id "
            "ORDER BY d.name, v.version"
        ).fetchall()
    for name, version, sha, size in rows:
        path = blobs.blob_path(sha)
        if not path.is_file():
            out(f"MISSING {name} v{version}: stored file {sha[:12]}… is gone")
            problems += 1
            continue
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while chunk := fh.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest() != sha or path.stat().st_size != size:
            out(f"DAMAGED {name} v{version}: stored file {sha[:12]}… does not match its checksum")
            problems += 1
    problems += _check_channels(db, out)
    out(f"ok      {len(rows)} stored version(s) checked" if not problems else f"{problems} problem(s) found")
    return 1 if problems else 0


def _check_channels(db: Database, out: Callable[[str], None]) -> int:
    """Every version, comment and event must carry the same channel as its document (channel isolation)."""
    problems = 0
    with db.connect() as conn:
        for table in ("versions", "comments", "events"):
            n = conn.execute(
                f"SELECT COUNT(*) FROM {table} t JOIN documents d ON d.id = t.doc_id WHERE t.channel_id <> d.channel_id"
            ).fetchone()[0]
            if n:
                out(f"FAILED  {n} row(s) in {table} belong to a different channel than their document")
                problems += 1
    if not problems:
        out("ok      every row belongs to the channel of its document")
    return problems
