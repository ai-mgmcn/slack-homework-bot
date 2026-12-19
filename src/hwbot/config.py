"""Runtime configuration, read from environment variables."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

_CHROME_CANDIDATES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
_SOFFICE_CANDIDATES = (
    "soffice",
    "libreoffice",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
)


NO_ADMINS_WARNING = "no administrators configured: the bot cannot be enabled in new channels"
_MEMBER_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,}$")


class ConfigError(Exception):
    """The environment is missing or has invalid settings."""


def _which(candidates: tuple[str, ...]) -> str | None:
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return found
        if os.path.isabs(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _int(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if not lo <= value <= hi:
        raise ConfigError(f"{key} must be between {lo} and {hi}, got {value}")
    return value


def _member_ids(env: Mapping[str, str], key: str) -> frozenset[str]:
    """Slack member IDs separated by commas and/or spaces (names would need an extra Slack permission, so only IDs)."""
    found = set()
    for token in re.split(r"[,\s]+", env.get(key, "")):
        if not token:
            continue
        if not _MEMBER_ID_RE.match(token):
            raise ConfigError(f"{key} must list Slack member IDs such as U0123ABCDEF (copy one from a profile), got {token!r}")
        found.add(token)
    return frozenset(found)


@dataclass(frozen=True)
class Config:
    slack_bot_token: str
    slack_app_token: str
    data_dir: Path
    max_upload_bytes: int
    max_concurrent_jobs: int
    job_wait_seconds: int
    tool_timeout_seconds: int
    chrome_bin: str | None
    soffice_bin: str | None
    pdftoppm_bin: str | None
    chrome_no_sandbox: bool
    backup_keep: int = 14
    backup_interval_hours: int = 24
    admin_users: frozenset[str] = frozenset()  # who may switch the bot on or off in a channel (Slack member IDs)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hwbot.sqlite3"

    @property
    def blob_dir(self) -> Path:
        return self.data_dir / "store"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"


def load_config(env: Mapping[str, str] | None = None, *, require_tokens: bool = True) -> Config:
    """Build a :class:`Config` from ``env`` (defaults to ``os.environ``)."""
    env = os.environ if env is None else env
    bot = env.get("SLACK_BOT_TOKEN", "").strip()
    app = env.get("SLACK_APP_TOKEN", "").strip()
    if require_tokens:
        if not bot.startswith("xoxb-"):
            raise ConfigError("SLACK_BOT_TOKEN must be set to a bot token (xoxb-...)")
        if not app.startswith("xapp-"):
            raise ConfigError("SLACK_APP_TOKEN must be set to an app-level token (xapp-...)")
    chrome = env.get("HW_CHROME_BIN", "").strip() or _which(_CHROME_CANDIDATES)
    soffice = env.get("HW_SOFFICE_BIN", "").strip() or _which(_SOFFICE_CANDIDATES)
    pdftoppm = env.get("HW_PDFTOPPM_BIN", "").strip() or shutil.which("pdftoppm")
    return Config(
        slack_bot_token=bot,
        slack_app_token=app,
        data_dir=Path(env.get("HW_DATA_DIR", "./data")).expanduser().resolve(),
        max_upload_bytes=_int(env, "HW_MAX_UPLOAD_MB", 25, 1, 200) * 1024 * 1024,
        max_concurrent_jobs=_int(env, "HW_MAX_CONCURRENT_JOBS", 2, 1, 16),
        job_wait_seconds=_int(env, "HW_JOB_WAIT_SECONDS", 30, 1, 600),
        tool_timeout_seconds=_int(env, "HW_TOOL_TIMEOUT_SECONDS", 120, 5, 900),
        chrome_bin=chrome,
        soffice_bin=soffice,
        pdftoppm_bin=pdftoppm,
        chrome_no_sandbox=env.get("HW_CHROME_NO_SANDBOX", "").strip() == "1",
        backup_keep=_int(env, "HW_BACKUP_KEEP", 14, 0, 365),
        backup_interval_hours=_int(env, "HW_BACKUP_INTERVAL_HOURS", 24, 1, 720),
        admin_users=_member_ids(env, "HW_ADMIN_USERS"),
    )
