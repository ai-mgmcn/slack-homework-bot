"""Pre-flight checks for OOXML (zip) files, run before any parser touches the content."""

from __future__ import annotations

import shutil
import zipfile
import zlib
from pathlib import Path

from lxml import etree

from ..errors import InvalidFile

MAX_ENTRIES = 5_000
MAX_TOTAL_UNCOMPRESSED = 200 * 1024 * 1024
MAX_ENTRY_UNCOMPRESSED = 100 * 1024 * 1024
MAX_RATIO = 100  # per entry, uncompressed / compressed
_READ_CHUNK = 64 * 1024

ZIP_MAGIC = b"PK\x03\x04"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def sniff(path: Path) -> str:
    """Return ``"zip"``, ``"ole"`` or raise :class:`InvalidFile` for anything else."""
    with open(path, "rb") as fh:
        head = fh.read(8)
    if head.startswith(ZIP_MAGIC):
        return "zip"
    if head.startswith(OLE_MAGIC):
        return "ole"
    raise InvalidFile(
        "This is not a valid Word/PowerPoint file. Please upload the original .docx/.pptx "
        "(or .doc/.ppt) file, not a web page, a screenshot or an encrypted file."
    )


def check_ole_header(path: Path) -> None:
    """Reject a file that only starts with the OLE magic bytes but has no valid compound-file header.

    LibreOffice would otherwise import such garbage as plain text and we would store it as a document.
    """
    with open(path, "rb") as fh:
        head = fh.read(32)
    # offset 26: major version (3 or 4); offset 28: byte-order mark 0xFFFE (little endian)
    if len(head) < 32 or head[26:28] not in (b"\x03\x00", b"\x04\x00") or head[28:30] != b"\xfe\xff":
        raise InvalidFile("This legacy Word/PowerPoint file is damaged or not a real .doc/.ppt file. "
                          "Please save it as .docx/.pptx and submit again.")


def check_zip(path: Path) -> frozenset[str]:
    """Validate zip structure/size and return the set of member names.

    Measures actual decompressed byte counts rather than trusting central-directory headers,
    so spoofed zip bombs are caught alongside oversized entries and corrupt archives.
    """
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ENTRIES:
                raise InvalidFile("The file structure is abnormal (too many internal entries).")
            total = 0
            for info in infos:
                if info.file_size > MAX_ENTRY_UNCOMPRESSED or total + info.file_size > MAX_TOTAL_UNCOMPRESSED:
                    raise InvalidFile("The file is too large once uncompressed and was rejected.")
                if info.compress_size and info.file_size / info.compress_size > MAX_RATIO and info.file_size > 1_000_000:
                    raise InvalidFile("The file has an abnormal compression ratio and was rejected.")
                if info.is_dir():
                    continue
                actual = 0
                with zf.open(info) as fh:
                    while True:
                        chunk = fh.read(_READ_CHUNK)
                        if not chunk:
                            break
                        actual += len(chunk)
                        total += len(chunk)
                        if actual > MAX_ENTRY_UNCOMPRESSED or total > MAX_TOTAL_UNCOMPRESSED:
                            raise InvalidFile("The file is too large once uncompressed and was rejected.")
                        if info.compress_size and actual / info.compress_size > MAX_RATIO and actual > 1_000_000:
                            raise InvalidFile("The file has an abnormal compression ratio and was rejected.")
            return frozenset(info.filename for info in infos)
    except zipfile.BadZipFile as exc:
        raise InvalidFile("The file is corrupted or is not a valid Office file.") from exc
    except (OSError, EOFError, NotImplementedError, RuntimeError, zlib.error) as exc:
        # encrypted members, unsupported compression, truncated reads ...
        raise InvalidFile("The file cannot be read (it may be encrypted or corrupted).") from exc


def detect_ooxml_kind(members: frozenset[str]) -> str:
    """``"word"`` or ``"ppt"`` based on required package members."""
    if "word/document.xml" in members:
        return "word"
    if "ppt/presentation.xml" in members:
        return "ppt"
    raise InvalidFile("This is an archive, but not a Word or PowerPoint document.")


_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_REL_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


def strip_external_links(src: Path, dst: Path) -> int:
    """Copy an OOXML package to ``dst`` without its external relationships.

    A document can reference remote or *local* files (linked pictures, OLE links, templates).
    LibreOffice would resolve those while rendering, which could leak server-side files into a
    thumbnail, so the copy that is handed to it has every non-hyperlink external link removed.
    Returns the number of relationships dropped. ``src`` must already have passed :func:`check_zip`.
    """
    dropped = 0
    try:
        with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                if info.is_dir():
                    continue
                if info.filename.endswith(".rels"):
                    try:
                        root = etree.fromstring(zin.read(info), _REL_PARSER)
                    except etree.XMLSyntaxError as exc:
                        raise InvalidFile("The internal structure of the file is corrupted.") from exc
                    for rel in list(root.iter(f"{{{_REL_NS}}}Relationship")):
                        if rel.get("TargetMode") == "External" and not (rel.get("Type") or "").endswith("/hyperlink"):
                            root.remove(rel)
                            dropped += 1
                    zout.writestr(info.filename, etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True))
                else:
                    with zin.open(info) as fin, zout.open(info.filename, "w") as fout:
                        shutil.copyfileobj(fin, fout, 1024 * 256)
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, NotImplementedError) as exc:
        raise InvalidFile("The file is corrupted or cannot be read.") from exc
    return dropped
