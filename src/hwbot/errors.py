"""Exception types.

Anything derived from :class:`UserError` carries a message that is safe and useful to show
to the Slack user. Every other exception is treated as a bug: it is logged with a reference
id and the user only sees a generic message (no internals leaked).
"""

from __future__ import annotations


class UserError(Exception):
    """An expected failure caused by user input or state. The message is shown to the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class UsageError(UserError):
    """The command line could not be parsed."""


class InvalidFile(UserError):
    """The uploaded file is not an acceptable Word/PPT document."""


class NotFoundError(UserError):
    """A document, version or comment does not exist."""


class ConflictError(UserError):
    """The request conflicts with current state (name taken, already resolved, ...)."""


class BusyError(UserError):
    """Too many heavy jobs are running; try again shortly."""


class ToolError(UserError):
    """An external tool (LibreOffice, Chrome, pdftoppm) failed, timed out or is missing."""
