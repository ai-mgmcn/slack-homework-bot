"""Regression tests for the fixes that came out of the independent code review."""

from __future__ import annotations

import re
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from slack_sdk.errors import SlackApiError

from conftest import all_text, make_docx
from hwbot import messages as m
from hwbot import render
from hwbot.commands import parse_submit_message
from hwbot.db import Document, Version
from hwbot.diffing import diff_documents
from hwbot.errors import UsageError
from hwbot.extract.model import Block, ExtractedDoc, Unit
from hwbot.render import ReportMeta, Thumbs, build_report_html
from hwbot.rich import MAX_TABLE_ROWS, Rich, User, _cell_block, call_with_blocks, respond_with, with_table
from hwbot.service import DocDetail
from hwbot.textutil import split_comments
from hwbot.tools import ChromePdf


@pytest.fixture
def essay(env, docs):
    env.upload("F1", "essay.docx", docs[0], user="U1", text="hw submit essay")
    env.slack.calls.clear()
    return env


# -- 1. a long single comment is clipped, never dropped from the public reply -----------------------


@pytest.mark.parametrize("body", ["&" * 2000, "<" * 2000, ">" * 2000, "\n".join(["a"] * 1000)])
def test_a_long_comment_is_clipped_not_dropped(essay, body):
    reply = essay.cmd("comment essay " + body, user="UT").last
    assert reply.type == "in_channel" and len(reply.text) <= m.LIMIT
    assert reply.text.startswith("💬 *New comment #1*  ·  essay") and "> " in reply.text   # the quote is there
    assert reply.text.rstrip().endswith("…") and "more line" not in reply.text.splitlines()[-1]
    assert "<!" not in reply.text and "<@UT>" in reply.text                                  # still escaped, still attributed
    assert len(essay.service.doc_detail("C1", "essay").comments[0].text) == len(body)       # the full text is stored


def test_fit_clips_the_first_overlong_line_and_notes_following_lines():
    out = m.fit(["head", "y" * 5000, "after one", "after two"], limit=600)
    assert len(out) <= 600 and "y" * 300 in out and "… 2 more lines not shown" in out


# -- 2. $ splitting ----------------------------------------------------------------------------------


@pytest.mark.parametrize("raw, expected", [
    ("a $ b", ["a", "b"]),
    ("a$b$c", ["a", "b", "c"]),
    ("one\nline two $ three", ["one\nline two", "three"]),
    (r"cost \$5 $ x", ["cost $5", "x"]),
    ("a\\\\$b", ["a\\", "b"]),                 # an escaped backslash does not escape the separator
    ("a\\\\\\$b", ["a\\$b"]),                  # backslash, backslash, backslash, dollar -> \ then literal $
    (r"C:\dir\ $ next", ["C:\\dir\\", "next"]),  # lone backslashes are kept
    ("trailing backslash \\", ["trailing backslash \\"]),
    ("a $$ b", ["a", "b"]),
    ("$ a $", ["a"]),
    ("emoji 😀 $ 日本語", ["emoji 😀", "日本語"]),  # CJK/Unicode regression
    ("tab\tkept $ x\r\ny", ["tab\tkept", "x\r\ny"]),
])
def test_split_comments_edge_cases(raw, expected):
    assert split_comments(raw) == expected


@pytest.mark.parametrize("raw", ["$$$", "   ", "", " $ \n $ ", "\\"[:0]])
def test_split_comments_without_text_is_an_error(raw):
    with pytest.raises(UsageError):
        split_comments(raw)


def test_split_comments_limits():
    assert len(split_comments(" $ ".join(str(i) for i in range(20)))) == 20
    with pytest.raises(UsageError, match="At most 20"):
        split_comments(" $ ".join(str(i) for i in range(21)))
    with pytest.raises(UsageError, match="too long"):
        split_comments("x" * 2001)


# -- 3. at most 4 documents + one note (Slack accepts 5 replies per response_url) ---------------------


@pytest.mark.parametrize("view", ["todo", "resolved"])
def test_channel_views_send_four_tables_and_one_note(env, tmp_path, view):
    for i in range(10):
        name = f"doc{i}"
        env.upload("F-" + name, name + ".docx", make_docx(tmp_path / (name + ".docx"), [("p", name)]), text=f"hw submit {name}", ts=name)
        env.cmd(f"comment {name} problem")
        if view == "resolved":
            env.cmd(f"resolve {name} 1")
    rec = env.cmd(view)
    assert len(rec.messages) == 5
    assert all(msg.blocks and msg.type == "in_channel" for msg in rec.messages[:4]) and rec.messages[4].blocks is None
    assert "6 more documents" in rec.messages[4].text and "doc9" in rec.messages[4].text
    assert [bool(re.search(rf"doc{i}\b", all_text(msg))) for i, msg in enumerate(rec.messages[:4])] == [True] * 4


def test_exactly_four_documents_have_no_note(env, tmp_path):
    for i in range(4):
        name = f"doc{i}"
        env.upload("F-" + name, name + ".docx", make_docx(tmp_path / (name + ".docx"), [("p", name)]), text=f"hw submit {name}", ts=name)
        env.cmd(f"comment {name} problem")
    assert len(env.cmd("todo").messages) == 4


# -- 4. the newest rows survive when a table is too long ----------------------------------------------


def test_with_table_keep_last_keeps_the_newest_rows():
    rows = [[f"v{i}", "x"] for i in range(1, MAX_TABLE_ROWS + 21)]
    message = with_table(["T"], ["V", "X"], rows, keep_last=True)
    shown = message.blocks[1]["rows"]
    assert len(shown) == MAX_TABLE_ROWS + 1 and shown[1][0]["text"] == "v21" and shown[-1][0]["text"] == f"v{MAX_TABLE_ROWS + 20}"
    assert message.blocks[2]["elements"][0]["text"] == "… 20 earlier rows not shown"
    first = with_table(["T"], ["V", "X"], rows)
    assert first.blocks[1]["rows"][1][0]["text"] == "v1" and first.blocks[2]["elements"][0]["text"] == "… 20 more rows not shown"


def test_a_document_with_100_versions_shows_the_newest_80():
    doc = Document(1, "C1", "essay", "U1", "word", 1)
    versions = [Version(i, 1, i, "a" * 64, "docx", 10, f"f{i}.docx", "U1", 1_700_000_000 + i, None) for i in range(1, 101)]
    message = m.doc_versions(DocDetail(doc, versions, []))
    rows = message.blocks[1]["rows"]
    assert len(rows) == 81 and rows[1][0]["text"] == "v21" and rows[-1][0]["text"] == "v100"
    assert "20 earlier rows not shown" in message.blocks[2]["elements"][0]["text"]


# -- 5. mention-free text next to the blocks, full text only for the plain-text retry ----------------


class Reply:
    def __init__(self, status):
        self.status_code, self.body = status, "invalid_blocks"


def test_summary_is_the_mention_free_headline():
    message = with_table(["📎 <@U1> uploaded this", "second line"], ["#", "By"], [["#1", User("U2")]])
    assert message.summary == "📎 someone uploaded this" and "<@U2>" in message.text
    assert Rich("plain").summary == ""


def test_respond_with_sends_no_mentions_next_to_blocks_but_the_retry_has_them():
    calls = []

    def respond(**kw):
        calls.append(kw)
        return Reply(400) if kw.get("blocks") else Reply(200)

    message = with_table(["<@U1> headline"], ["#", "By"], [["#1", User("U2")]])
    respond_with(respond, message, "in_channel")
    assert len(calls) == 2
    assert calls[0]["text"] == "someone headline" and "<@" not in calls[0]["text"] and calls[0]["blocks"]
    assert "blocks" not in calls[1] and "<@U2>" in calls[1]["text"] and "<@U1>" in calls[1]["text"]


def test_call_with_blocks_sends_no_mentions_next_to_blocks_but_the_retry_has_them():
    calls = []

    def post(**kw):
        calls.append(kw)
        if kw.get("blocks"):
            raise SlackApiError("bad", {"error": "invalid_blocks"})
        return {"ok": True}

    message = with_table(["<@U1> headline"], ["#", "By"], [["#1", User("U2")]])
    call_with_blocks(post, message, channel="C1")
    assert [bool(c.get("blocks")) for c in calls] == [True, False] or calls[1]["blocks"] == []
    assert "<@" not in calls[0]["text"] and "<@U2>" in calls[1]["text"] and calls[1]["channel"] == "C1"


def test_a_message_without_summary_sends_its_text():
    calls = []
    call_with_blocks(lambda **kw: calls.append(kw), Rich("full text", ({"type": "divider"},)), channel="C1")
    assert calls[0]["text"] == "full text"


# -- 6. whitespace-only cells ------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["", " ", "   ", "\n", "\t \n"])
def test_blank_cells_are_sent_as_the_empty_marker(value):
    assert _cell_block(value) == {"type": "raw_text", "text": "–"}


def test_a_cell_with_text_keeps_its_whitespace():
    assert _cell_block(" a b ") == {"type": "raw_text", "text": " a b "}


# -- 7. thumbnails per report are capped --------------------------------------------------------------


def _ppt(n):
    return ExtractedDoc("ppt", tuple(Unit(i, f"S{i}", (Block("para", f"slide {i} body text"),)) for i in range(1, n + 1)))


def _meta():
    return ReportMeta("deck", "ppt", 1, 2, "a.pptx", "b.pptx", "2026-01-01 00:00 UTC", "2026-01-02 00:00 UTC")


def test_only_the_first_cards_get_thumbnails(monkeypatch):
    monkeypatch.setattr(render, "MAX_THUMB_CARDS", 3)
    diff = diff_documents(_ppt(1), _ppt(8))                                      # 7 inserted slides
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    html = build_report_html(diff, _meta(), [], Thumbs(new={i: png for i in range(1, 9)}))
    assert html.count("data:image/png;base64,") == 3
    assert "Thumbnails are shown for the first 3 changed slides only." in html
    assert html.count('class="card insert"') == 7                                # the text diff of every slide is still there


def test_no_note_when_every_card_fits(monkeypatch):
    monkeypatch.setattr(render, "MAX_THUMB_CARDS", 3)
    html = build_report_html(diff_documents(_ppt(1), _ppt(4)), _meta(), [], Thumbs(new={i: b"x" for i in range(1, 5)}))
    assert html.count("data:image/png;base64,") == 3 and "Thumbnails are shown" not in html


def test_the_default_cap_is_60():
    assert render.MAX_THUMB_CARDS == 60


# -- 8. Chrome and /dev/shm -----------------------------------------------------------------------------


def test_chrome_does_not_use_dev_shm(tmp_path):
    argfile = tmp_path / "args"
    script = tmp_path / "fake-chrome"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$@" > {argfile}\n'
        'for a; do case "$a" in --print-to-pdf=*) out="${a#--print-to-pdf=}";; esac; done\n'
        "python3 -c \"open('$out','wb').write(b'%PDF'+b'x'*200+b'\\n%%EOF\\n')\"\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    ChromePdf(str(script), 10, scratch, False).render("<p>x</p>")
    assert "--disable-dev-shm-usage" in argfile.read_text()


def test_compose_gives_the_bot_a_bigger_dev_shm():
    compose = Path(__file__).resolve().parent.parent / "docker-compose.yml"
    if not compose.exists():  # the Docker test stage does not contain the compose file
        pytest.skip("docker-compose.yml is not part of this environment")
    text = compose.read_text()
    bot = text[text.index("\n  hwbot:"):]
    assert re.search(r"^\s+shm_size:\s*256m\s*$", bot, re.MULTILINE)


# -- 9. a failed prompt can be retried when Slack redelivers the event -------------------------------------


def test_a_failed_picker_post_is_forgotten_so_a_redelivered_event_posts_it(env, docs, monkeypatch):
    posted = []
    real = env.slack.chat_postMessage
    state = {"fail": True}

    def flaky(**kw):
        if state["fail"]:
            state["fail"] = False
            raise SlackApiError("rate limited", {"error": "ratelimited"})
        posted.append(kw)
        return real(**kw)

    monkeypatch.setattr(env.slack, "chat_postMessage", flaky)
    env.upload("F1", "a.docx", docs[0], text="look", ts="5.5")
    assert posted == [] and env.slack.named("chat_postEphemeral")          # the user was told, the bot survived
    env.upload("F1", "a.docx", docs[0], text="look", ts="5.5")             # Slack redelivers the same event
    assert len(posted) == 1 and posted[0]["thread_ts"] == "5.5"
    env.upload("F1", "a.docx", docs[0], text="look", ts="5.5")             # and a third delivery is a no-op again
    assert len(posted) == 1


# -- 10. Slack auto-links in "hw submit <name>" ---------------------------------------------------------------


@pytest.mark.parametrize("text, name", [
    ("hw submit <http://notes.md|notes.md>", "notes.md"),
    ("hw submit <https://report.com|report.com>", "report.com"),
    ("  HW   Submit   <http://x.py|x.py>  ", "x.py"),
    ("hw submit essay", "essay"),
    ("hw submit my-file_1.v2", "my-file_1.v2"),
])
def test_slack_links_are_unwrapped(text, name):
    assert parse_submit_message(text) == name


@pytest.mark.parametrize("text", [
    "hw submit <mailto:a@b.co|a@b.co>",       # unwrapped, then rejected as an invalid name
    "hw submit <http://x.com>",               # a link without a label is not a name
    "hw submit <http://a.com|a.com> extra",   # still exactly one word required
])
def test_links_that_do_not_make_a_valid_name_get_a_hint(text):
    with pytest.raises(UsageError):
        parse_submit_message(text)


def test_non_submit_text_with_links_is_ignored():
    assert parse_submit_message("see <http://notes.md|notes.md>") is None


def test_an_upload_with_a_linkified_name_is_submitted(env, docs):
    env.upload("F1", "a.docx", docs[0], text="hw submit <http://report.com|report.com>")
    assert [s.doc.name for s in env.service.list_docs("C1")] == ["report.com"]
    reply = env.slack.named("chat_postMessage")[-1]
    assert reply["thread_ts"] == "111.1" and "v1" in reply["text"] and not env.slack.named("chat_postEphemeral")


# -- messages reworked in the same round: remaining branches -----------------------------------------------


def test_empty_document_list_is_a_plain_hint():
    text = m.doc_list([])
    assert isinstance(text, str) and "No documents yet" in text


def test_last_event_ignores_an_empty_or_create_only_trail():
    assert m._last_event([], "reopen") is None
    create = SimpleNamespace(action="create")
    assert m._last_event([create], "reopen") is None
    resolve = SimpleNamespace(action="resolve")
    assert m._last_event([create, resolve], "reopen") is None          # the newest real event is the opposite one
    assert m._last_event([create, resolve], "resolve") is resolve


def _compare(open_prev=0, open_old=0, open_mid=0):
    doc = Document(1, "C1", "essay", "U1", "word", 1)
    return SimpleNamespace(doc=doc, old_version=3, new_version=5, summary="1 added · 0 removed · 2 modified paragraphs",
                           open_count=open_prev + open_old + open_mid, open_prev=open_prev, open_old=open_old, open_mid=open_mid)


def test_compare_comment_breaks_the_open_comments_down_by_origin():
    text = m.compare_comment(_compare(open_prev=1, open_old=2, open_mid=3), "U9")
    assert "essay  ·  *v3 → v5*" in text and "<@U9>" in text and "2 modified paragraphs" in text
    assert "• 2 raised in v3" in text and "• 3 raised in the versions in between" in text and "• 1 raised before v3" in text
    assert "/hw todo essay" in text
    only_old = m.compare_comment(_compare(open_old=1), "U9")
    assert "raised in v3" in only_old and "in between" not in only_old and "before v3" not in only_old


def test_compare_comment_when_nothing_is_open():
    text = m.compare_comment(_compare(), "U9")
    assert "No earlier comments are still open as of v5" in text and "/hw todo" not in text


def test_the_picker_lists_at_most_twelve_documents_and_counts_the_rest():
    def summary(i):
        return SimpleNamespace(doc=Document(i, "C1", f"doc{i:02d}", "U1", "word", 1), latest=SimpleNamespace(version=i), open_count=0)

    text = m.picker_text("U2", "new.docx", [summary(i) for i in range(1, 16)])
    assert text.count("• doc") == 12 and "and 3 more in the list" in text and "🔴" in text
