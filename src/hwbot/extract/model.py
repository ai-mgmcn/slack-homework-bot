"""Format-neutral document model shared by the extractors, the diff engine and the renderer."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

# Hard limits so a pathological document can never exhaust memory or CPU.
MAX_BLOCKS = 30_000
MAX_CHARS = 4_000_000
MAX_UNITS = 2_000

BLOCK_KINDS = frozenset({"heading", "para", "list", "table_row", "note", "image", "chart", "smartart", "unknown"})
DOC_KINDS = frozenset({"word", "ppt"})


@dataclass(frozen=True)
class Block:
    """A paragraph-like piece of content (a paragraph, a table row, a text box line...)."""

    kind: str
    text: str


@dataclass(frozen=True)
class Unit:
    """A top-level division: the whole body for Word, one slide for PPT."""

    index: int  # 1-based
    title: str
    blocks: tuple[Block, ...]

    @property
    def signature(self) -> str:
        return "\n".join(b.text for b in self.blocks)


@dataclass(frozen=True)
class ExtractedDoc:
    kind: str  # "word" | "ppt"
    units: tuple[Unit, ...]

    @property
    def block_count(self) -> int:
        return sum(len(u.blocks) for u in self.units)

    def to_json(self) -> str:
        return json.dumps(
            {
                "v": 1,
                "kind": self.kind,
                "units": [
                    {"i": u.index, "t": u.title, "b": [[b.kind, b.text] for b in u.blocks]} for u in self.units
                ],
            },
            ensure_ascii=False,
        )

    @staticmethod
    def from_json(raw: str) -> "ExtractedDoc":
        """Parse and strictly validate cached JSON. Raises ``ValueError`` on any problem."""
        try:
            data: Any = json.loads(raw)
            if data["v"] != 1 or data["kind"] not in DOC_KINDS:
                raise ValueError("unsupported cache version/kind")
            units = []
            for u in data["units"]:
                blocks = []
                for kind, text in u["b"]:
                    if kind not in BLOCK_KINDS or not isinstance(text, str):
                        raise ValueError("bad block")
                    blocks.append(Block(kind, text))
                if not isinstance(u["i"], int) or not isinstance(u["t"], str):
                    raise ValueError("bad unit")
                units.append(Unit(u["i"], u["t"], tuple(blocks)))
            return ExtractedDoc(data["kind"], tuple(units))
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid extracted cache: {exc}") from exc


class Budget:
    """Tracks how much content an extractor has produced and enforces the hard limits."""

    def __init__(self) -> None:
        self.blocks = 0
        self.chars = 0

    def add(self, text: str) -> None:
        from ..errors import InvalidFile

        self.blocks += 1
        self.chars += len(text)
        if self.blocks > MAX_BLOCKS or self.chars > MAX_CHARS:
            raise InvalidFile("The document has too much content to process (please split it up and submit again).")


def normalize_ws(text: str) -> str:
    """Collapse every run of whitespace (including tabs and vertical tabs) to one space."""
    return " ".join(text.split())
