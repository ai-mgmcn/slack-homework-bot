from __future__ import annotations

import pytest

from hwbot import diffing
from hwbot.diffing import (
    BlockChange, Segment, align, diff_blocks, diff_documents, inline_diff, similarity, tokenize,
)
from hwbot.extract.model import Block, ExtractedDoc, Unit


def B(text: str, kind: str = "para") -> Block:
    return Block(kind, text)


def word(*texts: str) -> ExtractedDoc:
    return ExtractedDoc("word", (Unit(1, "", tuple(B(t) for t in texts)),))


def ppt(*slides: tuple[str, ...]) -> ExtractedDoc:
    units = tuple(Unit(i, s[0] if s else "", tuple(B(t) for t in s)) for i, s in enumerate(slides, 1))
    return ExtractedDoc("ppt", units)


def ops(diff):
    return [c.op for c in diff.units[0].blocks]


class TestInline:
    def test_tokenize_ascii_words_and_cjk_chars(self):
        # CJK/Unicode regression: every CJK character is its own token
        assert tokenize("Hello, 世界 it's 42") == ["Hello", ",", " ", "世", "界", " ", "it's", " ", "42"]

    def test_identical_and_empty(self):
        assert inline_diff("abc", "abc") == (Segment("equal", "abc"),)
        assert inline_diff("", "") == ()

    def test_word_level_for_latin(self):
        segs = inline_diff("Hello big world", "Hello small world")
        assert segs == (Segment("equal", "Hello "), Segment("delete", "big"), Segment("insert", "small"),
                        Segment("equal", " world"))

    def test_char_level_for_cjk(self):
        # CJK/Unicode regression: character-level diff
        segs = inline_diff("今天天气很好", "今天天气不错")
        assert [s.op for s in segs] == ["equal", "delete", "insert"]
        assert segs[1].text == "很好" and segs[2].text == "不错"

    def test_pure_insert_and_delete(self):
        assert inline_diff("", "abc") == (Segment("insert", "abc"),)
        assert inline_diff("abc", "") == (Segment("delete", "abc"),)

    def test_reconstructs_both_sides(self):
        # CJK/Unicode regression: mixed CJK/English text round-trips exactly
        old, new = "第一段落的内容 has some English words here。", "第一段落内容 has several English words there，更多。"
        segs = inline_diff(old, new)
        assert "".join(s.text for s in segs if s.op != "insert") == old
        assert "".join(s.text for s in segs if s.op != "delete") == new

    def test_confetti_is_cleaned_up(self):
        # single-character islands between edits are folded into the edit
        segs = inline_diff("a,b,c,d", "x,y,z,w")
        assert all(s.op != "equal" or len(s.text.strip()) > 1 for s in segs[1:-1])
        assert "".join(s.text for s in segs if s.op != "insert") == "a,b,c,d"
        assert "".join(s.text for s in segs if s.op != "delete") == "x,y,z,w"

    def test_giant_inputs_degrade_gracefully(self):
        big_a, big_b = "字" * 5000, "文" * 5000  # CJK/Unicode regression: 1 char = 1 token
        assert inline_diff(big_a, big_b) == (Segment("delete", big_a), Segment("insert", big_b))

    def test_coalesce_drops_empty(self):
        assert diffing._coalesce([Segment("equal", ""), Segment("insert", "a"), Segment("insert", "b")]) == [
            Segment("insert", "ab")]


class TestSimilarityAndAlign:
    def test_similarity(self):
        assert similarity("abc", "abc") == 1.0
        assert similarity("", "abc") == 0.0 and similarity("abc", "") == 0.0
        assert similarity("completely different", "zzzzzzzzzzzzz") == 0.0
        assert 0.5 < similarity("今天天气很好我们去公园", "今天天气不错我们去公园") < 1.0  # CJK/Unicode regression
        assert similarity("a" * 5000, "a" * 5000 + "b") == 1.0  # compared on a bounded prefix

    def test_align_basic(self):
        pairs = align(["a", "b", "c"], ["a", "c", "d"], lambda x: x, 0.5)
        assert pairs == [(0, 0), (1, None), (2, 1), (None, 2)]

    def test_align_pairs_similar_items_in_gap(self):
        old = ["intro", "the quick brown fox", "outro"]
        new = ["intro", "the quick brown fox jumps", "outro"]
        assert align(old, new, lambda x: x, 0.5) == [(0, 0), (1, 1), (2, 2)]

    def test_dissimilar_gap_items_become_delete_insert(self):
        pairs = align(["aaaaaaaa"], ["zzzzzzzz"], lambda x: x, 0.5)
        assert pairs == [(0, None), (None, 0)]

    def test_gap_alignment_keeps_order(self):
        old = ["alpha beta gamma", "one two three four", "last line stays"]
        new = ["one two three five", "alpha beta gamma delta", "last line stays"]
        pairs = align(old, new, lambda x: x, 0.5)
        matched = [(i, j) for i, j in pairs if i is not None and j is not None]
        assert all(matched[k][0] < matched[k + 1][0] and matched[k][1] < matched[k + 1][1] for k in range(len(matched) - 1))
        assert (2, 2) in pairs

    def test_empty_sides(self):
        assert align([], ["x"], lambda x: x, 0.5) == [(None, 0)]
        assert align(["x"], [], lambda x: x, 0.5) == [(0, None)]
        assert align([], [], lambda x: x, 0.5) == []

    def test_huge_gap_uses_positional_fallback(self, monkeypatch):
        monkeypatch.setattr(diffing, "MAX_ALIGN_CELLS", 4)
        old = ["same text here one", "completely other", "third item text"]
        new = ["same text here one!", "zzzzzzzzzzzzzz", "third item text!", "extra new"]
        pairs = align(old, new, lambda x: x, 0.5)
        assert (0, 0) in pairs and (2, 2) in pairs
        assert (1, None) in pairs and (None, 1) in pairs and (None, 3) in pairs
        only_old = diffing._align_gap_positional(["a" * 10, "b" * 10], [], 0, 2, 0, 0, 0.5)
        assert only_old == [(0, None), (1, None)]


class TestBlocks:
    def test_equal_insert_delete_modify(self):
        old = [B("First paragraph"), B("This is the paragraph that needs a change"), B("Zebras gallop quickly across wide plains")]
        new = [B("First paragraph"), B("This is the paragraph that needed a change"), B("Quantum widgets hum softly")]
        changes = diff_blocks(old, new)
        assert [c.op for c in changes] == ["equal", "modify", "delete", "insert"]
        mod = changes[1]
        assert mod.old and mod.new and any(s.op == "insert" for s in mod.segments)

    def test_kind_change_is_a_modify_with_equal_text(self):
        changes = diff_blocks([Block("para", "Chapter title")], [Block("heading", "Chapter title")])
        assert changes[0].op == "modify" and changes[0].kind_changed
        assert changes[0].segments == (Segment("equal", "Chapter title"),)

    def test_kind_changed_false_cases(self):
        assert BlockChange("equal", B("a"), B("a")).kind_changed is False
        assert BlockChange("insert", None, B("a")).kind_changed is False


class TestDocuments:
    def test_word_identical(self):
        d = diff_documents(word("a", "b"), word("a", "b"))
        assert not d.has_changes and ops(d) == ["equal", "equal"]

    def test_word_changes_and_stats(self):
        d = diff_documents(word("keep", "old paragraph about cats"), word("keep", "old paragraph about dogs", "added"))
        assert d.has_changes
        assert (d.stats.blocks_added, d.stats.blocks_removed, d.stats.blocks_modified) == (1, 0, 1)
        assert d.units[0].op == "modify"

    def test_word_empty_documents(self):
        empty = ExtractedDoc("word", ())
        assert not diff_documents(empty, empty).has_changes
        d = diff_documents(empty, word("new text"))
        assert d.stats.blocks_added == 1

    def test_kind_mismatch(self):
        with pytest.raises(ValueError):
            diff_documents(word("a"), ppt(("a",)))

    def test_ppt_unchanged_shift_is_equal(self):
        old = ppt(("one", "x"), ("two", "y"))
        new = ppt(("zero", "z"), ("one", "x"), ("two", "y"))
        d = diff_documents(old, new)
        assert [u.op for u in d.units] == ["insert", "equal", "equal"]
        assert d.stats.units_added == 1 and d.stats.blocks_added == 2

    def test_ppt_modified_slide_title_only(self):
        old = ExtractedDoc("ppt", (Unit(1, "Old title", (B("same"),)),))
        new = ExtractedDoc("ppt", (Unit(1, "New title", (B("same"),)),))
        assert diff_documents(old, new).units[0].op == "modify"

    def test_ppt_pure_move(self):
        a, b, c = ("Slide A", "content a content a"), ("Slide B", "content b content b"), ("Slide C", "content c")
        d = diff_documents(ppt(a, b, c), ppt(b, c, a))
        assert d.stats.units_moved == 1 and d.stats.units_added == 0 and d.stats.units_removed == 0
        mv = next(u for u in d.units if u.op == "move")
        assert mv.old.index == 1 and mv.new.index == 3

    def test_ppt_moved_and_edited_is_a_modify(self):
        a = ("Intro", "this slide talks about the project background in detail")
        b = ("Data", "the survey covered two hundred households in the community")
        a2 = ("Intro", "this slide talks about the project background in more detail now")
        d = diff_documents(ppt(a, b), ppt(b, a2))
        assert d.stats.units_added == 0 and d.stats.units_removed == 0
        edited = [u for u in d.units if u.op == "modify"]
        assert len(edited) == 1 and edited[0].old.index == 1 and edited[0].new.index == 2

    def test_ppt_added_and_removed(self):
        d = diff_documents(ppt(("gone slide", "zzzzzzzzzz")), ppt(("brand new slide", "qqqqqqqqqqq")))
        assert (d.stats.units_added, d.stats.units_removed) == (1, 1)
        assert d.stats.blocks_added == 2 and d.stats.blocks_removed == 2

    def test_ppt_blank_slides_are_not_paired_as_moves(self):
        a, b = ("A", "alpha content here"), ("B", "beta content here")
        d = diff_documents(ppt(("",), a, b), ppt(a, b, ("",)))
        assert d.stats.units_moved == 0 and (d.stats.units_added, d.stats.units_removed) == (1, 1)

    def test_pairing_skipped_when_too_many_candidates(self, monkeypatch):
        a = ("Alpha", "the first topic is explained over here in some detail")
        b = ("Beta", "a completely unrelated subject about something else entirely")
        a2 = ("Alpha", "the first topic is explained over here in much more detail")
        b2 = ("Beta", "a completely unrelated subject about something else entirely, extended")
        old, new = ppt(a, b), ppt(b2, a2)  # both slides were swapped *and* edited
        normal = diff_documents(old, new)
        assert (normal.stats.units_added, normal.stats.units_removed, normal.stats.units_modified) == (0, 0, 2)
        monkeypatch.setattr(diffing, "MAX_PAIR_CANDIDATES", 0)
        capped = diff_documents(old, new)
        assert capped.stats.units_added == 1 and capped.stats.units_removed == 1

    def test_empty_ppt(self):
        e = ExtractedDoc("ppt", ())
        assert not diff_documents(e, e).has_changes

    def test_large_documents_stay_fast(self):
        import time

        old = word(*[f"paragraph number {i} with some filler text to compare" for i in range(1500)])
        new = word(*[f"paragraph number {i} with some filler text to compare{'!' if i % 7 == 0 else ''}" for i in range(1500)])
        start = time.perf_counter()
        d = diff_documents(old, new)
        assert time.perf_counter() - start < 10
        assert d.stats.blocks_modified == len(range(0, 1500, 7))
