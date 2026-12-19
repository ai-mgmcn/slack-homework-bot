# Robustness and security

The bot reads files and text from people it does not control, so it is built to treat all of it as hostile.

## Inputs

- **Uploads:** extension allow-list, magic bytes, and a content/extension consistency check (a PowerPoint renamed
  `.docx` is rejected). Downloads are size-limited **while streaming**; the URL must be `https://files.slack.com`
  and redirects are not followed.
- **Zip bombs and XML attacks:** entry count, per-entry and total uncompressed size and compression ratio are
  checked before parsing; XML is parsed with entity expansion and network access disabled; the number of text
  blocks and total characters are capped.
- **Slash-command and message text:** parsed defensively; unknown commands, missing arguments, absurdly long or
  odd Unicode input, and malformed Slack payloads produce a hint or are ignored, never an exception.
- **Limits per document:** 200 versions, 2000 comments.

## Output

- All user text sent to Slack is escaped (no `@channel`, no link injection, no broken formatting); messages are
  trimmed to stay below Slack's length limit.
- The report HTML is fully escaped, uses data-URI images only, and is rendered with JavaScript and network access
  disabled.

## Storage

- All SQL is parameterised. Files are stored under their sha256; **user-supplied filenames are never used as
  paths**.
- Files are written to a temp file and renamed atomically. Version and comment numbers are allocated inside
  `BEGIN IMMEDIATE` transactions, so concurrent submissions get distinct numbers and exactly one of several
  concurrent `resolve` calls wins. Several comments sent with one `/hw comment … $ …` are stored in a single
  transaction (all or none), and concurrent commenters never share or skip a number.
- A double click on *Confirm*, or Slack redelivering an upload event, is absorbed by an in-memory per-file guard
  plus a unique index on the Slack file id, so one upload becomes exactly one version.

## External programs

LibreOffice, Chrome and pdftoppm run with timeouts, in their own process group (a timeout kills children too),
with a throw-away home directory, **never through a shell**, and behind a concurrency limiter. External links are
stripped from a `.pptx` before thumbnails are rendered, so LibreOffice cannot read local files through a linked
picture. Chrome never touches the OS keychain.

## Error handling

Expected problems (bad file, name taken, unknown version, …) give a clear message. Anything unexpected is logged
with a **reference id** and the user sees only that id; no internals leak. Failing to deliver an error message
never crashes the bot. Program stderr goes to the operator's log, not to the user. Temp files are removed in
`finally` blocks and leftovers from a crash are purged at startup.

## Container

Non-root user (uid 10001), read-only root filesystem, `tmpfs` for `/tmp`, all capabilities dropped, no new
privileges, memory and process limits. The only writable place is the `/data` mount. (The short-lived `data-init`
helper runs as root with just the capabilities needed to change ownership.)

## Secrets

Tokens live only in `.env` (git-ignored and excluded from the Docker build context). `.env.example` contains
placeholders. CI scans for Slack tokens and private keys.

## How this is tested

- About 650 unit and integration tests, coverage gate 95 % (about 99 % in practice).
- `tests/test_fuzz.py`: random commands and payloads, malformed Slack events, modal always acknowledged exactly
  once, 12 concurrent submissions → distinct versions, concurrent commenters → consecutive numbers, 10 concurrent resolves → exactly one winner, garbage
  uploads leave no rows and no temp files.
- Hostile-file tests: zip bombs, entity expansion, corrupt archives, renamed files, linked pictures.
- `scripts/docker-smoke.sh` exercises the hardened image end to end.

## Data safety

- SQLite runs in WAL mode with `synchronous=FULL`, and every uploaded file is flushed (`fsync`) before the row that
  refers to it is committed.
- Automatic, verified, rotated database backups; `--verify` checks the database and every stored file against its
  checksum. See [deployment.md](deployment.md#backups-and-recovery).

## Admin gate (who the bot answers to)

Slack cannot stop people from inviting a bot, so the bot restricts itself: in a channel where an administrator has
not run `/hw enable`, it ignores uploads (no prompt, no reply, no file download, nothing stored), answers every
`/hw` command with a private "not enabled" note, and refuses the buttons and forms of an old prompt. The switch is
one indexed read of the `channels` table, checked once per entry point (command, message, each interaction), before
anything else happens.

- Administrators are the Slack member IDs in `HW_ADMIN_USERS`; the check compares the ID Slack puts in the signed
  request, so it cannot be forged from inside a channel. A non-administrator gets "Only an administrator can do
  that." and nothing changes; the answer does not describe the command.
- **Fail closed:** with no administrator configured, nobody can enable a new channel. Only channels that were already
  in use when the switch was introduced (grandfathered by the database upgrade) keep working.
- Disabling a channel only turns the switch off. All data stays and is restored by `/hw enable`.
- The `/hw enable` and `/hw disable` commands are not shown in `/hw help` or in the student documentation, and a
  student in a disabled channel is only told to ask an administrator.
- A person who is removed from `HW_ADMIN_USERS` loses the right at the next restart; channels they enabled stay on.

## Channel isolation

Each channel has its own documents, versions, comments, comment numbers and history. Every table stores the
channel, and every read and write is filtered by it, so a command typed in one channel cannot show or change
anything recorded in another one, even when both use the same document name. This is covered by a dedicated
test-suite (including a long randomized run over several channels). `hwbot --verify` reports any row whose
channel differs from its document's. The files themselves are content-addressed and shared on disk (the same
bytes are stored once), but a file is only reachable through a version row of the channel that submitted it.

An upgrade of the database layout never touches the data without a safety net: a copy of the old database is
written to `data/backups/pre-migration-v<N>-<time>.sqlite3` first, and the upgrade is a single transaction, so it
either completes or leaves the database exactly as it was (the bot then refuses to start and logs why).

## Known limits

Data is not encrypted at rest. Comparison results are visible to the whole channel. Anyone in the channel can add
a version to any document (by design for a small group); change `service.submit` if you need ownership rules.

Designed for a few channels with a handful of people each. Edge cases that were deliberately left alone because
they cannot happen in that setting: more than 100 documents of one type in a channel (the drop-down shows the
newest 100; `hw submit <filename>` still works), and two people creating the same new document name in the same
instant (the second file becomes the next version).
