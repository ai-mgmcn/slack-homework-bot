"""The shared error boundary for every Slack entry point.

Expected problems (:class:`UserError`) become a short message to the user. Anything unexpected is
logged with a reference id and reported generically (no internals leaked). Neither ever propagates
to the Slack library, so one bad request cannot take the bot down.
"""

from __future__ import annotations

import logging
import uuid
from typing import Callable

from .errors import UserError

log = logging.getLogger("hwbot.handlers")


def guarded(run: Callable[[], None], fail: Callable[[str], None], context: str) -> None:
    try:
        run()
        return
    except UserError as exc:
        text = f"⚠️ {exc.message}"
    except Exception:  # noqa: BLE001 - last line of defence
        ref = uuid.uuid4().hex[:8]
        log.exception("unexpected error ref=%s %s", ref, context)
        text = f"❌ Something went wrong (reference {ref}). Please try again later; if it keeps happening, send this reference to the administrator."
    try:
        fail(text)
    except Exception:  # noqa: BLE001 - never let reporting an error raise
        log.exception("failed to report error to user %s", context)
