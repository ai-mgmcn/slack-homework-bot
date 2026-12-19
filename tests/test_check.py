from __future__ import annotations

import os
import stat

from hwbot.check import run_check
from hwbot.config import load_config


def cfg(tmp_path, **env):
    return load_config({"HW_DATA_DIR": str(tmp_path / "d"), **env}, require_tokens=False)


def test_all_present(tmp_path):
    lines = []
    c = cfg(tmp_path, HW_CHROME_BIN="/x/chrome", HW_SOFFICE_BIN="/x/so", HW_PDFTOPPM_BIN="/x/pp")
    assert run_check(c, lines.append) == 0
    assert lines[-1] == "all good" and sum(l.startswith("ok") for l in lines) == 4


def test_missing_tools_and_unwritable_dir(tmp_path):
    lines = []
    c = cfg(tmp_path, HW_CHROME_BIN="", HW_SOFFICE_BIN="", HW_PDFTOPPM_BIN="")
    from dataclasses import replace

    c = replace(c, chrome_bin=None, soffice_bin=None, pdftoppm_bin=None)
    assert run_check(c, lines.append) == 1
    assert sum(l.startswith("MISSING") for l in lines) == 3 and "3 problem(s)" in lines[-1]
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(stat.S_IREAD | stat.S_IEXEC)
    try:
        if os.access(locked, os.W_OK):  # running as root: permissions do not apply
            return
        bad = replace(c, data_dir=locked / "sub")
        out = []
        assert run_check(bad, out.append) == 1 and any(l.startswith("FAILED") for l in out)
    finally:
        locked.chmod(stat.S_IRWXU)


def test_main_entry(tmp_path, monkeypatch, capsys):
    from hwbot.__main__ import main

    for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert main([]) == 2 and "Configuration error" in capsys.readouterr().err
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-1")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-1")
    monkeypatch.setenv("HW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HW_CHROME_BIN", "/x/chrome")
    monkeypatch.setenv("HW_SOFFICE_BIN", "/x/so")
    monkeypatch.setenv("HW_PDFTOPPM_BIN", "/x/pp")
    assert main(["--check"]) == 0 and "all good" in capsys.readouterr().out
