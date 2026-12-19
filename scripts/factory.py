"""Builders for small Word/PPT fixtures (used by tests and the demo script)."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Sequence

from docx import Document as NewDocx
from docx.shared import Inches
from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches as PInches


def png_bytes(color: tuple[int, int, int] = (200, 30, 30), size: tuple[int, int] = (64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def make_docx(
    path: Path,
    paragraphs: Sequence[tuple[str, str]],
    table: Sequence[Sequence[str]] | None = None,
    image: bytes | None = None,
) -> Path:
    """``paragraphs`` is a list of ``(style, text)``; style is ``"h1"``, ``"p"`` or ``"li"``."""
    doc = NewDocx()
    for style, text in paragraphs:
        if style == "h1":
            doc.add_heading(text, level=1)
        elif style == "li":
            doc.add_paragraph(text, style="List Bullet")
        else:
            doc.add_paragraph(text)
    if table:
        t = doc.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, val in enumerate(row):
                t.cell(r, c).text = val
    if image:
        doc.add_picture(io.BytesIO(image), width=Inches(1))
    doc.save(str(path))
    return path


def make_pptx(
    path: Path,
    slides: Sequence[dict],
) -> Path:
    """Each slide dict: ``title``, ``body`` (list[str]), optional ``notes``, ``image``, ``table``, ``chart``."""
    prs = Presentation()
    for spec in slides:
        slide = prs.slides.add_slide(prs.slide_layouts[5])  # title only
        slide.shapes.title.text = spec.get("title", "")
        if spec.get("body"):
            box = slide.shapes.add_textbox(PInches(1), PInches(1.6), PInches(8), PInches(2))
            frame = box.text_frame
            frame.text = spec["body"][0]
            for line in spec["body"][1:]:
                frame.add_paragraph().text = line
        if spec.get("notes"):
            slide.notes_slide.notes_text_frame.text = spec["notes"]
        if spec.get("image"):
            slide.shapes.add_picture(io.BytesIO(spec["image"]), PInches(1), PInches(4), PInches(1))
        if spec.get("table"):
            rows = spec["table"]
            shape = slide.shapes.add_table(len(rows), len(rows[0]), PInches(1), PInches(4), PInches(6), PInches(1.5))
            for r, row in enumerate(rows):
                for c, val in enumerate(row):
                    shape.table.cell(r, c).text = val
        if spec.get("chart"):
            data = CategoryChartData()
            data.categories = spec["chart"]["categories"]
            data.add_series(spec["chart"]["series"], spec["chart"]["values"])
            gf = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, PInches(1), PInches(4), PInches(5), PInches(3), data)
            gf.chart.has_title = True
            gf.chart.chart_title.text_frame.text = spec["chart"].get("title", "")
        if spec.get("group"):
            grp = slide.shapes.add_group_shape()
            tb = grp.shapes.add_textbox(PInches(1), PInches(6), PInches(3), PInches(1))
            tb.text_frame.text = spec["group"]
    prs.save(str(path))
    return path
