"""Download a file that was shared in Slack, safely.

The download URL comes from ``files.info`` (authoritative, not the event payload), must be an
https ``files.slack.com`` URL, is fetched without following redirects, and is streamed into
the content-addressed store with the size cap enforced as bytes arrive.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
from slack_sdk.errors import SlackApiError

from .errors import InvalidFile, ToolError
from .extract import validate_extension
from .storage import BlobStore, StagedBlob

ALLOWED_HOST = "files.slack.com"


@dataclass(frozen=True)
class FetchedFile:
    staged: StagedBlob
    filename: str
    file_id: str


class SlackFileFetcher:
    def __init__(self, client: Any, token: str, blobs: BlobStore, max_bytes: int, http: httpx.Client | None = None) -> None:
        self.client = client
        self.token = token
        self.blobs = blobs
        self.max_bytes = max_bytes
        self.http = http or httpx.Client(
            timeout=httpx.Timeout(20.0, read=60.0), follow_redirects=False, trust_env=False
        )

    def fetch(self, file_id: str) -> FetchedFile:
        info = self._info(file_id)
        filename = str(info.get("name") or info.get("title") or "")
        validate_extension(filename)
        size = info.get("size")
        if isinstance(size, int) and size > self.max_bytes:
            raise InvalidFile(f"The file is too large (limit {self.max_bytes // (1024 * 1024)} MB).")
        url = info.get("url_private_download") or info.get("url_private")
        if info.get("mode") == "tombstone" or not isinstance(url, str):
            raise InvalidFile("This file was deleted or is not accessible.")
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != ALLOWED_HOST:
            raise InvalidFile("The file download address is not valid.")
        return FetchedFile(self._download(url), filename, file_id)

    def info(self, file_id: str) -> dict[str, Any]:
        """Authoritative file metadata from ``files.info``."""
        return self._info(file_id)

    def _info(self, file_id: str) -> dict[str, Any]:
        try:
            resp = self.client.files_info(file=file_id)
        except SlackApiError as exc:
            code = exc.response.get("error", "unknown") if exc.response is not None else "unknown"
            raise ToolError(f"Reading the file information failed ({code}). Make sure the bot has the files:read permission.") from exc
        info = resp.get("file") if resp is not None else None
        if not isinstance(info, dict):
            raise ToolError("Reading the file information failed.")
        return info

    def _download(self, url: str) -> StagedBlob:
        try:
            with self.http.stream("GET", url, headers={"Authorization": f"Bearer {self.token}"}) as resp:
                if resp.status_code != 200:
                    raise ToolError(f"Downloading the file from Slack failed (HTTP {resp.status_code}).")
                ctype = resp.headers.get("content-type", "")
                if ctype.startswith("text/html"):
                    raise ToolError("Slack returned a web page instead of the file. Make sure the bot has the files:read permission.")
                length = resp.headers.get("content-length")
                if length and length.isdigit() and int(length) > self.max_bytes:
                    raise InvalidFile(f"The file is too large (limit {self.max_bytes // (1024 * 1024)} MB).")
                return self.blobs.stage(resp.iter_bytes(64 * 1024))
        except httpx.HTTPError as exc:
            raise ToolError("Something went wrong while downloading the file from Slack. Please try again later.") from exc
