# Contributing

## Setup

```bash
uv sync                        # Python 3.13 via .python-version; >= 3.12 is supported
uv run pytest --cov            # whole suite; fails below 95 % coverage
SLACK_BOT_TOKEN=x SLACK_APP_TOKEN=x uv run hwbot --check   # verify the external programs are found
```

Tests that render PDFs or convert Office files need Chrome/Chromium, LibreOffice and `pdftoppm`; they are skipped
automatically when a program is missing. To run the suite exactly as CI does:

```bash
docker build --target test -t hwbot-test .
scripts/docker-smoke.sh
```

## Conventions

- All user-facing text lives in `src/hwbot/messages.py` (pure functions, English).
- Keep `app.py` thin; logic belongs in `handlers.py`, `interactions.py` or `service.py`, where it can be tested
  with the fake Slack client in `tests/conftest.py`.
- Never use user text as a file path, and never run external programs through a shell.
- Add a test for every behaviour change, including the failure case.
- Keep `slack-app-manifest.yaml` and `.json` identical.
- Do not commit tokens, real names or workspace details. `tests/` uses short fake tokens such as `xoxb-1`.

## CI

`.github/workflows/ci.yml` runs the Docker test stage, the image smoke test, a manifest consistency check and a
secret scan on every push and pull request. Dependabot keeps Python, Docker and Actions dependencies current.
