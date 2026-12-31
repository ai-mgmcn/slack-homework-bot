"""Interactive submission: upload a file, then pick (or create) the document in a thread.

Flow, all in the channel so everybody can see it:

1. Someone uploads a Word/PowerPoint file. The bot replies in a thread with a picker: a drop-down of
   the channel's documents of the same kind, plus "New document…" and "Not a submission".
2. Choosing a document shows a confirmation ("currently v2 → this becomes v3"); *Confirm* submits.
   "New document…" opens a modal with a suggested name.
3. The prompt message is replaced by the result (and the comments that are still open).

Only the uploader can operate the prompt. Everything the Slack payloads carry (file id, uploader,
document name) is validated again here, because it round-trips through the client.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Any, Callable, Iterator

from . import messages
from .rich import Rich, call_with_blocks
from .errors import UserError
from .extract import file_kind
from .guard import guarded
from .service import DocSummary, Service, SubmitResult
from .slack_files import SlackFileFetcher
from .textutil import clip, normalize_name, slack_escape

PICK = "hw_pick_doc"
NEW = "hw_new_doc"
DISMISS = "hw_dismiss"
CONFIRM = "hw_confirm"
CANCEL = "hw_cancel"
MODAL = "hw_new_doc_modal"

MAX_PROMPTS_PER_MESSAGE = 5
MAX_OPTIONS = 100  # Slack's limit for a static select
_ID_RE = re.compile(r"^[A-Za-z0-9]{1,40}$")
_STALE = "This prompt is no longer valid. Please upload the file again."
_DISABLED = "🔒 The bot is not enabled in this channel, so this prompt no longer works."


@dataclass(frozen=True)
class Ref:
    """What a button / select carries: which file, who uploaded it, and (optionally) the chosen document."""

    file_id: str
    uploader: str
    doc: str | None = None


def pack(*parts: str) -> str:
    return "|".join(parts)


def unpack(value: Any) -> Ref:
    """Parse ``file|uploader[|doc]``; anything else is a stale or tampered payload."""
    parts = value.split("|") if isinstance(value, str) else []
    if len(parts) not in (2, 3) or not _ID_RE.match(parts[0]) or not _ID_RE.match(parts[1]):
        raise UserError(_STALE)
    doc = None
    if len(parts) == 3:
        doc = normalize_name(parts[2])[0]
    return Ref(parts[0], parts[1], doc)


def suggest_name(filename: str) -> str:
    """A valid document name derived from a filename (``My Essay (final).docx`` -> ``My-Essay-final``)."""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    cleaned = re.sub(r"[^\w.\-]+", "-", stem, flags=re.UNICODE).strip("-._")
    try:
        return normalize_name(cleaned[:64].strip("-._"))[0]
    except UserError:
        return "document"


def _button(text: str, action_id: str, value: str, style: str | None = None) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button", "action_id": action_id, "value": value,
        "text": {"type": "plain_text", "text": text},
    }
    if style:
        button["style"] = style
    return button


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def picker_blocks(filename: str, ref: Ref, docs: list[DocSummary]) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    if docs:
        options = [
            {"text": {"type": "plain_text", "text": clip(d.doc.name, 75)},
             "description": {"type": "plain_text", "text": f"latest v{d.latest.version} → your file becomes v{d.latest.version + 1}"},
             "value": d.doc.name}
            for d in docs[:MAX_OPTIONS]
        ]
        elements.append({
            "type": "static_select", "action_id": PICK,
            "placeholder": {"type": "plain_text", "text": "Add as a new version of…"}, "options": options,
        })
    elements.append(_button("New document…", NEW, pack(ref.file_id, ref.uploader)))
    elements.append(_button("Not a submission", DISMISS, pack(ref.file_id, ref.uploader)))
    return [
        _section(messages.picker_text(ref.uploader, filename, docs)),
        {"type": "actions", "block_id": pack("pick", ref.file_id, ref.uploader), "elements": elements},
    ]


def confirm_blocks(filename: str, ref: Ref, summary: DocSummary) -> list[dict[str, Any]]:
    return [
        _section(messages.confirm_text(ref.uploader, filename, summary)),
        {"type": "actions", "elements": [
            _button("Confirm", CONFIRM, pack(ref.file_id, ref.uploader, summary.doc.name), style="primary"),
            _button("Cancel", CANCEL, pack(ref.file_id, ref.uploader)),
        ]},
    ]


def modal_view(suggestion: str, meta: dict[str, str]) -> dict[str, Any]:
    return {
        "type": "modal", "callback_id": MODAL, "private_metadata": json.dumps(meta),
        "title": {"type": "plain_text", "text": "New document"},
        "submit": {"type": "plain_text", "text": "Submit"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [{
            "type": "input", "block_id": "name_block",
            "label": {"type": "plain_text", "text": "File name (without .docx / .pptx)"},
            "hint": {"type": "plain_text", "text": "Letters, digits, _ - . only (no spaces), up to 64 characters."},
            "element": {"type": "plain_text_input", "action_id": "name", "initial_value": suggestion, "max_length": 64},
        }],
    }


class Interactions:
    def __init__(self, service: Service, fetcher: SlackFileFetcher) -> None:
        self.service = service
        self.fetcher = fetcher
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()  # (channel, file)
        self._lock = Lock()
        self._inflight: set[tuple[str, str]] = set()  # (channel, file)

    # -- shared pieces ---------------------------------------------------------------
    def submit_file(self, channel: str, user: str, name: str, file_id: str) -> SubmitResult:
        """Download the Slack file and add it as the next version of ``name`` (temp files always removed)."""
        fetched = self.fetcher.fetch(file_id)
        try:
            return self.service.submit(channel, user, name, fetched.staged, fetched.filename, file_id)
        finally:
            fetched.staged.discard()

    @contextmanager
    def claim(self, channel: str, file_id: str) -> Iterator[bool]:
        """Yield ``True`` if nobody else is submitting ``file_id`` in ``channel`` right now (a double click, a redelivered event).

        Without this, the second of two simultaneous submissions fails with "duplicate file" and would
        overwrite the first one's success message.
        """
        with self._lock:
            key = (channel, file_id)
            mine = key not in self._inflight
            if mine:
                self._inflight.add(key)
        try:
            yield mine
        finally:
            if mine:
                with self._lock:
                    self._inflight.discard(key)

    def _forget(self, channel: str, file_id: str) -> None:
        with self._lock:
            self._seen.pop((channel, file_id), None)

    def _first_time(self, channel: str, file_id: str) -> bool:
        """False if this file already got a prompt in this channel (Slack redelivers events)."""
        with self._lock:
            if (channel, file_id) in self._seen:
                return False
            self._seen[(channel, file_id)] = None
            while len(self._seen) > 2000:
                self._seen.popitem(last=False)
            return True

    def _filename(self, file_id: str) -> str:
        info = self.fetcher.info(file_id)
        return str(info.get("name") or info.get("title") or "file")

    @staticmethod
    def _context(body: Any) -> tuple[str, str, str] | None:
        """``(user, channel, message_ts)`` of a button/select payload, or ``None`` if it is malformed."""
        try:
            user, channel, ts = body["user"]["id"], body["channel"]["id"], body["message"]["ts"]
        except (KeyError, TypeError):
            return None
        if all(isinstance(v, str) and v for v in (user, channel, ts)):
            return user, channel, ts
        return None

    @staticmethod
    def _require_uploader(user: str, ref: Ref) -> None:
        if user != ref.uploader:
            raise UserError(f"Only {messages.mention(ref.uploader)} can choose for this upload.")

    def _require_enabled(self, channel: str) -> None:
        """Every button / drop-down checks this first: the bot may have been switched off after the prompt was posted."""
        if not self.service.channel_enabled(channel):
            raise UserError(_DISABLED)

    def _guard(self, client: Any, channel: str, user: str, run: Callable[[], None], context: str) -> None:
        guarded(run, lambda text: client.chat_postEphemeral(channel=channel, user=user, text=text), context)

    @staticmethod
    def _update(client: Any, channel: str, ts: str, text: "str | Rich", blocks: list[dict[str, Any]] | None = None) -> None:
        if isinstance(text, Rich):  # a message with a table; falls back to plain text if Slack refuses the blocks
            call_with_blocks(client.chat_update, text, channel=channel, ts=ts)
            return
        client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks if blocks is not None else [])

    def _show_picker(self, client: Any, channel: str, ts: str, ref: Ref) -> None:
        filename = self._filename(ref.file_id)
        kind = file_kind(filename)
        docs = self.service.documents_of_kind(channel, kind) if kind else []
        self._update(client, channel, ts, messages.picker_text(ref.uploader, filename, docs), picker_blocks(filename, ref, docs))

    # -- 1. an upload without "hw submit": ask which document it is -------------------
    def prompt_for_files(self, channel: str, user: str, ts: str, files: list[Any], client: Any) -> None:
        for f in files[:MAX_PROMPTS_PER_MESSAGE]:
            file_id = f.get("id") if isinstance(f, dict) else None
            if not isinstance(file_id, str) or not _ID_RE.match(file_id):
                continue
            filename = f.get("name") if isinstance(f.get("name"), str) else None
            if filename is None:
                filename = self._filename(file_id)
            kind = file_kind(filename)
            if kind is None or self.service.is_known_slack_file(channel, file_id) or not self._first_time(channel, file_id):
                continue
            ref = Ref(file_id, user)
            docs = self.service.documents_of_kind(channel, kind)
            try:
                client.chat_postMessage(
                    channel=channel, thread_ts=ts, text=messages.picker_text(user, filename, docs),
                    blocks=picker_blocks(filename, ref, docs),
                )
            except Exception:
                self._forget(channel, file_id)  # not posted: a redelivered event must be allowed to try again
                raise

    # -- 2. the drop-down ---------------------------------------------------------------
    def handle_pick(self, body: dict[str, Any], client: Any) -> None:
        ctx = self._context(body)
        if ctx is None:
            return
        user, channel, ts = ctx

        def run() -> None:
            self._require_enabled(channel)
            action = body["actions"][0]
            parts = str(action.get("block_id", "")).split("|")
            if len(parts) != 3 or parts[0] != "pick":
                raise UserError(_STALE)
            ref = unpack(pack(parts[1], parts[2], normalize_name(action["selected_option"]["value"])[0]))
            self._require_uploader(user, ref)
            doc = self.service.find_document(channel, ref.doc or "")
            if doc is None:
                raise UserError(f"`{ref.doc}` no longer exists. Please pick another document.")
            summary = next(s for s in self.service.list_docs(channel) if s.doc.id == doc.id)
            filename = self._filename(ref.file_id)
            self._update(client, channel, ts, messages.confirm_text(user, filename, summary), confirm_blocks(filename, ref, summary))

        self._guard(client, channel, user, run, f"pick user={user}")

    # -- 3. confirm / cancel / dismiss ---------------------------------------------------
    def handle_confirm(self, body: dict[str, Any], client: Any) -> None:
        ctx = self._context(body)
        if ctx is None:
            return
        user, channel, ts = ctx

        def run() -> None:
            self._require_enabled(channel)
            ref = unpack(body["actions"][0].get("value"))
            self._require_uploader(user, ref)
            if ref.doc is None:
                raise UserError(_STALE)
            if self.service.is_known_slack_file(channel, ref.file_id):
                self._update(client, channel, ts, "This file was already submitted.")
                return
            self._finish_submit(client, channel, ts, ref, ref.doc)

        self._guard(client, channel, user, run, f"confirm user={user}")

    def _finish_submit(self, client: Any, channel: str, ts: str, ref: Ref, name: str) -> None:
        with self.claim(channel, ref.file_id) as mine:
            if not mine:
                return  # a double click: the first one is already submitting and will show the result
            if self.service.is_known_slack_file(channel, ref.file_id):
                self._update(client, channel, ts, "This file was already submitted.")
                return
            self._update(client, channel, ts, f"⏳ Submitting to {name}…")  # also removes the buttons
            try:
                result = self.submit_file(channel, ref.uploader, name, ref.file_id)
            except Exception:
                try:
                    self._show_picker(client, channel, ts, Ref(ref.file_id, ref.uploader))  # let the user try again
                except Exception:  # noqa: BLE001 - preserve the original error
                    pass
                raise
            self._update(client, channel, ts, messages.submit_ok(result))

    def handle_cancel(self, body: dict[str, Any], client: Any) -> None:
        ctx = self._context(body)
        if ctx is None:
            return
        user, channel, ts = ctx

        def run() -> None:
            self._require_enabled(channel)
            ref = unpack(body["actions"][0].get("value"))
            self._require_uploader(user, ref)
            self._show_picker(client, channel, ts, Ref(ref.file_id, ref.uploader))

        self._guard(client, channel, user, run, f"cancel user={user}")

    def handle_dismiss(self, body: dict[str, Any], client: Any) -> None:
        ctx = self._context(body)
        if ctx is None:
            return
        user, channel, ts = ctx

        def run() -> None:
            self._require_enabled(channel)
            ref = unpack(body["actions"][0].get("value"))
            self._require_uploader(user, ref)
            self._update(client, channel, ts, f"{messages.mention(user)} marked this file as not a submission.")

        self._guard(client, channel, user, run, f"dismiss user={user}")

    # -- 4. "New document…" -------------------------------------------------------------
    def handle_new_click(self, body: dict[str, Any], client: Any) -> None:
        ctx = self._context(body)
        if ctx is None:
            return
        user, channel, ts = ctx

        def run() -> None:
            self._require_enabled(channel)
            ref = unpack(body["actions"][0].get("value"))
            self._require_uploader(user, ref)
            meta = {"c": channel, "t": ts, "f": ref.file_id, "u": ref.uploader}
            client.views_open(trigger_id=body["trigger_id"], view=modal_view(suggest_name(self._filename(ref.file_id)), meta))

        self._guard(client, channel, user, run, f"new-doc user={user}")

    def handle_new_doc_submit(self, ack: Callable[..., None], body: dict[str, Any], view: dict[str, Any], client: Any) -> None:
        """The modal was submitted. Validate the name *before* acking so errors show inside the modal."""
        try:
            user = body["user"]["id"]
            if not isinstance(user, str) or not user:
                raise TypeError("no user")
            meta = json.loads(view["private_metadata"])
            channel, ts, file_id, uploader = (str(meta[k]) for k in ("c", "t", "f", "u"))
            ref = unpack(pack(file_id, uploader))
            raw = view["state"]["values"]["name_block"]["name"]["value"] or ""
        except (KeyError, TypeError, ValueError, AttributeError, UserError):
            ack(response_action="errors", errors={"name_block": _STALE})
            return
        problem = self._name_problem(channel, user, ref, raw)
        if problem:
            ack(response_action="errors", errors={"name_block": problem})
            return
        ack()
        name = normalize_name(raw)[0]
        self._guard(client, channel, user, lambda: self._finish_submit(client, channel, ts, ref, name), f"new-doc-submit user={user}")

    def _name_problem(self, channel: str, user: str, ref: Ref, raw: str) -> str | None:
        if not self.service.channel_enabled(channel):
            return _DISABLED
        if user != ref.uploader:
            return "Only the uploader can create this document."
        try:
            name = normalize_name(raw)[0]
        except UserError as exc:
            return exc.message
        if self.service.find_document(channel, name) is not None:
            return f"A document called {name} already exists. Close this window and pick it from the list instead."
        return None
