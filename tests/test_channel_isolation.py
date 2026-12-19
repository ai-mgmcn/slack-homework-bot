"""Channels are fully isolated: nothing recorded in one channel is ever visible or reachable from another.

Covers the data model (every row carries its channel), the service, the Slack handlers, the redelivery
guards, ``--verify`` and the automatic upgrade of a database created before channels were stored on every row.
"""

from __future__ import annotations

import json
import logging
import random
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from conftest import all_text, make_docx, submit_file
from hwbot import db as dbm
from hwbot.config import load_config
from hwbot.db import Database
from hwbot.errors import ConflictError, NotFoundError
from hwbot.verify import run_verify

CHANNELS = ("CA", "CB", "CC")


@contextmanager
def raw(path: Path):
    """A plain sqlite3 connection that commits and is always closed."""
    conn = sqlite3.connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def doc(tmp_path: Path, text: str, name: str | None = None) -> Path:
    return make_docx(tmp_path / (name or f"{abs(hash(text))}.docx"), [("p", text)])


@pytest.fixture
def three(service, tmp_path):
    """The same document name 'essay' in three channels, each with different content and comments."""
    for ch in CHANNELS:
        submit_file(service, doc(tmp_path, f"first draft in {ch}"), channel=ch, user=f"U{ch}")
        submit_file(service, doc(tmp_path, f"second draft in {ch}"), channel=ch, user=f"U{ch}")
        service.add_comments(ch, "essay", f"U{ch}", [f"secret remark of {ch} one", f"secret remark of {ch} two"])
    service.resolve("CA", "essay", 1, "UCA", "note from CA")
    return service


class TestServiceIsolation:
    def test_same_name_is_a_different_document_per_channel(self, three):
        ids = {three.find_document(ch, "essay").id for ch in CHANNELS}
        assert len(ids) == 3
        for ch in CHANNELS:
            detail = three.doc_detail(ch, "essay")
            assert [v.version for v in detail.versions] == [1, 2]
            assert {v.channel_id for v in detail.versions} == {ch}
            assert [c.idx for c in detail.comments] == [1, 2] and {c.channel_id for c in detail.comments} == {ch}

    def test_a_name_that_only_exists_elsewhere_is_unknown(self, three, tmp_path):
        submit_file(three, doc(tmp_path, "only here"), name="private-notes", channel="CA")
        assert three.find_document("CB", "private-notes") is None
        for call in (
            lambda: three.doc_detail("CB", "private-notes"),
            lambda: three.todo("CB", "private-notes"),
            lambda: three.resolved_history("CB", "private-notes"),
            lambda: three.add_comments("CB", "private-notes", "U1", ["x"]),
            lambda: three.resolve("CB", "private-notes", 1, "U1"),
            lambda: three.reopen("CB", "private-notes", 1, "U1"),
            lambda: three.compare("CB", "private-notes"),
        ):
            with pytest.raises(NotFoundError, match="No file named"):
                call()

    def test_lists_only_show_the_own_channel(self, three, tmp_path):
        submit_file(three, doc(tmp_path, "only in A"), name="a-only", channel="CA")
        assert [s.doc.name for s in three.list_docs("CA")] == ["a-only", "essay"]
        assert [s.doc.name for s in three.list_docs("CB")] == ["essay"]
        assert [d.name for d in three.list_docs_plain("CC")] == ["essay"]
        assert [s.doc.name for s in three.documents_of_kind("CB", "word")] == ["essay"]
        assert three.documents_of_kind("CZ", "word") == [] and three.list_docs("CZ") == []

    def test_open_counts_todo_and_resolved_are_per_channel(self, three):
        counts = {ch: three.list_docs(ch)[0].open_count for ch in CHANNELS}
        assert counts == {"CA": 1, "CB": 2, "CC": 2}
        todo_a = three.todo_all("CA")
        assert [c.text for d in todo_a for c in d.comments] == ["secret remark of CA two"]
        assert [c.text for d in three.todo_all("CB") for c in d.comments] == ["secret remark of CB one", "secret remark of CB two"]
        assert three.resolved_all("CB") == [] and three.resolved_all("CC") == []
        (detail, events), = three.resolved_all("CA")
        assert [c.text for c in detail.comments] == ["secret remark of CA one"]
        assert [e.note for e in events[1]] == ["", "note from CA"] and {e.channel_id for e in events[1]} == {"CA"}

    def test_events_never_leak_into_other_channels(self, three):
        three.reopen("CA", "essay", 1, "UCA", "again")
        for ch in ("CB", "CC"):
            _, events = three.comment_history(ch, "essay")
            assert {e.channel_id for evs in events.values() for e in evs} == {ch}
            assert all(e.actor_id == f"U{ch}" and e.note == "" for evs in events.values() for e in evs)
            assert [e.action for e in events[1]] == ["create"]

    def test_comment_numbers_restart_in_every_channel(self, three):
        _, added = three.add_comments("CB", "essay", "UX", ["third"])
        assert added[0].idx == 3
        assert three.add_comments("CC", "essay", "UX", ["third"])[1][0].idx == 3
        assert three.add_comments("CA", "essay", "UX", ["third", "fourth"])[1][-1].idx == 4

    def test_resolving_acts_only_on_the_own_channel(self, three):
        three.resolve("CB", "essay", 2, "UB", "done")
        assert [c.is_open for c in three.doc_detail("CB", "essay").comments] == [True, False]
        assert [c.is_open for c in three.doc_detail("CC", "essay").comments] == [True, True]
        assert [c.is_open for c in three.doc_detail("CA", "essay").comments] == [False, True]
        with pytest.raises(ConflictError, match="already resolved"):
            three.resolve("CA", "essay", 1, "UB")

    def test_the_same_slack_file_may_be_shared_into_two_channels(self, service, tmp_path):
        path = doc(tmp_path, "shared file")
        submit_file(service, path, channel="CA", file_id="F1")
        assert service.is_known_slack_file("CA", "F1") and not service.is_known_slack_file("CB", "F1")
        submit_file(service, path, channel="CB", file_id="F1")  # the same upload, shared into another channel
        assert service.is_known_slack_file("CB", "F1")
        with pytest.raises(ConflictError, match="already been submitted"):  # a redelivery inside one channel is refused
            submit_file(service, doc(tmp_path, "shared file 2"), channel="CB", file_id="F1")

    def test_compare_report_contains_only_the_own_channels_comments(self, service, tmp_path, chrome):
        for ch in CHANNELS:  # comments raised on v1, so the v1 -> v2 report lists them
            submit_file(service, doc(tmp_path, f"first draft in {ch}"), channel=ch)
            service.add_comments(ch, "essay", "U1", [f"secret remark of {ch}"])
            submit_file(service, doc(tmp_path, f"second draft in {ch}"), channel=ch)
        service.compare("CB", "essay")
        html = chrome.html[-1]
        assert "secret remark of CB" in html and "draft in CB" in html
        assert "secret remark of CA" not in html and "secret remark of CC" not in html and "draft in CA" not in html

    def test_concurrent_writes_in_different_channels_stay_apart(self, service, tmp_path):
        for ch in CHANNELS:
            submit_file(service, doc(tmp_path, f"base {ch}"), channel=ch)
        errors: list[BaseException] = []

        def worker(ch: str) -> None:
            try:
                for i in range(15):
                    service.add_comments(ch, "essay", "U1", [f"{ch}-{i}"])
                    service.resolve(ch, "essay", i + 1, "U1")
            except BaseException as exc:  # pragma: no cover - only on failure
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(ch,)) for ch in CHANNELS for _ in range(1)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        for ch in CHANNELS:
            comments = service.doc_detail(ch, "essay").comments
            assert [c.idx for c in comments] == list(range(1, 16))
            assert [c.text for c in comments] == [f"{ch}-{i}" for i in range(15)]
            assert not any(c.is_open for c in comments)

    def test_every_row_in_the_database_matches_its_documents_channel(self, three, db):
        with db.connect() as conn:
            for table in ("versions", "comments", "events"):
                assert conn.execute(
                    f"SELECT COUNT(*) FROM {table} t JOIN documents d ON d.id=t.doc_id WHERE t.channel_id<>d.channel_id"
                ).fetchone()[0] == 0
                assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE channel_id=''").fetchone()[0] == 0


class TestRandomizedModel:
    """A long random run over three channels, checked against a simple in-memory model after every step."""

    def test_random_operations_never_cross_channels(self, service, tmp_path):
        rng = random.Random(20260101)
        names = ("essay", "report")
        model: dict[tuple[str, str], dict] = {}
        counter = 0
        for step in range(300):
            ch, name = rng.choice(CHANNELS), rng.choice(names)
            state = model.get((ch, name))
            roll = rng.random()
            if state is None or roll < 0.15:
                counter += 1
                submit_file(service, doc(tmp_path, f"content {counter}", f"f{counter}.docx"), name=name, channel=ch)
                state = model.setdefault((ch, name), {"versions": 0, "comments": []})
                state["versions"] += 1
            elif roll < 0.55:
                text = f"{ch}/{name}/{step}"
                service.add_comments(ch, name, "U1", [text])
                state["comments"].append({"text": text, "open": True})
            elif state["comments"]:
                idx = rng.randrange(len(state["comments"]))
                item = state["comments"][idx]
                if item["open"]:
                    service.resolve(ch, name, idx + 1, "U2", "ok")
                else:
                    service.reopen(ch, name, idx + 1, "U2", "again")
                item["open"] = not item["open"]
            if step % 25 == 0 or step == 299:
                self._check(service, model)
        assert len(model) >= 4  # the run really did use several channels and names

    @staticmethod
    def _check(service, model):
        for ch in CHANNELS:
            expected = {name for (c, name) in model if c == ch}
            assert {d.name for d in service.list_docs_plain(ch)} == expected
            for name in expected:
                state = model[(ch, name)]
                detail = service.doc_detail(ch, name)
                assert len(detail.versions) == state["versions"]
                assert [(c.text, c.is_open) for c in detail.comments] == [(c["text"], c["open"]) for c in state["comments"]]
                assert {c.channel_id for c in detail.comments} == ({ch} if state["comments"] else set())
            open_texts = {c.text for d in service.todo_all(ch) for c in d.comments}
            assert open_texts == {c["text"] for (cc, _), s in model.items() if cc == ch for c in s["comments"] if c["open"]}
            assert all(t.startswith(f"{ch}/") for t in open_texts)


class TestHandlersIsolation:
    def test_commands_in_one_channel_never_show_another_channels_content(self, env, docs, tmp_path):
        env.upload("FA1", "essay.docx", docs[0], user="UA", channel="CA", ts="1.1")
        env.upload("FA2", "essay.docx", docs[1], user="UA", channel="CA", ts="1.2")
        env.cmd("comment essay classified remark from A", user="UA", channel="CA")
        deck = make_docx(tmp_path / "other.docx", [("p", "B only content")])
        env.upload("FB1", "other.docx", deck, text="hw submit other-doc", user="UB", channel="CB", ts="2.1")
        env.cmd("comment other-doc visible remark in B", user="UB", channel="CB")
        for text in ("list", "todo", "todo other-doc", "resolved"):
            out = all_text(env.cmd(text, user="UB", channel="CB").last)
            assert "classified remark" not in out and "essay" not in out, text
        assert "visible remark in B" in all_text(env.cmd("todo", user="UB", channel="CB").last)
        for text in ("todo essay", "resolved essay", "list essay", "compare essay", "comment essay x", "resolve essay 1", "reopen essay 1"):
            assert "No file named" in all_text(env.cmd(text, user="UB", channel="CB").last), text
        assert "other-doc" not in all_text(env.cmd("list", user="UA", channel="CA").last)
        assert "visible remark in B" not in all_text(env.cmd("todo", user="UA", channel="CA").last)

    def test_the_picker_only_offers_documents_of_its_own_channel(self, env, docs):
        env.upload("FA1", "essay.docx", docs[0], user="UA", channel="CA", ts="1.1")
        env.upload("FB1", "x.docx", docs[1], text="hw submit budget", user="UB", channel="CB", ts="2.1")
        env.slack.calls.clear()
        env.upload("FB2", "new.docx", docs[0], text="", user="UB", channel="CB", ts="2.2")
        posted = env.slack.named("chat_postMessage")[-1]
        assert posted["channel"] == "CB"
        options = [o["value"] for o in posted["blocks"][1]["elements"][0]["options"]]
        assert options == ["budget"] and "essay" not in json.dumps(posted)

    def test_a_slack_file_shared_into_two_channels_gets_a_prompt_in_each(self, env, docs):
        env.upload("F9", "essay.docx", docs[0], text="", user="UA", channel="CA", ts="1.1")
        env.upload("F9", "essay.docx", docs[0], text="", user="UA", channel="CB", ts="2.1")
        assert [c["channel"] for c in env.slack.named("chat_postMessage")] == ["CA", "CB"]
        env.upload("F9", "essay.docx", docs[0], text="", user="UA", channel="CA", ts="1.1")  # redelivery in CA: ignored
        assert len(env.slack.named("chat_postMessage")) == 2

    def test_shortcut_submit_of_the_same_file_in_two_channels_creates_two_documents(self, env, docs):
        env.upload("F9", "essay.docx", docs[0], text="hw submit essay", user="UA", channel="CA", ts="1.1")
        env.upload("F9", "essay.docx", docs[0], text="hw submit essay", user="UB", channel="CB", ts="2.1")
        assert [c["channel"] for c in env.slack.named("chat_postMessage")] == ["CA", "CB"]
        assert env.service.doc_detail("CA", "essay").versions[0].submitted_by == "UA"
        assert env.service.doc_detail("CB", "essay").versions[0].submitted_by == "UB"
        env.upload("F9", "essay.docx", docs[0], text="hw submit essay", user="UA", channel="CA", ts="1.1")  # redelivery
        assert len(env.slack.named("chat_postMessage")) == 2

    def test_claim_is_exclusive_per_channel_and_file(self, env):
        inter = env.h.interactions
        with inter.claim("CA", "F1") as a:
            with inter.claim("CB", "F1") as b, inter.claim("CA", "F1") as again:
                assert (a, b, again) == (True, True, False)

    def test_forgetting_a_file_only_affects_its_channel(self, env):
        inter = env.h.interactions
        assert inter._first_time("CA", "F1") and inter._first_time("CB", "F1")
        inter._forget("CA", "F1")
        assert inter._first_time("CA", "F1") and not inter._first_time("CB", "F1")


# ---- schema upgrade (v0 -> v1) ------------------------------------------------------------------------
V0_SCHEMA = """
CREATE TABLE documents (id INTEGER PRIMARY KEY, channel_id TEXT NOT NULL, name TEXT NOT NULL, name_key TEXT NOT NULL,
    owner_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('word', 'ppt')), created_at INTEGER NOT NULL,
    UNIQUE (channel_id, name_key));
CREATE TABLE versions (id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    version INTEGER NOT NULL, sha256 TEXT NOT NULL, ext TEXT NOT NULL, size INTEGER NOT NULL,
    original_filename TEXT NOT NULL, submitted_by TEXT NOT NULL, submitted_at INTEGER NOT NULL, slack_file_id TEXT,
    UNIQUE (doc_id, version));
CREATE UNIQUE INDEX idx_versions_slack_file ON versions(slack_file_id) WHERE slack_file_id IS NOT NULL;
CREATE TABLE comments (id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL, created_in_version INTEGER NOT NULL, text TEXT NOT NULL, author_id TEXT NOT NULL,
    created_at INTEGER NOT NULL, resolved_in_version INTEGER, resolved_by TEXT, resolved_at INTEGER,
    UNIQUE (doc_id, idx));
CREATE TABLE events (id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    comment_idx INTEGER NOT NULL, action TEXT NOT NULL CHECK (action IN ('create', 'resolve', 'reopen')),
    actor_id TEXT NOT NULL, version_at INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '', at INTEGER NOT NULL);
CREATE INDEX idx_events_comment ON events(doc_id, comment_idx, id);
"""


def make_v0(path: Path, rows: bool = True) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(V0_SCHEMA)
    if rows:
        for doc_id, ch in ((1, "CA"), (2, "CB")):
            conn.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", (doc_id, ch, "essay", "essay", f"U{ch}", "word", 1))
            conn.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (doc_id, doc_id, 1, "a" * 64, "docx", 5, "e.docx", f"U{ch}", 2, f"F{doc_id}"))
            conn.execute("INSERT INTO comments VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (doc_id, doc_id, 1, 1, f"remark {ch}", f"U{ch}", 3, None, None, None))
            conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", (doc_id, doc_id, 1, "create", f"U{ch}", 1, "", 3))
        conn.commit()
    conn.close()


def safety_copies(path: Path) -> list[Path]:
    return sorted((path.parent / "backups").glob("pre-migration-v1-*.sqlite3")) if (path.parent / "backups").exists() else []


class TestUpgrade:
    def test_a_fresh_database_starts_at_the_current_version_without_any_copy(self, tmp_path):
        path = tmp_path / "data" / "hw.sqlite3"
        Database(path)
        with raw(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbm.SCHEMA_VERSION == 2
        assert safety_copies(path) == []

    def test_an_old_database_is_upgraded_with_every_row_assigned_to_its_channel(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        db = Database(path)
        with db.connect() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbm.SCHEMA_VERSION
            for table in ("versions", "comments", "events"):
                assert {(r["doc_id"], r["channel_id"]) for r in conn.execute(f"SELECT * FROM {table}")} == {(1, "CA"), (2, "CB")}
        assert db.integrity_check() == []

    def test_the_old_database_is_copied_first_and_the_copy_is_intact(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        Database(path)
        (copy,) = safety_copies(path)
        assert not copy.name.startswith("hwbot-")  # never rotated away by the normal backups
        with raw(copy) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
            assert "channel_id" not in [r[1] for r in conn.execute("PRAGMA table_info(comments)")]

    def test_upgrading_is_idempotent(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        Database(path)
        Database(path)
        Database(path)
        assert len(safety_copies(path)) == 1
        with raw(path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2

    def test_an_empty_old_database_is_upgraded_without_a_copy(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v0(path, rows=False)
        Database(path)
        assert safety_copies(path) == []
        with raw(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbm.SCHEMA_VERSION
            assert "channel_id" in [r[1] for r in conn.execute("PRAGMA table_info(events)")]

    def test_the_slack_file_uniqueness_becomes_per_channel(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        db = Database(path)
        with db.connect() as conn:
            names = {r[1] for r in conn.execute("PRAGMA index_list(versions)")}
        assert "idx_versions_slack_file" not in names and "idx_versions_channel_slack_file" in names
        with db.transaction() as conn:  # the same Slack file id F1 now in channel CB: allowed
            conn.execute("INSERT INTO versions(doc_id, version, sha256, ext, size, original_filename, submitted_by,"
                         " submitted_at, slack_file_id, channel_id) VALUES (2, 2, 'b', 'docx', 1, 'f', 'U', 1, 'F1', 'CB')")
        with pytest.raises(sqlite3.IntegrityError):  # but not twice in the same channel
            with db.transaction() as conn:
                conn.execute("INSERT INTO versions(doc_id, version, sha256, ext, size, original_filename, submitted_by,"
                             " submitted_at, slack_file_id, channel_id) VALUES (2, 3, 'c', 'docx', 1, 'f', 'U', 1, 'F1', 'CB')")

    def test_the_bot_works_on_an_upgraded_database(self, tmp_path, blobs, soffice, chrome, thumbs, clock):
        from hwbot.service import JobLimiter, Service

        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        service = Service(Database(path), blobs, soffice, chrome, thumbs, JobLimiter(2, 1), clock)
        assert [c.text for c in service.doc_detail("CA", "essay").comments] == ["remark CA"]
        assert [c.text for c in service.doc_detail("CB", "essay").comments] == ["remark CB"]
        service.add_comments("CB", "essay", "UX", ["new"])
        service.resolve("CA", "essay", 1, "UX", "fine")
        assert [c.idx for c in service.doc_detail("CB", "essay").comments] == [1, 2]
        assert [c.is_open for c in service.doc_detail("CA", "essay").comments] == [False]
        assert {e.channel_id for evs in service.comment_history("CA", "essay")[1].values() for e in evs} == {"CA"}

    def test_a_failed_upgrade_changes_nothing_keeps_the_copy_and_stops_the_bot(self, tmp_path, monkeypatch, caplog):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        monkeypatch.setattr(dbm, "_MIGRATE_V0_TO_V1", dbm._MIGRATE_V0_TO_V1 + ("SELECT * FROM table_that_does_not_exist",))
        with caplog.at_level(logging.ERROR), pytest.raises(sqlite3.OperationalError):
            Database(path)
        assert "upgrading the database failed" in caplog.text and "pre-migration-v1-" in caplog.text
        with raw(path) as conn:  # untouched: still version 0, no new columns, all data present
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
            assert "channel_id" not in [r[1] for r in conn.execute("PRAGMA table_info(versions)")]
            assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
        assert len(safety_copies(path)) == 1

    def test_rows_that_belong_to_no_document_abort_the_upgrade(self, tmp_path, caplog):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        with raw(path) as conn:  # an orphan (possible only if foreign keys were off once)
            conn.execute("INSERT INTO comments VALUES (99, 77, 1, 1, 'orphan', 'U', 1, NULL, NULL, NULL)")
        with caplog.at_level(logging.ERROR), pytest.raises(sqlite3.IntegrityError, match="channel_id"):
            Database(path)
        with raw(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0

    def test_an_upgrade_finished_by_another_process_meanwhile_is_not_repeated(self, tmp_path, monkeypatch):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        real = Database._user_version
        calls = []

        def stale_first_read(conn):
            calls.append(1)
            if len(calls) == 1:  # another process upgrades the file right after we looked at it
                with monkeypatch.context() as m:
                    m.setattr(Database, "_user_version", staticmethod(real))
                    Database(path)
                return 0
            return real(conn)

        monkeypatch.setattr(Database, "_user_version", staticmethod(stale_first_read))
        db = Database(path)  # sees version 0, then (inside the lock) version 1: must not upgrade twice
        assert len(calls) == 3
        with db.connect() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbm.SCHEMA_VERSION
            assert conn.execute("SELECT COUNT(*) FROM comments WHERE channel_id IN ('CA','CB')").fetchone()[0] == 2

    def test_restoring_a_pre_upgrade_backup_upgrades_it_again(self, tmp_path):
        path = tmp_path / "restore" / "hw.sqlite3"
        path.parent.mkdir()
        make_v0(path)
        db = Database(path)
        assert db.integrity_check() == []
        with db.connect() as conn:
            assert [r["channel_id"] for r in conn.execute("SELECT channel_id FROM comments ORDER BY id")] == ["CA", "CB"]


class TestBackupAndVerify:
    def cfg(self, tmp_path):
        return load_config({"HW_DATA_DIR": str(tmp_path / "data")}, require_tokens=False)

    def test_a_backup_of_a_multi_channel_database_keeps_channels_apart(self, three, tmp_path):
        dest = tmp_path / "copy" / "hwbot-x.sqlite3"
        three.db.backup_to(dest)
        copy = Database(dest)
        with copy.connect() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbm.SCHEMA_VERSION
            rows = conn.execute("SELECT channel_id, COUNT(*) FROM comments GROUP BY channel_id ORDER BY 1").fetchall()
        assert [(r[0], r[1]) for r in rows] == [("CA", 2), ("CB", 2), ("CC", 2)]
        assert copy.integrity_check() == [] and not safety_copies(dest)

    def test_verify_reports_a_row_whose_channel_differs_from_its_document(self, tmp_path):
        from hwbot.bootstrap import build_service

        cfg = self.cfg(tmp_path)
        service, _ = build_service(cfg)
        submit_file(service, doc(tmp_path, "one"), channel="CA")
        service.add_comments("CA", "essay", "U1", ["remark"])
        lines: list[str] = []
        assert run_verify(cfg, lines.append) == 0
        assert any("every row belongs to the channel of its document" in l for l in lines)
        with service.db.transaction() as conn:
            conn.execute("UPDATE comments SET channel_id='CB'")
            conn.execute("UPDATE events SET channel_id='CB'")
            conn.execute("UPDATE versions SET channel_id='CB'")
        lines.clear()
        assert run_verify(cfg, lines.append) == 1
        for table in ("versions", "comments", "events"):
            assert any(f"in {table} belong to a different channel" in l for l in lines)
