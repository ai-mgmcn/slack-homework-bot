from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from conftest import FakeChrome, FakeThumbs, make_docx, make_pptx, png_bytes, submit_file
from hwbot.errors import BusyError, ConflictError, InvalidFile, NotFoundError, ToolError, UsageError
from hwbot.service import JobLimiter, Service


@pytest.fixture
def v1(tmp_path):
    return make_docx(tmp_path / "v1.docx", [("h1", "Title"), ("p", "First version content")])


@pytest.fixture
def v2(tmp_path):
    return make_docx(tmp_path / "v2.docx", [("h1", "Title"), ("p", "Second version content with more words")])


@pytest.fixture
def v3(tmp_path):
    return make_docx(tmp_path / "v3.docx", [("h1", "Title"), ("p", "Third version")])


class TestSubmit:
    def test_first_and_next_versions(self, service, v1, v2):
        r1 = submit_file(service, v1)
        assert r1.is_new_doc and r1.version.version == 1 and r1.doc.kind == "word" and r1.open_comments == []
        r2 = submit_file(service, v2)
        assert not r2.is_new_doc and r2.version.version == 2 and r2.doc.id == r1.doc.id
        assert service.blobs.has_blob(r2.version.sha256) and service.blobs.read_extracted(r2.version.sha256)

    def test_name_is_case_insensitive_per_channel(self, service, v1, v2):
        submit_file(service, v1, name="Essay")
        assert submit_file(service, v2, name="essay").version.version == 2
        other_channel = submit_file(service, v1, name="essay", channel="C2")
        assert other_channel.is_new_doc and other_channel.version.version == 1

    def test_identical_file_does_not_create_version(self, service, v1, tmp_path):
        submit_file(service, v1)
        same = tmp_path / "copy.docx"
        same.write_bytes(v1.read_bytes())
        with pytest.raises(ConflictError, match="identical to v1"):
            submit_file(service, same)
        assert len(service.doc_detail("C1", "essay").versions) == 1

    def test_reverting_to_an_older_file_is_allowed(self, service, v1, v2):
        submit_file(service, v1)
        submit_file(service, v2)
        assert submit_file(service, v1).version.version == 3

    def test_anyone_can_add_a_version_and_each_version_records_its_submitter(self, service, v1, v2):
        first = submit_file(service, v1, user="U1")
        second = submit_file(service, v2, user="U2")
        assert first.doc.owner_id == "U1" == second.doc.owner_id  # the creator stays the owner
        assert [(v.version, v.submitted_by) for v in service.doc_detail("C1", "essay").versions] == [(1, "U1"), (2, "U2")]

    def test_find_document_and_documents_of_kind(self, service, v1, v2, tmp_path):
        submit_file(service, v1, name="alpha")
        submit_file(service, v2, name="alpha")
        submit_file(service, make_pptx(tmp_path / "d.pptx", [{"title": "x"}]), name="deck")
        assert service.find_document("C1", "ALPHA").name == "alpha"
        assert service.find_document("C1", "ghost") is None and service.find_document("C1", "bad name!") is None
        assert service.find_document("C2", "alpha") is None
        assert [s.doc.name for s in service.documents_of_kind("C1", "word")] == ["alpha"]
        assert [s.doc.name for s in service.documents_of_kind("C1", "ppt")] == ["deck"]
        assert service.documents_of_kind("C9", "word") == []

    def test_documents_of_kind_lists_the_most_recently_updated_first(self, service, v1, v2, v3):
        submit_file(service, v1, name="older")
        submit_file(service, v2, name="newer")
        assert [s.doc.name for s in service.documents_of_kind("C1", "word")] == ["newer", "older"]
        submit_file(service, v3, name="older")
        assert [s.doc.name for s in service.documents_of_kind("C1", "word")] == ["older", "newer"]

    def test_todo_all(self, service, v1, v2):
        submit_file(service, v1, name="a")
        submit_file(service, v2, name="b")
        assert service.todo_all("C1") == []
        service.add_comment("C1", "a", "UT", "one")
        service.add_comment("C1", "a", "UT", "two")
        service.add_comment("C1", "b", "UT", "three")
        service.resolve("C1", "a", 1, "UT")
        got = {d.doc.name: [c.idx for c in d.comments] for d in service.todo_all("C1")}
        assert got == {"a": [2], "b": [1]}
        assert service.todo_all("C2") == []

    def test_cannot_switch_document_type(self, service, v1, tmp_path):
        submit_file(service, v1)
        deck = make_pptx(tmp_path / "d.pptx", [{"title": "x"}])
        with pytest.raises(ConflictError, match="Word"):
            submit_file(service, deck)
        submit_file(service, deck, name="slides")
        other = make_docx(tmp_path / "o.docx", [("p", "other")])
        with pytest.raises(ConflictError, match="PPT"):
            submit_file(service, other, name="slides")

    def test_rejections_leave_no_trace(self, service, tmp_path):
        bad = tmp_path / "evil.docx"
        bad.write_bytes(b"<html>not an office file</html>")
        with pytest.raises(InvalidFile):
            submit_file(service, bad)
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF")
        with pytest.raises(InvalidFile):
            submit_file(service, pdf)
        with pytest.raises(UsageError):
            submit_file(service, bad, name="../bad name")
        assert service.list_docs("C1") == []
        assert list(service.blobs.tmp_dir().iterdir()) == []

    def test_invalid_file_does_not_create_document_row(self, service, tmp_path):
        bad = tmp_path / "a.pptx"
        bad.write_bytes(b"PK\x03\x04" + b"junk" * 50)
        with pytest.raises(InvalidFile):
            submit_file(service, bad, name="slides")
        assert service.list_docs("C1") == []

    def test_duplicate_slack_file_id_is_a_clean_conflict(self, service, v1, v2):
        submit_file(service, v1, file_id="F1")
        assert service.is_known_slack_file("C1", "F1") and not service.is_known_slack_file("C1", "F2")
        with pytest.raises(ConflictError, match="already been submitted"):
            submit_file(service, v2, file_id="F1")
        assert len(service.doc_detail("C1", "essay").versions) == 1

    def test_submit_returns_open_comments_to_carry_over(self, service, v1, v2):
        submit_file(service, v1)
        service.add_comment("C1", "essay", "UT", "Add data")
        service.add_comment("C1", "essay", "UT", "Fix formatting")
        service.resolve("C1", "essay", 1, "UT")
        r2 = submit_file(service, v2)
        assert [c.idx for c in r2.open_comments] == [2]

    def test_failed_transaction_rolls_back(self, service, v1, monkeypatch):
        def explode(staged):
            raise OSError("disk full")

        monkeypatch.setattr(service.blobs, "adopt", explode)
        with pytest.raises(OSError):
            submit_file(service, v1)
        assert service.list_docs("C1") == []

    def test_legacy_conversion_needs_tool(self, service, tmp_path):
        from hwbot.extract.ziputil import OLE_MAGIC
        from hwbot.tools import Soffice

        service.soffice = Soffice(None, 5, tmp_path)
        old = tmp_path / "old.doc"
        old.write_bytes(OLE_MAGIC + bytes(18) + b"\x03\x00\xfe\xff" + bytes(64))
        with pytest.raises(ToolError, match="LibreOffice"):
            submit_file(service, old)
        assert list(service.blobs.tmp_dir().iterdir()) == []


class TestQueries:
    def test_list_docs_and_detail(self, service, v1, v2, tmp_path):
        assert service.list_docs("C1") == []
        submit_file(service, v1, name="beta")
        submit_file(service, v2, name="beta")
        submit_file(service, make_pptx(tmp_path / "d.pptx", [{"title": "t"}]), name="alpha")
        service.add_comment("C1", "beta", "UT", "x")
        summaries = service.list_docs("C1")
        assert [s.doc.name for s in summaries] == ["alpha", "beta"]
        assert summaries[1].latest.version == 2 and summaries[1].open_count == 1 and summaries[0].open_count == 0
        detail = service.doc_detail("C1", "BETA")
        assert [v.version for v in detail.versions] == [1, 2] and len(detail.comments) == 1

    def test_unknown_document(self, service):
        with pytest.raises(NotFoundError, match="No file named"):
            service.doc_detail("C1", "ghost")
        with pytest.raises(UsageError):
            service.doc_detail("C1", "bad name!")

    def test_documents_are_scoped_to_channel(self, service, v1):
        submit_file(service, v1)
        with pytest.raises(NotFoundError):
            service.doc_detail("C2", "essay")


class TestComments:
    @pytest.fixture(autouse=True)
    def _two_versions(self, service, v1, v2):
        submit_file(service, v1)
        self.v2 = v2

    def test_idx_is_per_document_and_stamped_with_version(self, service, tmp_path):
        _, c1 = service.add_comment("C1", "essay", "UT", "  First comment  ")
        assert (c1.idx, c1.created_in_version, c1.text) == (1, 1, "First comment")
        submit_file(service, self.v2)
        _, c2 = service.add_comment("C1", "essay", "UT", "Second comment")
        assert (c2.idx, c2.created_in_version) == (2, 2)
        submit_file(service, make_docx(tmp_path / "o.docx", [("p", "o")]), name="other")
        _, o1 = service.add_comment("C1", "other", "UT", "Another document")
        assert o1.idx == 1

    def test_comment_validation(self, service):
        with pytest.raises(UsageError):
            service.add_comment("C1", "essay", "UT", "   ")
        with pytest.raises(UsageError, match="too long"):
            service.add_comment("C1", "essay", "UT", "x" * 2001)
        with pytest.raises(NotFoundError):
            service.add_comment("C1", "ghost", "UT", "hi")

    def test_resolve_records_who_and_when_and_version(self, service):
        service.add_comment("C1", "essay", "UT", "fix")
        submit_file(service, self.v2)
        doc, c = service.resolve("C1", "essay", 1, "UX", "Fixed")
        assert (c.resolved_in_version, c.resolved_by, c.is_open) == (2, "UX", False)
        assert c.created_in_version == 1
        assert service.todo("C1", "essay").comments == []

    def test_resolved_comment_does_not_roll_into_next_submission(self, service, tmp_path):
        service.add_comment("C1", "essay", "UT", "A")
        service.add_comment("C1", "essay", "UT", "B")
        service.resolve("C1", "essay", 1, "UT")
        r = submit_file(service, self.v2)
        assert [c.idx for c in r.open_comments] == [2]
        service.add_comment("C1", "essay", "UT", "C (raised on v2)")
        r3 = submit_file(service, make_docx(tmp_path / "v3.docx", [("p", "third")]))
        assert [(c.idx, c.created_in_version) for c in r3.open_comments] == [(2, 1), (3, 2)]

    def test_resolve_errors(self, service):
        service.add_comment("C1", "essay", "UT", "A")
        with pytest.raises(NotFoundError, match="#9"):
            service.resolve("C1", "essay", 9, "UT")
        service.resolve("C1", "essay", 1, "UT")
        with pytest.raises(ConflictError, match="already resolved in v1 by <@UT>"):
            service.resolve("C1", "essay", 1, "UX")
        with pytest.raises(UsageError):
            service.resolve("C1", "essay", 1, "UX", "n" * 600)

    def test_reopen_and_history(self, service):
        service.add_comment("C1", "essay", "UT", "A")
        with pytest.raises(ConflictError, match="not resolved yet"):
            service.reopen("C1", "essay", 1, "UX")
        service.resolve("C1", "essay", 1, "U1", "done?")
        submit_file(service, self.v2)
        _, reopened = service.reopen("C1", "essay", 1, "U2", "still wrong")
        assert reopened.is_open and reopened.resolved_by is None
        service.resolve("C1", "essay", 1, "U3")
        detail, events = service.comment_history("C1", "essay")
        trail = [(e.action, e.actor_id, e.version_at, e.note) for e in events[1]]
        assert trail == [("create", "UT", 1, ""), ("resolve", "U1", 1, "done?"),
                         ("reopen", "U2", 2, "still wrong"), ("resolve", "U3", 2, "")]
        assert detail.comments[0].resolved_in_version == 2

    def test_open_after_semantics(self, service):
        service.add_comment("C1", "essay", "UT", "A")
        submit_file(service, self.v2)
        service.resolve("C1", "essay", 1, "UT")
        c = service.doc_detail("C1", "essay").comments[0]
        assert c.open_after(1) is True and c.open_after(2) is False
        assert c.open_after(0) is False  # not yet raised

    def test_concurrent_comments_get_unique_indexes(self, service):
        results, errors = [], []

        def work():
            try:
                results.append(service.add_comment("C1", "essay", "UT", "c")[1].idx)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errors and sorted(results) == list(range(1, 9))


class TestCompare:
    def test_default_compares_latest_two(self, service, v1, v2, chrome):
        submit_file(service, v1)
        service.add_comment("C1", "essay", "UT", "Add data source")
        submit_file(service, v2)
        r = service.compare("C1", "essay")
        assert r.pdf.startswith(b"%PDF") and r.filename == "essay_v1-v2.pdf"
        assert (r.old_version, r.new_version, r.open_count, r.has_changes) == (1, 2, 1, True)
        assert (r.open_old, r.open_prev, r.open_mid, r.resolved_old, r.raised_old) == (1, 0, 0, 0, 1)
        assert "modified" in r.summary
        assert "Add data source" in chrome.html[-1] and "more words" in chrome.html[-1]

    def test_explicit_versions_and_reverse(self, service, v1, v2, v3):
        for f in (v1, v2, v3):
            submit_file(service, f)
        r = service.compare("C1", "essay", 1, 3)
        assert r.filename == "essay_v1-v3.pdf"

    def test_reversed_versions_are_compared_oldest_to_newest(self, service, v1, v2, v3, chrome):
        for f in (v1, v2, v3):
            submit_file(service, f)
        forward = service.compare("C1", "essay", 1, 3)
        backward = service.compare("C1", "essay", 3, 1)
        assert (backward.old_version, backward.new_version) == (1, 3)
        assert backward.filename == "essay_v1-v3.pdf" and backward.summary == forward.summary
        assert chrome.html[-1] == chrome.html[-2]  # the very same report, not a reversed diff

    def test_comment_areas_follow_the_compared_versions(self, service, v1, v2, v3, tmp_path, chrome):
        v4 = make_docx(tmp_path / "v4.docx", [("h1", "Title"), ("p", "Fourth version content, edited again")])
        submit_file(service, v1)
        service.add_comment("C1", "essay", "UT", "Ancient open comment")      # #1 raised in v1
        service.add_comment("C1", "essay", "UT", "Ancient fixed comment")      # #2 raised in v1
        submit_file(service, v2)
        service.resolve("C1", "essay", 2, "UT")                                # resolved in v2
        service.add_comment("C1", "essay", "UT", "Raised on v2")               # #3
        submit_file(service, v3)
        service.add_comment("C1", "essay", "UT", "Raised on v3, still open")   # #4
        service.add_comment("C1", "essay", "UT", "Raised on v3, fixed in v4")  # #5
        submit_file(service, v4)
        service.resolve("C1", "essay", 5, "UT")                                # resolved while v4 is latest
        service.add_comment("C1", "essay", "UT", "Raised on v4 about v4")      # #6

        r = service.compare("C1", "essay", 3, 4)
        html = chrome.html[-1]
        assert (r.open_prev, r.open_old, r.open_mid, r.resolved_old, r.raised_old) == (2, 1, 0, 1, 2)
        assert r.open_count == 3
        assert "Raised in v3 — feedback" in html and "1 of 2 resolved by v4: #5" in html
        assert "Raised on v3, still open" in html and "Raised before v3 — still open as of v4" in html
        assert "Ancient open comment" in html and "Raised on v2" in html
        assert "Ancient fixed comment" not in html and "Raised on v3, fixed in v4" not in html
        assert "Raised on v4 about v4" not in html

        # as of v3 the comment that was resolved only while v4 was latest is still open
        r13 = service.compare("C1", "essay", 1, 3)
        html = chrome.html[-1]
        assert (r13.open_old, r13.open_mid, r13.open_prev) == (1, 1, 0)  # #1 open; #3 raised in v2 and open
        assert "Raised in v2 — still open as of v3" in html and "Raised on v2" in html
        assert "Ancient fixed comment" not in html  # resolved in v2, i.e. before v3

    def test_errors(self, service, v1, v2):
        submit_file(service, v1)
        with pytest.raises(ConflictError, match="only has v1"):
            service.compare("C1", "essay")
        submit_file(service, v2)
        with pytest.raises(NotFoundError, match="has no v9.*v1, v2"):
            service.compare("C1", "essay", 1, 9)
        with pytest.raises(NotFoundError):
            service.compare("C1", "ghost")

    def test_identical_text_in_a_different_file_is_reported_as_no_changes(self, service, v1, tmp_path, chrome):
        submit_file(service, v1)
        padded = make_docx(tmp_path / "padded.docx", [("h1", "Title"), ("p", ""), ("p", "First version content"), ("p", "")])
        assert submit_file(service, padded).version.version == 2  # different bytes -> a new version
        r = service.compare("C1", "essay")
        assert r.has_changes is False and r.summary == "No text changes"
        assert "is identical" in chrome.html[-1]

    def test_missing_cache_is_rebuilt_from_the_original(self, service, v1, v2):
        r1 = submit_file(service, v1)
        submit_file(service, v2)
        service.blobs.extracted_path(r1.version.sha256).unlink()
        assert service.compare("C1", "essay").has_changes
        assert service.blobs.read_extracted(r1.version.sha256)

    def test_corrupt_cache_is_rebuilt(self, service, v1, v2):
        r1 = submit_file(service, v1)
        submit_file(service, v2)
        service.blobs.write_extracted(r1.version.sha256, "{broken")
        assert service.compare("C1", "essay").has_changes
        assert service.blobs.read_extracted(r1.version.sha256).startswith("{\"v\": 1")

    def test_lost_original_is_reported(self, service, v1, v2):
        r1 = submit_file(service, v1)
        submit_file(service, v2)
        service.blobs.extracted_path(r1.version.sha256).unlink()
        service.blobs.blob_path(r1.version.sha256).unlink()
        with pytest.raises(NotFoundError, match="is missing"):
            service.compare("C1", "essay")

    def test_ppt_uses_thumbnails_and_survives_their_failure(self, service, tmp_path, chrome):
        a = make_pptx(tmp_path / "a.pptx", [{"title": "one", "body": ["x" * 10]}])
        b = make_pptx(tmp_path / "b.pptx", [{"title": "one", "body": ["y" * 10]}])
        submit_file(service, a, name="deck")
        submit_file(service, b, name="deck")
        service.thumbs = FakeThumbs({1: png_bytes()})
        service.compare("C1", "deck")
        assert "data:image/png;base64," in chrome.html[-1] and len(service.thumbs.calls) == 2
        service.thumbs = FakeThumbs(ToolError("No LibreOffice"))
        service.compare("C1", "deck")
        assert "Thumbnails were not generated: No LibreOffice" in chrome.html[-1]
        service.thumbs = FakeThumbs(InvalidFile("Bad file"))
        service.compare("C1", "deck")
        assert "Thumbnails were not generated: Bad file" in chrome.html[-1]

    def test_word_does_not_request_thumbnails(self, service, v1, v2, thumbs):
        submit_file(service, v1)
        submit_file(service, v2)
        service.compare("C1", "essay")
        assert thumbs.calls == []

    def test_pdf_failure_propagates_as_user_error(self, service, v1, v2):
        class Broken(FakeChrome):
            def render(self, html):
                raise ToolError("No Chrome")

        submit_file(service, v1)
        submit_file(service, v2)
        service.chrome = Broken()
        with pytest.raises(ToolError):
            service.compare("C1", "essay")


class TestLimiter:
    def test_busy_when_all_slots_taken(self):
        limiter = JobLimiter(1, 0.2)
        with limiter.slot():
            with pytest.raises(BusyError):
                with limiter.slot():
                    pass
        with limiter.slot():  # released afterwards
            pass

    def test_slot_released_on_error(self):
        limiter = JobLimiter(1, 0.2)
        with pytest.raises(RuntimeError):
            with limiter.slot():
                raise RuntimeError
        with limiter.slot():
            pass

    def test_waiters_proceed_when_slot_frees(self):
        limiter = JobLimiter(1, 3)
        order = []

        def hold():
            with limiter.slot():
                time.sleep(0.3)
                order.append("first")

        t = threading.Thread(target=hold)
        t.start()
        time.sleep(0.05)
        with limiter.slot():
            order.append("second")
        t.join()
        assert order == ["first", "second"]


def test_database_integrity(db):
    with db.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            conn.execute("INSERT INTO versions(doc_id, version, sha256, ext, size, original_filename, submitted_by,"
                         " submitted_at, channel_id) VALUES (999, 1, 'x', 'docx', 1, 'f', 'U', 1, 'C1')")


class TestCaps:
    def test_version_cap(self, service, v1, v2, monkeypatch):
        import hwbot.service as svc

        monkeypatch.setattr(svc, "MAX_VERSIONS_PER_DOC", 1)
        submit_file(service, v1)
        with pytest.raises(ConflictError, match="reached the limit"):
            submit_file(service, v2)

    def test_comment_cap(self, service, v1, monkeypatch):
        import hwbot.service as svc

        monkeypatch.setattr(svc, "MAX_COMMENTS_PER_DOC", 1)
        submit_file(service, v1)
        service.add_comment("C1", "essay", "UT", "one")
        with pytest.raises(ConflictError, match="reached the limit"):
            service.add_comment("C1", "essay", "UT", "two")
