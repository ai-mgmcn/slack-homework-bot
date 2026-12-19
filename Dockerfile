# syntax=docker/dockerfile:1
#
# Build:   docker build -t hwbot .
# Check:   docker run --rm --env-file .env hwbot --check
# Run:     docker compose up -d        (see docker-compose.yml)
# Test:    docker build --target test -t hwbot-test .     (runs the whole test suite inside the image)
#
# Behind a proxy/mirror, or to pin another Python: --build-arg PYTHON_IMAGE=registry.example.com/python:3.13-slim

ARG PYTHON_IMAGE=python:3.13-slim
FROM ${PYTHON_IMAGE} AS base

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python \
    PATH="/opt/venv/bin:$PATH"

# System tools: Chromium prints the PDF report, LibreOffice converts .doc/.ppt and renders slide
# thumbnails, poppler turns PDF pages into PNGs, Noto CJK provides Chinese glyphs, tini reaps zombies.
# Carlito/Caladea/Liberation are metric-compatible with Calibri/Cambria/Arial/Times New Roman/Courier New:
# without them LibreOffice substitutes wider or narrower fonts and slide text overlaps or wraps differently.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      chromium \
      libreoffice-writer libreoffice-impress \
      poppler-utils \
      fonts-noto-cjk fonts-noto-color-emoji \
      fonts-crosextra-carlito fonts-crosextra-caladea fonts-liberation fonts-dejavu-core \
      tini ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Free stand-ins for fonts that cannot be shipped (Aptos, Segoe UI, Tahoma, ...), see the file for the reasoning.
COPY docker/fonts.conf /etc/fonts/local.conf

RUN pip install --no-cache-dir "uv>=0.9,<1"

# Unprivileged user; /data is the only place the app writes (mount a volume there).
RUN useradd --system --uid 10001 --create-home --home-dir /home/hwbot hwbot \
 && mkdir -p /data /app \
 && chown hwbot:hwbot /data /app

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev

# ---- runtime stage (listed first so `--target runtime` never builds/runs the test stage) -------------------
FROM base AS runtime
COPY scripts ./scripts

ENV HW_DATA_DIR=/data \
    HOME=/home/hwbot \
    # Chromium's own sandbox needs user namespaces, which Docker's default seccomp profile blocks. The
    # container is the sandbox here: JavaScript and all network access are disabled for the renderer and
    # only escaped, generated HTML is ever opened.
    HW_CHROME_NO_SANDBOX=1

USER hwbot
VOLUME ["/data"]
ENTRYPOINT ["/usr/bin/tini", "--", "hwbot"]

# ---- test stage: run the full suite against the real Chromium/LibreOffice in this image -------------------
FROM base AS test
COPY tests ./tests
COPY scripts ./scripts
RUN uv sync --locked \
 && HW_CHROME_NO_SANDBOX=1 HW_DATA_DIR=/tmp/hwtest python -m pytest -p no:cacheprovider --cov --cov-report=term-missing
