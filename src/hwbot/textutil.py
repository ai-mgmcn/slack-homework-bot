"""Small, pure helpers for parsing and formatting user-supplied text."""

from __future__ import annotations

import re
import unicodedata

from .errors import UsageError

NAME_RE = re.compile(r"^[\w][\w.\-]{0,63}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
MAX_VERSION = 9999
MAX_COMMENT_CHARS = 2000
MAX_NOTE_CHARS = 500
MAX_COMMENTS_PER_COMMAND = 20


def normalize_name(raw: str) -> tuple[str, str]:
    """Validate a document name. Returns ``(display_name, unique_key)``.

    Names are letters/digits/``_``/``-``/``.`` (max 64 chars). Uniqueness is
    case-insensitive and ignores full-width/half-width differences.
    """
    name = unicodedata.normalize("NFKC", (raw or "").strip())
    if not NAME_RE.match(name):
        raise UsageError(
            "A file name here may only contain letters, digits, `_`, `-` and `.` (no spaces) "
            "and must be at most 64 characters, e.g. `alice-thesis`."
        )
    return name, name.casefold()


def parse_version(token: str) -> int:
    """Parse ``v2``, ``V2`` or ``2`` into an int in ``[1, MAX_VERSION]``."""
    t = unicodedata.normalize("NFKC", (token or "").strip())
    if t[:1] in ("v", "V"):
        t = t[1:]
    if not t.isascii() or not t.isdigit():
        raise UsageError(f"`{slack_escape(clip(token, 20))}` is not a valid version. Use a form like `v1` or `v2`.")
    value = int(t)
    if not 1 <= value <= MAX_VERSION:
        raise UsageError(f"The version number must be between 1 and {MAX_VERSION}.")
    return value


def parse_idx(token: str) -> int:
    """Parse a comment index such as ``3`` or ``#3``."""
    t = unicodedata.normalize("NFKC", (token or "").strip()).lstrip("#")
    if not t.isascii() or not t.isdigit() or not 1 <= int(t) <= 1_000_000:
        raise UsageError(f"`{slack_escape(clip(token, 20))}` is not a valid comment number. Use a form like `3` or `#3`.")
    return int(t)


def clean_text(raw: str, limit: int, what: str) -> str:
    """Strip control characters, trim, and enforce a non-empty / max length text."""
    text = _CONTROL_RE.sub("", raw or "").strip()
    if not text:
        raise UsageError(f"The {what} cannot be empty.")
    if len(text) > limit:
        raise UsageError(f"The {what} is too long (at most {limit} characters, got {len(text)}).")
    return text


def split_comments(raw: str) -> list[str]:
    """Split the text of ``/hw comment`` into separate comments at every ``$``.

    Each comment may span several lines. Empty pieces (a trailing ``$``, ``$$``) are ignored. A backslash
    escapes the next character when that is ``$`` or ``\\``: ``\\$`` is a literal dollar sign and ``\\\\`` a literal
    backslash (so ``C:\\dir\\\\$ next`` ends the first comment with a backslash). Any other backslash is kept as is.
    """
    pieces: list[str] = [""]
    text = raw or ""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] in "$\\":
            pieces[-1] += text[i + 1]
            i += 2
            continue
        if ch == "$":
            pieces.append("")
        else:
            pieces[-1] += ch
        i += 1
    texts = [clean_text(p, MAX_COMMENT_CHARS, "comment text") for p in pieces if p.strip()]
    if not texts:
        raise UsageError("The comment text cannot be empty.")
    if len(texts) > MAX_COMMENTS_PER_COMMAND:
        raise UsageError(f"At most {MAX_COMMENTS_PER_COMMAND} comments can be added with one command (got {len(texts)}).")
    return texts


def clean_optional(raw: str, limit: int, what: str) -> str:
    """Like :func:`clean_text` but an empty value yields ``""``."""
    if not (raw or "").strip():
        return ""
    return clean_text(raw, limit, what)


def safe_filename(name: str) -> str:
    """A display-only version of an uploaded filename (never used as a path)."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = _CONTROL_RE.sub("", base).strip()
    return clip(base, 120) or "unnamed"


def file_ext(filename: str) -> str:
    """Lower-cased extension without the dot (``""`` if none)."""
    base = (filename or "").rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return base.rsplit(".", 1)[-1].strip().lower()


def clip(text: str, limit: int) -> str:
    """Truncate to ``limit`` characters, marking truncation with an ellipsis."""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def slack_escape(text: str) -> str:
    """Escape the three characters Slack treats specially in mrkdwn.

    This also neutralises ``<!channel>``/``<@U..>`` injection from user supplied text.
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
