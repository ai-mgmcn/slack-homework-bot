"""Compose the application object graph from a :class:`Config`."""

from __future__ import annotations

from typing import Any

from .config import Config
from .db import Database
from .handlers import Handlers
from .service import JobLimiter, Service
from .slack_files import SlackFileFetcher
from .storage import BlobStore
from .thumbs import ThumbnailCache, render_tag
from .tools import ChromePdf, Pdftoppm, Soffice


def build_service(cfg: Config) -> tuple[Service, BlobStore]:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    blobs = BlobStore(cfg.blob_dir, cfg.max_upload_bytes)
    blobs.purge_tmp()
    blobs.thumb_tag = render_tag()  # thumbnails rendered with other fonts are not reused
    soffice = Soffice(cfg.soffice_bin, cfg.tool_timeout_seconds, blobs.tmp_dir())
    pdftoppm = Pdftoppm(cfg.pdftoppm_bin, cfg.tool_timeout_seconds)
    chrome = ChromePdf(cfg.chrome_bin, cfg.tool_timeout_seconds, blobs.tmp_dir(), cfg.chrome_no_sandbox)
    service = Service(
        Database(cfg.db_path),
        blobs,
        soffice,
        chrome,
        ThumbnailCache(blobs, soffice, pdftoppm),
        JobLimiter(cfg.max_concurrent_jobs, cfg.job_wait_seconds),
    )
    return service, blobs


def build_handlers(cfg: Config, client: Any) -> Handlers:
    service, blobs = build_service(cfg)
    return Handlers(service, SlackFileFetcher(client, cfg.slack_bot_token, blobs, cfg.max_upload_bytes), cfg.admin_users)
