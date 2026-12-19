"""Parsing of the ``/hw`` slash command and of the ``hw submit <filename>`` upload message."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .errors import UsageError
from .textutil import (
    MAX_NOTE_CHARS,
    clean_optional,
    clip,
    normalize_name,
    parse_idx,
    parse_version,
    slack_escape,
    split_comments,
)

_ALIASES = {
    "ls": "list",
    "diff": "compare",
    "done": "resolve",
    "?": "help",
}
ACTIONS = ("help", "submit", "list", "compare", "comment", "todo", "resolved", "resolve", "reopen", "enable", "disable")

USAGE = {
    "submit": "`/hw submit <filename>` explains how to upload (the actual submission is an uploaded file whose message says `hw submit <filename>`)",
    "list": "`/hw list` shows all documents; `/hw list <filename>` shows every version of one document",
    "compare": "`/hw compare <filename> [v1 v2]` compares two versions (the latest two if the versions are omitted)",
    "comment": "`/hw comment <filename> <text>` adds a comment to the latest version (separate several comments with `$`)",
    "todo": "`/hw todo [filename]` shows the comments that are still open (for one document, or for every document in the channel)",
    "resolved": "`/hw resolved [filename]` shows the comments that are already resolved (for one document, or for every document in the channel)",
    "resolve": "`/hw resolve <filename> <number> [note]` marks a comment as resolved (find the number with `/hw todo <filename>`)",
    "enable": "`/hw enable` takes no arguments",
    "disable": "`/hw disable` takes no arguments",
    "reopen": "`/hw reopen <filename> <number> [note]` reopens a resolved comment (find the number with `/hw resolved <filename>`)",
}


@dataclass(frozen=True)
class Command:
    action: str
    doc: str | None = None
    version_a: int | None = None
    version_b: int | None = None
    idx: int | None = None
    text: str = ""
    texts: tuple[str, ...] = ()  # /hw comment: every comment of the command (``text`` is the first one)


def _usage(action: str) -> UsageError:
    return UsageError(f"Usage: {USAGE[action]}")


def usage_error(action: str) -> UsageError:
    return _usage(action)


def parse_command(raw: str) -> Command:
    """Parse the text after ``/hw``. Raises :class:`UsageError` with a helpful message."""
    # Only the command word is normalised; document names/versions normalise themselves and the free
    # text (comments, notes) is kept verbatim so full-width Chinese punctuation is never altered.
    text = (raw or "").strip()
    if not text:
        return Command("help")
    parts = text.split(None, 1)
    action = unicodedata.normalize("NFKC", parts[0]).lower()
    action = _ALIASES.get(action, action)
    rest = parts[1] if len(parts) > 1 else ""
    if action not in ACTIONS:
        raise UsageError(f"Unknown command `{slack_escape(clip(action, 30))}`. Send `/hw help` to see all commands.")

    if action == "help":
        return Command("help")
    if action in ("enable", "disable"):
        # Never rejected here: who may run it is decided first, so a non-admin learns nothing about these commands.
        return Command(action, text=rest.strip())
    if action == "list":
        if not rest.strip():
            return Command("list")
        return Command("list", doc=_one_name(rest, "list"))
    if action in ("todo", "resolved") and not rest.strip():
        return Command(action)  # the whole channel
    if action in ("submit", "todo", "resolved"):
        return Command(action, doc=_one_name(rest, action))
    if action == "compare":
        return _parse_compare(rest)
    if action == "comment":
        doc, body = _name_and_rest(rest, "comment")
        texts = split_comments(body)
        return Command("comment", doc=doc, text=texts[0], texts=tuple(texts))
    # resolve / reopen: "<filename> <number> [note]" (finding the number is the job of /hw todo and /hw resolved)
    tokens = rest.split(None, 2)
    if len(tokens) < 2:
        raise _usage(action)
    doc = normalize_name(tokens[0])[0]
    note = clean_optional(tokens[2] if len(tokens) > 2 else "", MAX_NOTE_CHARS, "note")
    return Command(action, doc=doc, idx=parse_idx(tokens[1]), text=note)


def _one_name(rest: str, action: str) -> str:
    tokens = rest.split()
    if len(tokens) != 1:
        raise _usage(action)
    return normalize_name(tokens[0])[0]


def _name_and_rest(rest: str, action: str) -> tuple[str, str]:
    bits = rest.split(None, 1)
    if len(bits) < 2:
        raise _usage(action)
    return normalize_name(bits[0])[0], bits[1]


def _parse_compare(rest: str) -> Command:
    tokens = rest.split()
    if len(tokens) not in (1, 3):
        raise _usage("compare")
    doc = normalize_name(tokens[0])[0]
    if len(tokens) == 1:
        return Command("compare", doc=doc)
    a, b = parse_version(tokens[1]), parse_version(tokens[2])
    if a == b:
        raise UsageError("Please choose two different versions to compare.")
    return Command("compare", doc=doc, version_a=a, version_b=b)


_SLACK_LINK_RE = re.compile(r"<(?:https?://|mailto:)[^|>]*\|([^>]*)>")
_SUBMIT_RE = re.compile(r"^\s*hw\s+submit\s+(\S+)\s*$", re.IGNORECASE)
_SUBMIT_PREFIX_RE = re.compile(r"^\s*hw\s+submit(\s|$)", re.IGNORECASE)


def parse_submit_message(text: str) -> str | None:
    """Return the document name if an upload message is a submit request, else ``None``.

    The message text must be exactly ``hw submit <filename>`` (a one-word name). The ``hw`` prefix makes
    accidental triggering practically impossible, so anything that *starts* like a submit request
    but is malformed (no name, a name with spaces, ...) raises :class:`UsageError` so the sender gets
    help instead of silence. Any other message returns ``None`` and is ignored.
    """
    # Slack turns domain-like words (notes.md, report.com) in message text into <http://notes.md|notes.md>
    unlinked = _SLACK_LINK_RE.sub(lambda m: m.group(1), text or "")
    normalised = unicodedata.normalize("NFKC", unlinked)
    match = _SUBMIT_RE.match(normalised)
    if match:
        return normalize_name(match.group(1))[0]
    if _SUBMIT_PREFIX_RE.match(normalised):
        raise UsageError(
            "Could not read that. Write `hw submit <filename>` with a one-word name, for example "
            "`hw submit alice-thesis` (letters, digits, `_`, `-` and `.` only, no spaces)."
        )
    return None
