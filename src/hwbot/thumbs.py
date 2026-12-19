"""Slide thumbnails (LibreOffice -> PDF -> PNG), cached per file hash."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

from .errors import ToolError
from .extract.ziputil import strip_external_links
from .storage import THUMB_RENDER, BlobStore
from .tools import Pdftoppm, Soffice

MAX_THUMB_BYTES = 4 * 1024 * 1024  # a 1000 px wide slide is normally 50-400 KB; photos can reach a few MB


def render_tag(fonts_conf: Path = Path("/etc/fonts/local.conf")) -> str:
    """Cache key for rendered thumbnails: the renderer version plus a fingerprint of the installed fonts.

    A thumbnail depends on which fonts LibreOffice finds. If the font set or the substitution rules change
    (a rebuilt image), thumbnails rendered earlier with the old fonts must not be served from the cache.
    """
    digest = hashlib.sha256()
    try:
        digest.update(fonts_conf.read_bytes())
    except OSError:
        pass
    try:
        listing = subprocess.run(
            ["fc-list", ":", "family"], capture_output=True, timeout=20, check=False, text=True, errors="replace"
        ).stdout
        digest.update("\n".join(sorted(set(listing.splitlines()))).encode())
    except (OSError, subprocess.SubprocessError):
        pass
    return f"{THUMB_RENDER}-{digest.hexdigest()[:8]}"


class ThumbnailCache:
    def __init__(self, blobs: BlobStore, soffice: Soffice, pdftoppm: Pdftoppm) -> None:
        self.blobs = blobs
        self.soffice = soffice
        self.pdftoppm = pdftoppm

    def get(self, sha: str, ext: str, expected_pages: int) -> dict[int, bytes]:
        """PNG bytes keyed by 1-based slide number.

        Raises :class:`ToolError` if the tools are missing/fail, or if LibreOffice produced a
        different page count than the deck has slides (e.g. hidden slides), in which case the
        thumbnails could be misaligned and are not used.
        """
        cache = self.blobs.thumbs_dir(sha)
        cached = self._read(cache)
        if cached is not None:
            return cached
        work = self.blobs.make_workdir()
        try:
            src = work / f"deck.{ext}"
            original = self.blobs.blob_path(sha)
            if ext == "pptx":
                strip_external_links(original, src)  # never let LibreOffice resolve external/local links
            else:
                shutil.copyfile(original, src)
            pdf = self.soffice.convert(src, "pdf", work)
            pages_dir = work / "pages"
            pages_dir.mkdir()
            pngs = self.pdftoppm.render(pdf, pages_dir)
            if len(pngs) != expected_pages:
                raise ToolError("The thumbnail page count does not match the slide count (hidden slides?), so thumbnails were skipped.")
            staging = work / "cache"
            staging.mkdir()
            for number, png in enumerate(pngs, start=1):
                if png.stat().st_size > MAX_THUMB_BYTES:
                    raise ToolError("A thumbnail was unusually large and was skipped.")
                shutil.copyfile(png, staging / f"{number}.png")
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging, cache)
            except OSError:  # another worker won the race; its copy is equivalent
                pass
            return self._read(cache) or {}
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _read(cache: Path) -> dict[int, bytes] | None:
        if not cache.is_dir():
            return None
        out: dict[int, bytes] = {}
        for png in cache.glob("*.png"):
            if png.stem.isdigit():
                out[int(png.stem)] = png.read_bytes()
        return out or None
