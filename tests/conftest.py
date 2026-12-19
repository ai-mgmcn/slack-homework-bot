from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from factory import make_docx, make_pptx, png_bytes  # noqa: F401  (re-exported for convenience)
from hwbot.config import load_config
from hwbot.db import Database
from hwbot.handlers import Handlers
from hwbot.slack_files import SlackFileFetcher
from hwbot.service import JobLimiter, Service
from hwbot.storage import BlobStore
from hwbot.thumbs import ThumbnailCache
from hwbot.tools import ChromePdf, Pdftoppm, Soffice

HAVE_CHROME = load_config({}, require_tokens=False).chrome_bin is not None
HAVE_SOFFICE = (
    load_config({}, require_tokens=False).soffice_bin is not None
    and load_config({}, require_tokens=False).pdftoppm_bin is not None
)
needs_chrome = pytest.mark.skipif(not HAVE_CHROME, reason="Chrome/Chromium not installed")
needs_soffice = pytest.mark.skipif(not HAVE_SOFFICE, reason="LibreOffice/pdftoppm not installed")


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        self.now += 1
        return self.now


class FakeChrome:
    """Stands in for ChromePdf: records the HTML and returns a tiny fake PDF."""

    def __init__(self) -> None:
        self.html: list[str] = []

    def render(self, html: str) -> bytes:
        self.html.append(html)
        return b"%PDF-1.4 fake"


class FakeThumbs:
    def __init__(self, result: dict[int, bytes] | Exception | None = None) -> None:
        self.result = result if result is not None else {}
        self.calls: list[tuple[str, str, int]] = []

    def get(self, sha: str, ext: str, expected_pages: int) -> dict[int, bytes]:
        self.calls.append((sha, ext, expected_pages))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "store", max_bytes=5 * 1024 * 1024)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "test.sqlite3")


@pytest.fixture
def soffice(blobs: BlobStore) -> Soffice:
    cfg = load_config({}, require_tokens=False)
    return Soffice(cfg.soffice_bin, 120, blobs.tmp_dir())


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def chrome() -> FakeChrome:
    return FakeChrome()


@pytest.fixture
def thumbs() -> FakeThumbs:
    return FakeThumbs()


@pytest.fixture
def service(db, blobs, soffice, chrome, thumbs, clock) -> Service:
    return Service(db, blobs, soffice, chrome, thumbs, JobLimiter(2, 1), clock)  # type: ignore[arg-type]


@pytest.fixture
def real_service(tmp_path: Path) -> Service:
    """A Service wired with the real external tools (skip tests using it if they are missing)."""
    cfg = load_config({**os.environ, "HW_DATA_DIR": str(tmp_path / "real")}, require_tokens=False)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    blobs = BlobStore(cfg.blob_dir, cfg.max_upload_bytes)
    soffice = Soffice(cfg.soffice_bin, 120, blobs.tmp_dir())
    return Service(
        Database(cfg.db_path), blobs, soffice, ChromePdf(cfg.chrome_bin, 120, blobs.tmp_dir(), cfg.chrome_no_sandbox),
        ThumbnailCache(blobs, soffice, Pdftoppm(cfg.pdftoppm_bin, 120)), JobLimiter(2, 5),
    )


def submit_file(service: Service, path: Path, name: str = "essay", user: str = "U1", channel: str = "C1",
                file_id: str | None = None):
    staged = service.blobs.stage_file(path)
    try:
        return service.submit(channel, user, name, staged, path.name, file_id)
    finally:
        staged.discard()


class FakeSlack:
    """Records Slack Web API calls made by the handlers."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.files: dict[str, dict[str, Any]] = {}
        self.fail: dict[str, Exception] = {}

    def _rec(self, name: str, **kw: Any) -> dict[str, Any]:
        self.calls.append((name, kw))
        if name in self.fail:
            raise self.fail[name]
        return {"ok": True}

    def files_info(self, **kw: Any) -> dict[str, Any]:
        self._rec("files_info", **kw)
        return {"file": self.files[kw["file"]]}

    def files_upload_v2(self, **kw: Any) -> dict[str, Any]:
        return self._rec("files_upload_v2", **kw)

    def chat_postMessage(self, **kw: Any) -> dict[str, Any]:
        return self._rec("chat_postMessage", **kw)

    def chat_postEphemeral(self, **kw: Any) -> dict[str, Any]:
        return self._rec("chat_postEphemeral", **kw)

    def chat_update(self, **kw: Any) -> dict[str, Any]:
        return self._rec("chat_update", **kw)

    def views_open(self, **kw: Any) -> dict[str, Any]:
        return self._rec("views_open", **kw)

    def named(self, name: str) -> list[dict[str, Any]]:
        return [kw for n, kw in self.calls if n == name]


@pytest.fixture
def slack() -> FakeSlack:
    return FakeSlack()


def all_text(message: Any) -> str:
    """Everything a user would read in a message or API call: its ``text`` plus the text of every block.

    Accepts a Recorder message, a FakeSlack call dict or a ``Rich``. Section/context mrkdwn is included, table
    cells are joined with `` | `` (raw_text as is, user cells as ``<@ID>``).
    """
    if isinstance(message, dict):
        text, blocks = message.get("text") or "", message.get("blocks") or []
    else:
        text, blocks = getattr(message, "text", "") or "", getattr(message, "blocks", None) or []
    parts = [text]
    for block in blocks:
        kind = block.get("type")
        if kind == "section":
            parts.append(block["text"]["text"])
        elif kind == "context":
            parts.extend(e["text"] for e in block["elements"])
        elif kind == "table":
            for row in block["rows"]:
                cells = []
                for cell in row:
                    if cell["type"] == "raw_text":
                        cells.append(cell["text"])
                    else:
                        cells.append("<@%s>" % cell["elements"][0]["elements"][0]["user_id"])
                parts.append(" | ".join(cells))
    return "\n".join(parts)


class Recorder:
    """A ``respond`` callable that records messages."""

    def __init__(self) -> None:
        self.messages: list[SimpleNamespace] = []

    def __call__(self, text: str, response_type: str = "ephemeral", blocks: list | None = None) -> None:
        self.messages.append(SimpleNamespace(text=text, type=response_type, blocks=blocks))

    @property
    def last(self) -> SimpleNamespace:
        return self.messages[-1]


@pytest.fixture
def respond() -> Recorder:
    return Recorder()


# ---- shared handler-level test environment (used by test_handlers.py and test_interactions.py) ----
ADMIN = "UADMIN"
# The channels the handler tests work in; the bot is switched on in them by default (see tests/test_channel_enable.py).
# "CX" is deliberately left out: it is a channel where nobody ever enabled the bot.
ENABLED_CHANNELS = ("C1", "C2", "C9", "CA", "CB", "CC", "CZ")


class Env:
    """Handlers wired to a real Service, a fake Slack and an in-memory file server.

    The bot is enabled in ``ENABLED_CHANNELS``; ``ADMIN`` is the only administrator.
    """

    def __init__(self, service, slack, tmp_path, enabled=ENABLED_CHANNELS):
        self.service, self.slack, self.tmp_path = service, slack, tmp_path
        for channel in enabled:
            service.enable_channel(channel, ADMIN)
        self.downloads: dict[str, bytes] = {}
        transport = httpx.MockTransport(self._serve)
        fetcher = SlackFileFetcher(slack, "xoxb-t", service.blobs, service.blobs.max_bytes, httpx.Client(transport=transport))
        self.h = Handlers(service, fetcher, frozenset({ADMIN}))

    def _serve(self, request):
        key = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, content=self.downloads[key], headers={"content-type": "application/octet-stream"})

    def add_file(self, file_id: str, name: str, data: bytes):
        self.downloads[file_id] = data
        self.slack.files[file_id] = {"id": file_id, "name": name, "size": len(data),
                                     "url_private_download": f"https://files.slack.com/files-pri/T-{file_id}/{file_id}"}

    def upload(self, file_id, name, path, text="hw submit essay", user="U1", ts="111.1", channel="C1", **extra):
        self.add_file(file_id, name, path.read_bytes())
        event = {"type": "message", "subtype": "file_share", "user": user, "channel": channel, "ts": ts,
                 "text": text, "files": [{"id": file_id}]}
        event.update(extra)
        self.h.handle_message(event, self.slack)

    def cmd(self, text, user="U1", channel="C1") -> Recorder:
        rec = Recorder()
        self.h.handle_command({"text": text, "user_id": user, "channel_id": channel}, rec, self.slack)
        return rec


@pytest.fixture
def env(service, slack, tmp_path):
    return Env(service, slack, tmp_path)


@pytest.fixture
def docs(tmp_path):
    return (make_docx(tmp_path / "v1.docx", [("p", "First version content")]), make_docx(tmp_path / "v2.docx", [("p", "Second version content, edited")]))


