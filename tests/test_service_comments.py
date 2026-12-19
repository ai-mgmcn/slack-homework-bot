"""Multi-comment submission and the resolved-comment queries of the service."""

from __future__ import annotations

import pytest

from conftest import make_docx, submit_file
from hwbot import service as service_module
from hwbot.errors import ConflictError, NotFoundError, UsageError


@pytest.fixture
def essay(service, tmp_path):
    submit_file(service, make_docx(tmp_path / "a.docx", [("p", "one")]))
    return service


class TestAddComments:
    def test_several_comments_get_consecutive_numbers_in_the_same_version(self, essay):
        doc, added = essay.add_comments("C1", "essay", "UT", ["first", "second\nwith a second line", "third"])
        assert doc.name == "essay"
        assert [(c.idx, c.created_in_version, c.author_id) for c in added] == [(1, 1, "UT"), (2, 1, "UT"), (3, 1, "UT")]
        assert added[1].text == "second\nwith a second line"
        stored = essay.doc_detail("C1", "essay").comments
        assert [(c.idx, c.text) for c in stored] == [(1, "first"), (2, "second\nwith a second line"), (3, "third")]

    def test_numbers_continue_after_existing_comments_and_use_the_latest_version(self, essay, tmp_path):
        essay.add_comment("C1", "essay", "UT", "old")
        submit_file(essay, make_docx(tmp_path / "b.docx", [("p", "two")]))
        _, added = essay.add_comments("C1", "essay", "UT", ["new one", "new two"])
        assert [(c.idx, c.created_in_version) for c in added] == [(2, 2), (3, 2)]

    def test_every_comment_records_a_create_event(self, essay):
        essay.add_comments("C1", "essay", "UT", ["a", "b"])
        _, events = essay.comment_history("C1", "essay")
        assert [[e.action for e in events[i]] for i in (1, 2)] == [["create"], ["create"]]

    def test_the_limit_rejects_the_whole_batch_and_inserts_nothing(self, essay, monkeypatch):
        monkeypatch.setattr(service_module, "MAX_COMMENTS_PER_DOC", 3)
        essay.add_comments("C1", "essay", "UT", ["a", "b"])
        with pytest.raises(ConflictError, match="limit of 3"):
            essay.add_comments("C1", "essay", "UT", ["c", "d"])
        assert [c.idx for c in essay.doc_detail("C1", "essay").comments] == [1, 2]  # all or none
        essay.add_comments("C1", "essay", "UT", ["c"])  # exactly at the limit is fine
        with pytest.raises(ConflictError):
            essay.add_comment("C1", "essay", "UT", "one too many")

    def test_empty_inputs_are_rejected(self, essay):
        with pytest.raises(UsageError):
            essay.add_comments("C1", "essay", "UT", [])
        with pytest.raises(UsageError):
            essay.add_comments("C1", "essay", "UT", ["fine", "   "])
        assert essay.doc_detail("C1", "essay").comments == []

    def test_unknown_document(self, essay):
        with pytest.raises(NotFoundError):
            essay.add_comments("C1", "ghost", "UT", ["x"])

    def test_add_comment_wrapper_still_returns_a_single_comment(self, essay):
        doc, comment = essay.add_comment("C1", "essay", "UT", "just one")
        assert doc.name == "essay" and comment.idx == 1 and comment.text == "just one"


class TestResolvedQueries:
    def test_resolved_history_keeps_only_resolved_comments_with_their_events(self, essay):
        essay.add_comments("C1", "essay", "UT", ["open one", "fixed one", "fixed two"])
        essay.resolve("C1", "essay", 2, "UX", "done <b>")
        essay.resolve("C1", "essay", 3, "UY")
        detail, events = essay.resolved_history("C1", "essay")
        assert [c.idx for c in detail.comments] == [2, 3]
        assert [(e.action, e.actor_id, e.note) for e in events[2]] == [("create", "UT", ""), ("resolve", "UX", "done <b>")]
        assert 1 in events  # events of every comment are available; the view just filters the comments

    def test_resolved_history_is_empty_when_nothing_is_resolved(self, essay):
        essay.add_comment("C1", "essay", "UT", "open")
        detail, _ = essay.resolved_history("C1", "essay")
        assert detail.comments == []

    def test_reopened_comments_are_not_listed(self, essay):
        essay.add_comment("C1", "essay", "UT", "x")
        essay.resolve("C1", "essay", 1, "UX")
        essay.reopen("C1", "essay", 1, "UY")
        assert essay.resolved_history("C1", "essay")[0].comments == []

    def test_unknown_document(self, essay):
        with pytest.raises(NotFoundError):
            essay.resolved_history("C1", "ghost")

    def test_resolved_all_lists_only_documents_with_resolved_comments(self, essay, tmp_path):
        submit_file(essay, make_docx(tmp_path / "o.docx", [("p", "other")]), name="other")
        submit_file(essay, make_docx(tmp_path / "p.docx", [("p", "third")]), name="third")
        essay.add_comments("C1", "essay", "UT", ["a", "b"])
        essay.add_comment("C1", "other", "UT", "c")
        essay.add_comment("C1", "third", "UT", "d")
        essay.resolve("C1", "essay", 1, "UX", "ok")
        essay.resolve("C1", "other", 1, "UY")
        result = essay.resolved_all("C1")
        assert [d.doc.name for d, _ in result] == ["essay", "other"]  # sorted by name; "third" has none
        assert [c.idx for c in result[0][0].comments] == [1]

    def test_resolved_all_is_scoped_to_the_channel(self, essay):
        essay.add_comment("C1", "essay", "UT", "x")
        essay.resolve("C1", "essay", 1, "UX")
        assert essay.resolved_all("C2") == [] and len(essay.resolved_all("C1")) == 1

    def test_list_docs_plain_returns_documents_sorted_by_name(self, essay, tmp_path):
        submit_file(essay, make_docx(tmp_path / "o.docx", [("p", "other")]), name="Alpha")
        assert [d.name for d in essay.list_docs_plain("C1")] == ["Alpha", "essay"]
        assert essay.list_docs_plain("C9") == []


class TestConcurrentComments:
    def test_many_people_commenting_at_once_never_share_or_skip_a_number(self, essay):
        import threading

        errors: list[Exception] = []

        def work(user: str, batch: int) -> None:
            try:
                for round_ in range(3):
                    essay.add_comments("C1", "essay", user, [f"{user} r{round_} a", f"{user} r{round_} b"][: 1 + (batch % 2)])
            except Exception as exc:  # pragma: no cover - would fail the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(f"U{i}", i)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errors
        stored = essay.doc_detail("C1", "essay").comments
        numbers = [c.idx for c in stored]
        assert numbers == list(range(1, len(numbers) + 1))  # consecutive, no duplicates, no gaps
        assert len(numbers) == sum(3 * (1 + (i % 2)) for i in range(12))
        _, events = essay.comment_history("C1", "essay")
        assert sorted(events) == numbers and all(len(evs) == 1 for evs in events.values())
