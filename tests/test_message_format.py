"""Formatting guarantees for every Slack message: multi-line, bounded, and injection-proof."""

from __future__ import annotations

import pytest

from conftest import make_docx, submit_file
from hwbot import messages as m
from hwbot.rich import Rich

HOSTILE = "<!channel> <@U999> <!here> & <http://evil|click> `tick` *bold* _it_\nsecond line\n\nthird"


@pytest.fixture
def populated(service, tmp_path):
    submit_file(service, make_docx(tmp_path / "a.docx", [("p", "one")]))
    for i in range(3):
        service.add_comment("C1", "essay", "UT", f"{HOSTILE} {i}")
    submit_file(service, make_docx(tmp_path / "b.docx", [("p", "two")]))
    return service


def plain(message):
    """The plain-text rendering of a message (list of messages are joined)."""
    if isinstance(message, list):
        return "\n".join(plain(x) for x in message)
    return message if isinstance(message, str) else message.text


def all_messages(service):
    detail = service.doc_detail("C1", "essay")
    events = service.comment_history("C1", "essay")[1]
    summary = service.list_docs("C1")[0]
    doc, c = detail.doc, detail.comments[0]
    yield "list", m.doc_list(service.list_docs("C1"))
    yield "versions", m.doc_versions(detail)
    yield "todo", m.todo_list(service.todo("C1", "essay"))
    yield "todo_all", m.todo_all(service.todo_all("C1"))
    yield "history", m.comment_history(detail, events)
    yield "added", m.comment_added(doc, c, "UT")
    yield "resolved", m.resolved(doc, c, "UX", HOSTILE)
    yield "reopened", m.reopened(doc, c, "UY", HOSTILE)
    yield "picker", m.picker_text("U2", HOSTILE, service.documents_of_kind("C1", "word"))
    yield "confirm", m.confirm_text("U2", HOSTILE, summary)
    yield "help", m.help_text()
    yield "submit_instructions", m.submit_instructions(HOSTILE)


def test_every_message_is_multi_line_and_bounded(populated):
    for name, message in all_messages(populated):
        text = plain(message)
        assert "\n" in text, f"{name} is a single line"
        parts = message if isinstance(message, list) else [message]
        assert all(len(plain(x)) <= m.LIMIT + 600 for x in parts), name


def test_hostile_text_never_pings_or_injects_links(populated):
    for name, message in all_messages(populated):
        text = plain(message)
        for bad in ("<!channel>", "<!here>", "<@U999>", "<http://evil"):
            assert bad not in text, (name, bad)
        for part in message if isinstance(message, list) else [message]:
            if isinstance(part, Rich):  # section / context blocks are mrkdwn and must be clean too
                for block in part.blocks:
                    if block["type"] == "section":
                        assert all(bad not in block["text"]["text"] for bad in ("<!channel>", "<@U999>")), name


def test_multi_line_comments_stay_inside_the_block_quote():
    lines = m.quote("first line\n\nthird line").splitlines()
    assert len(lines) == 3 and all(line.startswith("> ") for line in lines)


def test_open_comments_are_a_table_with_a_short_headline(populated):
    message = m.todo_list(populated.todo("C1", "essay"))
    assert message.text.splitlines()[0] == "🔸 essay  ·  *3 open*"
    (table,) = [b for b in message.blocks if b["type"] == "table"]
    assert len(table["rows"]) == 4 and [c["text"] for c in table["rows"][0]] == ["#", "Comment", "Raised in", "Raised by"]
    assert table["rows"][1][1]["text"].startswith("<!channel>")  # raw_text cells are never interpreted by Slack


def test_headlines_follow_the_conventions(populated):
    detail = populated.doc_detail("C1", "essay")
    c = detail.comments[0]
    assert m.comment_added(detail.doc, c, "UT").startswith("💬 *New comment #1*  ·  essay")
    assert m.resolved(detail.doc, c, "UX", "").startswith("✅ *Comment #1 resolved*")
    assert m.reopened(detail.doc, c, "UX", "").startswith("🔁 *Comment #1 reopened*")
    assert m.doc_list(populated.list_docs("C1")).text.startswith("📂 *Documents in this channel*")
    (only,) = m.todo_all(populated.todo_all("C1"))
    assert only.text.startswith("🔸 essay  ·  *3 open*")


def test_huge_inputs_are_truncated_with_a_marker(service, tmp_path):
    submit_file(service, make_docx(tmp_path / "a.docx", [("p", "one")]))
    for i in range(200):
        service.add_comment("C1", "essay", "UT", f"{i} " + "word " * 300)
    todo = m.todo_list(service.todo("C1", "essay"))
    everything = m.todo_all(service.todo_all("C1"))[0]
    history = m.comment_history(*service.comment_history("C1", "essay"))
    for message in (todo, everything, history):
        (table,) = [b for b in message.blocks if b["type"] == "table"]
        assert len(table["rows"]) == 1 + 80  # header + MAX_TABLE_ROWS
        assert all(len(c.get("text", "")) <= 700 for row in table["rows"] for c in row)  # cells are clipped
        assert "120 more rows not shown" in message.blocks[-1]["elements"][0]["text"]
        assert len(message.text) <= 3600  # the plain-text fallback stays short as well
        assert "more rows not shown" in message.text


def test_ten_thousand_characters_of_text_are_clipped(populated):
    detail = populated.doc_detail("C1", "essay")
    out = m.resolved(detail.doc, detail.comments[0], "UX", "x" * 10_000)
    assert len(out) < m.LIMIT


class TestHelpers:
    def test_quote_prefixes_every_line_and_handles_empty_text(self):
        assert m.quote("a\nb\n\nc") == "> a\n> b\n> \n> c"
        assert m.quote("") == "> "
        assert m.quote("<!channel>") == "> &lt;!channel&gt;"

    def test_quote_truncates(self):
        assert len(m.quote("y" * 5000, limit=50)) < 60

    def test_code_cannot_break_out_of_the_span(self):
        out = m.code("a`b <@U1> &")
        assert out == "`a'b &lt;@U1&gt; &amp;`"

    def test_context_skips_empty_parts(self):
        assert m.context("a", "", "b") == "_a · b_"

    def test_fit_keeps_short_text_and_marks_truncation(self):
        assert m.fit(["a", "b"]) == "a\nb"
        out = m.fit([f"line {i}" * 20 for i in range(100)], limit=500)
        assert len(out) <= 500 and out.endswith("_… " + out.rsplit("… ", 1)[1])
        assert "more lines not shown" in out
        # one over-long line with room left is shortened, not dropped
        clipped = m.fit(["x"] + ["y" * 600], limit=300)
        assert len(clipped) <= 300 and clipped.startswith("x\ny") and clipped.endswith("…") and "not shown" not in clipped
        # ... but with too little room left it is dropped and the omission is marked
        assert m.fit(["x" * 100, "y" * 600], limit=300).endswith("_… 1 more line not shown_")

    def test_mention_strips_anything_but_alphanumerics(self):
        assert m.mention("U1>&<!channel") == "<@U1channel>"

    def test_size_and_plural(self):
        assert m.size_text(10) == "10 B" and m.size_text(2048) == "2 KB" and m.size_text(3 * 1024 * 1024) == "3.0 MB"
        assert m.plural(2, "file") == "2 files"


def test_resolved_views_are_tables_and_injection_proof(populated):
    populated.resolve("C1", "essay", 1, "UX", HOSTILE)
    messages = m.resolved_all(populated.resolved_all("C1"))
    single = m.comment_history(*populated.resolved_history("C1", "essay"), only_resolved=True)
    for message in (*messages, single):
        assert isinstance(message, Rich) and "\n" in message.text and len(message.text) <= 3600
        for bad in ("<!channel>", "<!here>", "<@U999>", "<http://evil"):
            assert bad not in message.text
        assert message.text.startswith("✅ essay  ·  *1 resolved*")
    (table,) = [b for b in single.blocks if b["type"] == "table"]
    assert table["rows"][1][6]["text"] == HOSTILE  # the note is kept verbatim in a raw_text cell
