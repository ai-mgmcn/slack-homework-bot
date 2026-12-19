"""Turn an uploaded Office file into an :class:`ExtractedDoc`, validating it on the way."""

from __future__ import annotations

import shutil
from pathlib import Path

from ..errors import InvalidFile
from ..textutil import file_ext
from ..tools import Soffice
from .docx import extract_docx
from .model import Block, ExtractedDoc, Unit
from .pptx import extract_pptx
from . import ziputil
from .ziputil import check_zip, detect_ooxml_kind, sniff

ALLOWED_EXTS = ("docx", "doc", "pptx", "ppt")
_FAMILY = {"docx": "word", "doc": "word", "pptx": "ppt", "ppt": "ppt"}
_MODERN = {"doc": "docx", "ppt": "pptx"}

__all__ = ["ALLOWED_EXTS", "Block", "ExtractedDoc", "Unit", "extract_file", "file_kind", "validate_extension"]


def file_kind(filename: str) -> str | None:
    """``"word"`` / ``"ppt"`` for a supported filename, else ``None`` (never raises)."""
    return _FAMILY.get(file_ext(filename))


def validate_extension(filename: str) -> str:
    """Return the lower-case extension or raise :class:`InvalidFile`."""
    ext = file_ext(filename)
    if ext not in ALLOWED_EXTS:
        raise InvalidFile("Only Word (.docx/.doc) and PowerPoint (.pptx/.ppt) files are supported.")
    return ext


def _extract_ooxml(path: Path, family: str) -> ExtractedDoc:
    kind = detect_ooxml_kind(check_zip(path))
    if kind != family:
        raise InvalidFile("The file extension does not match its content (for example a PowerPoint renamed to .docx).")
    return extract_docx(path) if kind == "word" else extract_pptx(path)


def extract_file(path: Path, filename: str, soffice: Soffice, workdir: Path) -> ExtractedDoc:
    """Validate ``path`` and extract its text. ``workdir`` is scratch space owned by the caller.

    Legacy ``.doc``/``.ppt`` files are converted with LibreOffice first.
    """
    ext = validate_extension(filename)
    family = _FAMILY[ext]
    container = sniff(path)
    if container == "zip":
        return _extract_ooxml(path, family)
    # OLE compound file: only legacy .doc/.ppt are legitimate.
    if ext not in _MODERN:
        raise InvalidFile("The file extension does not match its content (this is a legacy-format file). Please save it as .docx/.pptx and submit again.")
    ziputil.check_ole_header(path)
    src = workdir / f"legacy.{ext}"
    shutil.copyfile(path, src)
    converted = soffice.convert(src, _MODERN[ext], workdir)
    result = _extract_ooxml(converted, family)
    # LibreOffice "converts" some corrupt legacy files into a blank document. A legacy file we cannot verify
    # and that yields nothing readable is treated as corrupt rather than stored as an empty version.
    if (family == "word" and result.block_count == 0) or (family == "ppt" and not result.units):
        raise InvalidFile("No readable content was found in this legacy file; it may be damaged. "
                          "Please save it as .docx/.pptx and submit again.")
    return result
