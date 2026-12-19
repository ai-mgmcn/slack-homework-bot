"""Structural diff of two :class:`ExtractedDoc` objects.

Blocks (paragraphs) are aligned with an exact-match anchor pass followed by a similarity
alignment of the gaps, so an edited paragraph is reported as *modified* (with an inline,
word/character level diff) rather than as an unrelated delete + insert. For PPT the same
machinery aligns whole slides first, then blocks inside each matched slide, and detects
slides that were merely moved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable, Sequence, TypeVar

from .extract.model import Block, ExtractedDoc, Unit

T = TypeVar("T")

# Work caps: keep the quadratic parts bounded no matter what is uploaded.
MAX_ALIGN_CELLS = 40_000
MAX_INLINE_TOKENS = 4_000
SIM_CHARS = 1_500
BLOCK_SIM = 0.5
UNIT_SIM = 0.4

_TOKEN_RE = re.compile(r"[A-Za-z0-9_']+|\s+|.", re.DOTALL)


@dataclass(frozen=True)
class Segment:
    op: str  # "equal" | "insert" | "delete"
    text: str


@dataclass(frozen=True)
class BlockChange:
    op: str  # "equal" | "insert" | "delete" | "modify"
    old: Block | None
    new: Block | None
    segments: tuple[Segment, ...] = ()

    @property
    def kind_changed(self) -> bool:
        return self.op == "modify" and self.old is not None and self.new is not None and self.old.kind != self.new.kind


@dataclass(frozen=True)
class UnitChange:
    op: str  # "equal" | "insert" | "delete" | "modify" | "move"
    old: Unit | None
    new: Unit | None
    blocks: tuple[BlockChange, ...]


@dataclass(frozen=True)
class DiffStats:
    blocks_added: int = 0
    blocks_removed: int = 0
    blocks_modified: int = 0
    units_added: int = 0
    units_removed: int = 0
    units_modified: int = 0
    units_moved: int = 0


@dataclass(frozen=True)
class DocDiff:
    kind: str
    units: tuple[UnitChange, ...]
    stats: DiffStats

    @property
    def has_changes(self) -> bool:
        s = self.stats
        return any(
            (s.blocks_added, s.blocks_removed, s.blocks_modified, s.units_added, s.units_removed,
             s.units_modified, s.units_moved)
        )


# -- inline diff ----------------------------------------------------------------------
def tokenize(text: str) -> list[str]:
    """Split into ASCII words, whitespace runs and single other characters (so CJK is per-char)."""
    return _TOKEN_RE.findall(text)


def _coalesce(segments: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    for seg in segments:
        if not seg.text:
            continue
        if out and out[-1].op == seg.op:
            out[-1] = Segment(seg.op, out[-1].text + seg.text)
        else:
            out.append(seg)
    return out


def _cleanup(segments: list[Segment]) -> list[Segment]:
    """Fold tiny "equal" islands (single punctuation/space) between two edits into the edit.

    Prevents unreadable confetti such as one changed character per word.
    """
    changed = True
    segs = list(segments)
    while changed:
        changed = False
        for i in range(1, len(segs) - 1):
            mid = segs[i]
            if mid.op == "equal" and len(mid.text.strip()) <= 1 and len(mid.text) <= 2 \
                    and segs[i - 1].op != "equal" and segs[i + 1].op != "equal":
                left, right = _gather(segs[i - 1], mid, segs[i + 1])
                segs[i - 1 : i + 2] = [Segment("delete", left), Segment("insert", right)]
                segs = _coalesce_edits(segs)
                changed = True
                break
    return segs


def _gather(a: Segment, mid: Segment, b: Segment) -> tuple[str, str]:
    left = "".join(s.text for s in (a, mid, b) if s.op in ("delete", "equal"))
    right = "".join(s.text for s in (a, mid, b) if s.op in ("insert", "equal"))
    return left, right


def _coalesce_edits(segs: list[Segment]) -> list[Segment]:
    """Merge neighbouring edits so each run is one delete followed by one insert."""
    out: list[Segment] = []
    i = 0
    while i < len(segs):
        if segs[i].op == "equal":
            out.append(segs[i])
            i += 1
            continue
        dels, ins = [], []
        while i < len(segs) and segs[i].op != "equal":
            (dels if segs[i].op == "delete" else ins).append(segs[i].text)
            i += 1
        if dels:
            out.append(Segment("delete", "".join(dels)))
        if ins:
            out.append(Segment("insert", "".join(ins)))
    return _coalesce(out)


def inline_diff(old: str, new: str) -> tuple[Segment, ...]:
    """Fine-grained diff of two strings as ordered equal/delete/insert segments."""
    if old == new:
        return (Segment("equal", old),) if old else ()
    a, b = tokenize(old), tokenize(new)
    if len(a) > MAX_INLINE_TOKENS or len(b) > MAX_INLINE_TOKENS:
        return tuple(_coalesce([Segment("delete", old), Segment("insert", new)]))
    segments: list[Segment] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            segments.append(Segment("equal", "".join(a[i1:i2])))
        else:
            if tag in ("delete", "replace"):
                segments.append(Segment("delete", "".join(a[i1:i2])))
            if tag in ("insert", "replace"):
                segments.append(Segment("insert", "".join(b[j1:j2])))
    return tuple(_cleanup(_coalesce(segments)))


# -- alignment ------------------------------------------------------------------------
def similarity(a: str, b: str) -> float:
    """Similarity in [0, 1]; bounded work regardless of input length."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    a, b = a[:SIM_CHARS], b[:SIM_CHARS]
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    if matcher.real_quick_ratio() < 0.3 or matcher.quick_ratio() < 0.3:
        return 0.0
    return matcher.ratio()


def align(
    old: Sequence[T],
    new: Sequence[T],
    key: Callable[[T], str],
    threshold: float,
) -> list[tuple[int | None, int | None]]:
    """Align two sequences into ``(old_index, new_index)`` pairs, in order.

    ``(i, None)`` is a deletion, ``(None, j)`` an insertion and ``(i, j)`` a match (exact or,
    inside a changed gap, similar enough to be treated as an edit of the same item).
    """
    ka, kb = [key(x) for x in old], [key(x) for x in new]
    pairs: list[tuple[int | None, int | None]] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes():
        if tag == "equal":
            pairs.extend((i1 + k, j1 + k) for k in range(i2 - i1))
        elif tag == "delete":
            pairs.extend((i, None) for i in range(i1, i2))
        elif tag == "insert":
            pairs.extend((None, j) for j in range(j1, j2))
        else:
            pairs.extend(_align_gap(ka, kb, i1, i2, j1, j2, threshold))
    return pairs


def _align_gap(
    ka: list[str], kb: list[str], i1: int, i2: int, j1: int, j2: int, threshold: float
) -> list[tuple[int | None, int | None]]:
    n, m = i2 - i1, j2 - j1
    if n * m > MAX_ALIGN_CELLS:
        return _align_gap_positional(ka, kb, i1, i2, j1, j2, threshold)
    sims: dict[tuple[int, int], float] = {}

    def sim(i: int, j: int) -> float:
        cached = sims.get((i, j))
        if cached is None:
            cached = sims[(i, j)] = similarity(ka[i1 + i], kb[j1 + j])
        return cached

    # best[i][j] = best total similarity aligning old[:i] with new[:j]
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            score = max(best[i - 1][j], best[i][j - 1])
            s = sim(i - 1, j - 1)
            if s >= threshold:
                score = max(score, best[i - 1][j - 1] + s)
            best[i][j] = score
    matches: list[tuple[int, int]] = []
    i, j = n, m
    while i > 0 and j > 0:
        s = sim(i - 1, j - 1)
        if s >= threshold and best[i][j] == best[i - 1][j - 1] + s:
            matches.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif best[i][j] == best[i - 1][j]:
            i -= 1
        else:
            j -= 1
    matches.reverse()
    out: list[tuple[int | None, int | None]] = []
    pi = pj = 0
    for mi, mj in matches + [(n, m)]:
        out.extend((i1 + k, None) for k in range(pi, mi))
        out.extend((None, j1 + k) for k in range(pj, mj))
        if mi < n:
            out.append((i1 + mi, j1 + mj))
        pi, pj = mi + 1, mj + 1
    return out


def _align_gap_positional(
    ka: list[str], kb: list[str], i1: int, i2: int, j1: int, j2: int, threshold: float
) -> list[tuple[int | None, int | None]]:
    """Fallback for huge gaps: pair item k with item k when similar, else delete/insert."""
    out: list[tuple[int | None, int | None]] = []
    n, m = i2 - i1, j2 - j1
    for k in range(max(n, m)):
        has_old, has_new = k < n, k < m
        if has_old and has_new and similarity(ka[i1 + k], kb[j1 + k]) >= threshold:
            out.append((i1 + k, j1 + k))
            continue
        if has_old:
            out.append((i1 + k, None))
        if has_new:
            out.append((None, j1 + k))
    return out


# -- block / unit diff -----------------------------------------------------------------
def diff_blocks(old: Sequence[Block], new: Sequence[Block]) -> list[BlockChange]:
    changes: list[BlockChange] = []
    for i, j in align(old, new, lambda b: b.text, BLOCK_SIM):
        if i is None:
            changes.append(BlockChange("insert", None, new[j]))  # type: ignore[index]
        elif j is None:
            changes.append(BlockChange("delete", old[i], None))
        elif old[i] == new[j]:
            changes.append(BlockChange("equal", old[i], new[j]))
        else:
            changes.append(BlockChange("modify", old[i], new[j], inline_diff(old[i].text, new[j].text)))
    return changes


def _unit_changes(old: Sequence[Unit], new: Sequence[Unit], threshold: float) -> list[UnitChange]:
    out: list[UnitChange] = []
    for i, j in align(old, new, lambda u: u.signature, threshold):
        if i is None:
            u = new[j]  # type: ignore[index]
            out.append(UnitChange("insert", None, u, tuple(BlockChange("insert", None, b) for b in u.blocks)))
        elif j is None:
            u = old[i]
            out.append(UnitChange("delete", u, None, tuple(BlockChange("delete", b, None) for b in u.blocks)))
        else:
            blocks = tuple(diff_blocks(old[i].blocks, new[j].blocks))
            changed = any(b.op != "equal" for b in blocks) or old[i].title != new[j].title
            out.append(UnitChange("modify" if changed else "equal", old[i], new[j], blocks))
    return out


def _detect_moves(changes: list[UnitChange]) -> list[UnitChange]:
    """Turn a deleted slide + an identical inserted slide into a single ``move``."""
    deleted: dict[str, list[int]] = {}
    for idx, ch in enumerate(changes):
        if ch.op == "delete" and ch.old is not None and ch.old.signature:
            deleted.setdefault(ch.old.signature, []).append(idx)
    drop: set[int] = set()
    result = list(changes)
    for idx, ch in enumerate(changes):
        if ch.op == "insert" and ch.new is not None and deleted.get(ch.new.signature):
            src = deleted[ch.new.signature].pop(0)
            drop.add(src)
            old_unit = changes[src].old
            blocks = tuple(BlockChange("equal", b, b) for b in ch.new.blocks)
            result[idx] = UnitChange("move", old_unit, ch.new, blocks)
    return [c for k, c in enumerate(result) if k not in drop]


MAX_PAIR_CANDIDATES = 150


def _pair_moved_edits(changes: list[UnitChange]) -> list[UnitChange]:
    """Pair leftover deleted/inserted slides that are similar: a slide that was both moved and edited.

    The order-preserving alignment cannot match a slide that changed position, so it shows up
    as one delete plus one insert. Pair those greedily by similarity and report an edit.
    """
    dels = [i for i, c in enumerate(changes) if c.op == "delete" and c.old is not None and c.old.signature]
    ins = [i for i, c in enumerate(changes) if c.op == "insert" and c.new is not None and c.new.signature]
    if not dels or not ins or len(dels) > MAX_PAIR_CANDIDATES or len(ins) > MAX_PAIR_CANDIDATES:
        return changes
    scored = sorted(
        (
            (similarity(changes[d].old.signature, changes[i].new.signature), d, i)  # type: ignore[union-attr]
            for d in dels
            for i in ins
        ),
        reverse=True,
    )
    used_d: set[int] = set()
    used_i: set[int] = set()
    result = list(changes)
    for score, d, i in scored:
        if score < UNIT_SIM:
            break
        if d in used_d or i in used_i:
            continue
        used_d.add(d)
        used_i.add(i)
        old_u, new_u = changes[d].old, changes[i].new
        assert old_u is not None and new_u is not None
        result[i] = UnitChange("modify", old_u, new_u, tuple(diff_blocks(old_u.blocks, new_u.blocks)))
    return [c for k, c in enumerate(result) if k not in used_d]


def _stats(units: Sequence[UnitChange]) -> DiffStats:
    added = removed = modified = 0
    ua = ur = um = umv = 0
    for u in units:
        if u.op == "insert":
            ua += 1
        elif u.op == "delete":
            ur += 1
        elif u.op == "move":
            umv += 1
        elif u.op == "modify":
            um += 1
        if u.op in ("modify", "equal", "move"):
            for b in u.blocks:
                added += b.op == "insert"
                removed += b.op == "delete"
                modified += b.op == "modify"
        else:
            added += sum(b.op == "insert" for b in u.blocks)
            removed += sum(b.op == "delete" for b in u.blocks)
    return DiffStats(added, removed, modified, ua, ur, um, umv)


def diff_documents(old: ExtractedDoc, new: ExtractedDoc) -> DocDiff:
    """Diff two extracted documents of the same kind."""
    if old.kind != new.kind:
        raise ValueError("cannot diff documents of different kinds")
    if old.kind == "word":
        o = old.units[0] if old.units else Unit(1, "", ())
        n = new.units[0] if new.units else Unit(1, "", ())
        blocks = tuple(diff_blocks(o.blocks, n.blocks))
        op = "modify" if any(b.op != "equal" for b in blocks) else "equal"
        units: list[UnitChange] = [UnitChange(op, o, n, blocks)]
    else:
        units = _pair_moved_edits(_detect_moves(_unit_changes(old.units, new.units, UNIT_SIM)))
    return DocDiff(old.kind, tuple(units), _stats(units))
