"""Backups, integrity checks, fsync and --verify: the data must survive crashes and be recoverable."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from conftest import make_docx, submit_file
from hwbot import __main__ as entry
from hwbot import backup as bk
from hwbot import storage
from hwbot.config import ConfigError, load_config
from hwbot.db import Database
from hwbot.verify import run_verify


@pytest.fixture
def filled(service, tmp_path):
    submit_file(service, make_docx(tmp_path / "a.docx", [("p", "one")]))
    service.add_comments("C1", "essay", "U1", ["first", "second"])
    return service


def cfg_for(tmp_path, **env):
    return load_config({"HW_DATA_DIR": str(tmp_path / "data"), **env}, require_tokens=False)


class TestIntegrityAndBackupPrimitive:
    def test_a_healthy_database_has_no_problems(self, db):
        assert db.integrity_check() == []

    def test_a_damaged_database_is_reported_not_raised(self, tmp_path):
        path = tmp_path / "bad.sqlite3"
        path.write_bytes(b"this is not a database" * 100)
        problems = Database.__new__(Database)
        problems.path = path
        assert problems.integrity_check() and "cannot read" in problems.integrity_check()[0]

    def test_backup_is_a_complete_consistent_copy(self, filled, tmp_path):
        dest = tmp_path / "copy" / "b.sqlite3"
        filled.db.backup_to(dest)
        copy = sqlite3.connect(dest)
        assert copy.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
        assert copy.execute("SELECT COUNT(*) FROM versions").fetchone()[0] == 1
        copy.close()
        assert not list(dest.parent.glob("*.part"))

    def test_backup_while_people_are_writing_is_still_consistent(self, filled, tmp_path):
        stop = threading.Event()

        def writer():
            while not stop.is_set():
                filled.add_comments("C1", "essay", "U2", ["x", "y"])

        t = threading.Thread(target=writer)
        t.start()
        try:
            for i in range(5):
                dest = tmp_path / f"b{i}.sqlite3"
                filled.db.backup_to(dest)
                check = sqlite3.connect(dest)
                assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                n = check.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
                events = check.execute("SELECT COUNT(*) FROM events WHERE action='create'").fetchone()[0]
                assert n == events                                  # comments and their events are never split
                check.close()
        finally:
            stop.set()
            t.join()

    def test_writes_use_full_synchronous_mode(self, db):
        with db.connect() as conn:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL


class TestMakeBackup:
    def test_creates_a_verified_backup_and_rotates(self, filled, tmp_path):
        folder = tmp_path / "backups"
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for i in range(5):
            assert bk.make_backup(filled.db, folder, keep=3, now=start + timedelta(days=i))
        names = [p.name for p in bk.list_backups(folder)]
        assert names == ["hwbot-20260103-000000.sqlite3", "hwbot-20260104-000000.sqlite3", "hwbot-20260105-000000.sqlite3"]

    def test_keep_zero_disables_backups(self, filled, tmp_path):
        assert bk.make_backup(filled.db, tmp_path / "b", keep=0) is None and not (tmp_path / "b").exists()

    def test_a_damaged_live_database_never_overwrites_good_backups(self, filled, tmp_path, monkeypatch, caplog):
        folder = tmp_path / "backups"
        good = bk.make_backup(filled.db, folder, keep=1)
        monkeypatch.setattr(filled.db, "integrity_check", lambda: ["page 3 is corrupt"])
        with caplog.at_level(logging.ERROR):
            assert bk.make_backup(filled.db, folder, keep=1, now=datetime.now(timezone.utc) + timedelta(days=1)) is None
        assert bk.list_backups(folder) == [good] and "integrity check" in caplog.text

    def test_a_backup_that_fails_verification_is_discarded(self, filled, tmp_path, monkeypatch, caplog):
        calls = []
        real = Database.integrity_check

        def fake(self):
            calls.append(self.path)
            return [] if len(calls) == 1 else ["broken copy"]  # the live DB is fine, the new copy is not

        monkeypatch.setattr(Database, "integrity_check", fake)
        with caplog.at_level(logging.ERROR):
            assert bk.make_backup(filled.db, tmp_path / "b", keep=3) is None
        monkeypatch.setattr(Database, "integrity_check", real)
        assert bk.list_backups(tmp_path / "b") == [] and "failed verification" in caplog.text

    def test_a_backup_restores_to_a_working_service(self, filled, tmp_path):
        """The whole recovery story: back up, lose the database, restore the file, everything is back."""
        backup = bk.make_backup(filled.db, tmp_path / "backups", keep=3)
        restored = tmp_path / "restore" / "hwbot.sqlite3"
        restored.parent.mkdir()
        restored.write_bytes(backup.read_bytes())
        again = Database(restored)
        with again.connect() as conn:
            assert [r[0] for r in conn.execute("SELECT text FROM comments ORDER BY idx")] == ["first", "second"]
            assert conn.execute("SELECT name FROM documents").fetchone()[0] == "essay"


class TestWorker:
    def test_run_once_never_raises(self, filled, tmp_path, monkeypatch, caplog):
        worker = bk.BackupWorker(filled.db, tmp_path / "b", keep=2, interval_hours=1)
        monkeypatch.setattr(bk, "make_backup", lambda *a, **k: 1 / 0)
        with caplog.at_level(logging.ERROR):
            worker.run_once()
        assert "backup failed" in caplog.text

    def test_start_makes_a_backup_in_the_background_and_stop_is_clean(self, filled, tmp_path):
        worker = bk.BackupWorker(filled.db, tmp_path / "b", keep=2, interval_hours=24)
        worker.start()
        worker.start()  # a second start is a no-op
        for _ in range(100):
            if bk.list_backups(tmp_path / "b"):
                break
            threading.Event().wait(0.05)
        worker.stop()
        assert len(bk.list_backups(tmp_path / "b")) == 1

    def test_disabled_worker_starts_nothing(self, filled, tmp_path):
        worker = bk.BackupWorker(filled.db, tmp_path / "b", keep=0, interval_hours=24)
        worker.start()
        worker.stop()
        assert worker._thread is None


class TestStorageDurability:
    def test_staged_files_are_fsynced_and_renames_persisted(self, blobs, tmp_path, monkeypatch):
        synced = []
        real = os.fsync
        monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
        staged = blobs.stage([b"hello world"])
        blobs.adopt(staged)
        assert len(synced) >= 2  # the file itself, then the directory entry

    def test_directory_fsync_failures_are_ignored(self, tmp_path, monkeypatch):
        def boom(*a, **k):
            raise OSError("not supported")

        monkeypatch.setattr(os, "open", boom)
        storage._fsync_dir(tmp_path)  # cannot open the directory: must not raise
        monkeypatch.undo()
        monkeypatch.setattr(os, "fsync", boom)
        storage._fsync_dir(tmp_path)  # cannot fsync it: must not raise


class TestVerify:
    def run(self, cfg):
        lines: list[str] = []
        return run_verify(cfg, lines.append), lines

    def build(self, tmp_path):
        from hwbot.bootstrap import build_service

        cfg = cfg_for(tmp_path)
        service, blobs = build_service(cfg)
        submit_file(service, make_docx(tmp_path / "a.docx", [("p", "one")]))
        return cfg, service, blobs

    def test_nothing_to_verify_yet(self, tmp_path):
        code, lines = self.run(cfg_for(tmp_path))
        assert code == 0 and "does not exist" in lines[0]

    def test_healthy_data(self, tmp_path):
        cfg, *_ = self.build(tmp_path)
        code, lines = self.run(cfg)
        assert code == 0 and lines[0].startswith("ok") and "1 stored version" in lines[-1]

    def test_missing_and_damaged_files_are_named(self, tmp_path):
        cfg, service, blobs = self.build(tmp_path)
        sha = service.doc_detail("C1", "essay").versions[0].sha256
        blobs.blob_path(sha).write_bytes(b"tampered")
        code, lines = self.run(cfg)
        assert code == 1 and any("DAMAGED essay v1" in l for l in lines)
        blobs.blob_path(sha).unlink()
        code, lines = self.run(cfg)
        assert code == 1 and any("MISSING essay v1" in l for l in lines)

    def test_a_corrupt_database_is_reported(self, tmp_path):
        cfg, *_ = self.build(tmp_path)
        cfg.db_path.write_bytes(b"garbage" * 500)
        for extra in ("-wal", "-shm"):
            cfg.db_path.with_name(cfg.db_path.name + extra).unlink(missing_ok=True)
        with pytest.raises(sqlite3.DatabaseError):  # the schema step already refuses a non-database
            run_verify(cfg, lambda _l: None)


class TestConfigAndEntryPoint:
    def test_defaults_and_limits(self, tmp_path):
        c = cfg_for(tmp_path)
        assert (c.backup_keep, c.backup_interval_hours, c.backup_dir) == (14, 24, c.data_dir / "backups")
        assert cfg_for(tmp_path, HW_BACKUP_KEEP="0").backup_keep == 0
        for bad in ({"HW_BACKUP_KEEP": "-1"}, {"HW_BACKUP_KEEP": "x"}, {"HW_BACKUP_INTERVAL_HOURS": "0"}):
            with pytest.raises(ConfigError):
                cfg_for(tmp_path, **bad)

    def test_start_backups_starts_a_worker_and_reports_a_damaged_database(self, tmp_path, caplog):
        cfg = cfg_for(tmp_path)
        worker = entry._start_backups(cfg)
        assert worker is not None
        worker.stop()
        # damage the database: the problem is logged loudly but the bot would still start
        cfg.db_path.write_bytes(b"x" * 4096)
        for extra in ("-wal", "-shm"):
            cfg.db_path.with_name(cfg.db_path.name + extra).unlink(missing_ok=True)
        with caplog.at_level(logging.ERROR):
            assert entry._start_backups(cfg) is None
        assert "backup worker" in caplog.text

    def test_start_backups_reports_problems_but_continues(self, tmp_path, monkeypatch, caplog):
        cfg = cfg_for(tmp_path)
        monkeypatch.setattr(Database, "integrity_check", lambda self: ["page 7 is corrupt"])
        with caplog.at_level(logging.ERROR):
            worker = entry._start_backups(cfg)
        assert worker is not None and "DATABASE PROBLEM" in caplog.text
        worker.stop()

    def test_verify_flag(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HW_DATA_DIR", str(tmp_path / "d"))
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-1")
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-1")
        assert entry.main(["--verify"]) == 0
        assert "does not exist" in capsys.readouterr().out


def test_verify_reports_database_problems_and_still_checks_the_files(tmp_path, monkeypatch):
    from hwbot.bootstrap import build_service

    cfg = cfg_for(tmp_path)
    service, _ = build_service(cfg)
    submit_file(service, make_docx(tmp_path / "a.docx", [("p", "one")]))
    monkeypatch.setattr(Database, "integrity_check", lambda self: ["row 3 missing from index idx_x"])
    lines: list[str] = []
    assert run_verify(cfg, lines.append) == 1
    assert lines[0].startswith("FAILED  database") and "1 problem" in lines[-1]
