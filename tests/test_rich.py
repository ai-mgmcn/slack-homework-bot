"""Table messages: block structure, plain-text fallback and the retry-without-blocks senders."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from slack_sdk.errors import SlackApiError

from hwbot import rich
from hwbot.rich import EMPTY, MAX_CELL_CHARS, MAX_TABLE_ROWS, Rich, User, call_with_blocks, respond_with, table_block, text_of, with_table


class TestTableBlock:
    def test_header_row_comes_first_and_cells_are_raw_text(self):
        block = table_block(["#", "Comment"], [["#1", "hello"], ["#2", "world"]])
        assert block["type"] == "table"
        assert block["rows"][0] == [{"type": "raw_text", "text": "#"}, {"type": "raw_text", "text": "Comment"}]
        assert block["rows"][2] == [{"type": "raw_text", "text": "#2"}, {"type": "raw_text", "text": "world"}]
        assert block["column_settings"] == [{"is_wrapped": True}, {"is_wrapped": True}]

    def test_user_cell_is_a_rich_text_mention_with_a_sanitised_id(self):
        cell = table_block(["Who"], [[User("U123<>!channel")]])["rows"][1][0]
        assert cell == {"type": "rich_text", "elements": [
            {"type": "rich_text_section", "elements": [{"type": "user", "user_id": "U123channel"}]}]}

    def test_empty_cells_show_a_dash(self):
        assert table_block(["A"], [[""]])["rows"][1][0]["text"] == EMPTY == "–"

    def test_long_cells_are_clipped(self):
        text = table_block(["A"], [["x" * 5000]])["rows"][1][0]["text"]
        assert len(text) == MAX_CELL_CHARS and text.endswith("…")

    def test_multi_line_text_is_kept_verbatim(self):
        assert table_block(["A"], [["one\n\ntwo"]])["rows"][1][0]["text"] == "one\n\ntwo"


class TestWithTable:
    def test_blocks_are_header_section_table_and_optional_footer(self):
        message = with_table(["📂 *Title*", "_ctx_"], ["A", "B"], [["1", "2"]], foot="note")
        assert [b["type"] for b in message.blocks] == ["section", "table", "context"]
        assert message.blocks[0]["text"] == {"type": "mrkdwn", "text": "📂 *Title*\n_ctx_"}
        assert message.blocks[2]["elements"][0]["text"] == "note"
        assert [b["type"] for b in with_table(["h"], ["A"], [["1"]]).blocks] == ["section", "table"]

    def test_fallback_text_has_the_head_one_line_per_row_and_the_footer(self):
        message = with_table(["Title"], ["#", "Comment", "Raised in"], [["#1", "hello", "v1"], ["#2", "", "v2"]], foot="note")
        assert message.text.splitlines() == [
            "Title", "",
            "• #1  Comment: hello  ·  Raised in: v1",
            "• #2  Raised in: v2",  # empty cells are left out of the fallback
            "", "note",
        ]

    def test_fallback_never_contains_raw_user_text_that_could_ping(self):
        evil = "<!channel> <@U999> <http://evil|click> & more"
        message = with_table(["Title"], ["#", "Comment"], [["#1", evil]])
        assert "<!channel>" not in message.text and "<@U999>" not in message.text and "<http://evil" not in message.text
        assert "&lt;!channel&gt;" in message.text and "&amp; more" in message.text
        # raw_text cells are never interpreted by Slack, so the block keeps the original text
        assert message.blocks[1]["rows"][1][1]["text"] == evil

    def test_mentions_appear_only_for_user_cells(self):
        message = with_table(["T"], ["#", "By"], [["#1", User("U7")]])
        assert "By: <@U7>" in message.text

    def test_more_than_the_row_limit_is_cut_with_a_footer(self):
        rows = [[f"#{i}", "c"] for i in range(MAX_TABLE_ROWS + 25)]
        message = with_table(["T"], ["#", "C"], rows, foot="keep")
        assert len(message.blocks[1]["rows"]) == MAX_TABLE_ROWS + 1
        assert message.blocks[2]["elements"][0]["text"] == "keep  ·  … 25 more rows not shown"
        assert with_table(["T"], ["#"], rows).blocks[2]["elements"][0]["text"] == "… 25 more rows not shown"

    def test_fallback_text_is_bounded(self):
        rows = [[f"#{i}", "word " * 100] for i in range(MAX_TABLE_ROWS)]
        message = with_table(["T"], ["#", "C"], rows)
        assert len(message.text) <= rich.FALLBACK_LIMIT + 100 and "more rows not shown" in message.text

    def test_text_of(self):
        assert text_of("plain") == "plain" and text_of(Rich("fallback", ())) == "fallback"


class Reply:
    def __init__(self, status_code, body=""):
        self.status_code, self.body = status_code, body


class Responder:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, **kw):
        self.calls.append(kw)
        return self.replies.pop(0) if self.replies else None


class TestRespondWith:
    def test_plain_text(self):
        respond = Responder()
        respond_with(respond, "hello", "ephemeral")
        assert respond.calls == [{"text": "hello", "response_type": "ephemeral"}]

    def test_rich_message_is_sent_with_blocks_once_when_slack_accepts_it(self):
        respond = Responder(Reply(200))
        message = with_table(["T"], ["A"], [["1"]])
        respond_with(respond, message, "in_channel")
        assert len(respond.calls) == 1
        assert respond.calls[0]["blocks"] == list(message.blocks) and respond.calls[0]["text"] == "T"
        assert respond.calls[0]["response_type"] == "in_channel"

    def test_a_reply_without_status_code_counts_as_success(self):
        respond = Responder(None)
        respond_with(respond, with_table(["T"], ["A"], [["1"]]), "in_channel")
        assert len(respond.calls) == 1
        respond = Responder(SimpleNamespace())
        respond_with(respond, with_table(["T"], ["A"], [["1"]]), "in_channel")
        assert len(respond.calls) == 1

    @pytest.mark.parametrize("status", [400, 404, 500])
    def test_rejected_blocks_are_resent_as_plain_text(self, status):
        respond = Responder(Reply(status, "invalid_blocks"))
        message = with_table(["T"], ["A"], [["1"]])
        respond_with(respond, message, "ephemeral")
        assert len(respond.calls) == 2
        assert "blocks" in respond.calls[0] and respond.calls[1] == {"text": message.text, "response_type": "ephemeral"}


class Poster:
    def __init__(self, fail_first=True):
        self.calls, self.fail_first = [], fail_first

    def __call__(self, **kw):
        self.calls.append(kw)
        if self.fail_first and len(self.calls) == 1 and kw.get("blocks"):
            raise SlackApiError("bad", {"error": "invalid_blocks"})
        return {"ok": True}


class TestCallWithBlocks:
    def test_plain_text_is_sent_as_is(self):
        post = Poster()
        call_with_blocks(post, "hi", channel="C1", thread_ts="1.1")
        assert post.calls == [{"text": "hi", "channel": "C1", "thread_ts": "1.1"}]

    def test_blocks_are_sent_when_accepted(self):
        post = Poster(fail_first=False)
        message = with_table(["T"], ["A"], [["1"]])
        assert call_with_blocks(post, message, channel="C1") == {"ok": True}
        assert len(post.calls) == 1 and post.calls[0]["blocks"] == list(message.blocks)

    def test_slack_api_error_is_retried_without_blocks(self):
        post = Poster()
        message = with_table(["T"], ["A"], [["1"]])
        call_with_blocks(post, message, channel="C1", ts="2.2")
        assert len(post.calls) == 2
        assert post.calls[1] == {"text": message.text, "blocks": [], "channel": "C1", "ts": "2.2"}

    def test_error_without_a_response_is_also_retried(self):
        class P(Poster):
            def __call__(self, **kw):
                self.calls.append(kw)
                if len(self.calls) == 1:
                    raise SlackApiError("boom", None)

        post = P()
        call_with_blocks(post, with_table(["T"], ["A"], [["1"]]), channel="C1")
        assert len(post.calls) == 2

    def test_a_second_failure_propagates(self):
        def always_fails(**kw):
            raise SlackApiError("bad", {"error": "channel_not_found"})

        with pytest.raises(SlackApiError):
            call_with_blocks(always_fails, with_table(["T"], ["A"], [["1"]]), channel="C1")
