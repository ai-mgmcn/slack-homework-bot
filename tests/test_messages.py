from __future__ import annotations

from conftest import make_docx, submit_file
from hwbot import messages as m
from hwbot.db import Comment
from hwbot.rich import Rich, User


def text(message):
    return message if isinstance(message, str) else message.text


def table(message):
    """The (single) table block of a Rich message."""
    assert isinstance(message, Rich)
    (block,) = [b for b in message.blocks if b["type"] == "table"]
    return block


def cells(message):
    """Rows of the table as lists of plain strings (users as ``<@ID>``)."""
    out = []
    for row in table(message)["rows"]:
        out.append([c["text"] if c["type"] == "raw_text" else f"<@{c['elements'][0]['elements'][0]['user_id']}>" for c in row])
    return out


def test_helpers():
    assert m.mention("U123<@>!") == "<@U123>"
    assert m.size_text(10) == "10 B" and m.size_text(2048) == "2 KB" and m.size_text(5 * 1024 * 1024) == "5.0 MB"
    assert m.when(1_700_000_000).startswith("<!date^1700000000^") and "|2023-11-14 22:13 UTC>" in m.when(1_700_000_000)


def test_fit_truncates_and_reports_hidden_lines():
    lines = [f"line {i} " + "x" * 100 for i in range(100)]
    out = m.fit(lines)
    assert len(out) <= m.LIMIT and "more lines not shown" in out
    assert m.fit(["a", "b"]) == "a\nb"


def test_help_and_instructions():
    help_ = m.help_text()
    assert "/hw compare" in help_.text and cells(help_)[0] == ["Command", "What it does", "Example"]
    assert all(row[2] for row in cells(help_)[1:])  # every command has an example
    assert "`hw submit thesis`" in m.submit_instructions("thesis")


def comment(idx=1, text="t", resolved=None):
    return Comment(1, 1, idx, 2, text, "UT", 1, resolved, "UX" if resolved else None, 5 if resolved else None)


def test_user_text_cannot_ping_channels():
    evil = "<!channel> <@U999> & more"
    for out in (m.quote(evil),):
        assert "<!channel>" not in out and "&lt;!channel&gt;" in out and "<@U999>" not in out


def test_plural_helper():
    assert m.plural(1, "comment") == "1 comment" and m.plural(0, "comment") == "0 comments" and m.plural(3, "version") == "3 versions"


def test_non_ascii_comment_text_is_kept_but_cannot_ping():  # CJK/Unicode regression
    out = m.quote("请补充来源 <!channel>")
    assert "请补充来源" in out and "<!channel>" not in out and "&lt;!channel&gt;" in out
