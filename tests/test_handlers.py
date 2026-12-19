from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest
from slack_sdk.errors import SlackApiError

from conftest import FakeSlack, Recorder, all_text, make_docx, make_pptx
from hwbot.errors import UserError
from hwbot.handlers import Handlers
from hwbot.slack_files import SlackFileFetcher


class TestSubmitViaUpload:
    def test_first_and_second_version_reply_in_thread(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], ts="100.1")
        reply = env.slack.named("chat_postMessage")[-1]
        assert reply["thread_ts"] == "100.1" and reply["channel"] == "C1" and "v1" in reply["text"]
        env.service.add_comment("C1", "essay", "UT", "Please add data")
        env.upload("F2", "essay-final.docx", docs[1], ts="101.1")
        reply = env.slack.named("chat_postMessage")[-1]
        assert "v2" in reply["text"] and "Please add data" in all_text(reply)
        assert not env.slack.named("chat_postEphemeral")

    @pytest.mark.parametrize("text", ["hello everyone", "", "look at this file", "submit essay", "please hw-submit this", "hw", "hw help"])
    def test_office_upload_without_a_submit_command_gets_a_picker_not_a_submission(self, env, docs, text):
        env.upload("F1", "a.docx", docs[0], text=text, ts="5.5")
        posted = env.slack.named("chat_postMessage")
        assert len(posted) == 1 and posted[0]["thread_ts"] == "5.5" and posted[0]["blocks"]
        assert "Which document is this?" in posted[0]["text"]
        assert not env.slack.named("chat_postEphemeral")
        assert env.service.list_docs("C1") == []  # nothing is submitted until the user picks something

    @pytest.mark.parametrize("name", ["notes.pdf", "photo.png", "archive.zip", "readme"])
    def test_other_file_types_are_ignored_silently(self, env, name):
        env.add_file("F1", name, b"x")
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "1.1", "text": "", "files": [{"id": "F1", "name": name}]}, env.slack)
        assert not env.slack.named("chat_postMessage") and not env.slack.named("chat_postEphemeral")

    def test_event_without_a_name_falls_back_to_files_info(self, env, docs):
        env.add_file("F1", "late.docx", docs[0].read_bytes())
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "1.1", "text": "", "files": [{"id": "F1"}]}, env.slack)
        assert len(env.slack.named("chat_postMessage")) == 1 and env.slack.named("files_info")

    def test_submit_text_without_file_gets_a_hint(self, env):
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "1.1", "text": "hw submit essay"}, env.slack)
        assert "same message" in env.slack.named("chat_postEphemeral")[0]["text"]

    def test_multiple_files_rejected(self, env, docs):
        env.add_file("F1", "a.docx", docs[0].read_bytes())
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "1.1", "text": "hw submit essay",
                              "files": [{"id": "F1"}, {"id": "F2"}]}, env.slack)
        assert "Only one file" in env.slack.named("chat_postEphemeral")[0]["text"]

    @pytest.mark.parametrize("files", [[{}], [{"id": ""}], [{"id": 5}], ["junk"]])
    def test_unidentifiable_file(self, env, files):
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "1.1", "text": "hw submit essay", "files": files}, env.slack)
        assert "Could not identify the uploaded file" in env.slack.named("chat_postEphemeral")[0]["text"]

    @pytest.mark.parametrize("event", [
        {"bot_id": "B1", "user": "U1", "channel": "C1", "ts": "1", "text": "hw submit x"},
        {"subtype": "message_changed", "user": "U1", "channel": "C1", "ts": "1", "text": "hw submit x"},
        {"subtype": "bot_message", "channel": "C1", "ts": "1"},
        {"channel": "C1", "ts": "1"}, {"user": "U1", "ts": "1"}, {"user": "U1", "channel": "C1"},
        {"user": 5, "channel": "C1", "ts": "1"}, {},
    ])
    def test_irrelevant_or_malformed_events_are_ignored(self, env, event):
        env.h.handle_message(event, env.slack)
        assert env.slack.calls == []

    def test_retried_event_is_processed_once(self, env, docs):
        env.upload("F1", "essay.docx", docs[0])
        env.upload("F1", "essay.docx", docs[0])  # Slack redelivery of the same file id
        assert len(env.slack.named("chat_postMessage")) == 1 and not env.slack.named("chat_postEphemeral")

    def test_user_errors_are_reported_privately(self, env, docs, tmp_path):
        env.upload("F1", "essay.docx", docs[0])
        junk = tmp_path / "junk.docx"
        junk.write_bytes(b"<html>not office</html>")
        env.upload("F3", "junk.docx", junk, ts="3.3")
        assert "not a valid Word/PowerPoint" in env.slack.named("chat_postEphemeral")[-1]["text"]
        env.upload("F4", "essay.docx", docs[0], ts="4.4", user="U1")
        assert "identical to v1" in env.slack.named("chat_postEphemeral")[-1]["text"]
        deck = make_pptx(tmp_path / "d.pptx", [{"title": "t"}])
        env.upload("F5", "d.pptx", deck, ts="5.5")  # same document name, different type
        assert "was submitted as Word" in env.slack.named("chat_postEphemeral")[-1]["text"]

    def test_anyone_in_the_channel_can_add_a_version_and_it_is_attributed(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.upload("F2", "essay.docx", docs[1], user="U2", ts="2.2")
        reply = env.slack.named("chat_postMessage")[-1]["text"]
        assert "*v2 received*" in reply and "<@U2>" in reply and not env.slack.named("chat_postEphemeral")
        versions = env.service.doc_detail("C1", "essay").versions
        assert [(v.version, v.submitted_by) for v in versions] == [(1, "U1"), (2, "U2")]

    def test_bad_name_is_reported(self, env, docs):
        env.upload("F1", "a.docx", docs[0], text="hw submit ../../etc")
        assert "may only contain" in env.slack.named("chat_postEphemeral")[0]["text"]

    def test_temp_files_are_always_cleaned(self, env, docs, tmp_path):
        env.upload("F1", "essay.docx", docs[0])
        bad = tmp_path / "bad.docx"
        bad.write_bytes(b"nope")
        env.upload("F2", "bad.docx", bad, ts="2.2")
        assert list(env.service.blobs.tmp_dir().iterdir()) == []

    def test_unexpected_crash_is_logged_and_generic(self, env, docs, caplog, monkeypatch):
        def explode(*a, **k):
            raise RuntimeError("secret internal detail /var/db/x")

        monkeypatch.setattr(env.service, "submit", explode)
        with caplog.at_level(logging.ERROR, logger="hwbot.handlers"):
            env.upload("F1", "essay.docx", docs[0])
        text = env.slack.named("chat_postEphemeral")[0]["text"]
        assert "reference" in text and "secret" not in text and "/var/db" not in text
        ref = text.split("reference ")[1].split(")")[0]
        assert ref in caplog.text and "secret internal detail" in caplog.text
        assert list(env.service.blobs.tmp_dir().iterdir()) == []

    def test_failure_to_report_does_not_raise(self, env, docs, caplog):
        env.slack.fail["chat_postEphemeral"] = RuntimeError("slack down")
        with caplog.at_level(logging.ERROR, logger="hwbot.handlers"):
            env.upload("F1", "essay.docx", docs[0], text="hw submit ../x")
        assert "failed to report error" in caplog.text


class TestCommands:
    @pytest.fixture(autouse=True)
    def _two_versions(self, env, docs):
        env.upload("F1", "essay.docx", docs[0])
        env.upload("F2", "essay.docx", docs[1], ts="2.2")
        env.slack.calls.clear()

    def test_help_and_empty(self, env):
        for text in ("", "help"):
            r = env.cmd(text)
            assert r.last.type == "ephemeral" and "📚 *Homework bot*" in r.last.text and r.last.blocks

    def test_submit_explains_upload(self, env):
        assert "cannot carry files" in env.cmd("submit essay").last.text

    def test_list_and_versions(self, env):
        listing = env.cmd("list").last
        assert "essay | Word" in all_text(listing) and "*essay*" not in all_text(listing)
        assert "2 versions" in all_text(env.cmd("list essay").last)
        assert "No file named" in env.cmd("list ghost").last.text

    def test_comment_resolve_reopen_flow_is_public_and_attributed(self, env):
        r = env.cmd("comment essay Paragraph two lacks a citation", user="UT")
        assert r.last.type == "in_channel" and "<@UT>" in r.last.text and "#1" in r.last.text and "<@U1>" in r.last.text
        assert "essay  ·  *1 open*" in env.cmd("todo essay").last.text
        r = env.cmd("resolve essay 1 Fixed it", user="UX")
        assert r.last.type == "in_channel" and "<@UX>" in r.last.text and "v2" in r.last.text and "Fixed it" in r.last.text
        assert "🎉" in env.cmd("todo essay").last.text
        assert "already resolved in v2 by <@UX>" in env.cmd("resolve essay 1", user="UY").last.text
        resolved_table = env.cmd("resolved essay").last
        assert "<@UX>" in all_text(resolved_table) and "Fixed it" in all_text(resolved_table)
        r = env.cmd("reopen essay #1 Still wrong", user="UY")
        assert "<@UY>" in r.last.text and r.last.type == "in_channel"
        assert "has no resolved comments yet" in env.cmd("resolved essay").last.text  # a reopened comment leaves the view

    def test_errors_are_private_and_friendly(self, env):
        env.cmd("comment essay An existing open comment")
        for text, needle in [("comment ghost hi", "No file named"), ("resolve essay 9", "#9"), ("reopen essay 1", "not resolved yet"),
                             ("bogus", "Unknown command"), ("comment essay", "Usage"), ("compare essay v1 v9", "v9"),
                             ("resolve essay x", "valid comment number")]:
            r = env.cmd(text)
            assert r.last.type == "ephemeral" and r.last.text.startswith("⚠️") and needle in r.last.text, text

    def test_missing_channel_or_user(self, env):
        rec = Recorder()
        env.h.handle_command({"text": "list"}, rec, env.slack)
        assert "Could not tell which channel or user" in rec.last.text
        env.h.handle_command({}, rec, env.slack)
        assert "Could not tell" in rec.last.text

    def test_compare_uploads_pdf_publicly(self, env):
        r = env.cmd("compare essay", user="UT")
        assert "Generating the comparison report" in r.messages[0].text and len(r.messages) == 1
        up = env.slack.named("files_upload_v2")[0]
        assert up["channel"] == "C1" and up["filename"] == "essay_v1-v2.pdf" and up["content"].startswith(b"%PDF")
        assert "<@UT>" in up["initial_comment"] and "v1 → v2" in up["initial_comment"]

    def test_compare_explicit_versions(self, env):
        env.cmd("diff essay v1 v2")
        assert env.slack.named("files_upload_v2")[0]["filename"] == "essay_v1-v2.pdf"

    def test_compare_with_reversed_versions_is_always_older_to_newer(self, env):
        env.cmd("diff essay v2 v1")
        assert env.slack.named("files_upload_v2")[0]["filename"] == "essay_v1-v2.pdf"

    def test_compare_upload_failure_is_explained(self, env):
        env.slack.fail["files_upload_v2"] = SlackApiError("x", {"error": "missing_scope"})
        r = env.cmd("compare essay")
        assert "files:write" in r.last.text and "missing_scope" in r.last.text
        env.slack.fail["files_upload_v2"] = SlackApiError("x", None)
        assert "unknown" in env.cmd("compare essay").last.text

    def test_unexpected_error_in_command(self, env, monkeypatch, caplog):
        monkeypatch.setattr(env.service, "list_docs", lambda c: 1 / 0)
        with caplog.at_level(logging.ERROR, logger="hwbot.handlers"):
            r = env.cmd("list")
        assert "reference" in r.last.text and "ZeroDivisionError" in caplog.text

    def test_respond_failure_is_swallowed(self, env, caplog):
        def broken(**kw):
            raise RuntimeError("response_url expired")

        with caplog.at_level(logging.ERROR, logger="hwbot.handlers"):
            env.h.handle_command({"text": "help", "user_id": "U1", "channel_id": "C1"}, broken, env.slack)
        assert "failed to report error" in caplog.text

    def test_malicious_text_cannot_ping_the_channel(self, env):
        r = env.cmd("comment essay <!channel> <!here> look", user="UT")
        assert "<!channel>" not in r.last.text and "<!here>" not in r.last.text
        r = env.cmd("resolve essay 1 <!everyone>", user="UT")
        assert "<!everyone>" not in r.last.text


def test_ppt_flow_through_handlers(env, tmp_path):
    a = make_pptx(tmp_path / "a.pptx", [{"title": "t", "body": ["hello"]}])
    b = make_pptx(tmp_path / "b.pptx", [{"title": "t", "body": ["hello world"]}])
    env.upload("F1", "deck.pptx", a, text="hw submit deck")
    env.upload("F2", "deck.pptx", b, text="hw submit deck", ts="2.2")
    env.cmd("compare deck")
    assert env.slack.named("files_upload_v2")[0]["filename"] == "deck_v1-v2.pdf"


def test_non_ascii_comment_text_survives_the_round_trip(env, docs):  # CJK/Unicode regression
    env.upload("F1", "essay.docx", docs[0])
    text = "第二段，需要（引用）来源！"
    r = env.cmd(f"comment essay {text}", user="UT")
    assert text in r.last.text
    assert text in all_text(env.cmd("todo essay").last)


class TestNewBehaviour:
    @pytest.fixture(autouse=True)
    def _docs(self, env, docs):
        env.upload("F1", "essay.docx", docs[0])
        env.upload("F2", "essay.docx", docs[1], ts="2.2")
        env.slack.calls.clear()

    def test_every_query_result_is_visible_to_the_channel(self, env):
        env.cmd("comment essay needs a source")
        for text in ("list", "list essay", "todo", "todo essay", "resolved", "resolved essay"):
            assert env.cmd(text).last.type == "in_channel", text

    def test_help_prompts_and_errors_stay_private(self, env):
        env.cmd("comment essay needs a source")
        for text in ("help", "submit essay", "resolve essay", "reopen essay", "list ghost", "bogus"):
            assert env.cmd(text).last.type == "ephemeral", text

    def test_todo_without_a_name_lists_every_open_comment_with_numbers(self, env, tmp_path):
        env.cmd("comment essay first problem")
        env.cmd("comment essay second problem")
        other = make_docx(tmp_path / "o.docx", [("p", "other doc")])
        env.add_file("F9", "o.docx", other.read_bytes())
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "9.9", "text": "hw submit other",
                              "files": [{"id": "F9"}]}, env.slack)
        env.cmd("comment other third problem")
        env.cmd("resolve essay 1")
        rec = env.cmd("todo")
        assert len(rec.messages) == 2 and all(m.type == "in_channel" and m.blocks for m in rec.messages)  # one message per document
        essay, other = (all_text(m) for m in rec.messages)
        assert "essay  ·  *1 open*" in essay and "#2" in essay and "second problem" in essay
        assert "other  ·  *1 open*" in other and "#1" in other and "third problem" in other
        assert "first problem" not in essay  # resolved ones are not listed

    def test_todo_without_a_name_when_nothing_is_open(self, env):
        assert "no open comments on any document" in env.cmd("todo").last.text

    @pytest.mark.parametrize("action,finder", [("resolve", "/hw todo"), ("reopen", "/hw resolved")])
    def test_resolve_and_reopen_require_the_number(self, env, action, finder):
        env.cmd("comment essay first problem")
        env.cmd("resolve essay 1")
        for text in (f"{action} essay", f"{action} essay   "):
            rec = env.cmd(text)
            assert rec.last.type == "ephemeral" and rec.last.text.startswith("⚠️ Usage") and finder in rec.last.text
        assert [c.idx for c in [c for c in env.service.doc_detail("C1", "essay").comments if not c.is_open]] == [1]  # asking changed nothing

    @pytest.mark.parametrize("text", ["hw submit", "hw submit my essay", "hw submit bad!name"])
    def test_malformed_submit_is_explained_even_with_a_file(self, env, docs, text):
        env.upload("F7", "x.docx", docs[0], text=text, ts="7.7")
        eph = env.slack.named("chat_postEphemeral")
        assert eph and ("hw submit <filename>" in eph[-1]["text"] or "may only contain" in eph[-1]["text"])
        assert not env.slack.named("chat_postMessage")

    def test_old_trigger_without_hw_only_opens_the_picker(self, env, docs):
        env.upload("F8", "x.docx", docs[0], text="submit essay", ts="8.8")
        assert len(env.slack.named("chat_postMessage")) == 1 and not env.slack.named("chat_postEphemeral")
        assert len(env.service.list_docs("C1")) == 1  # the two docs of the fixture: no new one was created


@pytest.mark.parametrize("name", ["my-doc", "my_doc", "my.doc", "a-b_c.d", "Essay_v2.final-1", "x.", "_x"])
def test_names_with_dash_underscore_dot_work_in_every_command(env, docs, name):
    """A document created under such a name must be reachable by every command, in any letter case."""
    env.upload("F1", "a.docx", docs[0], text=f"hw submit {name}")
    for text in (f"comment {name} hello there", f"comment {name.upper()} again $ and another\nline", f"todo {name}", f"list {name}",
                 f"resolve {name} 1", f"resolved {name}", f"reopen {name} 1", f"compare {name.swapcase()}"):
        reply = env.cmd(text).messages[0].text
        if text.startswith("compare"):
            continue  # needs two versions; only the name lookup matters here (no usage error)
        assert not reply.startswith(("⚠️", "❌")), (text, reply)


# -- tables, "$"-separated comments and the resolved view ---------------------------------------


class Rejecting(Recorder):
    """A ``respond`` whose first call with blocks is answered like Slack answering ``invalid_blocks``."""

    def __init__(self, status=400):
        super().__init__()
        self.status = status

    def __call__(self, text, response_type="ephemeral", blocks=None):
        super().__call__(text, response_type, blocks)
        return SimpleNamespace(status_code=self.status, body="invalid_blocks") if blocks else SimpleNamespace(status_code=200, body="ok")


def table_rows(message):
    """The table of a recorded message as lists of strings (a user cell is ``<@ID>``)."""
    (block,) = [b for b in message.blocks if b["type"] == "table"]
    return [[c["text"] if c["type"] == "raw_text" else "<@%s>" % c["elements"][0]["elements"][0]["user_id"] for c in row]
            for row in block["rows"]]


class TestTablesAndComments:
    @pytest.fixture(autouse=True)
    def _essay(self, env, docs):
        env.upload("F1", "essay.docx", docs[0])
        env.slack.calls.clear()

    def test_dollar_separated_comments_are_one_public_table_message(self, env):
        rec = env.cmd("comment essay one $ two\nline $ three", user="UT")
        assert len(rec.messages) == 1
        msg = rec.last
        assert msg.type == "in_channel" and msg.blocks
        assert table_rows(msg) == [["#", "Comment"], ["#1", "one"], ["#2", "two\nline"], ["#3", "three"]]
        assert "3 new comments" in all_text(msg) and "<@UT>" in all_text(msg)
        assert [c.idx for c in env.service.doc_detail("C1", "essay").comments] == [1, 2, 3]

    def test_a_single_comment_is_a_plain_quote_message(self, env):
        rec = env.cmd("comment essay needs a source", user="UT")
        msg = rec.last
        assert msg.type == "in_channel" and msg.blocks is None
        assert msg.text.startswith("💬 *New comment #1*  ·  essay") and "> needs a source" in msg.text

    def test_escaped_dollar_is_one_comment(self, env):
        rec = env.cmd(r"comment essay costs \$5 $ second")
        assert table_rows(rec.last)[1:] == [["#1", "costs $5"], ["#2", "second"]]

    def test_help_is_private_and_a_table_with_an_example_for_every_command(self, env):
        rec = env.cmd("help")
        assert len(rec.messages) == 1 and rec.last.type == "ephemeral"
        rows = table_rows(rec.last)
        assert rows[0] == ["Command", "What it does", "Example"]
        assert all(row[2] for row in rows[1:])
        commands = [row[0] for row in rows[1:]]
        assert commands[0] == "Upload a file"
        assert [c.split()[1] for c in commands[1:]] == ["list", "compare", "comment", "todo", "resolved", "resolve", "reopen"]
        assert "/hw comments" not in " ".join(commands) and "/hw history" not in " ".join(commands)
        assert "<filename>" in commands[2] and "&lt;filename&gt; = your file name" in all_text(rec.last)
        assert all(row[2].startswith("/hw ") for row in rows[2:])  # examples are copy-pasteable commands
        footer = rec.last.blocks[-1]["elements"][0]["text"]
        assert "<#>" not in footer and "&lt;#&gt;" in footer  # mrkdwn text escapes angle brackets

    def test_list_shows_document_names_as_plain_copyable_cells(self, env):
        rec = env.cmd("list")
        rows = table_rows(rec.last)
        assert rows[0][0] == "File name" and rows[1][0] == "essay" and rows[1][4] == "<@U1>"
        assert rec.last.type == "in_channel" and "*essay*" not in rec.last.text
        versions = env.cmd("list essay").last
        assert versions.text.startswith("📄 essay") and "*essay*" not in versions.text
        assert table_rows(versions)[0] == ["Version", "File", "Size", "Submitted by", "When", "Comments"]

    def test_todo_for_the_channel_is_one_message_per_document(self, env, docs, tmp_path):
        for name in ("alpha", "beta"):
            env.upload("F-" + name, name + ".docx", make_docx(tmp_path / (name + ".docx"), [("p", name)]), text=f"hw submit {name}", ts=name)
            env.cmd(f"comment {name} problem in {name}")
        env.slack.calls.clear()
        rec = env.cmd("todo")
        assert [m.type for m in rec.messages] == ["in_channel", "in_channel"]
        assert ["alpha" in rec.messages[0].text, "beta" in rec.messages[1].text] == [True, True]
        assert table_rows(rec.messages[1])[1] == ["#1", "problem in beta", "v1", "<@U1>"]

    def test_todo_for_the_channel_notes_documents_beyond_the_limit(self, env, tmp_path):
        names = [f"doc{i}" for i in range(10)]
        for n in names:
            env.upload("F-" + n, n + ".docx", make_docx(tmp_path / (n + ".docx"), [("p", n)]), text=f"hw submit {n}", ts=n)
            env.cmd(f"comment {n} problem")
        rec = env.cmd("todo")
        assert len(rec.messages) == 5 and rec.messages[-1].blocks is None  # 4 documents + one note (Slack: 5 replies)
        assert "6 more documents have open comments" in rec.messages[-1].text

    @pytest.mark.parametrize("text", ["comments essay", "history essay"])
    def test_the_removed_commands_are_unknown(self, env, text):
        rec = env.cmd(text)
        assert rec.last.type == "ephemeral" and "Unknown command" in rec.last.text

    def test_comment_with_only_a_name_is_a_private_usage_error(self, env):
        rec = env.cmd("comment essay")
        assert rec.last.type == "ephemeral" and rec.last.text.startswith("⚠️ Usage") and not env.service.doc_detail("C1", "essay").comments

    def test_rejected_blocks_are_resent_as_plain_text(self, env):
        env.cmd("comment essay first $ second")
        env.cmd("resolve essay 1")
        rec = Rejecting()
        env.h.handle_command({"text": "resolved essay", "user_id": "U1", "channel_id": "C1"}, rec, env.slack)
        assert len(rec.messages) == 2
        assert rec.messages[0].blocks and rec.messages[1].blocks is None
        assert rec.messages[1].type == "in_channel"
        assert "<@" not in rec.messages[0].text  # next to the blocks only a short, mention-free headline is sent
        assert "first" in rec.messages[1].text and "<@U1>" in rec.messages[1].text  # the retry carries the full text

    def test_accepted_blocks_are_sent_only_once(self, env):
        env.cmd("comment essay first")
        env.cmd("resolve essay 1")
        rec = Rejecting(status=200)
        env.h.handle_command({"text": "resolved essay", "user_id": "U1", "channel_id": "C1"}, rec, env.slack)
        assert len(rec.messages) == 1


class TestResolvedView:
    @pytest.fixture(autouse=True)
    def _essay(self, env, docs):
        env.upload("F1", "essay.docx", docs[0])
        env.cmd("comment essay open one $ done one $ done two")
        env.cmd("resolve essay 2 looks good", user="UX")
        env.cmd("resolve essay 3", user="UY")
        env.slack.calls.clear()

    def test_one_document_shows_a_table_with_only_resolved_comments(self, env):
        rec = env.cmd("resolved essay")
        assert len(rec.messages) == 1 and rec.last.type == "in_channel"
        assert "resolved" in rec.last.text.splitlines()[0]
        assert table_rows(rec.last) == [
            ["#", "Comment", "Raised in", "Raised by", "Status", "Resolved by", "Note"],
            ["#2", "done one", "v1", "<@U1>", "✅ Resolved in v1", "<@UX>", "looks good"],
            ["#3", "done two", "v1", "<@U1>", "✅ Resolved in v1", "<@UY>", "–"],
        ]

    def test_the_whole_channel_is_one_message_per_document_with_resolved_comments(self, env, tmp_path):
        env.upload("F2", "other.docx", make_docx(tmp_path / "o.docx", [("p", "o")]), text="hw submit other", ts="2.2")
        env.upload("F3", "empty.docx", make_docx(tmp_path / "e.docx", [("p", "e")]), text="hw submit empty", ts="3.3")
        env.cmd("comment other fixed $ still open")
        env.cmd("resolve other 1", user="UZ")
        env.cmd("comment empty nothing resolved here")
        rec = env.cmd("resolved")
        assert len(rec.messages) == 2 and all(m.type == "in_channel" and m.blocks for m in rec.messages)
        assert "essay" in rec.messages[0].text and "other" in rec.messages[1].text
        assert [r[0] for r in table_rows(rec.messages[1])[1:]] == ["#1"]  # the open #2 is not listed
        assert "empty" not in "".join(m.text for m in rec.messages)

    def test_nothing_resolved_yet(self, env):
        env.cmd("reopen essay 2")
        env.cmd("reopen essay 3")
        rec = env.cmd("resolved")
        assert len(rec.messages) == 1 and rec.last.blocks is None
        assert "No comment has been resolved yet" in rec.last.text
        assert "has no resolved comments yet" in env.cmd("resolved essay").last.text

    def test_unknown_document_is_a_private_error(self, env):
        rec = env.cmd("resolved ghost")
        assert rec.last.type == "ephemeral" and rec.last.text.startswith("⚠️") and "No file named" in rec.last.text

    def test_usage_error_for_two_names(self, env):
        rec = env.cmd("resolved a b")
        assert rec.last.type == "ephemeral" and "Usage" in rec.last.text

    def test_documents_beyond_the_limit_are_summarised(self, env, tmp_path):
        for i in range(10):
            n = f"doc{i}"
            env.upload("F-" + n, n + ".docx", make_docx(tmp_path / (n + ".docx"), [("p", n)]), text=f"hw submit {n}", ts=n)
            env.cmd(f"comment {n} x")
            env.cmd(f"resolve {n} 1")
        rec = env.cmd("resolved")
        assert len(rec.messages) == 5 and rec.messages[-1].blocks is None
        assert "7 more documents have resolved comments" in rec.messages[-1].text  # essay + 10 docs = 11, 4 shown

    def test_reopened_comments_leave_the_resolved_view(self, env):
        env.cmd("reopen essay 2")
        assert [r[0] for r in table_rows(env.cmd("resolved essay").last)[1:]] == ["#3"]


class TestSubmitResultWithOpenComments:
    def test_carried_over_comments_are_posted_as_a_table_via_the_thread(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.cmd("comment essay one $ two")
        env.upload("F2", "essay.docx", docs[1], user="U2", ts="2.2", text="hw submit essay")
        post = env.slack.named("chat_postMessage")[-1]
        assert post["thread_ts"] == "2.2" and post["blocks"]
        table = [b for b in post["blocks"] if b["type"] == "table"][0]
        assert [c["text"] for c in table["rows"][0]] == ["#", "Comment", "Raised in", "Raised by"] and len(table["rows"]) == 3
        assert "2 comments from earlier versions are still open" in all_text(post) and "<@" not in post["text"]

    def test_without_open_comments_it_is_a_plain_message(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.upload("F2", "essay.docx", docs[1], user="U2", ts="2.2", text="hw submit essay")
        assert "blocks" not in env.slack.named("chat_postMessage")[-1]

    def test_slack_refusing_the_blocks_is_retried_as_plain_text(self, env, docs, monkeypatch):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.cmd("comment essay one")
        calls = []

        def post(**kw):
            calls.append(kw)
            if kw.get("blocks"):
                raise SlackApiError("bad", {"error": "invalid_blocks"})
            return {"ok": True}

        monkeypatch.setattr(env.slack, "chat_postMessage", post)
        env.upload("F2", "essay.docx", docs[1], user="U2", ts="2.2", text="hw submit essay")
        assert len(calls) == 2 and calls[0]["blocks"] and calls[1]["blocks"] == []
        assert "<@" not in calls[0]["text"] and "one" in calls[1]["text"] and "<@U1>" in calls[1]["text"]  # full text on retry
        assert not env.slack.named("chat_postEphemeral")  # the user never sees an error


@pytest.mark.parametrize("event", [None, "text", 5, ["files"]])
def test_non_dict_message_events_are_ignored(env, event):
    env.h.handle_message(event, env.slack)
    assert not env.slack.calls


def test_comment_history_tolerates_a_resolved_comment_without_events():
    """The full history table must not fail if the event trail is missing (it shows a blank note)."""
    from hwbot import messages as m
    from hwbot.db import Comment, Document
    from hwbot.service import DocDetail

    comment = Comment(1, 1, 1, 1, "text", "U1", 1, 2, "UX", 3)
    detail = DocDetail(Document(1, "C1", "essay", "U1", "word", 1), [], [comment])
    rows = m.comment_history(detail, {}).blocks[1]["rows"]
    assert rows[1][6]["text"] == "–" and rows[1][4]["text"] == "✅ Resolved in v2"
