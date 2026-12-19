"""The bot does nothing in a channel until an administrator enabled it there (``/hw enable``).

Layers: configuration (who is an administrator), the database (table ``channels``, the v2 upgrade that keeps
existing channels working), the service (switch on / off, data stays), and the Slack entry points (commands,
uploads, buttons), which all refuse to act in a channel that is off.
"""

from __future__ import annotations

import logging
import random
import re
import sqlite3

import pytest

from conftest import ADMIN, Env, FakeChrome, FakeClock, FakeSlack, FakeThumbs, Recorder, all_text, submit_file
from hwbot import db as dbm
from hwbot import messages
from hwbot.check import run_check
from hwbot.commands import ACTIONS, parse_command
from hwbot.config import NO_ADMINS_WARNING, ConfigError, load_config
from hwbot.db import Database
from hwbot.service import JobLimiter, Service
from hwbot.storage import BlobStore
from test_channel_isolation import make_v0, raw
from test_interactions import Ack, body, modal

OFF = "CX"  # a channel where nobody enabled the bot (the ``env`` fixture enables C1, C2, ...)
STUDENT = "U2STUDENT"
NOT_ENABLED = "🔒 This bot is not enabled in this channel. Please ask an administrator to turn it on."


def texts(rec: Recorder) -> list[str]:
    return [all_text(m) for m in rec.messages]


def row_counts(service: Service) -> dict[str, int]:
    with service.db.connect() as conn:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("documents", "versions", "comments", "events")}


# ---------------------------------------------------------------------------------- configuration
class TestAdminConfig:
    @pytest.mark.parametrize("raw_value, expected", [
        ("UABC123", {"UABC123"}),
        ("U0123ABCDEF,U0456GHIJKL", {"U0123ABCDEF", "U0456GHIJKL"}),
        ("U0123ABCDEF U0456GHIJKL", {"U0123ABCDEF", "U0456GHIJKL"}),
        ("  U0123ABCDEF ,, U0456GHIJKL ,\n WABC999  ", {"U0123ABCDEF", "U0456GHIJKL", "WABC999"}),  # W = enterprise grid member
        ("UABC123,UABC123", {"UABC123"}),
        ("", set()),
        ("   ,  ", set()),
    ])
    def test_valid_lists(self, raw_value, expected):
        cfg = load_config({"HW_ADMIN_USERS": raw_value}, require_tokens=False)
        assert cfg.admin_users == frozenset(expected) and isinstance(cfg.admin_users, frozenset)

    def test_no_setting_means_no_administrators(self):
        assert load_config({}, require_tokens=False).admin_users == frozenset()

    @pytest.mark.parametrize("bad", ["alice", "@alice", "uabc123", "U1", "UABC-123", "C0123ABCDEF", "UABC123;UDEF456", "U0123ABCDEF,bob"])
    def test_anything_but_member_ids_is_refused(self, bad):
        with pytest.raises(ConfigError, match="HW_ADMIN_USERS"):
            load_config({"HW_ADMIN_USERS": bad}, require_tokens=False)

    def test_check_warns_but_does_not_fail_without_administrators(self, tmp_path):
        lines: list[str] = []
        cfg = load_config({"HW_DATA_DIR": str(tmp_path / "d"), "HW_CHROME_BIN": "/x/c", "HW_SOFFICE_BIN": "/x/s", "HW_PDFTOPPM_BIN": "/x/p"},
                          require_tokens=False)
        assert run_check(cfg, lines.append) == 0
        assert f"WARNING {NO_ADMINS_WARNING}" in lines and lines[-1] == "all good"
        assert NO_ADMINS_WARNING == "no administrators configured: the bot cannot be enabled in new channels"

    def test_check_reports_the_administrators_when_there_are_some(self, tmp_path):
        lines: list[str] = []
        cfg = load_config({"HW_DATA_DIR": str(tmp_path / "d"), "HW_CHROME_BIN": "/x/c", "HW_SOFFICE_BIN": "/x/s", "HW_PDFTOPPM_BIN": "/x/p",
                           "HW_ADMIN_USERS": "UABC123,UDEF456"}, require_tokens=False)
        assert run_check(cfg, lines.append) == 0
        assert not any("WARNING" in line for line in lines) and "ok      administrators: 2 configured (HW_ADMIN_USERS)" in lines

    def test_startup_logs_the_same_warning(self, tmp_path, monkeypatch, caplog):
        from hwbot import __main__ as entry

        for key, value in (("SLACK_BOT_TOKEN", "xoxb-1"), ("SLACK_APP_TOKEN", "xapp-1"), ("HW_DATA_DIR", str(tmp_path / "d"))):
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("HW_ADMIN_USERS", raising=False)
        started = []

        class FakeHandler:
            def __init__(self, app, token): ...
            def start(self): started.append(1)

        import slack_bolt.adapter.socket_mode as sm
        monkeypatch.setattr(sm, "SocketModeHandler", FakeHandler)
        monkeypatch.setattr("hwbot.app.build_app", lambda cfg: object())
        monkeypatch.setattr(entry, "_start_backups", lambda cfg: None)
        with caplog.at_level(logging.WARNING):
            assert entry.main([]) == 0
        assert started and NO_ADMINS_WARNING in caplog.text
        caplog.clear()
        monkeypatch.setenv("HW_ADMIN_USERS", "UABC123")
        with caplog.at_level(logging.WARNING):
            entry.main([])
        assert NO_ADMINS_WARNING not in caplog.text


# ---------------------------------------------------------------------------------- the database
def make_v1(path, channels=("CA", "CB")) -> None:
    """A version-1 database (the release before this one): per-channel columns, but no ``channels`` table."""
    db = Database(path)
    with db.transaction() as conn:
        for i, ch in enumerate(channels, start=1):
            conn.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", (i, ch, "essay", "essay", "U1", "word", 1))
            conn.execute("INSERT INTO versions(doc_id, version, sha256, ext, size, original_filename, submitted_by, submitted_at,"
                         " slack_file_id, channel_id) VALUES (?, 1, ?, 'docx', 5, 'e.docx', 'U1', 2, ?, ?)", (i, "a" * 64, f"F{i}", ch))
            conn.execute("INSERT INTO comments(doc_id, idx, created_in_version, text, author_id, created_at, channel_id)"
                         " VALUES (?, 1, 1, ?, 'U1', 3, ?)", (i, f"remark {ch}", ch))
    with raw(path) as conn:
        conn.execute("DROP TABLE channels")
        conn.execute("PRAGMA user_version=1")


def enabled_rows(path):
    with raw(path) as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT channel_id, enabled_by FROM channels")}


def copies(path, version):
    folder = path.parent / "backups"
    return sorted(folder.glob(f"pre-migration-v{version}-*.sqlite3")) if folder.exists() else []


class TestSchemaV2:
    def test_a_fresh_database_has_the_channels_table_and_no_copy(self, tmp_path):
        path = tmp_path / "data" / "hw.sqlite3"
        Database(path)
        with raw(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbm.SCHEMA_VERSION == 2
            assert [(r[1], r[2], r[3], r[5]) for r in conn.execute("PRAGMA table_info(channels)")] == [
                ("channel_id", "TEXT", 0, 1), ("enabled_by", "TEXT", 1, 0), ("enabled_at", "INTEGER", 1, 0)]
        assert copies(path, 2) == [] and enabled_rows(path) == {}

    def test_v1_to_v2_grandfathers_exactly_the_channels_that_have_documents(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v1(path, channels=("CA", "CB"))
        db = Database(path)
        assert enabled_rows(path) == {"CA": "migration", "CB": "migration"}
        with raw(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM channels WHERE enabled_at > 0").fetchone()[0] == 2
        with db.connect() as conn:  # all the data is still there
            assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
        assert db.integrity_check() == []

    def test_a_channel_without_documents_is_not_grandfathered(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v1(path, channels=("CA",))
        service = Service(Database(path), None, None, None, None, JobLimiter(1, 1))  # type: ignore[arg-type]
        assert service.channel_enabled("CA") and not service.channel_enabled("CNEVERUSED")

    def test_v1_to_v2_writes_a_safety_copy_first(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v1(path)
        Database(path)
        (copy,) = copies(path, 2)
        assert not copy.name.startswith("hwbot-")  # the normal backup rotation never deletes it
        with raw(copy) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='channels'").fetchone() is None

    def test_an_empty_v1_database_is_upgraded_without_a_copy(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v1(path, channels=())
        Database(path)
        assert copies(path, 2) == [] and enabled_rows(path) == {}
        with raw(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2

    def test_the_upgrade_is_idempotent(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v1(path)
        Database(path)
        with raw(path) as conn:  # an admin switched a channel off, then the bot restarted
            conn.execute("DELETE FROM channels WHERE channel_id='CA'")
        Database(path)
        Database(path)
        assert len(copies(path, 2)) == 1
        assert enabled_rows(path) == {"CB": "migration"}  # not re-grandfathered: the admin's decision stands

    def test_rerunning_the_migration_statements_changes_nothing(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v1(path)
        Database(path)
        with raw(path) as conn:
            conn.execute("UPDATE channels SET enabled_by='UADMIN' WHERE channel_id='CA'")
            conn.execute(dbm._MIGRATE_V1_TO_V2[0])
            conn.execute(dbm._MIGRATE_V1_TO_V2[1], (999,))
        assert enabled_rows(path) == {"CA": "UADMIN", "CB": "migration"}

    def test_a_failed_upgrade_rolls_back_keeps_the_copy_and_stops_the_bot(self, tmp_path, monkeypatch, caplog):
        path = tmp_path / "hw.sqlite3"
        make_v1(path)
        monkeypatch.setattr(dbm, "_MIGRATE_V1_TO_V2", dbm._MIGRATE_V1_TO_V2[:1] + ("INSERT INTO table_that_does_not_exist VALUES (?)",))
        with caplog.at_level(logging.ERROR), pytest.raises(sqlite3.OperationalError):
            Database(path)
        assert "upgrading the database failed" in caplog.text and "pre-migration-v2-" in caplog.text
        with raw(path) as conn:  # untouched: still version 1, no channels table, all data present
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='channels'").fetchone() is None
            assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
        assert len(copies(path, 2)) == 1

    def test_a_v0_database_goes_through_v1_and_v2_in_one_start(self, tmp_path):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)  # documents in CA and CB
        db = Database(path)
        with raw(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            assert {r[0] for r in conn.execute("SELECT channel_id FROM comments")} == {"CA", "CB"}
        assert enabled_rows(path) == {"CA": "migration", "CB": "migration"}
        (copy,) = sorted((path.parent / "backups").glob("pre-migration-*.sqlite3"))  # ONE copy, of the original v0 file
        with raw(copy) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.integrity_check() == []
        Database(path)
        assert len(list((path.parent / "backups").glob("pre-migration-*.sqlite3"))) == 1

    def test_a_failed_v0_upgrade_never_leaves_a_half_upgraded_file(self, tmp_path, monkeypatch):
        path = tmp_path / "hw.sqlite3"
        make_v0(path)
        monkeypatch.setattr(dbm, "_MIGRATE_V1_TO_V2", dbm._MIGRATE_V1_TO_V2[:1] + ("SELECT ? FROM nope",))
        with pytest.raises(sqlite3.OperationalError):
            Database(path)
        with raw(path) as conn:  # the v0 -> v1 step was rolled back too
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
            assert "channel_id" not in [r[1] for r in conn.execute("PRAGMA table_info(versions)")]

    def test_grandfathered_channels_work_right_after_the_upgrade(self, tmp_path, docs):
        path = tmp_path / "hw.sqlite3"
        make_v1(path, channels=("C1",))
        blobs = BlobStore(tmp_path / "store", 5 * 1024 * 1024)
        service = Service(Database(path), blobs, None, FakeChrome(), FakeThumbs(), JobLimiter(2, 1), FakeClock())  # type: ignore[arg-type]
        env = Env(service, FakeSlack(), tmp_path, enabled=())  # nobody enables anything by hand
        env.upload("F9", "essay.docx", docs[1], text="hw submit essay", user="U1", channel="C1")
        assert "v2 received" in all_text(env.slack.named("chat_postMessage")[-1])
        assert "essay" in texts(env.cmd("list", user=STUDENT, channel="C1"))[0]
        assert NOT_ENABLED in texts(env.cmd("list", user=STUDENT, channel="CNEW"))[0]  # new channels still need an admin


# ---------------------------------------------------------------------------------- the service
class TestServiceSwitch:
    def test_off_by_default(self, service):
        assert service.channel_enabled("C1") is False

    def test_enable_is_idempotent_and_reports_whether_it_changed(self, service):
        assert service.enable_channel("C1", "UA") is True
        assert service.enable_channel("C1", "UB") is False  # already on: nothing changes, not even who did it
        assert service.channel_enabled("C1")
        with service.db.connect() as conn:
            row = conn.execute("SELECT * FROM channels WHERE channel_id='C1'").fetchone()
        assert (row["enabled_by"], row["enabled_at"] > 0) == ("UA", True)

    def test_disable_is_idempotent_and_reports_whether_it_changed(self, service):
        assert service.disable_channel("C1") is False
        service.enable_channel("C1", "UA")
        assert service.disable_channel("C1") is True and not service.channel_enabled("C1")
        assert service.disable_channel("C1") is False

    def test_disabling_keeps_every_document_version_and_comment(self, service, docs):
        service.enable_channel("C1", "UA")
        submit_file(service, docs[0], channel="C1")
        submit_file(service, docs[1], channel="C1")
        service.add_comments("C1", "essay", "U1", ["one", "two"])
        service.resolve("C1", "essay", 1, "U2", "done")
        before = row_counts(service)
        service.disable_channel("C1")
        assert row_counts(service) == before
        service.enable_channel("C1", "UB")
        assert row_counts(service) == before
        detail = service.doc_detail("C1", "essay")
        assert [v.version for v in detail.versions] == [1, 2] and [c.is_open for c in detail.comments] == [False, True]

    def test_channels_switch_independently(self, service):
        service.enable_channel("CA", "UA")
        service.enable_channel("CB", "UA")
        service.disable_channel("CA")
        assert not service.channel_enabled("CA") and service.channel_enabled("CB")

    def test_the_check_is_one_indexed_primary_key_read(self, service):
        with service.db.connect() as conn:
            plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN SELECT 1 FROM channels WHERE channel_id=?", ("C1",)))
        assert "SEARCH" in plan and "SCAN" not in plan


# ---------------------------------------------------------------------------------- /hw enable, /hw disable
class TestSwitchCommands:
    def test_an_admin_enables_the_channel_and_it_is_announced_publicly(self, env):
        rec = env.cmd("enable", user=ADMIN, channel=OFF)
        assert [m.type for m in rec.messages] == ["in_channel"]
        assert rec.last.text == f"✅ Bot enabled in this channel by <@{ADMIN}>. Upload a Word or PowerPoint file to start, or send /hw help."
        assert env.service.channel_enabled(OFF)
        with env.service.db.connect() as conn:
            assert conn.execute("SELECT enabled_by FROM channels WHERE channel_id=?", (OFF,)).fetchone()[0] == ADMIN

    def test_an_admin_disables_the_channel_and_it_is_announced_publicly(self, env):
        rec = env.cmd("disable", user=ADMIN, channel="C1")
        assert [m.type for m in rec.messages] == ["in_channel"]
        assert rec.last.text == (f"🔒 Bot disabled in this channel by <@{ADMIN}>. Nothing is deleted; "
                                 "an administrator can turn it back on.")
        assert not env.service.channel_enabled("C1")

    def test_already_enabled_or_disabled_is_a_private_note(self, env):
        rec = env.cmd("enable", user=ADMIN, channel="C1")
        assert [(m.type, m.text) for m in rec.messages] == [("ephemeral", "The bot is already enabled in this channel.")]
        rec = env.cmd("disable", user=ADMIN, channel=OFF)
        assert [(m.type, m.text) for m in rec.messages] == [("ephemeral", "The bot is already disabled in this channel.")]

    @pytest.mark.parametrize("command", ["enable", "disable", "ENABLE", "enable now", "disable   everything", "enable <#C1>"])
    def test_a_non_admin_gets_a_generic_private_refusal_and_nothing_changes(self, env, command):
        before = {c: env.service.channel_enabled(c) for c in ("C1", OFF)}
        for channel in ("C1", OFF):
            rec = env.cmd(command, user=STUDENT, channel=channel)
            assert [(m.type, m.text) for m in rec.messages] == [("ephemeral", "Only an administrator can do that.")]
        assert {c: env.service.channel_enabled(c) for c in ("C1", OFF)} == before

    def test_the_refusal_reveals_nothing_about_the_commands(self, env):
        text = env.cmd("enable extra words", user=STUDENT, channel=OFF).last.text.lower()
        assert not re.search(r"\b(enable|disable)\b", text) and "usage" not in text

    @pytest.mark.parametrize("command", ["enable now", "disable all", "enable C1 C2"])
    def test_an_admin_with_extra_words_gets_a_usage_error_and_nothing_changes(self, env, command):
        before = env.service.channel_enabled("C1")
        rec = env.cmd(command, user=ADMIN, channel="C1")
        assert [m.type for m in rec.messages] == ["ephemeral"] and "Usage: `/hw " in rec.last.text and "no arguments" in rec.last.text
        assert env.service.channel_enabled("C1") == before

    def test_the_parser_accepts_any_case(self):
        assert parse_command("  Enable ").action == "enable" and parse_command("DISABLE").action == "disable"
        assert parse_command("enable x").text == "x"  # rejected later, once it is known who is asking
        assert {"enable", "disable"} <= set(ACTIONS)

    def test_disable_then_enable_restores_everything(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.cmd("comment essay needs a source", user="U1")
        before = row_counts(env.service)
        env.cmd("disable", user=ADMIN)
        assert NOT_ENABLED in env.cmd("todo essay", user="U1").last.text
        env.cmd("enable", user=ADMIN)
        assert row_counts(env.service) == before
        assert "needs a source" in texts(env.cmd("todo essay", user="U1"))[0]

    def test_switching_one_channel_never_touches_another(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1", channel="CA")
        env.cmd("disable", user=ADMIN, channel="CB")
        assert env.service.channel_enabled("CA") and not env.service.channel_enabled("CB")
        assert "essay" in texts(env.cmd("list", user="U1", channel="CA"))[0]
        env.cmd("enable", user=ADMIN, channel=OFF)
        assert not env.service.channel_enabled("CB") and env.service.channel_enabled(OFF)
        env.cmd("disable", user=ADMIN, channel="CA")
        assert env.service.channel_enabled("C1") and env.cmd("list", user="U1", channel="CA").last.text == NOT_ENABLED

    def test_the_commands_are_not_advertised_to_students(self, env):
        for text in (messages.help_text().text, all_text(messages.help_text()), messages.not_enabled(False),
                     env.cmd("help").last.text, all_text(env.cmd("help").last), env.cmd("nonsense").last.text):
            assert not re.search(r"\b(enable|disable)\b", text.lower())  # "not enabled" is fine; the commands are not


# ---------------------------------------------------------------------------------- enforcement
COMMANDS = ["help", "?", "", "submit essay", "list", "ls", "list essay", "compare essay", "compare essay v1 v2", "diff essay",
            "comment essay hello", "comment essay a $ b", "todo", "todo essay", "resolved", "resolved essay",
            "resolve essay 1", "done essay 1 fine", "reopen essay 1 again"]


class TestDisabledChannel:
    def test_the_list_covers_every_action(self):
        assert {parse_command(c).action for c in COMMANDS} | {"enable", "disable"} == set(ACTIONS)

    @pytest.mark.parametrize("command", COMMANDS)
    def test_every_command_is_refused_privately_and_does_nothing(self, env, docs, command):
        env.upload("F1", "essay.docx", docs[0], user="U1", channel="C1")  # a document exists, but in ANOTHER channel
        env.cmd("comment essay secret remark", user="U1", channel="C1")
        env.slack.calls.clear()
        before = row_counts(env.service)
        rec = env.cmd(command, user=STUDENT, channel=OFF)
        assert [(m.type, m.text, m.blocks) for m in rec.messages] == [("ephemeral", NOT_ENABLED, None)]
        assert row_counts(env.service) == before and env.slack.calls == []  # no upload, no post, no Slack call at all
        assert "/hw enable" not in rec.last.text  # a student is not told the command

    @pytest.mark.parametrize("command", ["help", "list", "todo essay", "compare essay"])
    def test_an_admin_is_told_how_to_turn_it_on(self, env, command):
        rec = env.cmd(command, user=ADMIN, channel=OFF)
        assert [(m.type, m.text) for m in rec.messages] == [("ephemeral", NOT_ENABLED + " Run /hw enable to turn it on.")]

    def test_help_shows_only_the_lock_text_in_a_disabled_channel_and_the_table_elsewhere(self, env):
        assert env.cmd("help", user=STUDENT, channel=OFF).last.blocks is None
        assert "Homework bot" in all_text(env.cmd("help", user=STUDENT, channel="C1").last)

    def test_with_no_administrator_configured_new_channels_stay_closed(self, env, caplog):
        env.h.admin_users = frozenset()
        for user in (STUDENT, ADMIN):
            assert env.cmd("enable", user=user, channel=OFF).last.text == "Only an administrator can do that."
            with caplog.at_level(logging.WARNING):
                assert env.cmd("list", user=user, channel=OFF).last.text == NOT_ENABLED  # nobody is told how
        assert not env.service.channel_enabled(OFF)
        assert "HW_ADMIN_USERS is empty" in caplog.text  # the hint for the operator goes to the log

    def test_already_enabled_channels_keep_working_without_administrators(self, env, docs):
        env.h.admin_users = frozenset()
        assert env.cmd("list", user=STUDENT, channel="C1").last.text != NOT_ENABLED
        env.upload("F1", "essay.docx", docs[0], user=STUDENT)
        assert "v1 received" in all_text(env.slack.named("chat_postMessage")[-1])

    def test_a_syntax_error_is_still_reported_in_a_disabled_channel(self, env):
        assert env.cmd("nonsense", channel=OFF).last.text.startswith("⚠️ Unknown command")  # syntax only, nothing is revealed

    def test_commands_work_again_the_moment_the_channel_is_enabled(self, env):
        assert env.cmd("list", user=STUDENT, channel=OFF).last.text == NOT_ENABLED
        env.cmd("enable", user=ADMIN, channel=OFF)
        assert env.cmd("list", user=STUDENT, channel=OFF).last.text != NOT_ENABLED

    def test_a_database_failure_in_the_check_is_reported_not_raised(self, env, monkeypatch):
        monkeypatch.setattr(env.service, "channel_enabled", lambda c: 1 / 0)
        assert env.cmd("list", user=STUDENT).last.text.startswith("❌ Something went wrong")


class TestUploadsInADisabledChannel:
    @pytest.mark.parametrize("text", ["", "hw submit essay", "HW SUBMIT essay", "hw submit two words", "hw submit"])
    def test_an_upload_is_ignored_silently(self, env, docs, text):
        env.upload("F1", "essay.docx", docs[0], text=text, user=STUDENT, channel=OFF)
        assert env.slack.calls == []  # no files_info, no chat_postMessage, no ephemeral, nothing
        assert row_counts(env.service) == dict.fromkeys(("documents", "versions", "comments", "events"), 0)
        assert not env.service.is_known_slack_file(OFF, "F1")

    def test_nothing_is_downloaded(self, env, docs):
        fetched = []
        env.h.fetcher.fetch = lambda file_id: fetched.append(file_id)  # type: ignore[method-assign]
        env.upload("F1", "essay.docx", docs[0], text="hw submit essay", user=STUDENT, channel=OFF)
        assert fetched == []

    def test_a_message_without_files_is_ignored_too(self, env):
        env.h.handle_message({"user": STUDENT, "channel": OFF, "ts": "1.1", "text": "hw submit essay"}, env.slack)
        assert env.slack.calls == []

    def test_a_channel_that_is_switched_off_later_stops_taking_uploads(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.cmd("disable", user=ADMIN)
        env.slack.calls.clear()
        env.upload("F2", "essay.docx", docs[1], user="U1", ts="2.2")
        env.upload("F3", "other.docx", docs[1], text="", user="U1", ts="3.3")
        assert env.slack.calls == []
        assert [v.version for v in env.service.doc_detail("C1", "essay").versions] == [1]

    def test_an_upload_in_another_enabled_channel_is_unaffected(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user=STUDENT, channel=OFF)
        env.upload("F2", "essay.docx", docs[0], user=STUDENT, channel="C2", ts="2.2")
        assert len(env.slack.named("chat_postMessage")) == 1 and env.slack.named("chat_postMessage")[0]["channel"] == "C2"


class TestInteractionsInADisabledChannel:
    """A prompt posted while the bot was on stops working once an administrator switches the bot off."""

    @pytest.fixture
    def prompt(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.upload("F2", "essay-new.docx", docs[1], text="", user="U2", ts="50.5")
        env.slack.calls.clear()
        return env

    def refused(self, env, before):
        assert [n for n, _ in env.slack.calls] == ["chat_postEphemeral"]
        call = env.slack.named("chat_postEphemeral")[0]
        assert call["user"] == "U2" and call["channel"] == "C1" and "not enabled in this channel" in call["text"]
        assert row_counts(env.service) == before  # nothing was stored, edited or downloaded

    def test_pick(self, prompt):
        env = prompt
        before = row_counts(env.service)
        env.cmd("disable", user=ADMIN)
        env.h.interactions.handle_pick(body("U2", block_id="pick|F2|U2", selected="essay"), env.slack)
        self.refused(env, before)

    @pytest.mark.parametrize("handler", ["handle_confirm", "handle_cancel", "handle_dismiss", "handle_new_click"])
    def test_buttons(self, prompt, handler):
        env = prompt
        before = row_counts(env.service)
        env.cmd("disable", user=ADMIN)
        value = "F2|U2|essay" if handler == "handle_confirm" else "F2|U2"
        getattr(env.h.interactions, handler)(body("U2", value=value), env.slack)
        self.refused(env, before)

    def test_the_modal_is_refused_inside_the_modal_and_acked_exactly_once(self, prompt):
        env = prompt
        before = row_counts(env.service)
        env.cmd("disable", user=ADMIN)
        ack = Ack()
        user, view = modal("U2", "brand-new")
        env.h.interactions.handle_new_doc_submit(ack, user, view, env.slack)
        assert len(ack.calls) == 1 and "not enabled in this channel" in ack.errors["name_block"]
        assert row_counts(env.service) == before and env.slack.calls == []

    def test_everything_works_again_after_enabling(self, prompt):
        env = prompt
        env.cmd("disable", user=ADMIN)
        env.cmd("enable", user=ADMIN)
        env.slack.calls.clear()
        env.h.interactions.handle_pick(body("U2", block_id="pick|F2|U2", selected="essay"), env.slack)
        assert "chat_update" in [n for n, _ in env.slack.calls] and env.slack.named("chat_postEphemeral") == []

    def test_a_channel_that_was_never_enabled_refuses_forged_payloads(self, env):
        env.h.interactions.handle_dismiss(body("U2", value="F2|U2", channel=OFF), env.slack)
        assert "not enabled" in env.slack.named("chat_postEphemeral")[0]["text"] and env.slack.named("chat_update") == []


# ---------------------------------------------------------------------------------- fuzz
def test_random_commands_including_enable_and_disable_never_raise(env):
    rng = random.Random(7)
    words = ["enable", "disable", "ENABLE", "help", "list", "todo", "resolved", "comment", "essay", "1", "$", "x", "<#C1>", "😀", "", "?"]
    users = [ADMIN, STUDENT, "U1", "", "W1WORLD"]
    channels = ["C1", OFF, "CZ", "C%", "x" * 300, ""]
    for _ in range(600):
        text = " ".join(rng.choice(words) for _ in range(rng.randint(0, 4)))
        rec = Recorder()
        env.h.handle_command({"text": text, "user_id": rng.choice(users), "channel_id": rng.choice(channels)}, rec, env.slack)
        assert rec.messages and all(isinstance(m.text, str) for m in rec.messages)
    assert env.service.db.integrity_check() == []


def test_garbage_payloads_never_raise_in_a_disabled_channel(env):
    rng = random.Random(3)
    for _ in range(200):
        event = {"user": STUDENT, "channel": OFF, "ts": "1.1", "text": rng.choice(["", "hw submit a", "hw"]),
                 "subtype": rng.choice([None, "file_share"]), "files": rng.choice([None, [], [{"id": "F1"}], ["x"], 5])}
        env.h.handle_message(event, env.slack)
        env.h.interactions.handle_pick(body(STUDENT, value="bad", channel=OFF), env.slack)
    assert env.slack.named("files_info") == [] and env.slack.named("chat_postMessage") == []
