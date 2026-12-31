from __future__ import annotations

import os
import stat
import time

import pytest

from conftest import needs_chrome, needs_soffice
from hwbot import tools
from hwbot.config import load_config
from hwbot.errors import ToolError
from hwbot.tools import ChromePdf, Pdftoppm, Soffice, run_tool


def script(path, body: str):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


class TestRunTool:
    def test_success_and_failure_and_missing(self):
        run_tool(["true"], 5, "x")
        with pytest.raises(ToolError, match="exit code 1"):
            run_tool(["false"], 5, "x")
        with pytest.raises(ToolError, match="missing the program"):
            run_tool(["/definitely/not/here"], 5, "x")

    def test_timeout_kills_the_whole_process_group(self, tmp_path):
        marker = tmp_path / "child.pid"
        cmd = ["sh", "-c", f"sleep 30 & echo $! > {marker}; wait"]
        start = time.monotonic()
        with pytest.raises(ToolError, match="timed out"):
            run_tool(cmd, 1, "slow")
        assert time.monotonic() - start < 6
        time.sleep(0.2)
        child = int(marker.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)  # the grandchild is gone too

    def test_done_probe_ends_a_hanging_process(self, tmp_path):
        out = tmp_path / "out"
        start = time.monotonic()
        run_tool(["sh", "-c", f"echo hi > {out}; sleep 30"], 20, "x", done=out.exists)
        assert time.monotonic() - start < 5

    def test_done_probe_tolerates_nonzero_exit(self, tmp_path):
        out = tmp_path / "out"
        run_tool(["sh", "-c", f"echo hi > {out}; exit 3"], 5, "x", done=out.exists)
        with pytest.raises(ToolError):
            run_tool(["sh", "-c", "exit 3"], 5, "x", done=lambda: False)

    def test_exception_in_probe_still_kills_child(self, tmp_path):
        marker = tmp_path / "pid"

        def boom():
            raise RuntimeError("probe broke")

        with pytest.raises(RuntimeError):
            run_tool(["sh", "-c", f"echo $$ > {marker}; sleep 30"], 10, "x", done=boom)
        time.sleep(0.3)
        with pytest.raises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)

    def test_failures_log_stderr_for_the_operator_but_not_the_user(self, tmp_path, caplog):
        import logging

        with caplog.at_level(logging.ERROR, logger="hwbot.tools"):
            with pytest.raises(ToolError) as exc:
                run_tool(["sh", "-c", "echo 'secret-diagnostic: no display' >&2; exit 4"], 5, "rendering")
        assert "secret-diagnostic" in caplog.text and "code 4" in caplog.text
        assert "secret-diagnostic" not in exc.value.message
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="hwbot.tools"):
            with pytest.raises(ToolError):
                run_tool(["sh", "-c", "exit 5"], 5, "rendering")
        assert "(no stderr output)" in caplog.text
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="hwbot.tools"):
            with pytest.raises(ToolError, match="timed out"):
                run_tool(["sh", "-c", "echo stuck >&2; sleep 30"], 1, "rendering")
        assert "timed out" in caplog.text and "stuck" in caplog.text
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="hwbot.tools"):
            with pytest.raises(ToolError):
                run_tool(["/definitely/not/here"], 5, "rendering")
        assert "cannot start" in caplog.text

    def test_messages_keep_acronyms_intact(self):
        with pytest.raises(ToolError) as exc:
            run_tool(["false"], 5, "PDF rendering")
        assert exc.value.message.startswith("PDF rendering failed")  # not "Pdf rendering"
        assert tools._sentence("") == "" and tools._sentence("libreoffice conversion") == "Libreoffice conversion"

    def test_private_env_moves_every_user_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-secret")
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-secret")
        env = tools.private_env(tmp_path / "home")
        assert env["HOME"] == str(tmp_path / "home")
        assert all(env[k].startswith(str(tmp_path / "home")) for k in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"))
        assert env["PATH"] == os.environ["PATH"]
        assert "SLACK_BOT_TOKEN" not in env and "SLACK_APP_TOKEN" not in env

    def test_env_is_passed_to_the_child(self, tmp_path):
        out = tmp_path / "seen"
        run_tool(["sh", "-c", f'echo "$HOME" > {out}'], 5, "x", env=tools.private_env(tmp_path / "h"))
        assert out.read_text().strip() == str(tmp_path / "h")

    def test_kill_group_tolerates_dead_process(self):
        import subprocess

        p = subprocess.Popen(["true"], start_new_session=True)
        p.wait()
        tools._kill_group(p)


class TestSoffice:
    def test_missing_binary(self, tmp_path):
        with pytest.raises(ToolError, match="LibreOffice is not installed"):
            Soffice(None, 5, tmp_path).convert(tmp_path / "a.doc", "docx", tmp_path)

    def fake(self, tmp_path, body):
        scratch = tmp_path / "scratch"
        scratch.mkdir(exist_ok=True)
        binary = script(tmp_path / "fake-soffice", body)
        return Soffice(binary, 10, scratch), scratch

    CONVERT = (
        'while [ $# -gt 0 ]; do case "$1" in --outdir) out="$2"; shift;; --convert-to) ext="$2"; shift;; '
        '-*) ;; *) src="$1";; esac; shift; done\n'
    )

    def test_convert_success_and_profile_cleanup(self, tmp_path):
        so, scratch = self.fake(tmp_path, self.CONVERT + 'b=$(basename "$src"); echo data > "$out/${b%.*}.$ext"\n')
        src = tmp_path / "in.doc"
        src.write_bytes(b"x")
        out = tmp_path / "out"
        out.mkdir()
        assert so.convert(src, "docx", out) == out / "in.docx"
        assert list(scratch.iterdir()) == []  # temporary LibreOffice profile removed

    def test_no_output_or_empty_output(self, tmp_path):
        so, _ = self.fake(tmp_path, "exit 0\n")
        src = tmp_path / "in.doc"
        src.write_bytes(b"x")
        with pytest.raises(ToolError, match="produced no result"):
            so.convert(src, "docx", tmp_path)
        so2, _ = self.fake(tmp_path, self.CONVERT + ': > "$out/in.docx"\n')
        with pytest.raises(ToolError, match="produced no result"):
            so2.convert(src, "docx", tmp_path)

    def test_oversized_result(self, tmp_path, monkeypatch):
        so, _ = self.fake(tmp_path, self.CONVERT + 'echo data > "$out/in.docx"\n')
        src = tmp_path / "in.doc"
        src.write_bytes(b"x")
        monkeypatch.setattr(tools, "MAX_PDF_BYTES", 2)
        with pytest.raises(ToolError, match="too large"):
            so.convert(src, "docx", tmp_path)

    def test_failure_is_a_toolerror_and_profile_removed(self, tmp_path):
        so, scratch = self.fake(tmp_path, "exit 1\n")
        with pytest.raises(ToolError):
            so.convert(tmp_path / "x.doc", "docx", tmp_path)
        assert list(scratch.iterdir()) == []


class TestPdftoppm:
    def test_missing(self, tmp_path):
        with pytest.raises(ToolError, match="poppler"):
            Pdftoppm(None, 5).render(tmp_path / "a.pdf", tmp_path)

    def test_renders_sorted_pages(self, tmp_path):
        binary = script(tmp_path / "pp", 'for a; do last="$a"; done; echo a > "${last}-2.png"; echo b > "${last}-1.png"\n')
        out = tmp_path / "pages"
        out.mkdir()
        files = Pdftoppm(binary, 5).render(tmp_path / "x.pdf", out)
        assert [f.name for f in files] == ["page-1.png", "page-2.png"]

    def test_thumbnails_have_a_fixed_pixel_width(self, tmp_path):
        """Whatever the slide size, the PNG width is fixed (sharp text, bounded file size)."""
        log = tmp_path / "args.txt"
        binary = script(tmp_path / "pp", f'echo "$@" > {log}\nfor a; do last="$a"; done; echo a > "${{last}}-1.png"\n')
        out = tmp_path / "pages"
        out.mkdir()
        Pdftoppm(binary, 5).render(tmp_path / "x.pdf", out)
        args = log.read_text().split()
        assert args[args.index("-scale-to-x") + 1] == "1000" and args[args.index("-scale-to-y") + 1] == "-1"
        assert "-r" not in args


class TestChrome:
    def fake(self, tmp_path, body, no_sandbox=False):
        scratch = tmp_path / "scratch"
        scratch.mkdir(exist_ok=True)
        return ChromePdf(script(tmp_path / "fake-chrome", body), 10, scratch, no_sandbox), scratch

    WRITE = 'for a; do case "$a" in --print-to-pdf=*) out="${a#--print-to-pdf=}";; esac; done\n'

    def test_missing(self, tmp_path):
        with pytest.raises(ToolError, match="Chrome"):
            ChromePdf(None, 5, tmp_path).render("<p>x</p>")

    def test_success_even_if_chrome_dies_during_teardown(self, tmp_path):
        # a complete PDF is detected and the hanging process is killed
        body = self.WRITE + 'python3 - "$out" <<"EOF"\nimport sys\nopen(sys.argv[1],"wb").write(b"%PDF-1.4\\n"+b"x"*100+b"\\n%%EOF\\n")\nEOF\nsleep 30\n'
        chrome, scratch = self.fake(tmp_path, body)
        start = time.monotonic()
        assert chrome.render("<p>x</p>").startswith(b"%PDF")
        assert time.monotonic() - start < 8
        assert list(scratch.iterdir()) == []  # work directory removed

    def write_pdf(self, payload: str):
        return self.WRITE + f"printf '{payload}' > \"$out\"\n"

    def test_invalid_outputs(self, tmp_path):
        chrome, _ = self.fake(tmp_path, "exit 0\n")
        with pytest.raises(ToolError, match="PDF rendering failed"):
            chrome.render("x")
        chrome, _ = self.fake(tmp_path, self.WRITE + ': > "$out"\n')
        with pytest.raises(ToolError, match="unexpected size"):
            chrome.render("x")
        chrome, _ = self.fake(tmp_path, self.WRITE + 'python3 -c "open(\'$out\',\'wb\').write(b\'NOTPDF\'*50+b\'%%EOF\')"\n')
        with pytest.raises(ToolError, match="not valid"):
            chrome.render("x")

    def test_oversized_pdf(self, tmp_path, monkeypatch):
        body = self.WRITE + 'python3 -c "open(\'$out\',\'wb\').write(b\'%PDF\'+b\'x\'*200+b\'%%EOF\')"\n'
        chrome, _ = self.fake(tmp_path, body)
        monkeypatch.setattr(tools, "MAX_PDF_BYTES", 100)
        with pytest.raises(ToolError, match="unexpected size"):
            chrome.render("x")

    def test_flags_security_and_sandbox_option(self, tmp_path):
        argfile = tmp_path / "args"
        body = (f'echo "$@" > {argfile}\necho "HOME=$HOME" >> {argfile}\n' + self.WRITE +
                'python3 -c "open(\'$out\',\'wb\').write(b\'%PDF\'+b\'x\'*200+b\'\\n%%EOF\\n\')"\n')
        chrome, _ = self.fake(tmp_path, body, no_sandbox=True)
        chrome.render("x")
        args = argfile.read_text()
        assert "--no-sandbox" in args and "MAP * ~NOTFOUND" in args
        assert "--use-mock-keychain" in args and "--password-store=basic" in args  # no keychain prompts
        assert f"HOME={tmp_path / 'scratch'}" in args and "pdf-" in args  # private, per-render home
        chrome2, _ = self.fake(tmp_path, body, no_sandbox=False)
        chrome2.render("x")
        assert "--no-sandbox" not in argfile.read_text()

    def test_pdf_complete_probe(self, tmp_path):
        f = tmp_path / "f.pdf"
        assert tools._pdf_complete(f) is False  # missing
        f.write_bytes(b"%PDF" + b"x" * 10)
        assert tools._pdf_complete(f) is False  # too small
        f.write_bytes(b"%PDF" + b"x" * 200)
        assert tools._pdf_complete(f) is False  # no EOF marker
        f.write_bytes(b"%PDF" + b"x" * 200 + b"\n%%EOF\n")
        assert tools._pdf_complete(f) is True

    @needs_chrome
    def test_real_chrome_renders_cjk_pdf(self, tmp_path):
        cfg = load_config(dict(os.environ), require_tokens=False)
        # CJK/Unicode regression: real Chrome must render CJK text into a valid PDF
        pdf = ChromePdf(cfg.chrome_bin, 90, tmp_path, cfg.chrome_no_sandbox).render("<html><body><h1>你好 hello</h1></body></html>")
        assert pdf.startswith(b"%PDF") and len(pdf) > 1000


@needs_soffice
def test_real_pdftoppm_and_soffice_pipeline(tmp_path):
    from factory import make_pptx

    cfg = load_config({}, require_tokens=False)
    deck = make_pptx(tmp_path / "d.pptx", [{"title": "one"}, {"title": "two"}])
    pdf = Soffice(cfg.soffice_bin, 120, tmp_path).convert(deck, "pdf", tmp_path)
    pages = tmp_path / "pages"
    pages.mkdir()
    assert len(Pdftoppm(cfg.pdftoppm_bin, 60).render(pdf, pages)) == 2
