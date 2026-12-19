"""Chaos tests: hostile, random and malformed input must never escape as an unexpected exception,
leak temp files, or leave the data in an inconsistent state."""

from __future__ import annotations

import random
import string
import threading

import pytest

from conftest import Recorder, make_docx
from hwbot.commands import parse_command, parse_submit_message
from hwbot.errors import UserError
from hwbot.textutil import normalize_name, parse_idx, parse_version

ALPHABET = (
    string.printable + "　 ​‮﻿\x00\x07\x1b" + "中文日本語한국어😀🔥<>&|`*_~#@!/\\'\"{}[]()"
    + "̸́\U0001f9d1‍\U0001f4bb"
)


def rand_text(rng: random.Random, max_len: int = 80) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, max_len)))


def rand_value(rng: random.Random, depth: int = 0):
    kind = rng.randint(0, 7 if depth < 3 else 4)
    if kind == 0:
        return None
    if kind == 1:
        return rng.choice([0, 1, -1, 2**70, 3.14, True, False])
    if kind == 2:
        return rand_text(rng, 30)
    if kind == 3:
        return rng.choice(["F1", "U1", "C1", "essay", "F1|U1|essay", "pick|F1|U1", "1.1"])
    if kind == 4:
        return b"bytes"
    if kind == 5:
        return [rand_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return {rng.choice(["id", "name", "value", "user", "channel", "ts", "text", "files", "actions", "message",
                        "block_id", "selected_option", "trigger_id", "state", "values", "private_metadata", "type"]):
            rand_value(rng, depth + 1) for _ in range(rng.randint(0, 5))}


class TestParsersNeverCrash:
    def test_random_commands(self):
        rng = random.Random(1)
        for _ in range(4000):
            text = rand_text(rng)
            try:
                parse_command(text)
            except UserError:
                pass
            try:
                parse_submit_message(text)
            except UserError:
                pass

    def test_structured_garbage_around_real_commands(self):
        rng = random.Random(2)
        words = ["list", "compare", "comment", "todo", "resolved", "resolve", "reopen", "submit", "help", "hw"]
        for _ in range(3000):
            text = " ".join(rng.choice(words + [rand_text(rng, 10), "v1", "#2", "9" * 30, "-1"]) for _ in range(rng.randint(1, 6)))
            for fn in (parse_command, parse_submit_message):
                try:
                    fn(text)
                except UserError:
                    pass

    def test_dollar_separated_comments(self):
        rng = random.Random(11)
        pieces = ["", " ", "x", "line one\nline two", "\\$", "a\\$b", "$", "$$", "中文😀", "<!channel>", "\x00\x07", "y" * 3000, rand_text(rng, 40)]
        for _ in range(3000):
            body = "$".join(rng.choice(pieces) for _ in range(rng.randint(0, 30)))
            try:
                cmd = parse_command("comment essay " + body)
            except UserError:
                continue
            assert 1 <= len(cmd.texts) <= 20 and cmd.text == cmd.texts[0]
            assert all(t == t.strip() and t and len(t) <= 2000 for t in cmd.texts)

    def test_extreme_dollar_inputs(self):
        for body in ("$" * 10**5, "\\$" * 10**5, "a$" * 10**5, ("x" * 100 + "$") * 50):
            try:
                parse_command("comment essay " + body)
            except UserError:
                pass

    @pytest.mark.parametrize("fn", [normalize_name, parse_version, parse_idx])
    def test_scalar_parsers(self, fn):
        rng = random.Random(3)
        for _ in range(2000):
            try:
                fn(rand_text(rng, 100))
            except UserError:
                pass

    def test_extreme_sizes(self):
        for size in (10**5, 10**6):
            for fn in (parse_command, parse_submit_message):
                try:
                    fn("comment essay " + "x" * size)
                except UserError:
                    pass
        with pytest.raises(UserError):
            parse_command("comment essay " + "x" * 10**6)  # rejected, not processed


class TestHandlersNeverRaise:
    def test_random_comment_commands_against_a_real_document(self, env, docs):
        env.upload("F1", "essay.docx", docs[0])
        rng = random.Random(12)
        for _ in range(300):
            body = "$".join(rand_text(rng, 40) for _ in range(rng.randint(0, 25)))
            rec = Recorder()
            env.h.handle_command({"text": "comment essay " + body, "user_id": "U1", "channel_id": "C1"}, rec, env.slack)
            assert rec.messages  # always answered, publicly or privately
        for text in ("todo", "todo essay", "resolved", "resolved essay", "list", "list essay", "help"):
            rec = Recorder()
            env.h.handle_command({"text": text, "user_id": "U1", "channel_id": "C1"}, rec, env.slack)
            assert rec.messages and all(isinstance(m.text, str) and m.text for m in rec.messages)

    def test_random_slash_command_payloads(self, env):
        rng = random.Random(4)
        for _ in range(1500):
            payload = {"text": rand_text(rng), "user_id": rng.choice(["U1", "", None, 5, rand_text(rng, 8)]),
                       "channel_id": rng.choice(["C1", "", None, rand_text(rng, 8)])}
            env.h.handle_command(payload, Recorder(), env.slack)
        for _ in range(500):
            env.h.handle_command(rand_value(rng) if isinstance(rand_value(rng), dict) else {"text": rand_value(rng)}, Recorder(), env.slack)

    def test_random_message_events(self, env, docs):
        env.add_file("F1", "a.docx", docs[0].read_bytes())
        rng = random.Random(5)
        for _ in range(1500):
            event = {k: rand_value(rng) for k in rng.sample(["user", "channel", "ts", "text", "files", "subtype", "bot_id"], rng.randint(0, 7))}
            if rng.random() < 0.3:
                event.update(user="U1", channel="C1", ts="1.1", files=[rand_value(rng)])
            env.h.handle_message(event, env.slack)
        assert list(env.service.blobs.tmp_dir().iterdir()) == []

    def test_random_interaction_payloads(self, env):
        inter = env.h.interactions
        rng = random.Random(6)
        handlers = [inter.handle_pick, inter.handle_confirm, inter.handle_cancel, inter.handle_dismiss, inter.handle_new_click]
        for _ in range(2000):
            body = rand_value(rng)
            if not isinstance(body, dict) or rng.random() < 0.5:
                body = {"user": {"id": rng.choice(["U1", None, 3])}, "channel": {"id": "C1"}, "message": {"ts": "1.1"},
                        "actions": [{"value": rand_value(rng), "block_id": rand_value(rng),
                                     "selected_option": rand_value(rng)}], "trigger_id": rand_value(rng)}
            rng.choice(handlers)(body, env.slack)  # must not raise

    def test_random_modal_submissions_always_ack_exactly_once(self, env):
        rng = random.Random(7)
        for _ in range(1500):
            acks = []
            view = rand_value(rng)
            if not isinstance(view, dict) or rng.random() < 0.5:
                view = {"private_metadata": rng.choice(["{}", "[]", "null", "{not json", '{"c":"C1","t":"1","f":"F1","u":"U1"}',
                                                        rand_text(rng, 20)]),
                        "state": rand_value(rng)}
            body = rng.choice([{"user": {"id": "U1"}}, {}, {"user": None}, rand_value(rng)])
            env.h.interactions.handle_new_doc_submit(lambda **kw: acks.append(kw), body, view, env.slack)
            assert len(acks) == 1  # Slack shows an error to the user if a modal submission is never acknowledged


class TestConcurrency:
    def test_many_simultaneous_submissions_get_distinct_versions(self, service, tmp_path):
        files = [make_docx(tmp_path / f"f{i}.docx", [("p", f"content number {i}")]) for i in range(12)]
        errors, versions = [], []

        def work(path, user):
            staged = service.blobs.stage_file(path)
            try:
                versions.append(service.submit("C1", user, "shared", staged, path.name).version.version)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                staged.discard()

        threads = [threading.Thread(target=work, args=(f, f"U{i % 4}")) for i, f in enumerate(files)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errors and sorted(versions) == list(range(1, 13))
        assert [v.version for v in service.doc_detail("C1", "shared").versions] == list(range(1, 13))
        assert list(service.blobs.tmp_dir().iterdir()) == []

    def test_resolve_races_have_exactly_one_winner(self, service, tmp_path):
        staged = service.blobs.stage_file(make_docx(tmp_path / "a.docx", [("p", "x")]))
        service.submit("C1", "U1", "doc", staged, "a.docx")
        service.add_comment("C1", "doc", "UT", "problem")
        outcomes = []

        def work(user):
            try:
                service.resolve("C1", "doc", 1, user)
                outcomes.append("won")
            except UserError:
                outcomes.append("lost")

        threads = [threading.Thread(target=work, args=(f"U{i}",)) for i in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert outcomes.count("won") == 1 and outcomes.count("lost") == 9
        _, events = service.comment_history("C1", "doc")
        assert [e.action for e in events[1]] == ["create", "resolve"]


class TestHostileFiles:
    @pytest.mark.parametrize("payload", [
        b"", b"\x00" * 1000, b"PK\x03\x04", b"PK\x03\x04" + b"\xff" * 5000, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600,
        b"<?xml version='1.0'?><x/>", b"%PDF-1.7\n" + b"0" * 2000, bytes(range(256)) * 40,
    ])
    @pytest.mark.parametrize("name", ["a.docx", "a.pptx", "a.doc", "a.ppt", "A.DOCX", "a.docx.exe", "..docx", "a b c.docx"])
    def test_garbage_uploads_through_the_full_handler(self, env, payload, name):
        env.add_file("F1", name, payload)
        env.h.handle_message({"user": "U1", "channel": "C1", "ts": "1.1", "text": "hw submit essay", "files": [{"id": "F1"}]}, env.slack)
        assert env.service.list_docs("C1") == []
        assert list(env.service.blobs.tmp_dir().iterdir()) == []
        replies = env.slack.named("chat_postEphemeral")
        assert len(replies) == 1 and replies[0]["text"].startswith(("⚠️", "❌"))
