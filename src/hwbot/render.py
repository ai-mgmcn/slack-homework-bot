"""Build the self-contained HTML report that is printed to PDF.

All user-controlled strings are escaped; images are inlined as data URIs, so the document has
no external references.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from html import escape
from typing import Sequence

from .diffing import BlockChange, DocDiff, Segment, UnitChange

CONTEXT = 1  # unchanged blocks shown around each change (Word)
MAX_ROWS = 4000
MAX_THUMB_CARDS = 60  # each card embeds up to two PNGs; keeps the HTML and the PDF a sane size

_KIND_LABEL = {
    "heading": "heading", "para": "text", "list": "list", "table_row": "table", "note": "notes",
    "image": "image", "chart": "chart", "smartart": "SmartArt", "unknown": "other",
}
_OP_LABEL = {"insert": "added", "delete": "removed", "modify": "modified", "move": "moved", "equal": "unchanged"}

CSS = """
@page { size: A4; margin: 12mm 11mm; }
* { box-sizing: border-box; }
body { font-family: "PingFang SC","Hiragino Sans GB","Noto Sans CJK SC","Source Han Sans SC",
       "Microsoft YaHei","WenQuanYi Micro Hei",Helvetica,Arial,sans-serif;
       font-size: 10pt; color: #1f2328; line-height: 1.55; margin: 0; }
h1 { font-size: 16pt; margin: 0 0 2mm; }
.sub { color: #656d76; font-size: 9pt; margin-bottom: 3mm; }
.chips { margin: 2mm 0 4mm; }
.chip { display: inline-block; padding: 0.5mm 2.5mm; border-radius: 3mm; font-size: 9pt;
        margin-right: 2mm; border: 1px solid #d0d7de; }
.chip.add { background: #dafbe1; border-color: #a6e3b4; color: #116329; }
.chip.del { background: #ffebe9; border-color: #ffc1ba; color: #82071e; }
.chip.mod { background: #fff8c5; border-color: #eac54f; color: #7d4e00; }
.chip.mov { background: #ddf4ff; border-color: #9ad4f5; color: #0550ae; }
.box { border: 1px solid #d0d7de; border-radius: 2mm; padding: 2.5mm 4mm; margin: 0 0 4mm; background: #f6f8fa; }
.box h2 { font-size: 11pt; margin: 0 0 1.5mm; }
.box ul { margin: 0; padding-left: 5mm; }
.box li { margin: 0.8mm 0; }
.muted { color: #656d76; }
.box .sum { margin: 0 0 1.5mm; font-size: 9pt; color: #656d76; }
.ctable { width: 100%; border-collapse: collapse; font-size: 9.5pt; background: #fff; }
.ctable th { text-align: left; background: #eaeef2; font-size: 8.5pt; color: #656d76; }
.ctable th, .ctable td { border: 1px solid #d0d7de; padding: 1mm 2mm; vertical-align: top; }
.ctable td.n, .ctable td.w, .ctable td.s { white-space: nowrap; }
.ctable td.c { white-space: pre-wrap; word-break: break-word; }
.ctable td.s { color: #9a6700; font-weight: 700; }
.row { display: flex; border-left: 3px solid transparent; margin: 0; break-inside: avoid; }
.row .gut { width: 6mm; flex: none; text-align: center; font-weight: 700; color: #656d76; }
.row .txt { flex: 1; padding: 0.6mm 2mm; white-space: pre-wrap; word-break: break-word; }
.row.ctx .txt { color: #656d76; }
.row.ins { background: #e6ffec; border-left-color: #2da44e; }
.row.ins .gut { color: #116329; }
.row.del { background: #ffebe9; border-left-color: #cf222e; }
.row.del .gut { color: #82071e; }
.row.h .txt { font-weight: 700; font-size: 11pt; }
.row.tbl .txt { font-size: 9pt; }
ins, .hi { background: #abf2bc; text-decoration: none; border-radius: 0.6mm; }
del, .hd { background: #ffc1ba; text-decoration: line-through; border-radius: 0.6mm; }
.fold { color: #656d76; text-align: center; font-size: 8.5pt; padding: 1mm 0; margin: 1mm 0;
        background: #f6f8fa; border-top: 1px dashed #d0d7de; border-bottom: 1px dashed #d0d7de; }
.tag { display: inline-block; font-size: 8pt; border: 1px solid #d0d7de; border-radius: 1mm;
       padding: 0 1.2mm; margin-left: 1.5mm; color: #656d76; font-weight: 400; }
.card { border: 1px solid #d0d7de; border-radius: 2mm; margin: 0 0 4mm; overflow: hidden; }  /* may continue on the next page: a long slide card must not leave a blank page */
.card .hd2 { break-after: avoid; background: #f6f8fa; padding: 1.6mm 3.5mm; border-bottom: 1px solid #d0d7de; font-weight: 700; }
.card .bd { padding: 2mm 0; }
.card.insert .hd2 { background: #dafbe1; } .card.delete .hd2 { background: #ffebe9; }
.card.modify .hd2 { background: #fff8c5; } .card.move .hd2 { background: #ddf4ff; }
.thumbs { break-inside: avoid; display: flex; gap: 3mm; padding: 2mm 3.5mm 1mm; }
.thumb { flex: 1; text-align: center; font-size: 8pt; color: #656d76; }
.thumb img { display: block; width: 100%; height: auto; border: 1px solid #d0d7de; }
.empty { padding: 6mm; text-align: center; color: #656d76; border: 1px dashed #d0d7de; border-radius: 2mm; }
.note { color: #9a6700; font-size: 9pt; margin: 3mm 0; }
"""


@dataclass(frozen=True)
class ReportMeta:
    doc_name: str
    kind: str  # "word" | "ppt"
    old_version: int
    new_version: int
    old_filename: str
    new_filename: str
    old_when: str
    new_when: str


@dataclass(frozen=True)
class ReportComment:
    """A comment as shown in the report; ``open`` is its state *as of the newer version* being compared."""

    idx: int
    created_in_version: int
    text: str
    open: bool = True


@dataclass(frozen=True)
class CommentSections:
    """Comments grouped for a comparison ``old`` -> ``new`` (incremental view).

    * ``raised_in_old``  - feedback given on the older version, i.e. what the new version should address
    * ``before_old_open`` - raised on even earlier versions and still open
    * ``between_open``   - raised on versions between ``old`` and ``new`` and still open
    Comments raised on ``new`` itself or later are about the new file and are not listed.
    """

    old: int
    new: int
    raised_in_old: tuple[ReportComment, ...] = ()
    before_old_open: tuple[ReportComment, ...] = ()
    between_open: tuple[ReportComment, ...] = ()

    @property
    def open_old(self) -> list[ReportComment]:
        return [c for c in self.raised_in_old if c.open]

    @property
    def resolved_old(self) -> list[ReportComment]:
        return [c for c in self.raised_in_old if not c.open]

    @property
    def open_total(self) -> int:
        return len(self.open_old) + len(self.before_old_open) + len(self.between_open)


def split_comments(comments: Sequence[ReportComment], old: int, new: int) -> CommentSections:
    """Group ``comments`` into the incremental sections of a comparison (see :class:`CommentSections`)."""
    ordered = sorted(comments, key=lambda c: c.idx)
    return CommentSections(
        old,
        new,
        raised_in_old=tuple(c for c in ordered if c.created_in_version == old),
        before_old_open=tuple(c for c in ordered if c.created_in_version < old and c.open),
        between_open=tuple(c for c in ordered if old < c.created_in_version < new and c.open),
    )


@dataclass(frozen=True)
class Thumbs:
    """PNG bytes keyed by 1-based slide index, for each side."""

    old: dict[int, bytes] = field(default_factory=dict)
    new: dict[int, bytes] = field(default_factory=dict)
    note: str = ""


def summarize(diff: DocDiff) -> str:
    """One-line plain text summary, also used as the Slack message."""
    s = diff.stats
    if not diff.has_changes:
        return "No text changes"
    if diff.kind == "word":
        return f"{s.blocks_added} added · {s.blocks_removed} removed · {s.blocks_modified} modified paragraphs"
    return (
        f"Slides: {s.units_added} added · {s.units_removed} removed · {s.units_modified} modified · {s.units_moved} moved"
        f" (text blocks: +{s.blocks_added} −{s.blocks_removed} ~{s.blocks_modified})"
    )


def _segments_html(segments: Sequence[Segment], side: str) -> str:
    out = []
    for seg in segments:
        text = escape(seg.text)
        if seg.op == "equal":
            out.append(text)
        elif side == "old" and seg.op == "delete":
            out.append(f'<span class="hd">{text}</span>')
        elif side == "new" and seg.op == "insert":
            out.append(f'<span class="hi">{text}</span>')
    return "".join(out)


def _row(cls: str, sign: str, kind: str, inner: str, tag: str = "") -> str:
    extra = " h" if kind == "heading" else (" tbl" if kind == "table_row" else "")
    tag_html = f'<span class="tag">{escape(tag)}</span>' if tag else ""
    return f'<div class="row {cls}{extra}"><span class="gut">{sign}</span><div class="txt">{inner}{tag_html}</div></div>'


def _block_rows(change: BlockChange) -> list[str]:
    old, new = change.old, change.new
    if change.op == "equal":
        assert new is not None
        return [_row("ctx", "", new.kind, escape(new.text))]
    if change.op == "insert":
        assert new is not None
        return [_row("ins", "+", new.kind, escape(new.text))]
    if change.op == "delete":
        assert old is not None
        return [_row("del", "−", old.kind, escape(old.text))]
    assert old is not None and new is not None
    tag = f"style: {_KIND_LABEL.get(old.kind, old.kind)} → {_KIND_LABEL.get(new.kind, new.kind)}" if change.kind_changed else ""
    return [
        _row("del", "−", old.kind, _segments_html(change.segments, "old")),
        _row("ins", "+", new.kind, _segments_html(change.segments, "new"), tag),
    ]


def _collapse(changes: Sequence[BlockChange], context: int) -> list[str]:
    """Rows for ``changes`` with long unchanged stretches folded away."""
    n = len(changes)
    show = [False] * n
    for i, ch in enumerate(changes):
        if ch.op != "equal":
            for k in range(max(0, i - context), min(n, i + context + 1)):
                show[k] = True
    rows: list[str] = []
    i = 0
    while i < n:
        if show[i]:
            rows.extend(_block_rows(changes[i]))
            i += 1
            continue
        j = i
        while j < n and not show[j]:
            j += 1
        rows.append(f'<div class="fold">⋯ {j - i} unchanged paragraph{"" if j - i == 1 else "s"} hidden ⋯</div>')
        i = j
    return rows


def _data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _page_ranges(numbers: Sequence[int]) -> str:
    ranges: list[str] = []
    start = prev = None
    for n in sorted(numbers):
        if start is None:
            start = prev = n
        elif n == prev + 1:  # type: ignore[operator]
            prev = n
        else:
            ranges.append(str(start) if start == prev else f"{start}–{prev}")
            start = prev = n
    if start is not None:
        ranges.append(str(start) if start == prev else f"{start}–{prev}")
    return ", ".join(ranges)


def _unit_title(u: UnitChange) -> str:
    unit = u.new or u.old
    assert unit is not None
    return unit.title


def _thumb_html(u: UnitChange, thumbs: Thumbs, meta: ReportMeta) -> str:
    cells = []
    if u.old is not None and u.op in ("delete", "modify", "move") and u.old.index in thumbs.old:
        cells.append((f"v{meta.old_version} · slide {u.old.index}", thumbs.old[u.old.index]))
    if u.new is not None and u.op in ("insert", "modify", "move") and u.new.index in thumbs.new:
        cells.append((f"v{meta.new_version} · slide {u.new.index}", thumbs.new[u.new.index]))
    if not cells:
        return ""
    inner = "".join(
        f'<div class="thumb"><img src="{_data_uri(png)}" alt=""><div>{escape(label)}</div></div>' for label, png in cells
    )
    return f'<div class="thumbs">{inner}</div>'


def _unit_card(u: UnitChange, thumbs: Thumbs, meta: ReportMeta) -> str:
    unit = u.new or u.old
    assert unit is not None
    where = f"Slide {unit.index}"
    if u.old is not None and u.new is not None and u.old.index != u.new.index:
        where = f"Slide {u.new.index} (was slide {u.old.index})"
    elif u.op == "delete":
        where = f"Slide {unit.index} (removed)"
    title = _unit_title(u)
    head = f'{escape(where)} <span class="tag">{_OP_LABEL[u.op]}</span>'
    if title:
        head += f' <span class="muted">· {escape(title)}</span>'
    body = ""
    if u.op != "move":
        rows = _collapse(u.blocks, 2) if u.blocks else []
        body = "".join(rows) or '<div class="muted" style="padding:0 3.5mm">(no text on this slide)</div>'
    return (
        f'<div class="card {u.op}"><div class="hd2">{head}</div>'
        f'{_thumb_html(u, thumbs, meta)}<div class="bd">{body}</div></div>'
    )


def _ppt_body(diff: DocDiff, thumbs: Thumbs, meta: ReportMeta) -> list[str]:
    parts: list[str] = []
    unchanged: list[int] = []

    def flush() -> None:
        if unchanged:
            parts.append(f'<div class="fold">Unchanged slides: {escape(_page_ranges(unchanged))}</div>')
            unchanged.clear()

    budget = MAX_THUMB_CARDS
    for u in diff.units:
        if u.op == "equal" and u.new is not None:
            unchanged.append(u.new.index)
            continue
        flush()
        parts.append(_unit_card(u, thumbs if budget > 0 else Thumbs(), meta))
        budget -= 1
    flush()
    if budget < 0:
        parts.append(f'<div class="fold">Thumbnails are shown for the first {MAX_THUMB_CARDS} changed slides only.</div>')
    return parts


def _chips(diff: DocDiff) -> str:
    s = diff.stats
    if diff.kind == "word":
        items = [("add", f"+ {s.blocks_added} added"), ("del", f"− {s.blocks_removed} removed"),
                 ("mod", f"~ {s.blocks_modified} modified")]
    else:
        def slides(n: int) -> str:
            return f"{n} slide{'' if n == 1 else 's'}"

        items = [("add", f"+ {slides(s.units_added)} added"), ("del", f"− {slides(s.units_removed)} removed"),
                 ("mod", f"~ {slides(s.units_modified)} modified"), ("mov", f"↔ {slides(s.units_moved)} moved")]
    return "".join(f'<span class="chip {cls}">{escape(label)}</span>' for cls, label in items)


def _comment_table(rows: Sequence[ReportComment]) -> str:
    body = "".join(
        f'<tr><td class="n"><b>#{c.idx}</b></td><td class="c">{escape(c.text)}</td>'
        f'<td class="w">v{c.created_in_version}</td><td class="s">{"Open" if c.open else "Resolved"}</td></tr>'
        for c in rows
    )
    return (
        '<table class="ctable"><tr><th>#</th><th>Comment</th><th>Raised in</th><th>Status</th></tr>'
        f"{body}</table>"
    )


def _numbers(rows: Sequence[ReportComment]) -> str:
    return ", ".join(f"#{c.idx}" for c in rows)


def _comment_boxes(sec: CommentSections) -> list[str]:
    """The incremental comment areas at the top of the report (each only when it has something to say)."""
    boxes: list[str] = []
    if sec.raised_in_old:
        total, still = len(sec.raised_in_old), sec.open_old
        done = sec.resolved_old
        head = f"Raised in v{sec.old} — feedback this revision should address"
        head += f' <span class="muted">({len(still)} still open)</span>' if still else ' <span class="muted">(all resolved)</span>'
        line = f"{len(done)} of {total} resolved by v{sec.new}" + (f": {_numbers(done)}" if done else "")
        boxes.append(
            f'<div class="box"><h2>{head}</h2><div class="sum">{escape(line)}</div>'
            f'{_comment_table(still) if still else ""}</div>'
        )
    if sec.before_old_open:
        boxes.append(
            f'<div class="box"><h2>Raised before v{sec.old} — still open as of v{sec.new} '
            f'<span class="muted">({len(sec.before_old_open)})</span></h2>{_comment_table(sec.before_old_open)}</div>'
        )
    if sec.between_open:
        first, last = sec.old + 1, sec.new - 1
        span = f"v{first}" if first == last else f"v{first}–v{last}"
        boxes.append(
            f'<div class="box"><h2>Raised in {span} — still open as of v{sec.new} '
            f'<span class="muted">({len(sec.between_open)})</span></h2>{_comment_table(sec.between_open)}</div>'
        )
    return boxes


def build_report_html(
    diff: DocDiff, meta: ReportMeta, comments: Sequence[ReportComment], thumbs: Thumbs | None = None
) -> str:
    """Return the complete HTML document for the comparison report."""
    thumbs = thumbs or Thumbs()
    kind_label = "Word document" if meta.kind == "word" else "PowerPoint"
    parts = [
        f"<h1>{escape(meta.doc_name)}: v{meta.old_version} → v{meta.new_version}</h1>",
        f'<div class="sub">{kind_label} · v{meta.old_version} ({escape(meta.old_filename)}, {escape(meta.old_when)})'
        f"→ v{meta.new_version} ({escape(meta.new_filename)}, {escape(meta.new_when)})</div>",
        f'<div class="chips">{_chips(diff)}</div>',
    ]
    parts.extend(_comment_boxes(split_comments(comments, meta.old_version, meta.new_version)))
    if thumbs.note:
        parts.append(f'<div class="note">{escape(thumbs.note)}</div>')

    if not diff.has_changes:
        parts.append(
            '<div class="empty">The text of the two versions is identical.<br>'
            "Changes to formatting, fonts, picture positions or animations are not shown here.</div>"
        )
    elif diff.kind == "word":
        rows = _collapse(diff.units[0].blocks, CONTEXT)
        if len(rows) > MAX_ROWS:
            rows = rows[:MAX_ROWS] + ['<div class="fold">⋯ the report is too long and was truncated ⋯</div>']
        parts.extend(rows)
    else:
        parts.extend(_ppt_body(diff, thumbs, meta))
    body = "\n".join(parts)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{escape(meta.doc_name)}</title><style>{CSS}</style></head><body>{body}</body></html>"
    )
