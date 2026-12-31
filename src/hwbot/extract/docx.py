"""Word (.docx) text extraction.

The body is walked in document order. Track-changes are *accepted* (inserted text is kept,
deleted text is dropped) so the diff reflects what the student actually sees. Images are
represented by a short content hash token so replacing a picture shows up as a change.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from docx import Document as open_docx
from ..errors import InvalidFile
from .model import Block, Budget, ExtractedDoc, Unit, normalize_ws

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
V = "urn:schemas-microsoft-com:vml"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _w(tag: str) -> str:
    return f"{{{W}}}{tag}"


_SKIP = {_w("del"), _w("moveFrom"), _w("instrText"), _w("delText"), _w("pPr"), _w("rPr"), _w("tblPr"), _w("trPr")}
_P, _TBL, _TR, _TC, _SDT, _SDT_CONTENT = _w("p"), _w("tbl"), _w("tr"), _w("tc"), _w("sdt"), _w("sdtContent")
_T, _TAB, _BR, _CR, _NBH = _w("t"), _w("tab"), _w("br"), _w("cr"), _w("noBreakHyphen")
_BLIP, _IMAGEDATA = f"{{{A}}}blip", f"{{{V}}}imagedata"
_EMBED, _RID = f"{{{R}}}embed", f"{{{R}}}id"
_ALT, _CHOICE = f"{{{MC}}}AlternateContent", f"{{{MC}}}Choice"
_MAX_DEPTH = 60


class _Ctx:
    def __init__(self, related_parts: Any, budget: Budget) -> None:
        self.related = related_parts
        self.budget = budget

    def image_token(self, rid: str | None) -> str:
        if rid:
            try:
                blob = self.related[rid].blob
                return f"[image {hashlib.sha1(blob, usedforsecurity=False).hexdigest()[:8]}]"
            except (KeyError, AttributeError, TypeError):
                pass
        return "[image]"


def _collect(el: Any, out: list[str], ctx: _Ctx, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        return
    for child in el:
        tag = child.tag
        if not isinstance(tag, str) or tag in _SKIP:
            continue  # comments / processing instructions / deleted text
        if tag == _T:
            out.append(child.text or "")
        elif tag == _TAB:
            out.append(" ")
        elif tag in (_BR, _CR):
            out.append(" ")
        elif tag == _NBH:
            out.append("-")
        elif tag == _BLIP:
            out.append(" " + ctx.image_token(child.get(_EMBED)) + " ")
        elif tag == _IMAGEDATA:
            out.append(" " + ctx.image_token(child.get(_RID)) + " ")
        elif tag == _ALT:
            choice = next((c for c in child if c.tag == _CHOICE), None)
            if choice is not None:  # the Fallback duplicates the same content
                _collect(choice, out, ctx, depth + 1)
        else:
            _collect(child, out, ctx, depth + 1)


def _paragraph_text(p: Any, ctx: _Ctx) -> str:
    parts: list[str] = []
    _collect(p, parts, ctx)
    return normalize_ws("".join(parts))


def _paragraph_kind(p: Any) -> str:
    ppr = p.find(_w("pPr"))
    if ppr is None:
        return "para"
    style = ppr.find(_w("pStyle"))
    sid = (style.get(_w("val")) if style is not None else "") or ""
    low = sid.lower().replace(" ", "")
    # "\u6807\u9898" is the heading style id used by Chinese-localised Word.
    if low.startswith(("heading", "title", "\u6807\u9898")) or low in ("subtitle",):
        return "heading"
    if ppr.find(_w("numPr")) is not None or low.startswith(("list", "listparagraph")):
        return "list"
    return "para"


def _walk_table(tbl: Any, blocks: list[Block], ctx: _Ctx, depth: int) -> None:
    if depth > _MAX_DEPTH:
        return
    for row in tbl.findall(_TR):
        cells = []
        nested: list[Any] = []
        for cell in row.findall(_TC):
            cell_parts: list[str] = []
            for el in cell:
                if el.tag == _P:
                    t = _paragraph_text(el, ctx)
                    if t:
                        cell_parts.append(t)
                elif el.tag == _TBL:
                    nested.append(el)
                elif el.tag == _SDT:
                    content = el.find(_SDT_CONTENT)
                    if content is not None:
                        for sub in content:
                            if sub.tag == _P:
                                t = _paragraph_text(sub, ctx)
                                if t:
                                    cell_parts.append(t)
                            elif sub.tag == _TBL:
                                nested.append(sub)
            cells.append(" / ".join(cell_parts))
        line = " │ ".join(cells)
        if line.replace("│", "").replace("/", "").strip():
            ctx.budget.add(line)
            blocks.append(Block("table_row", line))
        # Emit nested tables after their enclosing row without duplicating text.
        for sub_tbl in nested:
            _walk_table(sub_tbl, blocks, ctx, depth + 1)


def _walk_body(parent: Any, blocks: list[Block], ctx: _Ctx, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        return
    for child in parent:
        tag = child.tag
        if tag == _P:
            text = _paragraph_text(child, ctx)
            if text:
                ctx.budget.add(text)
                blocks.append(Block(_paragraph_kind(child), text))
        elif tag == _TBL:
            _walk_table(child, blocks, ctx, depth + 1)
        elif tag == _SDT:
            content = child.find(_SDT_CONTENT)
            if content is not None:
                _walk_body(content, blocks, ctx, depth + 1)


def extract_docx(path: Path) -> ExtractedDoc:
    """Extract an .docx into a single-unit :class:`ExtractedDoc`."""
    try:
        document = open_docx(str(path))
        body = document.element.body
        ctx = _Ctx(document.part.related_parts, Budget())
        blocks: list[Block] = []
        _walk_body(body, blocks, ctx)
    except InvalidFile:
        raise
    except Exception as exc:  # python-docx/lxml raise assorted types for malformed packages
        raise InvalidFile("This Word file could not be read; it may be corrupted.") from exc
    return ExtractedDoc("word", (Unit(1, "", tuple(blocks)),))
