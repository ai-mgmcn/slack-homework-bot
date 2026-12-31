"""Slack event handling logic (framework independent, fully unit-testable).

``handle_command`` and ``handle_message`` take plain payload dicts plus a Slack ``client`` and a
``respond`` callable, so nothing here depends on Bolt. Every entry point is wrapped so that:

* expected problems (:class:`UserError`) become a short, friendly message to the user, and
* anything unexpected is logged with a reference id and reported generically,

and neither ever propagates to the Slack library, so one bad request cannot take the bot down.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from slack_sdk.errors import SlackApiError

from . import messages
from .commands import Command, parse_command, parse_submit_message, usage_error
from .guard import guarded
from .rich import Rich, call_with_blocks, respond_with
from .interactions import Interactions
from .errors import ToolError, UserError
from .service import Service
from .slack_files import SlackFileFetcher

Respond = Callable[..., Any]
log = logging.getLogger("hwbot.handlers")


class Handlers:
    def __init__(self, service: Service, fetcher: SlackFileFetcher, admin_users: frozenset[str] = frozenset()) -> None:
        self.service = service
        self.admin_users = admin_users  # Slack member IDs allowed to switch the bot on/off in a channel
        self.fetcher = fetcher
        self.interactions = Interactions(service, fetcher)

    # -- slash command ----------------------------------------------------------------
    def handle_command(self, payload: dict[str, Any], respond: Respond, client: Any) -> None:
        if not isinstance(payload, dict):
            return
        channel = str(payload.get("channel_id") or "")
        user = str(payload.get("user_id") or "")

        def fail(text: str) -> None:
            respond(text=text, response_type="ephemeral")

        def run() -> None:
            if not channel or not user:
                raise UserError("Could not tell which channel or user this came from. Please use the command in a channel.")
            cmd = parse_command(str(payload.get("text") or ""))
            self._dispatch(cmd, channel, user, respond, client)

        self._guard(run, fail, f"command user={user} channel={channel}")

    def _dispatch(self, cmd: Command, channel: str, user: str, respond: Respond, client: Any) -> None:
        svc = self.service
        eph = lambda msg: respond_with(respond, msg, "ephemeral")  # noqa: E731

        def pub(msg: "str | Rich | list[str | Rich]") -> None:
            for part in msg if isinstance(msg, list) else [msg]:
                respond_with(respond, part, "in_channel")

        action = cmd.action
        if action in ("enable", "disable"):
            self._switch(cmd, channel, user, eph, pub)
            return
        if not svc.channel_enabled(channel):  # the one gate for every other command, help included
            if not self.admin_users:
                log.warning("a command was refused in channel %s: it is not enabled and HW_ADMIN_USERS is empty", channel)
            eph(messages.not_enabled(user in self.admin_users))
            return
        if action == "help":
            eph(messages.help_text())
        elif action == "submit":
            eph(messages.submit_instructions(cmd.doc or "name"))
        elif action == "list":
            if cmd.doc:
                pub(messages.doc_versions(svc.doc_detail(channel, cmd.doc)))
            else:
                pub(messages.doc_list(svc.list_docs(channel)))
        elif action == "todo":
            if cmd.doc:
                pub(messages.todo_list(svc.todo(channel, cmd.doc)))
            else:
                pub(messages.todo_all(svc.todo_all(channel)))
        elif action == "resolved":
            if cmd.doc:
                detail, events = svc.resolved_history(channel, cmd.doc)
                pub(messages.comment_history(detail, events, only_resolved=True))
            else:
                pub(messages.resolved_all(svc.resolved_all(channel)))
        elif action == "comment":
            doc, added = svc.add_comments(channel, cmd.doc or "", user, cmd.texts)
            pub(messages.comments_added(doc, added, user))
        elif action == "resolve":
            doc, comment = svc.resolve(channel, cmd.doc or "", cmd.idx or 0, user, cmd.text)
            pub(messages.resolved(doc, comment, user, cmd.text))
        elif action == "reopen":
            doc, comment = svc.reopen(channel, cmd.doc or "", cmd.idx or 0, user, cmd.text)
            pub(messages.reopened(doc, comment, user, cmd.text))
        elif action == "compare":
            eph("⏳ Generating the comparison report, one moment…")
            result = svc.compare(channel, cmd.doc or "", cmd.version_a, cmd.version_b)
            self._upload(client, channel, result, user)

    def _switch(self, cmd: Command, channel: str, user: str, eph: Callable[[Any], None], pub: Callable[[Any], None]) -> None:
        """``/hw enable`` and ``/hw disable``: administrators only, and a non-admin is told nothing about them."""
        if user not in self.admin_users:
            eph(messages.not_admin())
            return
        if cmd.text:
            raise usage_error(cmd.action)
        if cmd.action == "enable":
            if self.service.enable_channel(channel, user):
                log.info("channel %s enabled by %s", channel, user)
                pub(messages.channel_enabled(user))
            else:
                eph(messages.already_enabled())
        elif self.service.disable_channel(channel):
            log.info("channel %s disabled by %s", channel, user)
            pub(messages.channel_disabled(user))
        else:
            eph(messages.already_disabled())

    @staticmethod
    def _upload(client: Any, channel: str, result: Any, user: str) -> None:
        try:
            client.files_upload_v2(
                channel=channel,
                content=result.pdf,
                filename=result.filename,
                title=result.filename,
                initial_comment=messages.compare_comment(result, user),
            )
        except SlackApiError as exc:
            code = exc.response.get("error", "unknown") if exc.response is not None else "unknown"
            raise ToolError(f"Uploading the report to Slack failed ({code}). Make sure the bot has the files:write permission and is a member of this channel.") from exc

    # -- file upload message -----------------------------------------------------------
    def handle_message(self, event: dict[str, Any], client: Any) -> None:
        if not isinstance(event, dict):
            return
        if event.get("bot_id") or event.get("subtype") not in (None, "file_share"):
            return
        user, channel, ts = event.get("user"), event.get("channel"), event.get("ts")
        if not (isinstance(user, str) and isinstance(channel, str) and isinstance(ts, str)):
            return

        def fail(text: str) -> None:
            client.chat_postEphemeral(channel=channel, user=user, text=text)

        def run() -> None:
            if not self.service.channel_enabled(channel):
                return  # the bot is off here: no picker, no reply, no download, nothing stored
            name = parse_submit_message(str(event.get("text") or ""))
            if name is None:
                # No "hw submit <filename>": offer the picker for any Word/PowerPoint file in the message
                self.interactions.prompt_for_files(channel, user, ts, event.get("files") or [], client)
                return
            files = event.get("files") or []
            if not files:
                raise UserError("Put the file and `hw submit <filename>` in the same message (upload the file, then type the command in its comment box).")
            if len(files) > 1:
                raise UserError("Only one file can be submitted at a time. Please upload them separately.")
            file_id = files[0].get("id") if isinstance(files[0], dict) else None
            if not isinstance(file_id, str) or not file_id:
                raise UserError("Could not identify the uploaded file. Please upload it again.")
            with self.interactions.claim(channel, file_id) as mine:
                if not mine or self.service.is_known_slack_file(channel, file_id):
                    return  # Slack redelivered the event; already handled (or being handled right now)
                result = self.interactions.submit_file(channel, user, name, file_id)
                reply_ts = event.get("thread_ts") or ts
                call_with_blocks(client.chat_postMessage, messages.submit_ok(result), channel=channel, thread_ts=reply_ts)

        self._guard(run, fail, f"message user={user} channel={channel}")

    # -- shared error boundary ----------------------------------------------------------
    _guard = staticmethod(guarded)
