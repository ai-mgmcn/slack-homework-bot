# Deployment

## 1. Create the Slack app (once)

1. Open <https://api.slack.com/apps> → **Create New App** → **From a manifest** → pick your workspace.
2. Paste the manifest. The editor has a **JSON** tab and a **YAML** tab:
   - JSON tab → [slack-app-manifest.json](../slack-app-manifest.json)
   - YAML tab → [slack-app-manifest.yaml](../slack-app-manifest.yaml)

   (Pasting YAML into the JSON tab fails with an error like "expecting string".) Both files are identical in
   content; CI checks that.
3. **Install to Workspace**, then copy the **Bot User OAuth Token** (`xoxb-…`) from *OAuth & Permissions*.
4. *Basic Information → App-Level Tokens → Generate Token* with the `connections:write` scope (`xapp-…`).
5. In each channel the bot should work in: `/invite @homework-bot`.

The manifest enables **Interactivity** (needed for the drop-down and buttons; Socket Mode needs no URL) and
Socket Mode. If you created the app from an older manifest, re-paste the manifest or enable *Interactivity &
Shortcuts* manually, then **reinstall** the app so the permissions apply.

Permissions requested: `commands`, `chat:write`, `files:read`, `files:write`, and `*:history` for channels,
private channels, DMs and group DMs (to see uploads).

## 2. Run with Docker (recommended)

```bash
cp .env.example .env          # put SLACK_BOT_TOKEN, SLACK_APP_TOKEN and HW_ADMIN_USERS in it; never commit this file
mkdir -p data                 # the persistent data folder
docker compose up -d --build
docker compose logs -f
docker compose run --rm hwbot --check     # self-check: Chromium / LibreOffice / pdftoppm / data directory
```

The image contains Chromium, LibreOffice, poppler and CJK fonts. The container runs as a non-root user with a
read-only root filesystem, all Linux capabilities dropped and memory/process limits
([docker-compose.yml](../docker-compose.yml)).

### Where the data lives

| What | Where |
|---|---|
| Database (`hwbot.sqlite3`) and every uploaded file (`store/…`) | `./data` on the host, mounted at `/data` in the container |

Because this is a bind mount, **`docker compose down`, rebuilding or removing the image never deletes it**. Only
deleting the `data` folder does. To keep it elsewhere set `HW_DATA_HOST_DIR=/srv/hwbot-data` in `.env`.

A small one-shot `data-init` service runs before the bot to give the container's unprivileged user (uid 10001)
write access to the folder. On Docker Desktop (macOS/Windows) it reports that `chown` is skipped; that is normal.

### Backups and recovery

- **Automatic database backups.** The bot writes a consistent, verified copy of the database to
  `./data/backups/hwbot-<date>-<time>.sqlite3` at start-up and then every 24 hours, and keeps the newest 14.
  It is safe while the bot is running. If the live database ever fails SQLite's integrity check, the backup is
  skipped (and an error is logged), so a damaged database can never push out the last good backup.
  Settings: `HW_BACKUP_KEEP` (0 turns it off) and `HW_BACKUP_INTERVAL_HOURS`.
- **The uploaded files never change.** They are stored once under their SHA-256 in `./data/store`, so the
  database backup plus the `store` folder is a complete backup of everything.
- **Copy the data off the machine** now and then, because `./data/backups` lives on the same disk:
  `tar czf hwbot-$(date +%F).tgz data` (or `rsync -a data/ backup-host:hwbot-data/`).
- **Check the data any time** (read-only, never contacts Slack): `docker compose run --rm hwbot --verify`
  checks the database and that every stored file is present and matches its checksum.
- **Restore the database** from a backup:

  ```bash
  docker compose down
  ls data/backups                                  # pick the newest hwbot-….sqlite3
  rm -f data/hwbot.sqlite3-wal data/hwbot.sqlite3-shm
  cp data/backups/hwbot-20260101-030000.sqlite3 data/hwbot.sqlite3
  docker compose run --rm hwbot --verify
  docker compose up -d
  ```
- **Crashes and power loss.** A submission is written in this order: the file is flushed to disk, then the
  database row is committed (with full synchronous mode). A crash in between leaves at most an unused file, never
  a version without its file. Half-written temporary files are removed at the next start-up, and Docker restarts
  the bot automatically (`restart: unless-stopped`).

### Administrators: who may switch the bot on in a channel

The bot does **nothing** in a channel until an administrator has enabled it there. Anyone can invite the bot
(Slack cannot restrict that), but it stays silent: uploads are ignored and every `/hw` command is answered
privately with "This bot is not enabled in this channel. Please ask an administrator to turn it on."

1. Collect the Slack **member IDs** of the administrators. In Slack open the person's profile, click the `⋮` menu and
   choose **Copy member ID** (it looks like `U0123ABCDEF`). Names are not supported on purpose: looking names up
   would need an extra Slack permission, and IDs never change.
2. Put them in `.env`, separated by commas or spaces, and restart (`docker compose up -d`):

   ```
   HW_ADMIN_USERS=U0123ABCDEF,U0456GHIJKL
   ```

   An ID that is not of that form stops the bot at start-up with a clear message.
3. In every channel where the bot should work, an administrator sends `/hw enable`. The bot announces it in the
   channel. `/hw disable` switches it off again; **nothing is deleted** (documents, versions and comments stay), and
   `/hw enable` brings everything back. Both commands are for administrators only and are deliberately not listed in
   `/hw help`: a non-administrator who types one gets the private answer "Only an administrator can do that." In a
   channel where the bot is off, only an administrator is told that `/hw enable` exists.

The switch is stored in the database (table `channels`), so it survives restarts and is part of every backup.

**No administrator configured = fail closed.** With an empty `HW_ADMIN_USERS` nobody can enable a new channel.
Channels that already work keep working. `hwbot --check` prints a `WARNING` line, the bot logs the same warning at
start-up, and each command refused for that reason is logged as well (users only see the generic text).

### Updating

```bash
git pull                       # or copy the new code over
docker compose up -d --build   # rebuilds and replaces the container; ./data is untouched
```

**Database upgrades are automatic.** When a new release changes the database layout (for example, storing the
channel on every row, so that channels are isolated), the bot upgrades the file the first time it starts:

1. it writes a verified copy of the old database to `data/backups/pre-migration-v<N>-<date>-<time>.sqlite3`
   (`N` is the first schema version it has to create: `v1` for a database from the first release, `v2` for one that
   is only missing the channel switch; not touched by the 14-copy rotation; delete it yourself once you are happy);
2. it upgrades the database in a single transaction (everything or nothing);
3. if anything fails, the database is left exactly as it was, the reason is logged
   (`docker compose logs hwbot`) and the bot does not start. To go back, restore that copy as shown above and
   start the previous release.

**Upgrading to the release with the channel switch (schema v2).** Every channel that already has documents is
switched on automatically (recorded as enabled by `migration`), so nothing stops working. New channels need
`/hw enable` from an administrator, so set `HW_ADMIN_USERS` in `.env` *before* you restart. A very old database
(schema v0) is upgraded straight to v2 in the same start, with a single safety copy.

After the first start, run `docker compose run --rm hwbot --verify` once. Starting an older release on an
upgraded database is not supported; restore a backup instead.

### Migrating from the older named-volume setup

Earlier versions of `docker-compose.yml` kept the data in a Docker named volume called `<folder>_hwdata`
(for example `homework-bot_hwdata`). To carry that data over once, before `docker compose up`:

```bash
docker volume ls | grep hwdata                     # confirm the volume name
mkdir -p data
docker run --rm -v homework-bot_hwdata:/from -v "$PWD/data":/to --user 0 \
  --entrypoint cp hwbot:latest -a /from/. /to/
docker compose up -d --build
```

### Base image and proxies

The default base image is `python:3.13-slim`. If pulling from Docker Hub fails (for example a corporate proxy
replaces TLS certificates) use a mirror or an image you already have:

```bash
PYTHON_IMAGE=registry.example.com/python:3.13-slim docker compose up -d --build
```

### Fonts in slide thumbnails

Slide thumbnails are rendered by LibreOffice, so a missing font changes how text wraps. The image ships free
look-alikes (Carlito for Calibri, Liberation for Arial / Times New Roman / Courier New, Caladea for Cambria, Noto
CJK for Japanese and Chinese) and [docker/fonts.conf](../docker/fonts.conf) maps other common PowerPoint fonts
(Aptos, Segoe UI, Tahoma, Yu Gothic, Meiryo, MS Gothic, …) to the closest one. Add a font by installing it in the
Dockerfile or by adding an alias to that file. Rendered thumbnails are cached under `data/store/thumbs/<tag>/`,
where the tag includes a fingerprint of the installed fonts and `fonts.conf`: after a rebuild with other fonts the
thumbnails are regenerated automatically, and the old folders can be deleted (`rm -rf data/store/thumbs/r*`; it is
just a cache).

### Chromium and `--no-sandbox`

Chromium runs with `--no-sandbox` inside the container, because Docker's default seccomp profile blocks
Chromium's own sandbox. The renderer only opens HTML that the bot generated and escaped itself, with JavaScript
and all network access disabled, so the container is the isolation boundary.

### Verifying an image (never contacts Slack)

```bash
scripts/docker-smoke.sh                              # same hardening as compose
KEEP_OUTPUT=./demo-output scripts/docker-smoke.sh    # also copy the generated sample PDFs out
docker build --target test -t hwbot-test .           # whole test suite inside the image
```

The smoke script checks: non-root user, fast failure (exit code 2) when the configuration is missing, the
self-check, the whole submit → comment → resolve → compare → PDF flow, and that the PDFs embed CJK fonts.

## 3. Run without Docker (development)

Needs Python ≥ 3.12, [uv](https://docs.astral.sh/uv/), Chrome/Chromium, LibreOffice and poppler (`pdftoppm`).

```bash
uv sync
export SLACK_BOT_TOKEN=xoxb-…  SLACK_APP_TOKEN=xapp-…
uv run hwbot --check
uv run hwbot
```

## Configuration

Environment variables (in `.env` for Docker):

| Variable | Default | Meaning |
|---|---|---|
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` | — (required) | The two Slack tokens |
| `HW_ADMIN_USERS` | empty (nobody) | Slack member IDs (comma or space separated) of the administrators who may run `/hw enable` / `/hw disable` |
| `HW_DATA_HOST_DIR` | `./data` | Docker only: host folder that is mounted as `/data` |
| `HW_DATA_DIR` | `./data` (`/data` in Docker) | Directory of the database and files |
| `HW_MAX_UPLOAD_MB` | 25 | Largest accepted file |
| `HW_MAX_CONCURRENT_JOBS` | 2 | Concurrent LibreOffice/Chrome jobs; extra requests wait, then get a "try again shortly" reply |
| `HW_JOB_WAIT_SECONDS` | 30 | How long a request waits for a free job slot |
| `HW_TOOL_TIMEOUT_SECONDS` | 120 | Timeout for one external program |
| `HW_CHROME_BIN`, `HW_SOFFICE_BIN`, `HW_PDFTOPPM_BIN` | auto-detected | Override program paths |
| `HW_CHROME_NO_SANDBOX` | 0 (1 in the image) | Adds `--no-sandbox` to Chrome |
| `HW_BACKUP_KEEP` | 14 | Database backups to keep (0 = no automatic backups) |
| `HW_BACKUP_INTERVAL_HOURS` | 24 | Hours between automatic database backups |
| `PYTHON_IMAGE` | `python:3.13-slim` | Docker build argument: base image |
