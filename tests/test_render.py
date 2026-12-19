from __future__ import annotations

import pytest

from conftest import png_bytes
from hwbot import render
from hwbot.diffing import diff_documents
from hwbot.extract.model import Block, ExtractedDoc, Unit
from hwbot.render import ReportComment, ReportMeta, Thumbs, build_report_html, split_comments, summarize


def META(kind="word"):
    return ReportMeta("essay", kind, 1, 2, "a.docx", "b.docx", "2026-01-01 00:00 UTC", "2026-01-02 00:00 UTC")


def word(*blocks: Block) -> ExtractedDoc:
    return ExtractedDoc("word", (Unit(1, "", tuple(blocks)),))


def P(t, kind="para"):
    return Block(kind, t)


def ppt(*slides) -> ExtractedDoc:
    return ExtractedDoc("ppt", tuple(Unit(i, s[0], tuple(P(t) for t in s)) for i, s in enumerate(slides, 1)))


def test_word_report_contents():
    old = word(
        P("Title", "heading"), P("An unchanged paragraph"), P("This sentence needs an edit"),
        P("alpha beta gamma delta epsilon"),
    )
    new = word(
        P("Title", "heading"), P("An unchanged paragraph"), P("This sentence needs one edit"),
        P("one two three four five"),
    )
    html = build_report_html(diff_documents(old, new), META(), [ReportComment(2, 1, "Add the data source")])
    assert "essay: v1 → v2" in html and "Word document" in html
    assert 'class="row del' in html and 'class="row ins' in html
    assert 'class="hd"' in html and 'class="hi"' in html
    assert "Raised in v1" in html and "1 still open" in html and "Add the data source" in html and "#2" in html
    assert "0 of 1 resolved by v2" in html
    assert "+ 1 added" in html and "− 1 removed" in html and "~ 1 modified" in html


def test_all_user_text_is_escaped():
    evil = '<script>alert(1)</script><img src=x onerror=alert(2)>'
    old = word(P("safe"))
    new = word(P("safe"), P(evil))
    meta = ReportMeta(evil, "word", 1, 2, evil, evil, evil, evil)
    html = build_report_html(diff_documents(old, new), meta, [ReportComment(1, 1, evil)])
    assert "<script>" not in html and "<img src=x" not in html
    assert html.count("&lt;script&gt;") >= 3


def test_cjk_text_is_rendered_and_escaped():  # CJK/Unicode regression
    old = word(P("第一段原文"))
    new = word(P("第一段新的原文 <b>"))
    html = build_report_html(diff_documents(old, new), META(), [ReportComment(1, 1, "补充来源")])
    assert "补充来源" in html and "&lt;b&gt;" in html and "原文 <b>" not in html
    assert 'lang="en"' in html and "Noto Sans CJK SC" in html  # CJK glyphs still have a font fallback


def test_unchanged_runs_are_folded_with_context():
    blocks = [P(f"para {i}") for i in range(20)]
    changed = list(blocks)
    changed[10] = P("para 10 edited")
    html = build_report_html(diff_documents(word(*blocks), word(*changed)), META(), [])
    assert "9 unchanged paragraphs hidden" in html and "8 unchanged paragraphs hidden" in html
    assert "para 9" in html and "para 11" in html and "para 5" not in html


def test_single_hidden_paragraph_is_singular():
    blocks = [P(f"para {i}") for i in range(3)]
    changed = list(blocks)
    changed[2] = P("para 2 edited")
    html = build_report_html(diff_documents(word(*blocks), word(*changed)), META(), [])
    assert "1 unchanged paragraph hidden" in html and "1 unchanged paragraphs" not in html


def test_no_changes_message():
    d = diff_documents(word(P("same")), word(P("same")))
    html = build_report_html(d, META(), [])
    assert "The text of the two versions is identical." in html
    assert summarize(d) == "No text changes"


def test_kind_change_tag_and_truncation(monkeypatch):
    d = diff_documents(word(P("Chapter title")), word(P("Chapter title", "heading")))
    assert "style: text → heading" in build_report_html(d, META(), [])
    monkeypatch.setattr(render, "MAX_ROWS", 2)
    many = diff_documents(word(), word(*[P(f"added {i}") for i in range(10)]))
    assert "the report is too long and was truncated" in build_report_html(many, META(), [])


def test_summaries():
    w = diff_documents(word(P("a")), word(P("a"), P("b")))
    assert summarize(w) == "1 added · 0 removed · 0 modified paragraphs"
    p = diff_documents(ppt(("A", "x")), ppt(("A", "x"), ("B", "y")))
    assert "Slides: 1 added · 0 removed · 0 modified · 0 moved" in summarize(p)
    assert "(text blocks: +2 −0 ~0)" in summarize(p)


def test_ppt_report_cards_thumbs_and_unchanged_ranges():
    a, b, c, d_, e = [("S%d" % i, "content number %d is here" % i) for i in range(1, 6)]
    c2 = ("S3", "content number 3 is here, edited")
    old = ppt(a, b, c, d_, e)
    new = ppt(a, b, c2, d_, e, ("S6", "brand new"))
    diff = diff_documents(old, new)
    thumbs = Thumbs(old={3: png_bytes()}, new={3: png_bytes((0, 255, 0)), 6: png_bytes()})
    html = build_report_html(diff, META("ppt"), [], thumbs)
    assert "PowerPoint · v1" in html and html.count("data:image/png;base64,") == 3
    assert "Unchanged slides: 1–2" in html and "Unchanged slides: 4–5" in html
    assert 'class="card modify"' in html and 'class="card insert"' in html
    assert "v1 · slide 3" in html and "v2 · slide 6" in html
    assert "+ 1 slide added" in html and "~ 1 slide modified" in html


def test_ppt_move_delete_and_renumbered_cards():
    a, b = ("Alpha", "alpha slide body text"), ("Beta", "beta slide body text")
    html = build_report_html(diff_documents(ppt(a, b), ppt(b, a)), META("ppt"), [])
    assert "Slide 1 (was slide 2)" in html and 'class="card move"' in html and ">moved<" in html
    gone = build_report_html(diff_documents(ppt(a, b), ppt(a)), META("ppt"), [])
    assert "Slide 2 (removed)" in gone and 'class="card delete"' in gone
    blank = ExtractedDoc("ppt", (Unit(1, "", ()),))
    added = build_report_html(diff_documents(ExtractedDoc("ppt", ()), blank), META("ppt"), [])
    assert "(no text on this slide)" in added


def test_thumbs_note_is_shown_and_missing_thumbs_ok():
    d = diff_documents(ppt(("A", "x1x1x1")), ppt(("A", "x2x2x2")))
    html = build_report_html(d, META("ppt"), [], Thumbs(note="Thumbnails were not generated: test"))
    assert "Thumbnails were not generated: test" in html and "data:image" not in html


def test_page_ranges():
    assert render._page_ranges([5, 1, 2, 3, 7]) == "1–3, 5, 7"
    assert render._page_ranges([4]) == "4"
    assert render._page_ranges([]) == ""


def test_slide_chips_use_correct_plurals():
    one = [("S%d" % i, "slide body number %d" % i) for i in range(1, 4)]
    many_new = one + [("S9", "another brand new slide body"), ("S10", "yet another new slide body")]
    html = build_report_html(diff_documents(ppt(*one[:1]), ppt(*many_new)), META("ppt"), [])
    assert "+ 4 slides added" in html and "− 0 slides removed" in html and "↔ 0 slides moved" in html
    single = build_report_html(diff_documents(ppt(one[0]), ppt(one[0], one[1])), META("ppt"), [])
    assert "+ 1 slide added" in single


def _sections_html(comments, old=3, new=4):
    meta = ReportMeta("essay", "word", old, new, "a.docx", "b.docx", "t1", "t2")
    return build_report_html(diff_documents(word(P("a")), word(P("b"))), meta, comments)


def test_split_comments_is_incremental():
    cs = [
        ReportComment(1, 1, "from v1, open"), ReportComment(2, 1, "from v1, fixed", open=False),
        ReportComment(3, 2, "from v2, open"), ReportComment(4, 3, "from v3, open"),
        ReportComment(5, 3, "from v3, fixed", open=False), ReportComment(6, 4, "about the new file"),
        ReportComment(7, 5, "later"),
    ]
    sec = split_comments(cs, 3, 5)
    assert [c.idx for c in sec.raised_in_old] == [4, 5]
    assert [c.idx for c in sec.open_old] == [4] and [c.idx for c in sec.resolved_old] == [5]
    assert [c.idx for c in sec.before_old_open] == [1, 3]  # resolved #2 is not listed
    assert [c.idx for c in sec.between_open] == [6]
    assert sec.open_total == 4  # comments raised on the newer version (#6 here only because new=5) or later are separate


def test_report_has_separate_areas_for_old_feedback_and_older_leftovers():
    html = _sections_html([
        ReportComment(1, 1, "ancient and open"), ReportComment(2, 3, "raised on v3, open"),
        ReportComment(3, 3, "raised on v3, fixed", open=False), ReportComment(4, 2, "v2 fixed", open=False),
    ])
    assert "Raised in v3 — feedback this revision should address" in html
    assert "1 of 2 resolved by v4: #3" in html and "1 still open" in html
    assert "Raised before v3 — still open as of v4" in html
    assert "ancient and open" in html and "raised on v3, open" in html
    assert "raised on v3, fixed" not in html and "v2 fixed" not in html
    assert html.index("feedback this revision") < html.index("Raised before v3")
    assert "Raised in v4" not in html and "between" not in html


def test_non_adjacent_compare_lists_the_versions_in_between():
    html = _sections_html([ReportComment(1, 2, "mid comment"), ReportComment(2, 3, "mid 2")], old=1, new=4)
    assert "Raised in v2–v3 — still open as of v4" in html and "mid comment" in html
    html = _sections_html([ReportComment(1, 2, "mid comment")], old=1, new=3)
    assert "Raised in v2 — still open as of v3" in html


def test_all_resolved_old_feedback_has_no_table():
    html = _sections_html([ReportComment(1, 3, "done", open=False), ReportComment(2, 3, "done too", open=False)])
    assert "all resolved" in html and "2 of 2 resolved by v4: #1, #2" in html
    assert "<table" not in html and "done too" not in html


def test_comment_text_keeps_line_breaks_and_no_comments_means_no_boxes():
    html = _sections_html([ReportComment(1, 3, "line one\nline two")])
    assert "line one\nline two" in html and "white-space: pre-wrap" in html
    assert 'class="box"' not in _sections_html([])
