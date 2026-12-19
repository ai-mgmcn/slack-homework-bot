# Architecture

```text
Slack ──(Socket Mode)──► app.py ──► handlers.py ─┐
                          │                      ├──► service.py ──► db.py (SQLite)
                          └──► interactions.py ──┘        │            storage.py (files by sha256)
                                                          ├──► extract/  (docx, pptx → text blocks)
                                                          ├──► diffing.py → render.py (HTML)
                                                          └──► tools.py (Chrome → PDF, LibreOffice, pdftoppm)
```

| Module | Responsibility |
|---|---|
| `app.py` | Bolt wiring only: registers `/hw`, the `message` event, the five button/drop-down actions and the modal. Every action is acknowledged first. |
| `commands.py` | Parses `/hw …` and the `hw submit <filename>` message into a `Command`; usage errors carry a hint. |
| `handlers.py` | Slash-command and message logic, independent of Bolt, so it can be tested with a fake Slack client. Decides what is public and what is private. Holds the channel gate for commands and uploads (see *Channel gate* below). |
| `interactions.py` | The upload prompt: drop-down, confirm/cancel, the *New document* modal. Only the uploader can operate a prompt. Every handler first checks that the channel is still enabled. |
| `guard.py` | The shared error boundary: expected errors become a clear message; anything else is logged with a reference id and the user sees a generic message. |
| `service.py` | Business rules: submit, versions, comments, resolve/reopen, compare. Each operation is one transaction. |
| `db.py`, `storage.py` | SQLite (WAL, `BEGIN IMMEDIATE`, a fresh connection per operation) and the content-addressed file store. |
| `extract/` | Word and PowerPoint → one common model of text blocks, tables, images; includes zip-bomb and XML safety checks. |
| `diffing.py`, `render.py` | Paragraph/slide alignment, inline diff, and the HTML report. |
| `tools.py`, `thumbs.py` | Safe wrappers around Chrome, LibreOffice and pdftoppm; PowerPoint thumbnails cached by file hash. |
| `slack_files.py` | Downloads an uploaded file from Slack with a size cap. |
| `messages.py` | All user-facing Slack text as pure functions. List-like output is a header plus a table (`rich.py`). |
| `rich.py` | Slack `table` blocks with a plain-text fallback, and senders that resend as plain text if Slack rejects the blocks. |
| `config.py`, `check.py`, `bootstrap.py` | Environment configuration, the `--check` self-test, object wiring. |

## A submission, step by step

1. A message with a file arrives. `handlers.handle_message` ignores anything that is not a well-formed event.
2. No `hw submit <filename>` text → `interactions.prompt_for_files` posts the drop-down in a thread
   (at most five prompts per message; a redelivered event does not post twice).
3. The uploader picks a document → a confirm step → `Interactions.submit_file`. A per-file in-flight guard
   (`Interactions.claim`) makes a double click or a redelivered event a no-op, so the first submission's success
   message is never overwritten.
4. The file is downloaded from `https://files.slack.com` with a streaming size cap into a temporary file, hashed,
   validated (extension, magic bytes, content/extension match, zip-bomb checks) and parsed.
5. `service.submit` opens a `BEGIN IMMEDIATE` transaction, allocates the next version number, inserts the version
   and links the blob. A duplicate Slack file id is rejected by a unique constraint.
6. The blob is moved into the store by sha256 (atomic rename). The reply lists the still-open comments.

## A comparison

`service.compare` loads both versions (parsed text is cached next to the blob), `diffing` aligns paragraphs or
slides, `thumbs` renders slide images for PowerPoint, `render` produces escaped HTML, and Chrome prints it to a
PDF under a timeout and a concurrency limiter. The PDF is uploaded to the channel.

## Data model (SQLite)

`documents` (per channel, unique case-insensitive name, kind) → `versions` (number, sha256, filename, submitter,
Slack file id) and `comments` (number per document, text, version raised/resolved, state) with an `events` table
recording create / resolve / reopen with actor and version.

**Channel isolation.** Every table carries a `channel_id` column, and every query filters on it in addition to
the document id, so a row of one channel can never be read or changed through another channel (two independent
checks instead of one). The same document name, comment numbers and version numbers exist independently in each
channel. A Slack file id is unique per channel (`UNIQUE(channel_id, slack_file_id)`), so a file shared into
two channels is handled in both, while a redelivered event inside one channel is still ignored. The in-memory
double-click and redelivery guards are keyed by (channel, file) as well. `hwbot --verify` checks that every
row has the same channel as its document.

**Channel gate.** The bot does nothing in a channel until an administrator has switched it on. The switch is a row in
the `channels` table (`channel_id`, `enabled_by`, `enabled_at`); administrators are the Slack user ids in
`HW_ADMIN_USERS`. There is one check per entry point and none inside the individual commands:
`Handlers._dispatch` for slash commands (a disabled channel gets one private refusal), the top of
`Handlers.handle_message` for uploads (ignored silently: no download, no reply, nothing stored) and
`Interactions._require_enabled` for every button, drop-down and modal (so a prompt posted before the channel was
switched off cannot be completed). The check is a single primary-key read. It fails closed: with no administrator
configured a new channel can never be enabled. Switching a channel off keeps all its data; switching it on again
restores everything. The two switch commands are administrator-only and deliberately absent from the help text;
see [deployment.md](deployment.md) and [security.md](security.md).

**Schema versions** are tracked with `PRAGMA user_version` (0 = first release, 1 = `channel_id` on every row,
2 = the `channels` table; channels that already had documents are enabled by the migration). An older database is
upgraded automatically at start-up, step by step in one transaction, after a safety copy
`backups/pre-migration-v<N>-<UTC>.sqlite3`; see [deployment.md](deployment.md#updating).
