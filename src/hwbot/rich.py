"""Rich Slack messages: a short header plus a native table, with a plain-text fallback.

Slack's ``table`` block (one per message) renders aligned, wrapped columns. If Slack refuses the blocks for
any reason, the same information is sent again as plain mrkdwn lines, so a message is never lost.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from slack_sdk.errors import SlackApiError

from .textutil import clip, slack_escape

log = logging.getLogger(__name__)

MAX_TABLE_ROWS = 80  # Slack allows 100 rows including the header
MAX_CELL_CHARS = 700
FALLBACK_LIMIT = 3500  # the plain-text rendering must stay readable if it is ever the only thing Slack shows
EMPTY = "–"
_ID_RE = re.compile(r"[^A-Za-z0-9]")


@dataclass(frozen=True)
class User:
    """A table cell showing a Slack user (rendered as a mention)."""

    id: str


@dataclass(frozen=True)
class Rich:
    """``text`` is the complete plain mrkdwn rendering (fallback and notification text)."""

    text: str
    blocks: tuple[dict[str, Any], ...] = ()
    summary: str = ""  # short, mention-free text sent next to the blocks (notification text)


def text_of(message: "str | Rich") -> str:
    return message if isinstance(message, str) else message.text


def _cell_text(cell: "str | User") -> str:
    """The mrkdwn rendering of a cell for the plain-text fallback (user text is escaped: no pings)."""
    return f"<@{_ID_RE.sub('', cell.id)}>" if isinstance(cell, User) else slack_escape(cell or EMPTY)


def _cell_block(cell: "str | User") -> dict[str, Any]:
    if isinstance(cell, User):
        user = {"type": "user", "user_id": _ID_RE.sub("", cell.id)}
        return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [user]}]}
    return {"type": "raw_text", "text": clip(cell, MAX_CELL_CHARS) if cell and cell.strip() else EMPTY}


def table_block(header: Sequence[str], rows: Sequence[Sequence["str | User"]]) -> dict[str, Any]:
    return {
        "type": "table",
        "column_settings": [{"is_wrapped": True} for _ in header],
        "rows": [[_cell_block(h) for h in header]] + [[_cell_block(c) for c in row] for row in rows],
    }


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _fallback_row(header: Sequence[str], row: Sequence["str | User"]) -> str:
    first, rest = _cell_text(row[0]), row[1:]
    parts = []
    for name, cell in zip(header[1:], rest):
        value = _cell_text(cell)
        if value != EMPTY:
            parts.append(f"{name}: {clip(value, 300)}")
    return f"• {first}  " + "  ·  ".join(parts) if parts else f"• {first}"


def with_table(
    head: Sequence[str], header: Sequence[str], rows: Sequence[Sequence["str | User"]], foot: str = "",
    keep_last: bool = False,
) -> Rich:
    """``head`` lines (mrkdwn), a table, and an optional dimmed footer line.

    Too many rows are cut: the first ones are kept, or the last ones with ``keep_last`` (newest last).
    """
    shown = list(rows[-MAX_TABLE_ROWS:] if keep_last else rows[:MAX_TABLE_ROWS])
    hidden = len(rows) - len(shown)
    footer = foot
    if hidden > 0:
        more = f"… {hidden} {'earlier' if keep_last else 'more'} rows not shown"
        footer = f"{foot}  ·  {more}" if foot else more
    head_text = "\n".join(head)
    blocks = [_section(head_text), table_block(header, shown)]
    if footer:
        blocks.append(_context(footer))
    fallback = [head_text, ""]
    used = len(head_text) + len(footer) + 80
    for i, row in enumerate(shown):
        line = _fallback_row(header, row)
        if used + len(line) + 1 > FALLBACK_LIMIT:
            fallback.append(f"_… {len(shown) - i} more rows not shown_")
            break
        fallback.append(line)
        used += len(line) + 1
    if footer:
        fallback += ["", footer]
    summary = re.sub(r"<@[A-Za-z0-9]+>", "someone", head[0]) if head else ""
    return Rich("\n".join(fallback), tuple(blocks), summary)


# -- sending ------------------------------------------------------------------------------


def respond_with(respond: Callable[..., Any], message: "str | Rich", response_type: str) -> None:
    """Answer a slash command; if Slack rejects the blocks, answer again with plain text."""
    if isinstance(message, str):
        respond(text=message, response_type=response_type)
        return
    reply = respond(text=message.summary or message.text, blocks=list(message.blocks), response_type=response_type)
    status = getattr(reply, "status_code", None)
    if isinstance(status, int) and status >= 400:
        log.warning("Slack rejected blocks (HTTP %s: %s); resending as plain text", status, getattr(reply, "body", ""))
        respond(text=message.text, response_type=response_type)


def call_with_blocks(call: Callable[..., Any], message: "str | Rich", **kwargs: Any) -> Any:
    """``chat.postMessage`` / ``chat.update`` style call; retried without blocks if Slack refuses them."""
    if isinstance(message, str):
        return call(text=message, **kwargs)
    try:
        return call(text=message.summary or message.text, blocks=list(message.blocks), **kwargs)
    except SlackApiError as exc:
        log.warning("Slack rejected blocks (%s); resending as plain text", exc.response.get("error") if exc.response else exc)
        return call(text=message.text, blocks=[], **kwargs)
