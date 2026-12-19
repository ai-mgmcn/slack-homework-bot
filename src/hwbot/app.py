"""Slack Bolt wiring. Deliberately thin: every behaviour lives in :mod:`hwbot.handlers`."""

from __future__ import annotations

import logging
from typing import Any

from slack_bolt import App

from .bootstrap import build_handlers
from .config import Config
from .interactions import CANCEL, CONFIRM, DISMISS, MODAL, NEW, PICK

log = logging.getLogger("hwbot.app")


def build_app(cfg: Config, **app_kwargs: Any) -> App:
    app = App(token=cfg.slack_bot_token, **app_kwargs)
    handlers = build_handlers(cfg, app.client)

    @app.command("/hw")
    def _command(ack, command, respond, client):  # type: ignore[no-untyped-def]
        ack()  # Slack requires an answer within 3 seconds; the real work happens after
        handlers.handle_command(command, respond, client)

    @app.event("message")
    def _message(event, client):  # type: ignore[no-untyped-def]
        handlers.handle_message(event, client)

    inter = handlers.interactions

    @app.action(PICK)
    def _pick(ack, body, client):  # type: ignore[no-untyped-def]
        ack()
        inter.handle_pick(body, client)

    @app.action(CONFIRM)
    def _confirm(ack, body, client):  # type: ignore[no-untyped-def]
        ack()
        inter.handle_confirm(body, client)

    @app.action(CANCEL)
    def _cancel(ack, body, client):  # type: ignore[no-untyped-def]
        ack()
        inter.handle_cancel(body, client)

    @app.action(DISMISS)
    def _dismiss(ack, body, client):  # type: ignore[no-untyped-def]
        ack()
        inter.handle_dismiss(body, client)

    @app.action(NEW)
    def _new(ack, body, client):  # type: ignore[no-untyped-def]
        ack()  # views.open must happen within 3 seconds of the click; it is the first thing done
        inter.handle_new_click(body, client)

    @app.view(MODAL)
    def _modal(ack, body, view, client):  # type: ignore[no-untyped-def]
        inter.handle_new_doc_submit(ack, body, view, client)  # acks itself so it can show errors in the modal

    @app.error
    def _error(error, body):  # type: ignore[no-untyped-def]
        log.error("unhandled Bolt error: %r", error)

    return app
