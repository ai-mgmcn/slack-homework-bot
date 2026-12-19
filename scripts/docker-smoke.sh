#!/usr/bin/env bash
# Smoke-test the runtime image the way docker-compose.yml runs it (non-root, read-only root fs,
# no capabilities, memory/pids limits). Never contacts Slack.
#
#   scripts/docker-smoke.sh                      # default Python base image
#   PYTHON_IMAGE=registry.example.com/python:3.13-slim scripts/docker-smoke.sh
set -euo pipefail
cd "$(dirname "$0")/.."

IMAGE="${IMAGE:-hwbot:smoke}"
PYTHON_IMAGE="${PYTHON_IMAGE:-python:3.13-slim}"
VOL="hwbot-smoke-$$"
HARDEN=(--read-only --tmpfs /tmp:size=512m --cap-drop ALL --security-opt no-new-privileges:true
        --memory 2g --pids-limit 512 --cpus 2)
trap 'docker volume rm -f "$VOL" >/dev/null 2>&1 || true' EXIT

step() { printf '\n== %s ==\n' "$*"; }

step "build runtime image"
docker build --target runtime --build-arg PYTHON_IMAGE="$PYTHON_IMAGE" -t "$IMAGE" .

step "runs as an unprivileged user"
uid=$(docker run --rm "${HARDEN[@]}" --entrypoint id "$IMAGE" -u)
[ "$uid" != "0" ] || { echo "FAIL: container runs as root"; exit 1; }
echo "uid=$uid"

step "missing configuration fails fast with exit code 2"
set +e
docker run --rm "${HARDEN[@]}" "$IMAGE" --check >/dev/null 2>&1
code=$?
set -e
[ "$code" = "2" ] || { echo "FAIL: expected exit 2, got $code"; exit 1; }
echo "ok"

step "environment self-check (Chromium, LibreOffice, pdftoppm, writable /data)"
docker run --rm "${HARDEN[@]}" -e SLACK_BOT_TOKEN=xoxb-smoke -e SLACK_APP_TOKEN=xapp-smoke \
  -v "$VOL":/data "$IMAGE" --check

step "end to end: submit v1/v2 of a Word file and a PPT, comment, resolve, compare -> PDF"
docker run --rm "${HARDEN[@]}" -v "$VOL":/data --entrypoint /usr/bin/tini "$IMAGE" -- \
  python scripts/make_demo.py /data/demo

step "the demo PDFs are valid"
docker run --rm -v "$VOL":/data --entrypoint sh "$IMAGE" -c '
  set -e
  for f in /data/demo/*.pdf; do
    head -c 4 "$f" | grep -q "%PDF" || { echo "FAIL: $f is not a PDF"; exit 1; }
    echo "ok  $f ($(wc -c < "$f") bytes, $(pdfinfo "$f" | grep Pages))"
  done'

step "documents containing CJK text render with an embedded CJK font"
docker run --rm -i "${HARDEN[@]}" --entrypoint /usr/bin/tini "$IMAGE" -- python - <<'PY'
import subprocess, sys, tempfile
from pathlib import Path
from hwbot.config import load_config
from hwbot.tools import ChromePdf

cfg = load_config(require_tokens=False)
sample = "\u4e2d\u6587\u6587\u6863 \u65e5\u672c\u8a9e \ud55c\uad6d\uc5b4"  # Chinese, Japanese, Korean
pdf = ChromePdf(cfg.chrome_bin, 90, Path(tempfile.gettempdir()), cfg.chrome_no_sandbox).render(
    f"<html><body><p>{sample}</p></body></html>")
out = Path(tempfile.gettempdir()) / "cjk.pdf"
out.write_bytes(pdf)
fonts = subprocess.run(["pdffonts", str(out)], capture_output=True, text=True, check=True).stdout
text = subprocess.run(["pdftotext", str(out), "-"], capture_output=True, text=True, check=True).stdout
assert "CJK" in fonts or "Noto" in fonts, f"no CJK font embedded:\n{fonts}"
assert sample.split()[0] in text, "CJK text was not rendered"
print("ok  CJK text rendered with an embedded CJK font")
PY

if [ -n "${KEEP_OUTPUT:-}" ]; then
  mkdir -p "$KEEP_OUTPUT"
  docker run --rm -v "$VOL":/data --entrypoint tar "$IMAGE" -C /data/demo -cf - . | tar -x -C "$KEEP_OUTPUT"
  echo "demo files copied to $KEEP_OUTPUT"
fi
printf '\nDocker smoke test passed.\n'
