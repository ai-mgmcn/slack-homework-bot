from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import needs_chrome, needs_soffice, make_docx, make_pptx, png_bytes, submit_file
from hwbot import app as app_mod
from hwbot import bootstrap
from hwbot.config import load_config


class FakeBoltApp:
    """Captures the listeners that build_app registers."""

    def __init__(self, token, **kw):
        self.token, self.kw = token, kw
        self.client = object()
        self.commands, self.events, self.errors = {}, {}, []
        self.actions, self.views = {}, {}

    def command(self, name):
        return lambda fn: self.commands.setdefault(name, fn)

    def event(self, name):
        return lambda fn: self.events.setdefault(name, fn)

    def action(self, name):
        return lambda fn: self.actions.setdefault(name, fn)

    def view(self, name):
        return lambda fn: self.views.setdefault(name, fn)

    def error(self, fn):
        self.errors.append(fn)
        return fn


def test_build_app_registers_thin_listeners(tmp_path, monkeypatch):
    monkeypatch.setattr(app_mod, "App", FakeBoltApp)
    cfg = load_config({"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1", "HW_DATA_DIR": str(tmp_path / "d"),
                      "HW_ADMIN_USERS": "UADMIN"})
    bolt = app_mod.build_app(cfg, token_verification_enabled=False)
    assert bolt.token == "xoxb-1" and set(bolt.commands) == {"/hw"} and set(bolt.events) == {"message"}

    order, sent = [], []
    respond = lambda **kw: (order.append("respond"), sent.append(kw))  # noqa: E731
    for text in ("enable", "help"):  # the configured administrator switches the bot on, then it answers
        bolt.commands["/hw"](ack=lambda: order.append("ack"), command={"text": text, "user_id": "UADMIN", "channel_id": "C1"},
                             respond=respond, client=None)
    assert order == ["ack", "respond", "ack", "respond"] and "enabled" in sent[0]["text"]  # acked before doing any work
    assert "Homework bot" in sent[1]["text"]
    bolt.events["message"](event={"user": "U1"}, client=None)  # malformed event: ignored, no exception
    bolt.errors[0](RuntimeError("boom"), {})  # error hook only logs

    from hwbot import interactions as ix

    assert set(bolt.actions) == {ix.PICK, ix.CONFIRM, ix.CANCEL, ix.DISMISS, ix.NEW} and set(bolt.views) == {ix.MODAL}
    acked = []
    for action_id in bolt.actions:  # every button acks first, then a malformed payload is reported rather than raised
        body = {"user": {"id": "U1"}, "channel": {"id": "C1"}, "message": {"ts": "1.1"}, "actions": [{"value": "bad"}]}
        client = type("C", (), {"chat_postEphemeral": lambda self, **kw: acked.append(kw)})()
        bolt.actions[action_id](ack=lambda: acked.append("ack"), body=body, client=client)
    assert acked.count("ack") == 5


def test_real_bolt_app_can_be_constructed_offline(tmp_path):
    cfg = load_config({"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1", "HW_DATA_DIR": str(tmp_path / "d")})
    bolt = app_mod.build_app(cfg, token_verification_enabled=False)
    assert bolt is not None


def test_bootstrap_cleans_stale_temp_files(tmp_path):
    cfg = load_config({"HW_DATA_DIR": str(tmp_path / "d")}, require_tokens=False)
    cfg.blob_dir.mkdir(parents=True)
    (cfg.blob_dir / "tmp").mkdir()
    (cfg.blob_dir / "tmp" / "stale-upload").write_text("left over from a crash")
    service, blobs = bootstrap.build_service(cfg)
    assert list(blobs.tmp_dir().iterdir()) == []


def pdf_text(pdf: bytes, tmp_path: Path) -> str | None:
    if not shutil.which("pdftotext"):
        return None
    f = tmp_path / "out.pdf"
    f.write_bytes(pdf)
    return subprocess.run(["pdftotext", "-layout", str(f), "-"], capture_output=True, text=True, check=True).stdout


@needs_chrome
def test_end_to_end_word_with_real_chrome(real_service, tmp_path):
    v1 = make_docx(tmp_path / "v1.docx", [("h1", "City transport"), ("p", "Metro coverage is insufficient."), ("p", "Transfers are inconvenient.")])
    v2 = make_docx(tmp_path / "v2.docx", [("h1", "City transport"), ("p", "Metro coverage is clearly insufficient."), ("p", "Transfers are inconvenient."), ("p", "A newly added paragraph.")])
    submit_file(real_service, v1)
    real_service.add_comment("C1", "essay", "UT", "Add the data sources")  # raised in v1, still open in v2
    submit_file(real_service, v2)
    result = real_service.compare("C1", "essay")
    assert result.pdf.startswith(b"%PDF") and result.has_changes
    text = pdf_text(result.pdf, tmp_path)
    if text is not None:
        assert "City transport" in text and "newly added paragraph" in text and "Add the data sources" in text


@needs_chrome
@needs_soffice
def test_end_to_end_ppt_with_thumbnails(real_service, tmp_path):
    a = make_pptx(tmp_path / "a.pptx", [{"title": "Intro", "body": ["Background"]}, {"title": "Plan", "body": ["x"], "image": png_bytes()}])
    b = make_pptx(tmp_path / "b.pptx", [{"title": "Intro", "body": ["Background and goals"]}, {"title": "Plan", "body": ["x"], "image": png_bytes((0, 0, 255))}])
    submit_file(real_service, a, name="deck")
    submit_file(real_service, b, name="deck")
    result = real_service.compare("C1", "deck")
    assert result.pdf.startswith(b"%PDF") and result.summary.startswith("Slides")
    # thumbnails were generated and cached for both versions
    for v in real_service.doc_detail("C1", "deck").versions:
        assert (real_service.blobs.thumbs_dir(v.sha256) / "1.png").is_file()
    again = real_service.compare("C1", "deck")  # served from cache
    assert again.pdf.startswith(b"%PDF")


@needs_chrome
@needs_soffice
def test_ppt_with_hidden_slide_degrades_gracefully(real_service, tmp_path):
    a = make_pptx(tmp_path / "a.pptx", [{"title": "one"}, {"title": "two"}])
    b = make_pptx(tmp_path / "b.pptx", [{"title": "one"}, {"title": "two!"}])
    from pptx import Presentation

    for f in (a, b):
        prs = Presentation(str(f))
        prs.slides[1]._element.set("show", "0")  # hidden slide: LibreOffice omits it from the PDF
        prs.save(str(f))
    submit_file(real_service, a, name="deck")
    submit_file(real_service, b, name="deck")
    result = real_service.compare("C1", "deck")
    assert result.pdf.startswith(b"%PDF")  # report still produced, just without thumbnails


@needs_chrome
def test_chrome_escapes_hostile_content(real_service, tmp_path):
    evil = '<script>document.title="pwned"</script><img src="http://127.0.0.1:9/x">'
    v1 = make_docx(tmp_path / "v1.docx", [("p", "ok")])
    v2 = make_docx(tmp_path / "v2.docx", [("p", "ok"), ("p", evil)])
    submit_file(real_service, v1)
    submit_file(real_service, v2)
    result = real_service.compare("C1", "essay")
    text = pdf_text(result.pdf, tmp_path)
    if text is not None:
        assert "<script>" in text  # shown as literal text, never executed
