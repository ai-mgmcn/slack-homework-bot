from __future__ import annotations

import json
import logging

import pytest

from conftest import all_text, make_docx, make_pptx
from hwbot import interactions as ix
from hwbot import messages
from hwbot.errors import ConflictError, UserError
from hwbot.guard import guarded


class Ack:
    def __init__(self):
        self.calls = []

    def __call__(self, **kw):
        self.calls.append(kw)

    @property
    def errors(self):
        return next((c.get("errors") for c in self.calls if c.get("response_action") == "errors"), None)


def body(user, value=None, ts="50.5", channel="C1", block_id=None, selected=None):
    action = {"value": value, "block_id": block_id}
    if selected is not None:
        action["selected_option"] = {"value": selected}
    return {"user": {"id": user}, "channel": {"id": channel}, "message": {"ts": ts}, "actions": [action], "trigger_id": "TRIG"}


def modal(user, name, meta=None, channel="C1", ts="50.5", file_id="F2", uploader="U2"):
    meta = meta if meta is not None else {"c": channel, "t": ts, "f": file_id, "u": uploader}
    return (
        {"user": {"id": user}},
        {"private_metadata": json.dumps(meta), "state": {"values": {"name_block": {"name": {"value": name}}}}},
    )


@pytest.fixture
def seeded(env, docs):
    """Document 'essay' (v1, by U1) exists; U2 then uploads a second file without any command."""
    env.upload("F1", "essay.docx", docs[0], user="U1")
    env.upload("F2", "essay-new.docx", docs[1], text="", user="U2", ts="50.5")
    env.slack.calls.clear()
    return env


def last_update(env):
    return env.slack.named("chat_update")[-1]


class TestPicker:
    def test_prompt_is_a_public_thread_reply_with_select_and_buttons(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.upload("F2", "essay-new.docx", docs[1], text="", user="U2", ts="50.5")
        prompt = env.slack.named("chat_postMessage")[-1]
        assert prompt["thread_ts"] == "50.5" and "<@U2> uploaded `essay-new.docx`" in prompt["text"]
        actions = prompt["blocks"][1]
        assert actions["block_id"] == "pick|F2|U2"
        select, new, dismiss = actions["elements"]
        assert select["type"] == "static_select" and select["action_id"] == ix.PICK
        assert [o["value"] for o in select["options"]] == ["essay"]
        option = select["options"][0]
        assert option["text"]["text"] == "essay" and option["description"]["text"] == "latest v1 → your file becomes v2"
        assert (new["action_id"], new["value"]) == (ix.NEW, "F2|U2") and dismiss["action_id"] == ix.DISMISS

    def test_only_documents_of_the_same_kind_are_offered(self, env, docs, tmp_path):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        deck = make_pptx(tmp_path / "d.pptx", [{"title": "t"}])
        env.upload("F2", "deck.pptx", deck, text="", user="U1", ts="2.2")
        select = env.slack.named("chat_postMessage")[-1]["blocks"][1]["elements"][0] if env.slack.named("chat_postMessage") else None
        elements = env.slack.named("chat_postMessage")[-1]["blocks"][1]["elements"]
        assert [e["action_id"] for e in elements] == [ix.NEW, ix.DISMISS]  # no Word documents offered for a deck, and no PPT exists yet

    def test_no_select_when_the_channel_has_no_documents(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], text="", user="U1")
        elements = env.slack.named("chat_postMessage")[-1]["blocks"][1]["elements"]
        assert [e["action_id"] for e in elements] == [ix.NEW, ix.DISMISS]

    def test_option_list_is_capped(self, env, docs, monkeypatch):
        monkeypatch.setattr(ix, "MAX_OPTIONS", 2)
        for i in range(3):
            env.upload(f"F{i}", "a.docx", make_docx(env.tmp_path / f"d{i}.docx", [("p", f"doc {i}")]), text=f"hw submit d{i}", ts=f"{i}.1")
        env.upload("F9", "x.docx", docs[0], text="", user="U2", ts="9.9")
        select = env.slack.named("chat_postMessage")[-1]["blocks"][1]["elements"][0]
        assert len(select["options"]) == 2

    def test_redelivered_event_gets_one_prompt(self, env, docs):
        for _ in range(3):
            env.upload("F1", "a.docx", docs[0], text="", ts="1.1")
        assert len(env.slack.named("chat_postMessage")) == 1

    def test_already_submitted_file_gets_no_prompt(self, env, docs):
        env.upload("F1", "a.docx", docs[0])  # submitted through the shortcut
        env.slack.calls.clear()
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "7.7", "text": "", "files": [{"id": "F1", "name": "a.docx"}]}, env.slack)
        assert not env.slack.named("chat_postMessage")

    def test_several_files_get_one_prompt_each_up_to_a_limit(self, env, docs):
        files = []
        for i in range(8):
            env.add_file(f"F{i}", f"f{i}.docx", docs[0].read_bytes())
            files.append({"id": f"F{i}", "name": f"f{i}.docx"})
        files += [{"id": "bad id!", "name": "x.docx"}, "junk", {"name": "no-id.docx"}]
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "1.1", "text": "", "files": files}, env.slack)
        assert len(env.slack.named("chat_postMessage")) == ix.MAX_PROMPTS_PER_MESSAGE

    def test_filename_cannot_inject_mentions(self, env, docs):
        env.upload("F1", "<!channel>.docx", docs[0], text="", user="U1")
        assert "<!channel>" not in env.slack.named("chat_postMessage")[-1]["text"]


class TestPickerContent:
    @pytest.fixture
    def prompt(self, env, docs, tmp_path):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.upload("F7", "long.docx", make_docx(tmp_path / "l.docx", [("p", "x")]), user="U1", text="hw submit " + "a-very-long-document-name-" * 2 + "x", ts="7.7")
        env.upload("F2", "essay-v2.docx", docs[1], text="", user="U2", ts="50.5")
        return env.slack.named("chat_postMessage")[-1]

    def test_the_reminder_is_highlighted_and_explains_automatic_versions(self, prompt):
        text = prompt["text"]
        assert "🔴 *Submitted this document before?*" in text
        assert "same name" in text and "next version (v2, v3, …)" in text
        assert "🆕 Choose *New document…* only for a brand-new document." in text
        assert prompt["blocks"][0]["text"]["text"] == text  # the section shows exactly the same text

    def test_existing_documents_are_listed_in_full_with_their_latest_version(self, prompt):
        long_name = "a-very-long-document-name-" * 2 + "x"
        assert "• essay  ·  latest v1" in prompt["text"] and f"• {long_name}  ·  latest v1" in prompt["text"]
        assert "*essay*" not in prompt["text"]  # names are plain so they can be copied

    def test_select_options_are_plain_names_with_a_description(self, prompt):
        select = prompt["blocks"][1]["elements"][0]
        options = {o["value"]: o for o in select["options"]}
        assert set(options) == {"essay", "a-very-long-document-name-" * 2 + "x"}
        for name, option in options.items():
            assert option["text"] == {"type": "plain_text", "text": name[:75]}
            assert option["description"] == {"type": "plain_text", "text": "latest v1 → your file becomes v2"}
            assert len(option["description"]["text"]) <= 75

    def test_very_long_names_are_clipped_in_the_option_label_only(self):
        from hwbot.service import DocSummary
        from hwbot.db import Document, Version

        name = "n" * 64
        summary = DocSummary(Document(1, "C1", name, "U1", "word", 1), Version(1, 1, 120, "s", "docx", 1, "f.docx", "U1", 1, None), 0)
        blocks = ix.picker_blocks("f.docx", ix.Ref("F1", "U1"), [summary])
        option = blocks[1]["elements"][0]["options"][0]
        assert option["value"] == name and len(option["text"]["text"]) <= 75 and len(option["description"]["text"]) <= 75

    def test_the_cancel_button_restores_the_same_content(self, env, docs):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        env.upload("F2", "n.docx", docs[1], text="", user="U2", ts="50.5")
        env.h.interactions.handle_cancel(body("U2", value="F2|U2"), env.slack)
        restored = last_update(env)
        assert "🔴 *Submitted this document before?*" in restored["text"] and "• essay  ·  latest v1" in restored["text"]
        assert restored["blocks"][1]["elements"][0]["options"][0]["description"]["text"].endswith("becomes v2")


class TestResultMessages:
    def pick_and_confirm(self, env):
        env.h.interactions.handle_pick(body("U2", block_id="pick|F2|U2", selected="essay"), env.slack)
        env.h.interactions.handle_confirm(body("U2", value="F2|U2|essay"), env.slack)

    def test_result_with_open_comments_is_updated_with_a_table(self, seeded):
        env = seeded
        env.service.add_comments("C1", "essay", "UT", ["Cite the source", "Add a conclusion"])
        self.pick_and_confirm(env)
        update = last_update(env)
        assert update["blocks"] and [b["type"] for b in update["blocks"]] == ["section", "table"]
        assert [r[0]["text"] for r in update["blocks"][1]["rows"]] == ["#", "#1", "#2"]
        assert "2 comments from earlier versions are still open" in all_text(update) and "<@" not in update["text"]

    def test_result_without_open_comments_clears_the_blocks(self, seeded):
        env = seeded
        self.pick_and_confirm(env)
        assert last_update(env)["blocks"] == []

    def test_slack_refusing_the_table_falls_back_to_plain_text(self, seeded, monkeypatch):
        from slack_sdk.errors import SlackApiError

        env = seeded
        env.service.add_comment("C1", "essay", "UT", "Cite the source")
        calls = []
        original = env.slack.chat_update

        def update(**kw):
            calls.append(kw)
            if kw.get("blocks") and kw["blocks"][0]["type"] == "section" and any(b["type"] == "table" for b in kw["blocks"]):
                raise SlackApiError("bad", {"error": "invalid_blocks"})
            return original(**kw)

        monkeypatch.setattr(env.slack, "chat_update", update)
        self.pick_and_confirm(env)
        final = last_update(env)
        assert final["blocks"] == [] and "Cite the source" in final["text"]
        assert not env.slack.named("chat_postEphemeral")

    def test_submitting_is_shown_with_a_plain_document_name(self, seeded):
        env = seeded
        self.pick_and_confirm(env)
        assert env.slack.named("chat_update")[-2]["text"] == "⏳ Submitting to essay…"


class TestPickAndConfirm:
    def pick(self, env, user="U2", doc="essay", block_id="pick|F2|U2"):
        env.h.interactions.handle_pick(body(user, block_id=block_id, selected=doc), env.slack)

    def test_full_flow_from_upload_to_new_version(self, seeded):
        env = seeded
        self.pick(env)
        confirm = last_update(env)
        assert confirm["ts"] == "50.5" and "currently *v1*" in confirm["text"] and "will become *v2*" in confirm["text"]
        assert "<@U1>" in confirm["text"] and "<@U2>" in confirm["text"]
        buttons = confirm["blocks"][1]["elements"]
        assert [b["action_id"] for b in buttons] == [ix.CONFIRM, ix.CANCEL] and buttons[0]["value"] == "F2|U2|essay"

        env.h.interactions.handle_confirm(body("U2", value="F2|U2|essay"), env.slack)
        updates = env.slack.named("chat_update")
        assert "Submitting to essay" in updates[-2]["text"] and "*essay*" not in updates[-2]["text"] and updates[-2]["blocks"] == []  # buttons removed first
        assert "essay  ·  *v2 received*" in updates[-1]["text"] and "<@U2>" in updates[-1]["text"] and updates[-1]["blocks"] == []
        assert [(v.version, v.submitted_by) for v in env.service.doc_detail("C1", "essay").versions] == [(1, "U1"), (2, "U2")]
        assert not env.slack.named("chat_postEphemeral")

    def test_open_comments_are_shown_with_the_result(self, seeded):
        env = seeded
        env.service.add_comment("C1", "essay", "UT", "Cite the source")
        self.pick(env)
        env.h.interactions.handle_confirm(body("U2", value="F2|U2|essay"), env.slack)
        assert "Cite the source" in all_text(last_update(env))

    def test_only_the_uploader_can_operate_the_prompt(self, seeded):
        env = seeded
        self.pick(env, user="U3")
        env.h.interactions.handle_confirm(body("U3", value="F2|U2|essay"), env.slack)
        env.h.interactions.handle_cancel(body("U3", value="F2|U2"), env.slack)
        env.h.interactions.handle_dismiss(body("U3", value="F2|U2"), env.slack)
        env.h.interactions.handle_new_click(body("U3", value="F2|U2"), env.slack)
        eph = env.slack.named("chat_postEphemeral")
        assert len(eph) == 5 and all(e["user"] == "U3" and "Only <@U2> can choose" in e["text"] for e in eph)
        assert not env.slack.named("chat_update") and not env.slack.named("views_open")
        assert len(env.service.doc_detail("C1", "essay").versions) == 1

    def test_cancel_restores_the_picker(self, seeded):
        env = seeded
        self.pick(env)
        env.h.interactions.handle_cancel(body("U2", value="F2|U2"), env.slack)
        restored = last_update(env)
        assert "Which document is this?" in restored["text"] and restored["blocks"][1]["block_id"] == "pick|F2|U2"
        assert len(env.service.doc_detail("C1", "essay").versions) == 1

    def test_dismiss_closes_the_prompt(self, seeded):
        env = seeded
        env.h.interactions.handle_dismiss(body("U2", value="F2|U2"), env.slack)
        assert "<@U2> marked this file as not a submission" in last_update(env)["text"]
        assert len(env.service.doc_detail("C1", "essay").versions) == 1

    def test_picking_a_document_that_vanished(self, seeded):
        env = seeded
        self.pick(env, doc="ghost")
        assert "no longer exists" in env.slack.named("chat_postEphemeral")[-1]["text"]

    def test_double_confirm_is_harmless(self, seeded):
        env = seeded
        env.h.interactions.handle_confirm(body("U2", value="F2|U2|essay"), env.slack)
        env.h.interactions.handle_confirm(body("U2", value="F2|U2|essay"), env.slack)
        assert "already submitted" in last_update(env)["text"]
        assert len(env.service.doc_detail("C1", "essay").versions) == 2

    def test_failed_submission_restores_the_picker_and_explains(self, seeded, monkeypatch):
        env = seeded

        def refuse(*a, **k):
            raise ConflictError("This file is identical to v1, so no new version was created.")

        monkeypatch.setattr(env.service, "submit", refuse)
        env.h.interactions.handle_confirm(body("U2", value="F2|U2|essay"), env.slack)
        assert "Which document is this?" in last_update(env)["text"]  # the user can try again
        eph = env.slack.named("chat_postEphemeral")[-1]
        assert eph["user"] == "U2" and "identical to v1" in eph["text"]
        assert list(env.service.blobs.tmp_dir().iterdir()) == []

    def test_a_kind_mismatch_from_a_tampered_payload_is_refused(self, env, docs, tmp_path):
        env.upload("F1", "essay.docx", docs[0], user="U1")
        deck = make_pptx(tmp_path / "d.pptx", [{"title": "t"}])
        env.upload("F2", "deck.pptx", deck, text="", user="U1", ts="2.2")
        env.slack.calls.clear()
        env.h.interactions.handle_confirm(body("U1", value="F2|U1|essay"), env.slack)  # a PowerPoint into a Word document
        assert "was submitted as Word" in env.slack.named("chat_postEphemeral")[-1]["text"]

    @pytest.mark.parametrize("value", [None, 5, "", "F2", "F2|U2|a|b", "bad id|U2", "F2|bad user", "F2|U2|bad name!", "F2|U2|../x"])
    def test_stale_or_tampered_values_are_rejected_politely(self, seeded, value):
        env = seeded
        for handler in (env.h.interactions.handle_confirm, env.h.interactions.handle_cancel,
                        env.h.interactions.handle_dismiss, env.h.interactions.handle_new_click):
            handler(body("U2", value=value), env.slack)
        eph = env.slack.named("chat_postEphemeral")
        assert len(eph) == 4 and all("no longer valid" in e["text"] or "may only contain" in e["text"] for e in eph)
        assert not env.slack.named("chat_update") and len(env.service.doc_detail("C1", "essay").versions) == 1

    def test_confirm_without_a_document_is_stale(self, seeded):
        seeded.h.interactions.handle_confirm(body("U2", value="F2|U2"), seeded.slack)
        assert "no longer valid" in seeded.slack.named("chat_postEphemeral")[-1]["text"]

    @pytest.mark.parametrize("block_id", ["", "pick|F2", "other|F2|U2", "pick|bad id|U2", None])
    def test_pick_with_a_bad_block_id(self, seeded, block_id):
        self.pick(seeded, block_id=block_id)
        assert "no longer valid" in seeded.slack.named("chat_postEphemeral")[-1]["text"]

    def test_unexpected_error_is_generic_and_logged(self, seeded, monkeypatch, caplog):
        monkeypatch.setattr(seeded.service, "list_docs", lambda c: 1 / 0)
        with caplog.at_level(logging.ERROR, logger="hwbot.handlers"):
            self.pick(seeded)
        text = seeded.slack.named("chat_postEphemeral")[-1]["text"]
        assert "reference" in text and "ZeroDivisionError" not in text and "ZeroDivisionError" in caplog.text


class TestNewDocument:
    def test_click_opens_a_modal_with_a_suggested_name(self, seeded):
        env = seeded
        env.h.interactions.handle_new_click(body("U2", value="F2|U2"), env.slack)
        opened = env.slack.named("views_open")[0]
        assert opened["trigger_id"] == "TRIG"
        view = opened["view"]
        assert view["callback_id"] == ix.MODAL and json.loads(view["private_metadata"]) == {"c": "C1", "t": "50.5", "f": "F2", "u": "U2"}
        assert view["blocks"][0]["element"]["initial_value"] == "essay-new"

    def test_submitting_the_modal_creates_the_document(self, seeded):
        env, ack = seeded, Ack()
        user, view = modal("U2", "Fresh-Doc")
        env.h.interactions.handle_new_doc_submit(ack, user, view, env.slack)
        assert ack.calls == [{}]  # acked once, without errors
        assert "Fresh-Doc  ·  *v1 received*" in last_update(env)["text"] and "<@U2>" in last_update(env)["text"] and "First version" in last_update(env)["text"]
        assert env.service.find_document("C1", "fresh-doc").owner_id == "U2"

    @pytest.mark.parametrize("name,fragment", [
        ("", "may only contain"), ("two words", "may only contain"), ("../x", "may only contain"),
        ("ESSAY", "already exists"), ("essay", "already exists"),
    ])
    def test_invalid_or_taken_names_are_reported_inside_the_modal(self, seeded, name, fragment):
        env, ack = seeded, Ack()
        user, view = modal("U2", name)
        env.h.interactions.handle_new_doc_submit(ack, user, view, env.slack)
        assert fragment in ack.errors["name_block"] and len(ack.calls) == 1
        assert not env.slack.named("chat_update")

    def test_only_the_uploader_can_submit_the_modal(self, seeded):
        env, ack = seeded, Ack()
        user, view = modal("U3", "stolen")
        env.h.interactions.handle_new_doc_submit(ack, user, view, env.slack)
        assert "Only the uploader" in ack.errors["name_block"] and env.service.find_document("C1", "stolen") is None

    @pytest.mark.parametrize("meta", [{}, {"c": "C1"}, {"c": "C1", "t": "1", "f": "bad id", "u": "U2"}, None])
    def test_corrupt_modal_state_is_reported(self, seeded, meta):
        ack = Ack()
        user, view = modal("U2", "x", meta=meta if meta is not None else {})
        if meta is None:
            view["private_metadata"] = "{not json"
        seeded.h.interactions.handle_new_doc_submit(ack, user, view, seeded.slack)
        assert "no longer valid" in ack.errors["name_block"]

    def test_missing_input_value_is_handled(self, seeded):
        ack = Ack()
        user, view = modal("U2", None)
        seeded.h.interactions.handle_new_doc_submit(ack, user, view, seeded.slack)
        assert ack.errors is not None

    def test_failure_after_the_ack_restores_the_picker(self, seeded, monkeypatch):
        env, ack = seeded, Ack()
        monkeypatch.setattr(env.service, "submit", lambda *a, **k: (_ for _ in ()).throw(ConflictError("nope")))
        user, view = modal("U2", "brand-new")
        env.h.interactions.handle_new_doc_submit(ack, user, view, env.slack)
        assert ack.calls == [{}] and "Which document is this?" in last_update(env)["text"]
        assert "nope" in env.slack.named("chat_postEphemeral")[-1]["text"]


class TestHelpers:
    @pytest.mark.parametrize("filename,expected", [
        ("My Essay (final).docx", "My-Essay-final"),
        ("alice_thesis.v2.docx", "alice_thesis.v2"),
        ("report", "report"),
        ("...docx", "document"), ("---.pptx", "document"), (".docx", "document"), ("", "document"),
        ("论文.docx", "论文"),  # CJK/Unicode regression: a CJK filename gives a valid CJK name
        ("a" * 200 + ".docx", "a" * 64),
    ])
    def test_suggest_name(self, filename, expected):
        suggestion = ix.suggest_name(filename)
        assert suggestion == expected
        from hwbot.textutil import normalize_name

        assert normalize_name(suggestion)  # whatever it returns is always a valid document name

    def test_unpack(self):
        assert ix.unpack("F1|U1") == ix.Ref("F1", "U1", None)
        assert ix.unpack("F1|U1|Essay") == ix.Ref("F1", "U1", "Essay")
        for bad in (None, 3, "", "a", "a|b|c|d", "a b|c", "a|b c", "a|b|bad name!"):
            with pytest.raises(UserError):
                ix.unpack(bad)

    def test_guard_boundary(self, caplog):
        seen = []
        guarded(lambda: None, seen.append, "ctx")
        assert seen == []
        guarded(lambda: (_ for _ in ()).throw(UserError("friendly")), seen.append, "ctx")
        assert seen == ["⚠️ friendly"]
        with caplog.at_level(logging.ERROR, logger="hwbot.handlers"):
            guarded(lambda: 1 / 0, seen.append, "ctx")
            assert "reference" in seen[-1] and "division" not in seen[-1]
            guarded(lambda: 1 / 0, lambda t: (_ for _ in ()).throw(RuntimeError("slack down")), "ctx")
        assert "failed to report error" in caplog.text


class TestRedeliveryMemory:
    def test_the_seen_file_memory_is_bounded(self, env):
        inter = env.h.interactions
        for i in range(2100):
            assert inter._first_time("C1", f"F{i}") is True
        assert len(inter._seen) == 2000 and inter._first_time("C1", "F2099") is False and inter._first_time("C1", "F0") is True


def test_modal_without_a_user_id_is_reported_as_stale(seeded):
    env, ack = seeded, Ack()
    env.h.interactions.handle_new_doc_submit(ack, {"user": {"id": 123}}, {"private_metadata": "{}", "state": {}}, env.slack)
    assert ack.errors is not None and not env.slack.named("chat_update")


class TestDoubleSubmitGuard:
    """A double click on Confirm, or a redelivered upload event, must submit exactly once and never
    overwrite the first one's success message with an error or a picker."""

    def test_claim_is_exclusive_per_file_and_released_afterwards(self, seeded):
        inter = seeded.h.interactions
        with inter.claim("C1", "F2") as first:
            with inter.claim("C1", "F2") as second, inter.claim("C1", "F9") as other:
                assert first is True and second is False and other is True
        with inter.claim("C1", "F2") as again:
            assert again is True

    def test_claim_is_released_after_an_exception(self, seeded):
        inter = seeded.h.interactions
        with pytest.raises(RuntimeError):
            with inter.claim("C1", "F2"):
                raise RuntimeError("boom")
        with inter.claim("C1", "F2") as again:
            assert again is True

    def test_second_click_while_the_first_is_running_does_nothing(self, seeded):
        inter = seeded.h.interactions
        ref = ix.Ref("F2", "U2", "essay")
        with inter.claim("C1", "F2"):
            inter._finish_submit(seeded.slack, "C1", "50.5", ref, "essay")
        assert seeded.slack.named("chat_update") == [] and seeded.service.doc_detail("C1", "essay").versions[-1].version == 1

    def test_two_simultaneous_confirms_create_one_version_and_keep_the_success_message(self, seeded):
        import threading

        ref = ix.Ref("F2", "U2", "essay")
        threads = [threading.Thread(target=seeded.h.interactions._finish_submit, args=(seeded.slack, "C1", "50.5", ref, "essay"))
                   for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert [v.version for v in seeded.service.doc_detail("C1", "essay").versions] == [1, 2]
        last = seeded.slack.named("chat_update")[-1]
        assert "received" in last["text"] or "already submitted" in last["text"]
        assert not seeded.slack.named("chat_postEphemeral")

    def test_a_file_that_is_already_a_version_is_reported_not_resubmitted(self, seeded):
        ref = ix.Ref("F1", "U1", "essay")
        seeded.h.interactions._finish_submit(seeded.slack, "C1", "9.9", ref, "essay")
        assert "already submitted" in seeded.slack.named("chat_update")[-1]["text"]
