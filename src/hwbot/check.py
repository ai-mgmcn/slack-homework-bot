"""Environment self-check: ``hwbot --check``. Useful in Docker and in CI. Never contacts Slack."""

from __future__ import annotations

import tempfile
from typing import Callable

from .config import NO_ADMINS_WARNING, Config


def run_check(cfg: Config, out: Callable[[str], None] = print) -> int:
    """Print a report and return 0 if everything needed is present, else 1."""
    problems = 0
    for label, binary in (("Chrome/Chromium (PDF)", cfg.chrome_bin), ("LibreOffice (.doc/.ppt, thumbnails)", cfg.soffice_bin),
                          ("pdftoppm (thumbnails)", cfg.pdftoppm_bin)):
        if binary:
            out(f"ok      {label}: {binary}")
        else:
            out(f"MISSING {label}")
            problems += 1
    if cfg.admin_users:
        out(f"ok      administrators: {len(cfg.admin_users)} configured (HW_ADMIN_USERS)")
    else:  # only a warning: grandfathered channels keep working, but new ones cannot be enabled
        out(f"WARNING {NO_ADMINS_WARNING}")
    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cfg.data_dir):
            pass
        out(f"ok      data dir writable: {cfg.data_dir}")
    except OSError as exc:
        out(f"FAILED  data dir {cfg.data_dir} is not writable: {exc}")
        problems += 1
    out("all good" if not problems else f"{problems} problem(s) found")
    return 1 if problems else 0
