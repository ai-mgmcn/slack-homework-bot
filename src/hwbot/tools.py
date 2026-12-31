"""Safe wrappers around external programs (LibreOffice, pdftoppm, Chrome).

Every call has a timeout, runs in its own process group (so a hung child and all its
descendants are killed), uses a private scratch directory, and never goes through a shell.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from .errors import ToolError

MAX_PDF_BYTES = 80 * 1024 * 1024
log = logging.getLogger("hwbot.tools")

_SAFE_ENV_KEYS = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "LANGUAGE", "TERM", "TZ", "TMPDIR",
    "FONTCONFIG_FILE", "FONTCONFIG_PATH", "LD_LIBRARY_PATH", "SAL_USE_VCLPLUGIN",
    "USER", "LOGNAME", "SYSTEMROOT",
)


def private_env(home: Path) -> dict[str, str]:
    """A minimal environment for untrusted document renderers, with user dirs under ``home``.

    Only safe runtime variables are copied from the parent process so secrets such as
    ``SLACK_BOT_TOKEN`` and ``SLACK_APP_TOKEN`` are never exposed to LibreOffice, Chromium, or
    pdftoppm. Per-user config/cache/data directories point at the disposable scratch directory.
    """
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_CACHE_HOME=str(home / ".cache"),
        XDG_DATA_HOME=str(home / ".local" / "share"),
    )
    return env


def run_tool(
    cmd: list[str], timeout: int, what: str, done: Callable[[], bool] | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Run ``cmd``; raise :class:`ToolError` on a missing binary, non-zero exit or timeout.

    ``done`` is an optional "the output is complete" probe. Some programs (headless Chrome in
    particular) write their result and then hang or exit non-zero while tearing down; when the
    probe reports completion the process group is killed and the run counts as a success.

    The program's stderr goes to a temp file; on failure its tail is logged (for the operator)
    but never shown to the Slack user.
    """
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err,
                start_new_session=True,
                env=env,
            )
        except OSError as exc:
            log.error("cannot start %s (%s): %s", what, cmd[0], exc)
            raise ToolError(f"The server is missing the program needed for {what}. Please contact the administrator.") from exc
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    code = proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if done is not None and done():
                        _kill_group(proc)
                        return
                    if time.monotonic() >= deadline:
                        _kill_group(proc)
                        log.error("%s timed out after %ss: %s", what, timeout, _tail(err))
                        raise ToolError(f"{_sentence(what)} timed out; the file may be too complex.") from None
        except BaseException:
            _kill_group(proc)
            raise
        _kill_group(proc)  # reap any stragglers the process left behind
        if code != 0 and not (done is not None and done()):
            log.error("%s exited with code %s: %s", what, code, _tail(err))
            raise ToolError(f"{_sentence(what)} failed (exit code {code}); the file may be corrupted.")


def _sentence(text: str) -> str:
    """Upper-case only the first letter (``str.capitalize`` would turn "PDF" into "Pdf")."""
    return text[:1].upper() + text[1:]


def _tail(fh, limit: int = 1500) -> str:
    try:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - limit))
        return fh.read().decode("utf-8", "replace").strip() or "(no stderr output)"
    except OSError:  # pragma: no cover - best effort diagnostics only
        return "(stderr unavailable)"


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL cannot be ignored
        pass


class Soffice:
    """LibreOffice headless conversions."""

    def __init__(self, binary: str | None, timeout: int, scratch_root: Path) -> None:
        self.binary = binary
        self.timeout = timeout
        self.scratch_root = scratch_root

    def _require(self) -> str:
        if not self.binary:
            raise ToolError("LibreOffice is not installed on the server, so .doc/.ppt files and slide thumbnails are unavailable.")
        return self.binary

    def convert(self, src: Path, target_ext: str, out_dir: Path) -> Path:
        """Convert ``src`` to ``target_ext`` (``docx``, ``pptx`` or ``pdf``) inside ``out_dir``."""
        binary = self._require()
        profile = Path(tempfile.mkdtemp(prefix="lo-profile-", dir=self.scratch_root))
        try:
            run_tool(
                [
                    binary,
                    f"-env:UserInstallation={profile.as_uri()}",
                    "--headless",
                    "--convert-to",
                    target_ext,
                    "--outdir",
                    str(out_dir),
                    str(src),
                ],
                self.timeout,
                "LibreOffice conversion",
                env=private_env(profile),
            )
        finally:
            shutil.rmtree(profile, ignore_errors=True)
        result = out_dir / f"{src.stem}.{target_ext}"
        if not result.is_file() or result.stat().st_size == 0:
            raise ToolError("The conversion produced no result; the file may be corrupted.")
        if result.stat().st_size > MAX_PDF_BYTES:
            raise ToolError("The conversion result is too large.")
        return result


class Pdftoppm:
    """Rasterise PDF pages to PNG thumbnails of a fixed pixel width (whatever the slide size is)."""

    def __init__(self, binary: str | None, timeout: int) -> None:
        self.binary = binary
        self.timeout = timeout

    def render(self, pdf: Path, out_dir: Path, width_px: int = 1000, max_pages: int = 200) -> list[Path]:
        if not self.binary:
            raise ToolError("pdftoppm (poppler) is not installed on the server, so slide thumbnails are unavailable.")
        prefix = out_dir / "page"
        run_tool(
            [self.binary, "-png", "-scale-to-x", str(width_px), "-scale-to-y", "-1", "-l", str(max_pages), str(pdf), str(prefix)],
            self.timeout,
            "thumbnail rendering",
            env=private_env(out_dir),
        )
        return sorted(out_dir.glob("page-*.png"))


def _pdf_complete(path: Path) -> bool:
    """True once ``path`` is a finished PDF (tail ends with the ``%%EOF`` marker)."""
    try:
        size = path.stat().st_size
        if size < 64:
            return False
        with open(path, "rb") as fh:
            fh.seek(max(0, size - 1024))
            return fh.read().rstrip().endswith(b"%%EOF")
    except OSError:
        return False


class ChromePdf:
    """HTML -> PDF using headless Chrome/Chromium with JavaScript and the network disabled."""

    def __init__(self, binary: str | None, timeout: int, scratch_root: Path, no_sandbox: bool = False) -> None:
        self.binary = binary
        self.timeout = timeout
        self.scratch_root = scratch_root
        self.no_sandbox = no_sandbox

    def render(self, html: str) -> bytes:
        if not self.binary:
            raise ToolError("Chrome/Chromium is not installed on the server, so PDF reports are unavailable.")
        work = Path(tempfile.mkdtemp(prefix="pdf-", dir=self.scratch_root))
        try:
            src, out = work / "report.html", work / "report.pdf"
            csp = '<meta http-equiv="Content-Security-Policy" content="script-src \'none\';">'
            if "<head>" in html:
                safe_html = html.replace("<head>", "<head>" + csp, 1)
            else:
                safe_html = csp + html
            src.write_text(safe_html, encoding="utf-8")
            cmd = [
                self.binary,
                "--headless=new",
                "--disable-gpu",
                "--disable-dev-shm-usage",  # Docker's /dev/shm is only 64 MB; use /tmp instead
                "--disable-extensions",
                "--no-first-run",
                # Never touch the OS keychain / password store (macOS would pop up an access prompt).
                "--use-mock-keychain",
                "--password-store=basic",
                "--no-pdf-header-footer",
                f"--user-data-dir={work / 'profile'}",
                f"--print-to-pdf={out}",
                "--host-resolver-rules=MAP * ~NOTFOUND",
            ]
            if self.no_sandbox:
                cmd.append("--no-sandbox")
            cmd.append(src.as_uri())
            run_tool(cmd, self.timeout, "PDF rendering", done=lambda: _pdf_complete(out), env=private_env(work))
            if not out.is_file():
                raise ToolError("PDF rendering failed.")
            size = out.stat().st_size
            if size == 0 or size > MAX_PDF_BYTES:
                raise ToolError("The generated PDF has an unexpected size.")
            data = out.read_bytes()
            if not data.startswith(b"%PDF"):
                raise ToolError("The generated PDF is not valid.")
            return data
        finally:
            shutil.rmtree(work, ignore_errors=True)
