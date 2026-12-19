"""Entry point: ``python -m hwbot`` (or the ``hwbot`` script). ``--check`` verifies the environment."""

from __future__ import annotations

import logging
import sys

from .config import NO_ADMINS_WARNING, ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if "--check" in args:
        from .check import run_check

        return run_check(cfg)
    if "--verify" in args:
        from .verify import run_verify

        return run_verify(cfg)
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    from .app import build_app

    for label, binary in (("Chrome", cfg.chrome_bin), ("LibreOffice", cfg.soffice_bin), ("pdftoppm", cfg.pdftoppm_bin)):
        if not binary:
            logging.warning("%s not found: related features will report an error to users", label)
    if not cfg.admin_users:
        logging.warning(NO_ADMINS_WARNING)
    app = build_app(cfg)
    worker = _start_backups(cfg)
    try:
        SocketModeHandler(app, cfg.slack_app_token).start()
    finally:
        if worker is not None:
            worker.stop()
    return 0


def _start_backups(cfg):  # type: ignore[no-untyped-def]
    """Check the database once and start the periodic backup (never prevents the bot from starting)."""
    from .backup import BackupWorker
    from .db import Database

    try:
        db = Database(cfg.db_path)
        problems = db.integrity_check()
        if problems:
            logging.error("DATABASE PROBLEM: %s. Restore the newest file in %s (see docs/deployment.md)", problems[:3], cfg.backup_dir)
        worker = BackupWorker(db, cfg.backup_dir, cfg.backup_keep, cfg.backup_interval_hours)
        worker.start()
        return worker
    except Exception:  # noqa: BLE001
        logging.exception("could not start the backup worker; the bot continues without automatic backups")
        return None


if __name__ == "__main__":
    sys.exit(main())
