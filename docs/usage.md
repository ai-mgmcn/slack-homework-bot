# Using the bot

## Channels are separate

Every channel has its own documents, version numbers, comments and comment numbers. A command only sees the
channel it is typed in: `/hw list` in channel A never shows channel B's files, and the same file name can be used
independently in both channels.

## Submitting a file

Slack slash commands cannot carry files, so a submission starts with an **upload** in the channel. No text is
needed.

1. Upload a `.docx`, `.doc`, `.pptx` or `.ppt` file in the channel.
2. The bot answers in a thread: **"Which document is this?"**
   - pick an existing document of the same type from the drop-down — **use the existing name when this is a
     new version of something already submitted**; the file then becomes v2, v3, … automatically (the prompt
     highlights this and lists the existing documents with their latest version), or
   - press **New document…** (a window opens with a suggested name), or
   - press **Not a submission** to dismiss the prompt.
3. After you pick a document the bot asks you to confirm: *currently v2 — this file will become v3*.
4. On **Confirm** the prompt turns into the result, including the earlier comments that are still open.

Only the person who uploaded the file can operate the prompt; everyone in the channel can see it. Anyone may add
a version to any document — every version records who submitted it.

**Typing shortcut.** If you prefer, write `hw submit <filename>` (no slash, one-word name) as the message of the
upload and the bot skips the questions. A malformed `hw submit …` gets a private hint instead of being ignored.

Other files (PDFs, images, …) are ignored silently.

## Commands

| Command | Visible to | What it does |
|---|---|---|
| `/hw list` | channel | All documents: type, latest version, number of open comments |
| `/hw list <filename>` | channel | Every version of one document, who submitted it and when |
| `/hw compare <filename>` | channel | Posts a PDF comparing the latest two versions |
| `/hw compare <filename> v1 v3` | channel | …or two specific versions |
| `/hw comment <filename> <text>` | channel | Adds comments to the **latest version**; separate several with `$` (see below) |
| `/hw todo` | channel | Every open comment, across all documents |
| `/hw todo <filename>` | channel | The open comments of one document — the to-do list for the next version. Columns: number, comment, version raised in, who raised it; for a comment that was reopened, also who reopened it and their note (replacing the earlier resolver) |
| `/hw resolved [filename]` | channel | Only the comments that are already resolved: who raised them, who resolved them, in which version, and the note (if a comment was resolved again after a reopen, the latest resolver and note are shown) |
| `/hw resolve <filename> <#> [note]` | channel | Marks comment number `#` resolved (the `2` in `#2`) |
| `/hw reopen <filename> <#> [note]` | channel | Reopens a resolved comment |
| `/hw help` | you only | Help |

Help text, usage hints and error messages are private to whoever triggered them; everything else is posted to
the channel so everybody sees what everybody did.

### Several comments at once

Separate comments with `$`. A comment may span several lines (Shift+Enter in Slack):

```text
/hw comment essay Add a thesis to the introduction $ Cite a source in paragraph 2
and fix the formatting $ The conclusion repeats the introduction
```

The bot answers with one table listing the new numbers (`#3`, `#4`, `#5`). Use `\$` for a literal dollar sign;
empty pieces are ignored; at most 20 comments per command.

### Tables

`/hw list`, `/hw todo`, `/hw resolved`, the help and the submit result are shown as tables. Document names in
them are plain text, so you can copy them straight into a command. `/hw todo` without a name sends one table
per document (Slack allows one table per message). If Slack ever refuses a table, the bot resends the same
information as plain text.

Each command does one thing: `todo` shows what is open, `resolved` shows what is done, `resolve` / `reopen` change one
comment. The `<#>` they need is the number after `#` in the `todo` / `resolved` tables (the `2` in `#2`).

## Rules

- **File names**: a document is identified by its file name without the extension (`essay` for `essay.docx`;
  the New document window suggests it, and you may change it). Letters, digits, `_` `-` `.`, up to 64 characters,
  unique per channel and case-insensitive. A document cannot change between Word and PowerPoint.
- **Identical file**: re-uploading a file whose content equals the previous version does not create a new
  version.
- **Comment numbers** increase per document and are never reused.
- Each comment records: the version it was raised in, whether it is resolved, the version it was resolved in
  (the latest version at that moment), who resolved it and when. Reopening clears the resolved state; the full
  history (who raised, resolved and reopened it, with notes) stays in the database.
- **Rolling over**: when a new version is submitted the bot lists the comments from earlier versions that are
  still open. Resolved ones do not come back.
- **Limits**: 200 versions and 2000 comments per document, 25 MB per file (configurable).
- User text is escaped in the bot's replies, so it can never trigger `@channel` or other mentions.

## The comparison report (PDF)

- **Word**: paragraphs are aligned, and an edited paragraph shows inline highlights (per word for Latin text,
  per character for CJK). Unchanged content is folded away. Tables, lists, heading-style changes and replaced
  images (by content hash) are detected. Track Changes are treated as "accept all".
- **PowerPoint**: slides are aligned (moved slides, and slides that were moved *and* edited, are recognised).
  Every changed slide shows both versions' thumbnails side by side and a red/green text diff. Speaker notes,
  tables, grouped shapes, charts (title, series, values) and SmartArt text are included.
- The first page shows the change counts and then the comments *incrementally* for the pair being compared
  (older → newer, whichever order you type): the comments raised in the older version that are still open (what
  this revision should have fixed), those raised even earlier that are still open, and — for non-adjacent
  comparisons — those raised in between. The comparison `/hw compare essay v4 v3` is treated as v3 → v4.

**Limitations.** Purely visual changes (fonts, colours, layout, animations) are not compared. Charts and SmartArt
are compared by their text and data only. Decks with hidden slides get no thumbnails (the text diff still works).

## Privacy

Everything the bot posts is visible to the whole channel, and data is not encrypted at rest. If a student wants
privacy they can submit in a direct message with the bot.
