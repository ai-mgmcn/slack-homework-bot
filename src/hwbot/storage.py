"""Content-addressed file storage.

Files are stored under ``<root>/blobs/<aa>/<sha256>``. User supplied filenames are never used
as paths, so path traversal is impossible. Writes go to a temp file first and are moved into
place atomically; a size cap is enforced while streaming so a huge upload can never fill the
disk or memory.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .errors import InvalidFile

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK = 1024 * 256
THUMB_RENDER = "r3"  # r1 = 45 dpi; r2 = 1000 px wide; r3 = cache key also covers the installed fonts (see thumbs.render_tag)


def _fsync_dir(path: Path) -> None:
    """Persist a rename (best effort: not every platform can open a directory)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


@dataclass
class StagedBlob:
    """A fully-written, hashed temp file that has not been adopted into the store yet."""

    path: Path
    sha256: str
    size: int
    _done: bool = field(default=False, repr=False)

    def discard(self) -> None:
        """Delete the temp file (a no-op once adopted or already discarded)."""
        if not self._done:
            self._done = True
            self.path.unlink(missing_ok=True)


class BlobStore:
    def __init__(self, root: Path, max_bytes: int) -> None:
        self.root = Path(root)
        self.max_bytes = max_bytes
        self._blobs = self.root / "blobs"
        self._tmp = self.root / "tmp"
        self._extracted = self.root / "extracted"
        self._thumbs = self.root / "thumbs"
        self.thumb_tag = THUMB_RENDER  # bootstrap sets a tag that also reflects the installed fonts
        for d in (self._blobs, self._tmp, self._extracted, self._thumbs):
            d.mkdir(parents=True, exist_ok=True)

    # -- paths -------------------------------------------------------------------------
    @staticmethod
    def _check_sha(sha: str) -> str:
        if not isinstance(sha, str) or not _SHA_RE.match(sha):
            raise ValueError("invalid sha256")
        return sha

    def blob_path(self, sha: str) -> Path:
        self._check_sha(sha)
        return self._blobs / sha[:2] / sha

    def extracted_path(self, sha: str) -> Path:
        self._check_sha(sha)
        return self._extracted / f"{sha}.json"

    def thumbs_dir(self, sha: str) -> Path:
        # THUMB_RENDER changes whenever thumbnail rendering improves, so older (blurrier) cached images are not reused
        self._check_sha(sha)
        return self._thumbs / self.thumb_tag / sha

    def tmp_dir(self) -> Path:
        return self._tmp

    def make_workdir(self) -> Path:
        """A fresh private scratch directory (caller must remove it)."""
        return Path(tempfile.mkdtemp(prefix="work-", dir=self._tmp))

    # -- staging ----------------------------------------------------------------------
    def stage(self, chunks: Iterable[bytes]) -> StagedBlob:
        """Stream ``chunks`` to a temp file, hashing and enforcing the size cap."""
        fd, name = tempfile.mkstemp(prefix="up-", dir=self._tmp)
        path = Path(name)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                for chunk in chunks:
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise InvalidFile(f"The file is too large (limit {self.max_bytes // (1024 * 1024)} MB).")
                    digest.update(chunk)
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())  # the bytes are on disk before a version row can point at them
            if size == 0:
                raise InvalidFile("The file is empty.")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return StagedBlob(path=path, sha256=digest.hexdigest(), size=size)

    def stage_file(self, src: Path) -> StagedBlob:
        """Stage an existing local file (used by tests and tooling)."""

        def _read() -> Iterable[bytes]:
            with open(src, "rb") as fh:
                while chunk := fh.read(_CHUNK):
                    yield chunk

        return self.stage(_read())

    def adopt(self, staged: StagedBlob) -> Path:
        """Move a staged file into the store (idempotent for identical content)."""
        dest = self.blob_path(staged.sha256)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            staged.discard()
            return dest
        os.replace(staged.path, dest)
        staged._done = True
        _fsync_dir(dest.parent)
        return dest

    def write_extracted(self, sha: str, text: str) -> None:
        """Atomically cache the extracted-text JSON for a blob."""
        dest = self.extracted_path(sha)
        fd, name = tempfile.mkstemp(prefix="ex-", dir=self._tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(name, dest)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise

    def read_extracted(self, sha: str) -> str | None:
        try:
            return self.extracted_path(sha).read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            return None

    def has_blob(self, sha: str) -> bool:
        return self.blob_path(sha).is_file()

    # -- cleanup ----------------------------------------------------------------------
    def purge_tmp(self) -> int:
        """Remove leftovers from a previous crash. Call once at startup."""
        removed = 0
        for entry in self._tmp.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        return removed
