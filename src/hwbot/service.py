"""Business logic: submissions, versions, review comments and comparison reports.

This layer knows nothing about Slack. Every method either returns a result or raises a
:class:`~hwbot.errors.UserError` whose message is safe to show to the user.
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterator, Sequence

from . import db as dbm
from .db import Comment, Database, Document, Event, Version
from .diffing import diff_documents
from .errors import BusyError, ConflictError, InvalidFile, NotFoundError, ToolError, UsageError, UserError
from .extract import ExtractedDoc, extract_file, validate_extension
from .render import ReportComment, ReportMeta, Thumbs, build_report_html, split_comments, summarize
from .storage import BlobStore, StagedBlob
from .textutil import MAX_COMMENT_CHARS, MAX_NOTE_CHARS, clean_optional, clean_text, normalize_name, safe_filename
from .thumbs import ThumbnailCache
from .tools import ChromePdf, Soffice


MAX_VERSIONS_PER_DOC = 200
MAX_COMMENTS_PER_DOC = 2000


class JobLimiter:
    """Bounds concurrent heavy jobs (LibreOffice/Chrome). Waiters give up after ``wait`` seconds."""

    def __init__(self, max_concurrent: int, wait_seconds: float) -> None:
        self._sem = threading.BoundedSemaphore(max_concurrent)
        self._wait = wait_seconds

    @contextmanager
    def slot(self) -> Iterator[None]:
        if not self._sem.acquire(timeout=self._wait):
            raise BusyError("The bot is busy with other jobs. Please try again shortly.")
        try:
            yield
        finally:
            self._sem.release()


@dataclass(frozen=True)
class SubmitResult:
    doc: Document
    version: Version
    is_new_doc: bool
    open_comments: list[Comment]


@dataclass(frozen=True)
class DocSummary:
    doc: Document
    latest: Version
    open_count: int


@dataclass(frozen=True)
class DocDetail:
    doc: Document
    versions: list[Version]
    comments: list[Comment]
    events: dict[int, list[Event]] = field(default_factory=dict)  # comment number -> its history (todo views only)


@dataclass(frozen=True)
class CompareResult:
    pdf: bytes
    filename: str
    summary: str
    doc: Document
    old_version: int
    new_version: int
    open_count: int
    has_changes: bool
    # incremental comment view (see render.CommentSections); open_count == open_prev + open_old + open_mid
    open_prev: int = 0     # raised before the older version, still open as of the newer one
    open_old: int = 0      # raised on the older version, still open as of the newer one
    open_mid: int = 0      # raised on versions between the two, still open
    resolved_old: int = 0  # raised on the older version and resolved by the newer one
    raised_old: int = 0    # all comments raised on the older version


class Service:
    def __init__(
        self,
        db: Database,
        blobs: BlobStore,
        soffice: Soffice,
        chrome: ChromePdf,
        thumbs: ThumbnailCache,
        limiter: JobLimiter,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db, self.blobs, self.soffice = db, blobs, soffice
        self.chrome, self.thumbs, self.limiter, self.clock = chrome, thumbs, limiter, clock

    # -- helpers ----------------------------------------------------------------------
    def _now(self) -> int:
        return int(self.clock())

    @staticmethod
    def _find_doc(conn, channel_id: str, name: str) -> Document:
        _, key = normalize_name(name)
        row = conn.execute("SELECT * FROM documents WHERE channel_id=? AND name_key=?", (channel_id, key)).fetchone()
        if row is None:
            raise NotFoundError(f"No file named `{name}` was found. Send `/hw list` to see the files in this channel.")
        return dbm.to_document(row)

    @staticmethod
    def _versions(conn, doc: Document) -> list[Version]:
        rows = conn.execute(
            "SELECT * FROM versions WHERE channel_id=? AND doc_id=? ORDER BY version", (doc.channel_id, doc.id)
        ).fetchall()
        return [dbm.to_version(r) for r in rows]

    @staticmethod
    def _events(conn, doc: Document) -> dict[int, list[Event]]:
        """The history of every comment of ``doc``, keyed by comment number."""
        events: dict[int, list[Event]] = {}
        for row in conn.execute("SELECT * FROM events WHERE channel_id=? AND doc_id=? ORDER BY id", (doc.channel_id, doc.id)):
            ev = dbm.to_event(row)
            events.setdefault(ev.comment_idx, []).append(ev)
        return events

    @staticmethod
    def _comments(conn, doc: Document) -> list[Comment]:
        rows = conn.execute(
            "SELECT * FROM comments WHERE channel_id=? AND doc_id=? ORDER BY idx", (doc.channel_id, doc.id)
        ).fetchall()
        return [dbm.to_comment(r) for r in rows]

    # -- which channels the bot is switched on in --------------------------------------------
    def channel_enabled(self, channel_id: str) -> bool:
        """One primary-key read. Checked before anything else happens in a channel."""
        with self.db.connect() as conn:
            return conn.execute("SELECT 1 FROM channels WHERE channel_id=?", (channel_id,)).fetchone() is not None

    def enable_channel(self, channel_id: str, user_id: str) -> bool:
        """Switch the bot on here. ``False`` if it already was (nothing changes then)."""
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO channels (channel_id, enabled_by, enabled_at) VALUES (?, ?, ?)",
                (channel_id, user_id, self._now()),
            )
            return cur.rowcount == 1

    def disable_channel(self, channel_id: str) -> bool:
        """Switch the bot off here. Only the switch goes: documents, versions and comments stay. ``False`` if it was off."""
        with self.db.transaction() as conn:
            return conn.execute("DELETE FROM channels WHERE channel_id=?", (channel_id,)).rowcount == 1

    # -- submit -----------------------------------------------------------------------
    def is_known_slack_file(self, channel_id: str, slack_file_id: str) -> bool:
        """Was this Slack file already submitted in this channel? (The same file shared elsewhere does not count.)"""
        with self.db.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM versions WHERE channel_id=? AND slack_file_id=?", (channel_id, slack_file_id)
            ).fetchone() is not None

    def submit(
        self, channel_id: str, user_id: str, raw_name: str, staged: StagedBlob, filename: str,
        slack_file_id: str | None = None,
    ) -> SubmitResult:
        """Validate and store ``staged`` as the next version of document ``raw_name``."""
        name, key = normalize_name(raw_name)
        ext = validate_extension(filename)
        extracted = self._extract(staged, filename)
        try:
            with self.db.transaction() as conn:
                row = conn.execute("SELECT * FROM documents WHERE channel_id=? AND name_key=?", (channel_id, key)).fetchone()
                is_new = row is None
                if is_new:
                    cur = conn.execute(
                        "INSERT INTO documents(channel_id, name, name_key, owner_id, kind, created_at) VALUES (?,?,?,?,?,?)",
                        (channel_id, name, key, user_id, extracted.kind, self._now()),
                    )
                    doc = Document(cur.lastrowid, channel_id, name, user_id, extracted.kind, self._now())
                else:
                    doc = dbm.to_document(row)
                    if doc.kind != extracted.kind:
                        label = "Word" if doc.kind == "word" else "PPT"
                        raise ConflictError(f"`{doc.name}` was submitted as {label}; a different type of file cannot be submitted to it.")
                versions = self._versions(conn, doc)
                latest = versions[-1] if versions else None
                if latest is not None and latest.sha256 == staged.sha256:
                    raise ConflictError(f"This file is identical to v{latest.version}, so no new version was created.")
                number = (latest.version + 1) if latest else 1
                if number > MAX_VERSIONS_PER_DOC:
                    raise ConflictError(f"`{doc.name}` has reached the limit of {MAX_VERSIONS_PER_DOC} versions. Please use a different name to keep submitting.")
                self.blobs.adopt(staged)
                self.blobs.write_extracted(staged.sha256, extracted.to_json())
                cur = conn.execute(
                    "INSERT INTO versions(doc_id, version, sha256, ext, size, original_filename, submitted_by, submitted_at,"
                    " slack_file_id, channel_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (doc.id, number, staged.sha256, ext, staged.size, safe_filename(filename), user_id, self._now(),
                     slack_file_id, channel_id),
                )
                version = Version(cur.lastrowid, doc.id, number, staged.sha256, ext, staged.size, safe_filename(filename),
                                  user_id, self._now(), slack_file_id, channel_id)
                open_comments = [c for c in self._comments(conn, doc) if c.is_open]
        except sqlite3.IntegrityError as exc:  # same Slack file delivered twice, or a racing duplicate
            raise ConflictError("This file has already been submitted.") from exc
        return SubmitResult(doc, version, is_new, open_comments)

    def _extract(self, staged: StagedBlob, filename: str) -> ExtractedDoc:
        with self.limiter.slot():
            work = self.blobs.make_workdir()
            try:
                return extract_file(staged.path, filename, self.soffice, work)
            finally:
                shutil.rmtree(work, ignore_errors=True)

    # -- queries ----------------------------------------------------------------------
    def find_document(self, channel_id: str, name: str) -> Document | None:
        """The document called ``name`` in the channel, or ``None`` (a syntactically bad name also gives ``None``)."""
        try:
            _, key = normalize_name(name)
        except UserError:
            return None
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM documents WHERE channel_id=? AND name_key=?", (channel_id, key)).fetchone()
        return dbm.to_document(row) if row else None

    def documents_of_kind(self, channel_id: str, kind: str) -> list[DocSummary]:
        """Every document of the given kind in the channel, most recently updated first."""
        items = [s for s in self.list_docs(channel_id) if s.doc.kind == kind]
        return sorted(items, key=lambda s: s.latest.submitted_at, reverse=True)

    def list_docs(self, channel_id: str) -> list[DocSummary]:
        with self.db.connect() as conn:
            docs = [dbm.to_document(r) for r in conn.execute(
                "SELECT * FROM documents WHERE channel_id=? ORDER BY name_key", (channel_id,))]
            out = []
            for doc in docs:
                latest = self._versions(conn, doc)[-1]
                n_open = conn.execute(
                    "SELECT COUNT(*) FROM comments WHERE channel_id=? AND doc_id=? AND resolved_in_version IS NULL",
                    (channel_id, doc.id),
                ).fetchone()[0]
                out.append(DocSummary(doc, latest, n_open))
            return out

    def doc_detail(self, channel_id: str, name: str) -> DocDetail:
        with self.db.connect() as conn:
            doc = self._find_doc(conn, channel_id, name)
            return DocDetail(doc, self._versions(conn, doc), self._comments(conn, doc))

    def comment_history(self, channel_id: str, name: str) -> tuple[DocDetail, dict[int, list[Event]]]:
        with self.db.connect() as conn:
            doc = self._find_doc(conn, channel_id, name)
            return DocDetail(doc, self._versions(conn, doc), self._comments(conn, doc)), self._events(conn, doc)

    def todo(self, channel_id: str, name: str) -> DocDetail:
        """Open comments for ``name`` (the carried-over to-do list)."""
        detail, events = self.comment_history(channel_id, name)
        return DocDetail(detail.doc, detail.versions, [c for c in detail.comments if c.is_open], events)

    def todo_all(self, channel_id: str) -> list[DocDetail]:
        """Every document in the channel that still has open comments (with only those comments)."""
        with self.db.connect() as conn:
            out = []
            for row in conn.execute("SELECT * FROM documents WHERE channel_id=? ORDER BY name_key", (channel_id,)):
                doc = dbm.to_document(row)
                open_comments = [c for c in self._comments(conn, doc) if c.is_open]
                if open_comments:
                    out.append(DocDetail(doc, [], open_comments, self._events(conn, doc)))
            return out

    def resolved_history(self, channel_id: str, name: str) -> tuple[DocDetail, dict[int, list[Event]]]:
        """``name`` with only its resolved comments, plus their events (who resolved, note)."""
        detail, events = self.comment_history(channel_id, name)
        return DocDetail(detail.doc, detail.versions, [c for c in detail.comments if not c.is_open]), events

    def resolved_all(self, channel_id: str) -> list[tuple[DocDetail, dict[int, list[Event]]]]:
        """Every document of the channel that has resolved comments (with only those comments)."""
        names = [d.name for d in self.list_docs_plain(channel_id)]
        out = []
        for name in names:
            detail, events = self.resolved_history(channel_id, name)
            if detail.comments:
                out.append((detail, events))
        return out

    def list_docs_plain(self, channel_id: str) -> list[Document]:
        with self.db.connect() as conn:
            return [dbm.to_document(r) for r in conn.execute(
                "SELECT * FROM documents WHERE channel_id=? ORDER BY name_key", (channel_id,))]

    # -- comments ---------------------------------------------------------------------
    def add_comment(self, channel_id: str, name: str, user_id: str, text: str) -> tuple[Document, Comment]:
        doc, comments = self.add_comments(channel_id, name, user_id, [text])
        return doc, comments[0]

    def add_comments(
        self, channel_id: str, name: str, user_id: str, texts: Sequence[str]
    ) -> tuple[Document, list[Comment]]:
        """Add several comments to the latest version in one transaction (all of them or none)."""
        bodies = [clean_text(t, MAX_COMMENT_CHARS, "comment text") for t in texts]
        if not bodies:
            raise UsageError("The comment text cannot be empty.")
        with self.db.transaction() as conn:
            doc = self._find_doc(conn, channel_id, name)
            latest = self._versions(conn, doc)[-1].version
            first = conn.execute(
                "SELECT COALESCE(MAX(idx), 0) + 1 FROM comments WHERE channel_id=? AND doc_id=?", (channel_id, doc.id)
            ).fetchone()[0]
            if first + len(bodies) - 1 > MAX_COMMENTS_PER_DOC:
                raise ConflictError(f"`{doc.name}` has reached the limit of {MAX_COMMENTS_PER_DOC} comments.")
            now = self._now()
            added: list[Comment] = []
            for offset, body in enumerate(bodies):
                idx = first + offset
                cur = conn.execute(
                    "INSERT INTO comments(doc_id, idx, created_in_version, text, author_id, created_at, channel_id)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (doc.id, idx, latest, body, user_id, now, channel_id),
                )
                conn.execute(
                    "INSERT INTO events(doc_id, comment_idx, action, actor_id, version_at, note, at, channel_id)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (doc.id, idx, "create", user_id, latest, "", now, channel_id),
                )
                added.append(Comment(cur.lastrowid, doc.id, idx, latest, body, user_id, now, None, None, None, channel_id))
            return doc, added

    def resolve(self, channel_id: str, name: str, idx: int, user_id: str, note: str = "") -> tuple[Document, Comment]:
        return self._transition(channel_id, name, idx, user_id, note, resolving=True)

    def reopen(self, channel_id: str, name: str, idx: int, user_id: str, note: str = "") -> tuple[Document, Comment]:
        return self._transition(channel_id, name, idx, user_id, note, resolving=False)

    def _transition(self, channel_id: str, name: str, idx: int, user_id: str, note: str, resolving: bool):
        note = clean_optional(note, MAX_NOTE_CHARS, "note")
        with self.db.transaction() as conn:
            doc = self._find_doc(conn, channel_id, name)
            row = conn.execute(
                "SELECT * FROM comments WHERE channel_id=? AND doc_id=? AND idx=?", (channel_id, doc.id, idx)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"`{doc.name}` has no comment #{idx}.")
            comment = dbm.to_comment(row)
            latest = self._versions(conn, doc)[-1].version
            now = self._now()
            if resolving:
                if not comment.is_open:
                    raise ConflictError(f"#{idx} was already resolved in v{comment.resolved_in_version} by <@{comment.resolved_by}>.")
                conn.execute(
                    "UPDATE comments SET resolved_in_version=?, resolved_by=?, resolved_at=? WHERE id=? AND channel_id=?",
                    (latest, user_id, now, comment.id, channel_id),
                )
                updated = Comment(comment.id, doc.id, idx, comment.created_in_version, comment.text, comment.author_id,
                                  comment.created_at, latest, user_id, now, channel_id)
            else:
                if comment.is_open:
                    raise ConflictError(f"#{idx} is not resolved yet, so there is nothing to reopen.")
                conn.execute(
                    "UPDATE comments SET resolved_in_version=NULL, resolved_by=NULL, resolved_at=NULL WHERE id=? AND channel_id=?",
                    (comment.id, channel_id),
                )
                updated = Comment(comment.id, doc.id, idx, comment.created_in_version, comment.text, comment.author_id,
                                  comment.created_at, None, None, None, channel_id)
            conn.execute(
                "INSERT INTO events(doc_id, comment_idx, action, actor_id, version_at, note, at, channel_id)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (doc.id, idx, "resolve" if resolving else "reopen", user_id, latest, note, now, channel_id),
            )
            return doc, updated

    # -- compare ----------------------------------------------------------------------
    def compare(self, channel_id: str, name: str, a: int | None = None, b: int | None = None) -> CompareResult:
        detail = self.doc_detail(channel_id, name)
        by_number = {v.version: v for v in detail.versions}
        if a is None or b is None:
            if len(detail.versions) < 2:
                raise ConflictError(f"`{detail.doc.name}` only has v1, so there is nothing to compare yet.")
            a, b = detail.versions[-2].version, detail.versions[-1].version
        for number in (a, b):
            if number not in by_number:
                have = ", ".join(f"v{v.version}" for v in detail.versions)
                raise NotFoundError(f"`{detail.doc.name}` has no v{number}. Available versions: {have}.")
        if a > b:  # always compare older -> newer, whatever order the user typed
            a, b = b, a
        old_v, new_v = by_number[a], by_number[b]
        report_comments = [
            ReportComment(c.idx, c.created_in_version, c.text, c.open_after(new_v.version))
            for c in detail.comments if c.created_in_version < new_v.version
        ]
        sections = split_comments(report_comments, old_v.version, new_v.version)
        with self.limiter.slot():
            old_doc, new_doc = self._load(old_v), self._load(new_v)
            diff = diff_documents(old_doc, new_doc)
            thumbs = self._thumbs(detail.doc, old_v, new_v, old_doc, new_doc) if diff.kind == "ppt" and diff.has_changes else Thumbs()
            meta = ReportMeta(
                detail.doc.name, detail.doc.kind, old_v.version, new_v.version, old_v.original_filename,
                new_v.original_filename, _fmt_time(old_v.submitted_at), _fmt_time(new_v.submitted_at),
            )
            pdf = self.chrome.render(build_report_html(diff, meta, report_comments, thumbs))
        return CompareResult(
            pdf, f"{detail.doc.name}_v{old_v.version}-v{new_v.version}.pdf", summarize(diff), detail.doc,
            old_v.version, new_v.version, sections.open_total, diff.has_changes,
            len(sections.before_old_open), len(sections.open_old), len(sections.between_open),
            len(sections.resolved_old), len(sections.raised_in_old),
        )

    def _load(self, version: Version) -> ExtractedDoc:
        raw = self.blobs.read_extracted(version.sha256)
        if raw is not None:
            try:
                return ExtractedDoc.from_json(raw)
            except ValueError:
                pass  # corrupt cache: fall through and rebuild it from the original file
        if not self.blobs.has_blob(version.sha256):
            raise NotFoundError(f"The original file of v{version.version} is missing, so it cannot be compared.")
        work = self.blobs.make_workdir()
        try:
            extracted = extract_file(self.blobs.blob_path(version.sha256), f"x.{version.ext}", self.soffice, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.blobs.write_extracted(version.sha256, extracted.to_json())
        return extracted

    def _thumbs(self, doc: Document, old_v: Version, new_v: Version, old_doc: ExtractedDoc, new_doc: ExtractedDoc) -> Thumbs:
        try:
            old = self.thumbs.get(old_v.sha256, old_v.ext, len(old_doc.units))
            new = self.thumbs.get(new_v.sha256, new_v.ext, len(new_doc.units))
        except (ToolError, InvalidFile) as exc:
            return Thumbs(note=f"Thumbnails were not generated: {exc.message}")
        return Thumbs(old=old, new=new)


def _fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
