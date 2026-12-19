from __future__ import annotations

import hashlib
import os

import pytest

from hwbot.errors import InvalidFile
from hwbot.storage import BlobStore


def test_stage_and_adopt(blobs):
    staged = blobs.stage([b"hello ", b"world"])
    assert staged.sha256 == hashlib.sha256(b"hello world").hexdigest()
    assert staged.size == 11 and staged.path.exists()
    dest = blobs.adopt(staged)
    assert dest.read_bytes() == b"hello world"
    assert not staged.path.exists()
    assert blobs.has_blob(staged.sha256)
    staged.discard()  # no-op after adoption


def test_adopt_is_idempotent_for_same_content(blobs):
    a, b = blobs.stage([b"same"]), blobs.stage([b"same"])
    first = blobs.adopt(a)
    second = blobs.adopt(b)
    assert first == second
    assert not b.path.exists()  # duplicate temp removed


def test_size_cap_enforced_while_streaming(blobs):
    def chunks():
        yield b"x" * (blobs.max_bytes - 10)
        yield b"y" * 100
        raise AssertionError("must stop reading after the cap is hit")

    with pytest.raises(InvalidFile, match="too large"):
        blobs.stage(chunks())
    assert list(blobs.tmp_dir().iterdir()) == []  # temp file cleaned up


def test_empty_upload_rejected(blobs):
    with pytest.raises(InvalidFile, match="empty"):
        blobs.stage([])
    assert list(blobs.tmp_dir().iterdir()) == []


def test_error_in_source_cleans_temp(blobs):
    def boom():
        yield b"abc"
        raise RuntimeError("network died")

    with pytest.raises(RuntimeError):
        blobs.stage(boom())
    assert list(blobs.tmp_dir().iterdir()) == []


def test_discard_removes_temp(blobs):
    staged = blobs.stage([b"data"])
    staged.discard()
    assert not staged.path.exists()
    staged.discard()  # idempotent


def test_stage_file(blobs, tmp_path):
    src = tmp_path / "f.bin"
    src.write_bytes(b"abc" * 1000)
    assert blobs.stage_file(src).size == 3000


@pytest.mark.parametrize("bad", ["", "abc", "../" * 20, "g" * 64, "A" * 64, None, "a" * 63])
def test_sha_is_validated_so_paths_cannot_escape(blobs, bad):
    for fn in (blobs.blob_path, blobs.extracted_path, blobs.thumbs_dir):
        with pytest.raises(ValueError):
            fn(bad)  # type: ignore[arg-type]


def test_extracted_cache_roundtrip(blobs):
    sha = "a" * 64
    assert blobs.read_extracted(sha) is None
    # CJK/Unicode regression: non-ASCII text survives the cache file round trip
    blobs.write_extracted(sha, "{\"x\": \"中文\"}")
    assert blobs.read_extracted(sha) == "{\"x\": \"中文\"}"
    blobs.write_extracted(sha, "{}")  # overwrite
    assert blobs.read_extracted(sha) == "{}"


def test_read_extracted_handles_garbage_bytes(blobs):
    sha = "b" * 64
    blobs.extracted_path(sha).write_bytes(b"\xff\xfe\x00bad")
    assert blobs.read_extracted(sha) is None


def test_write_extracted_cleans_temp_on_failure(blobs, monkeypatch):
    def fail(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        blobs.write_extracted("c" * 64, "x")
    assert list(blobs.tmp_dir().iterdir()) == []


def test_workdir_and_purge(blobs):
    work = blobs.make_workdir()
    (work / "f").write_text("x")
    (blobs.tmp_dir() / "stray").write_text("y")
    assert blobs.purge_tmp() == 2
    assert list(blobs.tmp_dir().iterdir()) == []


def test_store_dirs_created(tmp_path):
    root = tmp_path / "a" / "b"
    BlobStore(root, 10)
    assert (root / "blobs").is_dir() and (root / "thumbs").is_dir()


def test_thumbnail_cache_is_versioned_so_old_low_resolution_images_are_not_reused(tmp_path):
    from hwbot.storage import THUMB_RENDER

    blobs = BlobStore(tmp_path / "b", 1024)
    assert blobs.thumbs_dir("a" * 64).parent.name == THUMB_RENDER == blobs.thumb_tag
