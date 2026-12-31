from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree

from conftest import needs_soffice
from factory import make_docx, make_pptx, png_bytes
from hwbot.errors import InvalidFile, ToolError, UserError
from hwbot.extract import ExtractedDoc, extract_file, validate_extension
from hwbot.extract import docx as docx_mod
from hwbot.extract import pptx as pptx_mod
from hwbot.extract import ziputil
from hwbot.extract.model import MAX_BLOCKS, Block, Budget, Unit, normalize_ws
from hwbot.tools import Soffice


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


@pytest.fixture
def no_soffice(tmp_path):
    return Soffice(None, 5, tmp_path)


def texts(doc: ExtractedDoc) -> list[str]:
    return [b.text for u in doc.units for b in u.blocks]


# --------------------------------------------------------------------------- model
class TestModel:
    def test_json_roundtrip(self):
        # CJK/Unicode regression: non-ASCII text survives the JSON cache round trip
        doc = ExtractedDoc("ppt", (Unit(1, "标题", (Block("heading", "标题"), Block("para", "Body \"quoted\""))),))
        assert ExtractedDoc.from_json(doc.to_json()) == doc

    @pytest.mark.parametrize("raw", [
        "not json", "{}", "[]", '{"v": 2, "kind": "word", "units": []}', '{"v": 1, "kind": "pdf", "units": []}',
        '{"v": 1, "kind": "word", "units": [{"i": 1, "t": "", "b": [["bogus", "x"]]}]}',
        '{"v": 1, "kind": "word", "units": [{"i": 1, "t": "", "b": [["para", 5]]}]}',
        '{"v": 1, "kind": "word", "units": [{"i": "1", "t": "", "b": []}]}',
        '{"v": 1, "kind": "word", "units": [{"i": 1, "t": "", "b": [["para"]]}]}',
        '{"v": 1, "kind": "word", "units": [5]}',
    ])
    def test_from_json_rejects_garbage(self, raw):
        with pytest.raises(ValueError):
            ExtractedDoc.from_json(raw)

    def test_budget_limits(self):
        b = Budget()
        for _ in range(MAX_BLOCKS):
            b.add("x")
        with pytest.raises(InvalidFile):
            b.add("x")
        with pytest.raises(InvalidFile):
            Budget().add("x" * 5_000_000)

    def test_normalize_and_props(self):
        assert normalize_ws(" a\t b\x0bc\n ") == "a b c"
        doc = ExtractedDoc("word", (Unit(1, "", (Block("para", "a"), Block("para", "b"))),))
        assert doc.block_count == 2 and doc.units[0].signature == "a\nb"


# --------------------------------------------------------------------------- zip checks
class TestZipUtil:
    def test_sniff(self, tmp_path):
        z = tmp_path / "a"
        z.write_bytes(b"PK\x03\x04rest")
        assert ziputil.sniff(z) == "zip"
        o = tmp_path / "b"
        o.write_bytes(ziputil.OLE_MAGIC + b"xx")
        assert ziputil.sniff(o) == "ole"
        for payload in (b"<html>", b"%PDF-1.4", b"", b"MZ\x90"):
            bad = tmp_path / "c"
            bad.write_bytes(payload)
            with pytest.raises(InvalidFile):
                ziputil.sniff(bad)

    def test_corrupt_zip(self, tmp_path):
        f = tmp_path / "x.docx"
        f.write_bytes(b"PK\x03\x04" + b"garbage" * 20)
        with pytest.raises(InvalidFile, match="corrupted"):
            ziputil.check_zip(f)

    def test_too_many_entries(self, tmp_path, monkeypatch):
        f = tmp_path / "many.zip"
        with zipfile.ZipFile(f, "w") as zf:
            for i in range(5):
                zf.writestr(f"f{i}", "x")
        monkeypatch.setattr(ziputil, "MAX_ENTRIES", 3)
        with pytest.raises(InvalidFile, match="too many internal entries"):
            ziputil.check_zip(f)

    def test_zip_bomb_ratio(self, tmp_path):
        f = tmp_path / "bomb.zip"
        with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("zeros", b"\0" * 20_000_000)
        assert f.stat().st_size < 100_000
        with pytest.raises(InvalidFile, match="compression ratio"):
            ziputil.check_zip(f)

    def test_total_size_limit(self, tmp_path, monkeypatch):
        f = tmp_path / "big.zip"
        with zipfile.ZipFile(f, "w") as zf:
            zf.writestr("a", b"x" * 1000)
            zf.writestr("b", b"y" * 1000)
        monkeypatch.setattr(ziputil, "MAX_TOTAL_UNCOMPRESSED", 1500)
        with pytest.raises(InvalidFile, match="too large once uncompressed"):
            ziputil.check_zip(f)

    def test_encrypted_member_is_reported_not_crash(self, tmp_path, monkeypatch):
        f = tmp_path / "ok.zip"
        with zipfile.ZipFile(f, "w") as zf:
            zf.writestr("a", "x")

        def boom(*a, **k):
            raise NotImplementedError("compression type 99")

        monkeypatch.setattr(ziputil.zipfile, "ZipFile", boom)
        with pytest.raises(InvalidFile, match="cannot be read"):
            ziputil.check_zip(f)

    def test_detect_kind(self):
        assert ziputil.detect_ooxml_kind(frozenset({"word/document.xml"})) == "word"
        assert ziputil.detect_ooxml_kind(frozenset({"ppt/presentation.xml"})) == "ppt"
        with pytest.raises(InvalidFile):
            ziputil.detect_ooxml_kind(frozenset({"xl/workbook.xml"}))


# --------------------------------------------------------------------------- docx
class TestDocx:
    def test_basic_structure_and_kinds(self, tmp_path):
        p = make_docx(tmp_path / "a.docx", [("h1", "Chapter one"), ("p", "Body  text\tone"), ("li", "Key point"), ("p", "")],
                      table=[["Name", "Score"], ["", ""], ["Alice", "90"]])
        doc = docx_mod.extract_docx(p)
        blocks = doc.units[0].blocks
        assert doc.kind == "word" and len(doc.units) == 1
        assert [(b.kind, b.text) for b in blocks] == [
            ("heading", "Chapter one"), ("para", "Body text one"), ("list", "Key point"),
            ("table_row", "Name │ Score"), ("table_row", "Alice │ 90"),
        ]

    def test_images_become_hash_tokens(self, tmp_path):
        a = docx_mod.extract_docx(make_docx(tmp_path / "a.docx", [("p", "x")], image=png_bytes((1, 2, 3))))
        b = docx_mod.extract_docx(make_docx(tmp_path / "b.docx", [("p", "x")], image=png_bytes((9, 9, 9))))
        ta, tb = texts(a)[-1], texts(b)[-1]
        assert ta.startswith("[image ") and tb.startswith("[image ") and ta != tb

    def test_track_changes_are_accepted(self, tmp_path):
        p = make_docx(tmp_path / "t.docx", [("p", "Before")])
        d = Document(str(p))
        para = d.paragraphs[0]._p
        ins = OxmlElement("w:ins")
        run = OxmlElement("w:r")
        t = OxmlElement("w:t")
        t.text = "inserted text"
        run.append(t)
        ins.append(run)
        para.append(ins)
        dele = OxmlElement("w:del")
        drun = OxmlElement("w:r")
        dt = OxmlElement("w:delText")
        dt.text = "deleted text"
        drun.append(dt)
        dele.append(drun)
        para.append(dele)
        moved = OxmlElement("w:moveFrom")
        mrun = OxmlElement("w:r")
        mt = OxmlElement("w:t")
        mt.text = "moved away text"
        mrun.append(mt)
        moved.append(mrun)
        para.append(moved)
        d.save(str(p))
        assert texts(docx_mod.extract_docx(p)) == ["Beforeinserted text"]

    def test_alternate_content_not_duplicated_and_misc_tags(self, tmp_path):
        p = make_docx(tmp_path / "m.docx", [("p", "base")])
        d = Document(str(p))
        para = d.paragraphs[0]._p
        mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"
        alt = etree.SubElement(para, f"{{{mc}}}AlternateContent")
        choice = etree.SubElement(alt, f"{{{mc}}}Choice")
        fallback = etree.SubElement(alt, f"{{{mc}}}Fallback")
        for parent, txt in ((choice, "X"), (fallback, "Y")):
            r = etree.SubElement(parent, qn("w:r"))
            etree.SubElement(r, qn("w:t")).text = txt
        empty_alt = etree.SubElement(para, f"{{{mc}}}AlternateContent")
        etree.SubElement(empty_alt, f"{{{mc}}}Fallback")
        r = etree.SubElement(para, qn("w:r"))
        etree.SubElement(r, qn("w:noBreakHyphen"))
        etree.SubElement(r, qn("w:cr"))
        etree.SubElement(r, qn("w:instrText")).text = "PAGE"
        para.append(etree.Comment("note"))
        etree.SubElement(r, f"{{{docx_mod.V}}}imagedata").set(f"{{{docx_mod.R}}}id", "rIdMissing")
        d.save(str(p))
        assert texts(docx_mod.extract_docx(p)) == ["baseX- [image]"]

    def test_content_controls_and_nested_tables(self, tmp_path):
        p = make_docx(tmp_path / "s.docx", [("p", "head")])
        d = Document(str(p))
        body = d.element.body
        sdt = OxmlElement("w:sdt")
        content = OxmlElement("w:sdtContent")
        para = OxmlElement("w:p")
        r = OxmlElement("w:r")
        t = OxmlElement("w:t")
        t.text = "text inside a content control"
        r.append(t)
        para.append(r)
        content.append(para)
        sdt.append(content)
        body.insert(1, sdt)
        empty_sdt = OxmlElement("w:sdt")
        body.insert(2, empty_sdt)
        d.save(str(p))
        assert texts(docx_mod.extract_docx(p)) == ["head", "text inside a content control"]



    def test_nested_table_is_not_duplicated(self, tmp_path):
        p = make_docx(tmp_path / "nested.docx", [("p", "intro")])
        d = Document(str(p))
        outer = d.add_table(rows=1, cols=1)
        cell = outer.cell(0, 0)
        cell.text = "outer cell"
        inner = cell.add_table(rows=1, cols=1)
        inner.cell(0, 0).text = "inner cell"
        d.save(str(p))
        out = texts(docx_mod.extract_docx(p))
        assert out == ["intro", "outer cell", "inner cell"]

    def test_title_style_and_localized_heading(self, tmp_path):
        p = make_docx(tmp_path / "h.docx", [("p", "a"), ("p", "b")])
        d = Document(str(p))
        for para, sid in zip(d.paragraphs, ("Title", "\u6807\u9898" "1")):  # CJK/Unicode regression: Chinese-localised heading style id
            ppr = para._p.get_or_add_pPr()
            style = OxmlElement("w:pStyle")
            style.set(qn("w:val"), sid)
            ppr.append(style)
        d.save(str(p))
        assert [b.kind for b in docx_mod.extract_docx(p).units[0].blocks] == ["heading", "heading"]

    def test_empty_document(self, tmp_path):
        doc = docx_mod.extract_docx(make_docx(tmp_path / "e.docx", []))
        assert doc.units[0].blocks == ()

    def test_depth_guard(self, tmp_path, monkeypatch):
        p = make_docx(tmp_path / "d.docx", [("p", "x")])
        d = Document(str(p))
        node = d.paragraphs[0]._p
        for _ in range(5):
            node = etree.SubElement(node, qn("w:smartTag"))
        etree.SubElement(node, qn("w:r"))
        d.save(str(p))
        monkeypatch.setattr(docx_mod, "_MAX_DEPTH", 2)
        assert texts(docx_mod.extract_docx(p)) == ["x"]
        sdt_chain = Document(str(p))
        outer = sdt_chain.element.body
        for _ in range(4):
            sdt = etree.SubElement(outer, qn("w:sdt"))
            outer = etree.SubElement(sdt, qn("w:sdtContent"))
        sdt_chain.save(str(p))
        assert texts(docx_mod.extract_docx(p)) == ["x"]

    def test_not_a_docx_raises_invalidfile(self, tmp_path):
        p = tmp_path / "fake.docx"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("word/document.xml", "<broken")
        with pytest.raises(InvalidFile, match="Word"):
            docx_mod.extract_docx(p)

    def test_budget_exceeded_surfaces_as_invalid(self, tmp_path, monkeypatch):
        p = make_docx(tmp_path / "big.docx", [("p", f"para {i}") for i in range(6)])
        monkeypatch.setattr("hwbot.extract.model.MAX_BLOCKS", 3)
        with pytest.raises(InvalidFile, match="too much content"):
            docx_mod.extract_docx(p)

    def test_image_token_failure_modes(self):
        ctx = docx_mod._Ctx({}, Budget())
        assert ctx.image_token(None) == "[image]"
        assert ctx.image_token("rId9") == "[image]"
        ctx2 = docx_mod._Ctx(None, Budget())
        assert ctx2.image_token("rId1") == "[image]"


# --------------------------------------------------------------------------- pptx
class TestPptx:
    def test_slides_text_notes_tables_images(self, tmp_path):
        p = make_pptx(tmp_path / "a.pptx", [
            {"title": "Cover", "body": ["Subtitle one", "Second line"], "notes": "Speaker  notes"},
            {"title": "Data", "table": [["Col A", "Col B"], ["1", "2"], ["", ""]], "image": png_bytes()},
        ])
        doc = pptx_mod.extract_pptx(p)
        assert doc.kind == "ppt" and [u.title for u in doc.units] == ["Cover", "Data"]
        s1 = [(b.kind, b.text) for b in doc.units[0].blocks]
        assert s1 == [("heading", "Cover"), ("para", "Subtitle one"), ("para", "Second line"), ("note", "Speaker notes")]
        s2 = [(b.kind, b.text) for b in doc.units[1].blocks]
        assert s2[0] == ("heading", "Data") and ("table_row", "Col A │ Col B") in s2 and ("table_row", "1 │ 2") in s2
        assert any(k == "image" and t.startswith("[image ") for k, t in s2)
        assert len([1 for k, _ in s2 if k == "table_row"]) == 2  # blank row dropped

    def test_chart_and_group(self, tmp_path):
        p = make_pptx(tmp_path / "c.pptx", [{
            "title": "Chart slide", "group": "Grouped text",
            "chart": {"title": "Sales", "categories": ["Q1", "Q2"], "series": "Product A", "values": [1.0, 2.5]},
        }])
        blocks = pptx_mod.extract_pptx(p).units[0].blocks
        chart = next(b for b in blocks if b.kind == "chart")
        assert "Sales" in chart.text and "Q1" in chart.text and "Product A" in chart.text and "Categories:" in chart.text and "2.5" in chart.text
        assert any(b.text == "Grouped text" for b in blocks)

    def test_title_fallback_and_empty_deck(self, tmp_path):
        p = make_pptx(tmp_path / "t.pptx", [{"title": "", "body": ["only body"]}])
        assert pptx_mod.extract_pptx(p).units[0].title == ""
        assert pptx_mod.extract_pptx(make_pptx(tmp_path / "e.pptx", [])).units == ()

    def test_smartart_text_parser(self):
        xml = (
            '<d:dataModel xmlns:d="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:t>Step  one</a:t><a:t> </a:t>'
            "<a:t>Step two</a:t></d:dataModel>"
        ).encode()
        assert pptx_mod.smartart_text(xml) == ["Step one", "Step two"]
        assert pptx_mod.smartart_text(b"<broken") == []

    def test_smartart_text_rejects_xxe(self):
        xml = (b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
               b'<d xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:t>&x;</a:t></d>')
        assert "root:" not in " ".join(pptx_mod.smartart_text(xml))

    def test_smartart_block(self):
        class El:
            def __init__(self, rel):
                self.rel = rel

            def xpath(self, *a, **k):
                return [self.rel] if self.rel is not None else []

        class Rel:
            def get(self, key):
                return "rId1"

        class Shape:
            def __init__(self, rel):
                self._element = El(rel)

        class Part:
            def __init__(self, blob):
                self.related_parts = {"rId1": type("P", (), {"blob": blob})()}

        out, budget = [], Budget()
        assert pptx_mod._smartart_block(Shape(None), Part(b""), out, budget) is False
        blob = '<d xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:t>Node</a:t></d>'.encode()
        assert pptx_mod._smartart_block(Shape(Rel()), Part(blob), out, budget) is True
        assert out[-1] == Block("smartart", "[SmartArt] Node")
        assert pptx_mod._smartart_block(Shape(Rel()), Part(b"<bad"), out, budget) is True
        assert out[-1] == Block("smartart", "[SmartArt]")
        bad_part = type("P", (), {"related_parts": {}})()
        assert pptx_mod._smartart_block(Shape(Rel()), bad_part, out, budget) is True

    def test_odd_shape_does_not_sink_the_deck(self, tmp_path, monkeypatch):
        p = make_pptx(tmp_path / "o.pptx", [{"title": "t", "body": ["ok"]}])
        original = pptx_mod._text_blocks
        calls = {"n": 0}

        def flaky(shape, out, budget):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("weird shape")
            return original(shape, out, budget)

        monkeypatch.setattr(pptx_mod, "_text_blocks", flaky)
        blocks = pptx_mod.extract_pptx(p).units[0].blocks
        assert Block("unknown", "[unreadable content]") in blocks and Block("para", "ok") in blocks

    def test_shape_type_error_is_tolerated(self):
        class S:
            @property
            def shape_type(self):
                raise NotImplementedError

        assert pptx_mod._shape_type(S()) is None

    def test_group_depth_guard(self):
        pptx_mod._walk_shapes([object()], [], None, Budget(), depth=999)

    def test_slide_title_edge_cases(self):
        class NoTitle:
            class shapes:
                title = None

        assert pptx_mod._slide_title(NoTitle, [Block("heading", "H")]) == "H"
        assert pptx_mod._slide_title(NoTitle, []) == ""

        class Boom:
            @property
            def shapes(self):
                raise RuntimeError

        assert pptx_mod._slide_title(Boom(), [Block("para", "x")]) == ""

    def test_shape_kind_swallows_introspection_errors(self):
        class S:
            is_placeholder = True

            @property
            def placeholder_format(self):
                raise RuntimeError

        assert pptx_mod._shape_kind(S()) == "para"

    def test_too_many_slides_and_corrupt(self, tmp_path, monkeypatch):
        p = make_pptx(tmp_path / "m.pptx", [{"title": str(i)} for i in range(3)])
        monkeypatch.setattr(pptx_mod, "MAX_UNITS", 2)
        with pytest.raises(InvalidFile, match="too many slides"):
            pptx_mod.extract_pptx(p)
        bad = tmp_path / "bad.pptx"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("ppt/presentation.xml", "<nope")
        with pytest.raises(InvalidFile, match="PowerPoint"):
            pptx_mod.extract_pptx(bad)


# --------------------------------------------------------------------------- dispatcher
class TestDispatch:
    def test_validate_extension(self):
        assert validate_extension("A.DOCX") == "docx"
        for bad in ("x.pdf", "x", "x.exe", "x.docm", ""):
            with pytest.raises(InvalidFile):
                validate_extension(bad)

    def test_docx_and_pptx(self, tmp_path, work, no_soffice):
        d = extract_file(make_docx(tmp_path / "a.docx", [("p", "hi")]), "a.docx", no_soffice, work)
        assert d.kind == "word" and texts(d) == ["hi"]
        p = extract_file(make_pptx(tmp_path / "a.pptx", [{"title": "T"}]), "a.pptx", no_soffice, work)
        assert p.kind == "ppt"

    def test_mismatched_extension_rejected(self, tmp_path, work, no_soffice):
        deck = make_pptx(tmp_path / "deck.pptx", [{"title": "T"}])
        with pytest.raises(InvalidFile, match="does not match its content"):
            extract_file(deck, "deck.docx", no_soffice, work)
        word = make_docx(tmp_path / "w.docx", [("p", "x")])
        with pytest.raises(InvalidFile, match="does not match its content"):
            extract_file(word, "w.pptx", no_soffice, work)

    def test_non_office_content_rejected(self, tmp_path, work, no_soffice):
        for name, payload in (("a.docx", b"<html>login</html>"), ("b.pptx", b"%PDF-1.7 ..."), ("c.docx", b"x")):
            f = tmp_path / name
            f.write_bytes(payload)
            with pytest.raises(InvalidFile):
                extract_file(f, name, no_soffice, work)

    def test_generic_zip_rejected(self, tmp_path, work, no_soffice):
        f = tmp_path / "x.docx"
        with zipfile.ZipFile(f, "w") as zf:
            zf.writestr("hello.txt", "hi")
        with pytest.raises(InvalidFile, match="not a Word or PowerPoint document"):
            extract_file(f, "x.docx", no_soffice, work)

    def test_ole_with_modern_extension_rejected(self, tmp_path, work, no_soffice):
        f = tmp_path / "old.docx"
        f.write_bytes(ziputil.OLE_MAGIC + b"\0" * 100)
        with pytest.raises(InvalidFile, match="legacy-format"):
            extract_file(f, "old.docx", no_soffice, work)

    @pytest.mark.parametrize("tail", [
        bytes(100),                                    # magic only, header is all zeros
        bytes(18) + b"\x09\x00\xfe\xff" + bytes(80),   # unknown major version
        bytes(18) + b"\x03\x00\xff\xfe" + bytes(80),   # wrong byte-order mark
        bytes(10),                                     # truncated header
    ])
    def test_legacy_with_invalid_ole_header_is_rejected(self, tmp_path, work, no_soffice, tail):
        """LibreOffice would import such garbage as plain text; it must never get that far."""
        f = tmp_path / "old.doc"
        f.write_bytes(ziputil.OLE_MAGIC + tail)
        with pytest.raises(InvalidFile, match="damaged"):
            extract_file(f, "old.doc", no_soffice, work)

    def test_legacy_without_soffice_gives_clear_error(self, tmp_path, work, no_soffice):
        f = tmp_path / "old.doc"
        f.write_bytes(ziputil.OLE_MAGIC + bytes(18) + b"\x03\x00\xfe\xff" + bytes(100))
        with pytest.raises(ToolError, match="LibreOffice"):
            extract_file(f, "old.doc", no_soffice, work)

    @needs_soffice
    def test_legacy_doc_and_ppt_via_libreoffice(self, tmp_path, work, soffice):
        src = make_docx(tmp_path / "m.docx", [("h1", "Legacy heading"), ("p", "Legacy body")])
        legacy = soffice.convert(src, "doc", tmp_path)
        assert legacy.read_bytes().startswith(ziputil.OLE_MAGIC)
        doc = extract_file(legacy, "legacy.doc", soffice, work)
        assert texts(doc) == ["Legacy heading", "Legacy body"]
        deck = make_pptx(tmp_path / "m.pptx", [{"title": "Legacy slide", "body": ["Content"]}])
        legacy_ppt = soffice.convert(deck, "ppt", tmp_path)
        work2 = tmp_path / "work2"
        work2.mkdir()
        out = extract_file(legacy_ppt, "legacy.ppt", soffice, work2)
        assert out.kind == "ppt" and "Legacy slide" in texts(out)

    @needs_soffice
    def test_legacy_file_that_converts_to_nothing_is_rejected(self, tmp_path, work, soffice):
        """LibreOffice turns some corrupt OLE files into a blank document; that must not become a version."""
        blank = make_docx(tmp_path / "blank.docx", [])
        legacy = soffice.convert(blank, "doc", tmp_path)
        with pytest.raises(InvalidFile, match="No readable content"):
            extract_file(legacy, "blank.doc", soffice, work)

    @needs_soffice
    def test_legacy_family_mismatch(self, tmp_path, work, soffice):
        src = make_docx(tmp_path / "m.docx", [("p", "x")])
        legacy = soffice.convert(src, "doc", tmp_path)
        with pytest.raises(UserError):  # LibreOffice cannot turn a Word file into a deck
            extract_file(legacy, "mislabeled.ppt", soffice, work)


# --------------------------------------------------------------------------- hostile input
class TestExternalLinks:
    def make_with_external(self, tmp_path):
        p = make_pptx(tmp_path / "linked.pptx", [{"title": "t", "body": ["hi"]}])
        out = tmp_path / "linked2.pptx"
        with zipfile.ZipFile(p) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                data = zin.read(info)
                if info.filename == "ppt/slides/_rels/slide1.xml.rels":
                    extra = (b'<Relationship Id="rIdX1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                             b'relationships/image" Target="file:///etc/passwd" TargetMode="External"/>'
                             b'<Relationship Id="rIdX2" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                             b'relationships/hyperlink" Target="https://example.com" TargetMode="External"/>')
                    data = data.replace(b"</Relationships>", extra + b"</Relationships>")
                zout.writestr(info, data)
        return out

    def test_external_links_are_removed_but_hyperlinks_kept(self, tmp_path):
        src = self.make_with_external(tmp_path)
        dst = tmp_path / "clean.pptx"
        assert ziputil.strip_external_links(src, dst) == 1
        with zipfile.ZipFile(dst) as zf:
            rels = zf.read("ppt/slides/_rels/slide1.xml.rels").decode()
        assert "etc/passwd" not in rels and "example.com" in rels
        assert pptx_mod.extract_pptx(dst).units[0].title == "t"  # still a valid deck

    def test_broken_rels_part_is_reported(self, tmp_path):
        bad = tmp_path / "bad.pptx"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("ppt/_rels/presentation.xml.rels", "<oops")
            zf.writestr("some/dir/", "")
        with pytest.raises(InvalidFile, match="corrupted"):
            ziputil.strip_external_links(bad, tmp_path / "out.pptx")


class TestRobustness:
    """No input, however mangled, may escape as anything other than a friendly UserError."""

    def test_truncated_and_corrupted_files_only_raise_user_errors(self, tmp_path, work, no_soffice):
        from hwbot.errors import UserError

        docx = make_docx(tmp_path / "ok.docx", [("h1", "Title"), ("p", "Content " * 50)], image=png_bytes()).read_bytes()
        pptx = make_pptx(tmp_path / "ok.pptx", [{"title": "t", "body": ["x"], "image": png_bytes()}]).read_bytes()
        for name, data in (("f.docx", docx), ("f.pptx", pptx)):
            step = max(1, len(data) // 40)
            for cut in range(0, len(data), step):
                f = tmp_path / name
                f.write_bytes(data[:cut])
                try:
                    extract_file(f, name, no_soffice, work)
                except UserError:
                    pass
            for pos in range(0, len(data), step):
                mangled = bytearray(data)
                for k in range(pos, min(pos + 16, len(mangled))):
                    mangled[k] ^= 0xFF
                f = tmp_path / name
                f.write_bytes(bytes(mangled))
                try:
                    extract_file(f, name, no_soffice, work)
                except UserError:
                    pass

    def test_random_bytes_with_valid_magic(self, tmp_path, work, no_soffice):
        import os

        from hwbot.errors import UserError

        for magic, name in ((b"PK\x03\x04", "r.docx"), (b"PK\x03\x04", "r.pptx"), (ziputil.OLE_MAGIC, "r.doc")):
            f = tmp_path / name
            f.write_bytes(magic + os.urandom(2000))
            with pytest.raises(UserError):
                extract_file(f, name, no_soffice, work)

    def test_xml_bomb_in_document_is_not_expanded(self, tmp_path, work, no_soffice):
        from hwbot.errors import UserError

        p = make_docx(tmp_path / "x.docx", [("p", "ok")])
        bomb = (b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">'
                b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">]>'
                b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r>'
                b"<w:t>&c;</w:t></w:r></w:p></w:body></w:document>")
        out = tmp_path / "bomb.docx"
        with zipfile.ZipFile(p) as zin, zipfile.ZipFile(out, "w") as zout:
            for info in zin.infolist():
                zout.writestr(info, bomb if info.filename == "word/document.xml" else zin.read(info))
        try:
            doc = extract_file(out, "bomb.docx", no_soffice, work)
            assert all(len(t) < 1000 for t in texts(doc))  # entities were not expanded
        except UserError:
            pass
