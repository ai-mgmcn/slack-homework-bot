# Troubleshooting

First run `docker compose run --rm hwbot --check`; it tests Chromium, LibreOffice, pdftoppm and the data folder.

| Symptom | Cause / fix |
|---|---|
| Slack manifest error "expecting string" | YAML pasted into the JSON tab. Use [slack-app-manifest.json](../slack-app-manifest.json) in the JSON tab. |
| The bot does not react to uploads | It is not in the channel (`/invite @homework-bot`), or the app was not reinstalled after the manifest changed. |
| Drop-down / buttons do nothing | Interactivity is off. Enable *Interactivity & Shortcuts* (or re-paste the manifest) and reinstall. |
| `/hw` says "dispatch_failed" or is unknown | The bot is not running (`docker compose logs`), or the app tokens are wrong. |
| Container exits immediately with code 2 | A token is missing in `.env`. |
| `data dir writable` fails | The `./data` folder is owned by another user. On Linux: `sudo chown -R 10001:10001 data`. |
| Docker build: "x509: certificate signed by unknown authority" | A proxy intercepts TLS. Use `PYTHON_IMAGE=<mirror or local image>`. |
| `docker compose up` cannot create `./data` (Docker Desktop) | Create it yourself first: `mkdir -p data`. |
| A PDF is not produced / "try again shortly" | All job slots are busy (raise `HW_MAX_CONCURRENT_JOBS`) or a tool timed out (`HW_TOOL_TIMEOUT_SECONDS`). Logs show the program's stderr. |
| A list shows as plain bullet lines instead of a table | Slack refused the table block (the bot logs `Slack rejected blocks`) and resent plain text. Check the log line for the reason. |
| User sees "❌ … (reference ab12cd)" | An unexpected error. `docker compose logs hwbot \| grep ab12cd` shows the details. |
| macOS shows a Keychain prompt for Chrome (local runs) | Should not happen: Chrome is started with a mock keychain. Update to the latest code. |

Logs: `docker compose logs -f hwbot`. Tokens are never logged.
