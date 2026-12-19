"""PowerPoint (.pptx) text extraction, one :class:`Unit` per slide.

Besides plain text frames this reads tables, grouped shapes, speaker notes, chart titles and
series, SmartArt text, and represents pictures by a content-hash token so a swapped image is
visible in the diff.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from ..errors import InvalidFile
from .model import MAX_UNITS, Block, Budget, ExtractedDoc, Unit, normalize_ws

_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MAX_DEPTH = 20
_SAFE_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
_UNPARSEABLE = "[unreadable content]"


def smartart_text(xml: bytes) -> list[str]:
    """All ``a:t`` strings of a SmartArt data part (parsed with a hardened XML parser)."""
    try:
        root = etree.fromstring(xml, _SAFE_PARSER)
    except etree.XMLSyntaxError:
        return []
    return [t for t in (normalize_ws(el.text or "") for el in root.iter(f"{{{_A}}}t")) if t]


def _shape_kind(shape: Any) -> str:
    try:
        if shape.is_placeholder and shape.placeholder_format.type is not None:
            name = str(shape.placeholder_format.type)
            if "TITLE" in name:
                return "heading"
    except Exception:  # noqa: BLE001 - placeholder introspection is best effort
        pass
    return "para"


def _text_blocks(shape: Any, out: list[Block], budget: Budget) -> None:
    kind = _shape_kind(shape)
    for para in shape.text_frame.paragraphs:
        text = normalize_ws(para.text)
        if text:
            budget.add(text)
            out.append(Block(kind, text))


def _table_blocks(shape: Any, out: list[Block], budget: Budget) -> None:
    for row in shape.table.rows:
        cells = [normalize_ws(cell.text_frame.text) if cell.text_frame is not None else "" for cell in row.cells]
        line = " │ ".join(cells)
        if line.replace("│", "").strip():
            budget.add(line)
            out.append(Block("table_row", line))


def _chart_block(shape: Any, out: list[Block], budget: Budget) -> None:
    chart = shape.chart
    pieces: list[str] = []
    if chart.has_title and chart.chart_title.has_text_frame:
        pieces.append(normalize_ws(chart.chart_title.text_frame.text))
    for plot in chart.plots:
        cats = [str(c) for c in plot.categories]
        if cats:
            pieces.append("Categories: " + ", ".join(cats[:30]))
        for series in plot.series:
            vals = ", ".join(str(v) for v in list(series.values)[:30])
            pieces.append(f"{series.name}: {vals}")
    text = "[chart] " + "; ".join(p for p in pieces if p)
    budget.add(text)
    out.append(Block("chart", text[:1500]))


def _smartart_block(shape: Any, slide_part: Any, out: list[Block], budget: Budget) -> bool:
    rel_ids = shape._element.xpath(".//dgm:relIds", namespaces={"dgm": _DGM})
    if not rel_ids:
        return False
    rid = rel_ids[0].get(f"{{{_R}}}dm")
    try:
        blob = slide_part.related_parts[rid].blob
        texts = smartart_text(blob)
    except (KeyError, AttributeError):
        texts = []
    text = "[SmartArt] " + " / ".join(texts) if texts else "[SmartArt]"
    budget.add(text)
    out.append(Block("smartart", text[:1500]))
    return True


def _shape_type(shape: Any) -> Any:
    try:
        return shape.shape_type
    except Exception:  # noqa: BLE001 - some placeholders raise NotImplementedError
        return None


def _walk_shapes(shapes: Any, out: list[Block], slide_part: Any, budget: Budget, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        return
    for shape in shapes:
        try:
            stype = _shape_type(shape)
            if stype == MSO_SHAPE_TYPE.GROUP:
                _walk_shapes(shape.shapes, out, slide_part, budget, depth + 1)
                continue
            if getattr(shape, "has_chart", False) and shape.has_chart:
                _chart_block(shape, out, budget)
                continue
            if getattr(shape, "has_table", False) and shape.has_table:
                _table_blocks(shape, out, budget)
                continue
            if stype == MSO_SHAPE_TYPE.PICTURE:
                token = f"[image {shape.image.sha1[:8]}]"
                budget.add(token)
                out.append(Block("image", token))
                continue
            if shape.has_text_frame:
                _text_blocks(shape, out, budget)
                continue
            if _smartart_block(shape, slide_part, out, budget):
                continue
        except InvalidFile:
            raise
        except Exception:  # noqa: BLE001 - one odd shape must not sink the whole deck
            budget.add(_UNPARSEABLE)
            out.append(Block("unknown", _UNPARSEABLE))


def _slide_title(slide: Any, blocks: list[Block]) -> str:
    try:
        title = slide.shapes.title
        if title is not None and title.has_text_frame:
            text = normalize_ws(title.text_frame.text)
            if text:
                return text
    except Exception:  # noqa: BLE001
        pass
    return next((b.text for b in blocks if b.kind == "heading"), "")


def extract_pptx(path: Path) -> ExtractedDoc:
    """Extract a .pptx into one :class:`Unit` per slide."""
    try:
        prs = Presentation(str(path))
        budget = Budget()
        units: list[Unit] = []
        for number, slide in enumerate(prs.slides, start=1):
            if number > MAX_UNITS:
                raise InvalidFile("The presentation has too many slides to process.")
            blocks: list[Block] = []
            _walk_shapes(slide.shapes, blocks, slide.part, budget)
            if slide.has_notes_slide:
                notes = normalize_ws(slide.notes_slide.notes_text_frame.text) if slide.notes_slide.notes_text_frame else ""
                if notes:
                    budget.add(notes)
                    blocks.append(Block("note", notes))
            units.append(Unit(number, _slide_title(slide, blocks), tuple(blocks)))
    except InvalidFile:
        raise
    except Exception as exc:  # python-pptx/lxml raise assorted types for malformed packages
        raise InvalidFile("This PowerPoint file could not be read; it may be corrupted.") from exc
    return ExtractedDoc("ppt", tuple(units))
