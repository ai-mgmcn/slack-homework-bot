"""Who raised / reopened / resolved a comment is visible in the tables, and every table is valid Block Kit."""

from __future__ import annotations

import re

import pytest

from conftest import make_docx


def table_of(message):
    (table,) = [b for b in message.blocks if b["type"] == "table"]
    return table


def cells(table):
    out = []
    for row in table["rows"]:
        out.append([c["text"] if c["type"] == "raw_text" else "<@%s>" % c["elements"][0]["elements"][0]["user_id"] for c in row])
    return out


@pytest.fixture
def essay(env, docs):
    env.upload("F1", "essay.docx", docs[0], user="U1", text="hw submit essay")
    env.cmd("comment essay needs a thesis $ cite a source", user="UA")
    env.slack.calls.clear()
    return env


def test_todo_shows_who_raised_each_comment(essay):
    rows = cells(table_of(essay.cmd("todo essay").last))
    assert rows[0] == ["#", "Comment", "Raised in", "Raised by"]
    assert rows[1] == ["#1", "needs a thesis", "v1", "<@UA>"] and rows[2][3] == "<@UA>"


def test_a_reopened_comment_shows_who_reopened_it_instead_of_the_old_resolver(essay):
    essay.cmd("resolve essay 1 fixed", user="UB")
    essay.cmd("reopen essay 1 still wrong", user="UC")
    rows = cells(table_of(essay.cmd("todo essay").last))
    assert rows[0] == ["#", "Comment", "Raised in", "Raised by", "Reopened by", "Note"]
    assert rows[1][4:] == ["<@UC>", "still wrong"]          # the reopener replaces the earlier resolver
    assert rows[2][4:] == ["–", "–"]                         # never reopened: blank cells
    assert "UB" not in str(rows)


def test_resolving_again_after_a_reopen_shows_the_latest_resolver_and_note(essay):
    essay.cmd("resolve essay 1 first try", user="UB")
    essay.cmd("reopen essay 1 no", user="UC")
    essay.cmd("resolve essay 1 now really fixed", user="UD")
    rows = cells(table_of(essay.cmd("resolved essay").last))
    assert rows[1][4:] == ["✅ Resolved in v1", "<@UD>", "now really fixed"]
    todo = essay.cmd("todo essay").last
    assert "Reopened by" not in str(cells(table_of(todo)))   # #2 never reopened, #1 is resolved again


def test_reopen_without_a_note_leaves_the_note_cell_blank(essay):
    essay.cmd("resolve essay 1", user="UB")
    essay.cmd("reopen essay 1", user="UC")
    assert cells(table_of(essay.cmd("todo essay").last))[1][4:] == ["<@UC>", "–"]


def test_todo_for_the_channel_also_shows_reopeners(essay):
    essay.cmd("resolve essay 2", user="UB")
    essay.cmd("reopen essay 2 oops", user="UC")
    rec = essay.cmd("todo")
    assert "<@UC>" in str(cells(table_of(rec.messages[0])))


# -- every table we can produce is valid -------------------------------------------------------


def assert_valid(message):
    if isinstance(message, str):
        return
    assert len(message.text) <= 40000
    assert "<!channel>" not in message.text and "<!here>" not in message.text
    tables = [b for b in message.blocks if b["type"] == "table"]
    assert len(tables) <= 1                                  # Slack allows one table per message
    for block in message.blocks:
        if block["type"] == "section":
            assert 0 < len(block["text"]["text"]) <= 3000
        if block["type"] == "context":
            assert all(0 < len(e["text"]) <= 3000 for e in block["elements"])
    for table in tables:
        rows = table["rows"]
        assert 2 <= len(rows) <= 100 and 1 <= len(rows[0]) <= 20
        assert len({len(r) for r in rows}) == 1              # a rectangular table
        assert len(table["column_settings"]) == len(rows[0])
        for row in rows:
            for cell in row:
                if cell["type"] == "raw_text":
                    assert cell["text"]                      # Slack rejects empty cells
                else:
                    assert cell["type"] == "rich_text"
                    user = cell["elements"][0]["elements"][0]
                    assert user["type"] == "user" and re.fullmatch(r"[A-Za-z0-9]+", user["user_id"])


def test_every_table_message_the_bot_can_produce_is_valid(env, docs, tmp_path):
    env.upload("F1", "essay.docx", docs[0], user="U1", text="hw submit essay")
    env.cmd("comment essay <!channel> evil & text\nsecond line $ b $ c", user="UA")
    env.cmd("comment essay " + " $ ".join(f"item {i}" for i in range(20)), user="UB")
    env.cmd("resolve essay 1 note <@U999>", user="UC")
    env.cmd("resolve essay 2", user="UC")
    env.cmd("reopen essay 2 <!here>", user="UD")
    env.upload("F2", "essay2.docx", docs[1], user="U2", ts="9.9", text="hw submit essay")
    env.upload("F3", "other.docx", make_docx(tmp_path / "o.docx", [("p", "other")]), user="U2", ts="9.8", text="hw submit other")
    env.cmd("comment other something", user="U3")
    produced = []
    for text in ("help", "list", "list essay", "todo", "todo essay", "resolved", "resolved essay", "todo other", "resolved other"):
        produced += env.cmd(text).messages
    for call in env.slack.named("chat_postMessage"):
        produced.append(type("M", (), {"text": call["text"], "blocks": call.get("blocks")})())
    assert len(produced) >= 9
    from hwbot.rich import Rich

    for message in produced:
        if message.blocks:
            assert_valid(Rich(message.text, tuple(message.blocks)))
        else:
            assert "<!channel>" not in message.text and "<!here>" not in message.text


def test_reopening_twice_is_refused_and_repeated_cycles_stay_consistent(essay):
    essay.cmd("resolve essay 1 a", user="UB")
    assert essay.cmd("reopen essay 1 b", user="UC").last.type == "in_channel"
    again = essay.cmd("reopen essay 1 c", user="UD").last                    # already open: refused, privately
    assert again.type == "ephemeral" and "not resolved yet" in again.text
    for who in ("UE", "UF", "UG"):                                           # resolve/reopen cycles
        assert essay.cmd("resolve essay 1", user=who).last.type == "in_channel"
        assert essay.cmd("reopen essay 1 again", user=who).last.type == "in_channel"
    rows = cells(table_of(essay.cmd("todo essay").last))
    assert rows[1][4:] == ["<@UG>", "again"]                                 # the latest reopener only
    detail, events = essay.service.comment_history("C1", "essay")
    assert [e.action for e in events[1]] == ["create", "resolve", "reopen", "resolve", "reopen", "resolve", "reopen", "resolve", "reopen"]
    assert detail.comments[0].is_open and detail.comments[0].resolved_by is None
