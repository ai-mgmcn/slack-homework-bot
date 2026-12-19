from __future__ import annotations

import os

import pytest

from hwbot.errors import ToolError
from hwbot.thumbs import ThumbnailCache

SHA = "d" * 64


class FakeSoffice:
    def __init__(self):
        self.calls = 0

    def convert(self, src, ext, out_dir):
        self.calls += 1
        pdf = out_dir / "deck.pdf"
        pdf.write_bytes(b"%PDF fake")
        return pdf


class FakePdftoppm:
    def __init__(self, n=2, size=10):
        self.n, self.size = n, size

    def render(self, pdf, out_dir, width_px=1000, max_pages=200):
        files = []
        for i in range(1, self.n + 1):
            f = out_dir / f"page-{i}.png"
            f.write_bytes(b"x" * self.size)
            files.append(f)
        return files


@pytest.fixture
def stored(blobs, tmp_path):
    from factory import make_pptx

    staged = blobs.stage_file(make_pptx(tmp_path / "deck.pptx", [{"title": "a"}, {"title": "b"}]))
    blobs.adopt(staged)
    return staged.sha256


def test_generates_then_serves_from_cache(blobs, stored):
    so = FakeSoffice()
    cache = ThumbnailCache(blobs, so, FakePdftoppm(2))
    first = cache.get(stored, "pptx", 2)
    assert sorted(first) == [1, 2] and so.calls == 1
    again = cache.get(stored, "pptx", 2)
    assert again == first and so.calls == 1  # no second conversion
    assert list(blobs.tmp_dir().iterdir()) == []


def test_page_count_mismatch_is_refused(blobs, stored):
    cache = ThumbnailCache(blobs, FakeSoffice(), FakePdftoppm(2))
    with pytest.raises(ToolError, match="does not match the slide count"):
        cache.get(stored, "pptx", 3)
    assert not blobs.thumbs_dir(stored).exists()
    assert list(blobs.tmp_dir().iterdir()) == []


def test_oversized_thumbnail_is_refused(blobs, stored, monkeypatch):
    monkeypatch.setattr("hwbot.thumbs.MAX_THUMB_BYTES", 5)
    with pytest.raises(ToolError, match="unusually large"):
        ThumbnailCache(blobs, FakeSoffice(), FakePdftoppm(1, size=50)).get(stored, "pptx", 1)


def test_lost_race_is_tolerated(blobs, stored, monkeypatch):
    def fail(*a, **k):
        raise OSError("target exists")

    monkeypatch.setattr(os, "replace", fail)
    assert ThumbnailCache(blobs, FakeSoffice(), FakePdftoppm(1)).get(stored, "pptx", 1) == {}


def test_ignores_non_numeric_files_in_cache(blobs, stored):
    d = blobs.thumbs_dir(stored)
    d.mkdir(parents=True)
    (d / "1.png").write_bytes(b"a")
    (d / "notes.png").write_bytes(b"b")
    assert ThumbnailCache(blobs, FakeSoffice(), FakePdftoppm()).get(stored, "pptx", 1) == {1: b"a"}


def test_pptx_thumbnails_use_a_link_stripped_copy(blobs, tmp_path):
    from factory import make_pptx

    seen = {}

    class Spy(FakeSoffice):
        def convert(self, src, ext, out_dir):
            import zipfile as z

            with z.ZipFile(src) as zf:
                seen["rels"] = b"".join(zf.read(n) for n in zf.namelist() if n.endswith(".rels"))
            return super().convert(src, ext, out_dir)

    deck = make_pptx(tmp_path / "d.pptx", [{"title": "t"}])
    staged = blobs.stage_file(deck)
    blobs.adopt(staged)
    ThumbnailCache(blobs, Spy(), FakePdftoppm(1)).get(staged.sha256, "pptx", 1)
    assert b'TargetMode="External"' not in seen["rels"]


def test_legacy_ppt_is_passed_through_unmodified(blobs):
    staged = blobs.stage([b"\xd0\xcf\x11\xe0 legacy bytes"])
    blobs.adopt(staged)
    got = {}

    class Spy(FakeSoffice):
        def convert(self, src, ext, out_dir):
            got["bytes"] = src.read_bytes()
            return super().convert(src, ext, out_dir)

    ThumbnailCache(blobs, Spy(), FakePdftoppm(1)).get(staged.sha256, "ppt", 1)
    assert got["bytes"].startswith(b"\xd0\xcf\x11\xe0")


def test_corrupt_stored_deck_is_a_user_error(blobs):
    from hwbot.errors import InvalidFile

    staged = blobs.stage([b"not a zip at all"])
    blobs.adopt(staged)
    with pytest.raises(InvalidFile, match="corrupted"):
        ThumbnailCache(blobs, FakeSoffice(), FakePdftoppm(1)).get(staged.sha256, "pptx", 1)
    assert list(blobs.tmp_dir().iterdir()) == []


class TestRenderTag:
    """The thumbnail cache key follows the installed fonts, so a rebuilt image never serves stale thumbnails."""

    def fake_fc_list(self, monkeypatch, families):
        import subprocess
        from types import SimpleNamespace

        monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="\n".join(families)))

    def test_same_fonts_same_tag_and_order_does_not_matter(self, monkeypatch, tmp_path):
        from hwbot.storage import THUMB_RENDER
        from hwbot.thumbs import render_tag

        conf = tmp_path / "local.conf"
        conf.write_text("<fontconfig/>")
        self.fake_fc_list(monkeypatch, ["Carlito", "Liberation Sans"])
        first = render_tag(conf)
        self.fake_fc_list(monkeypatch, ["Liberation Sans", "Carlito", "Carlito"])
        assert render_tag(conf) == first and first.startswith(THUMB_RENDER + "-")

    def test_a_new_font_or_a_changed_substitution_file_changes_the_tag(self, monkeypatch, tmp_path):
        from hwbot.thumbs import render_tag

        conf = tmp_path / "local.conf"
        conf.write_text("<fontconfig/>")
        self.fake_fc_list(monkeypatch, ["Carlito"])
        base = render_tag(conf)
        self.fake_fc_list(monkeypatch, ["Carlito", "Noto Sans CJK JP"])
        with_font = render_tag(conf)
        conf.write_text("<fontconfig><alias/></fontconfig>")
        with_conf = render_tag(conf)
        assert len({base, with_font, with_conf}) == 3

    def test_missing_fontconfig_tools_still_give_a_usable_tag(self, monkeypatch, tmp_path):
        import subprocess

        from hwbot.storage import THUMB_RENDER
        from hwbot.thumbs import render_tag

        def boom(*a, **k):
            raise FileNotFoundError("fc-list")

        monkeypatch.setattr(subprocess, "run", boom)
        assert render_tag(tmp_path / "missing.conf").startswith(THUMB_RENDER + "-")

    def test_bootstrap_uses_the_tag_for_the_thumbnail_folder(self, tmp_path):
        from hwbot.bootstrap import build_service
        from hwbot.config import load_config

        cfg = load_config({"HW_DATA_DIR": str(tmp_path / "d")}, require_tokens=False)
        _, blobs = build_service(cfg)
        assert blobs.thumbs_dir("a" * 64).parent.name.startswith("r3-")
