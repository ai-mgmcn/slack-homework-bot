# hwbot — homework versions, diffs and review comments for Slack

> **⚠️ Read this first.** This bot is a special-purpose tool built for old-fashioned, non-IT people who do not
> want to use GitHub. **If you are a normal person, please use GitHub or GitLab instead** (pull requests, issues and
> file history do all of this better).

A Slack bot for a small class or study group. Students upload Word or PowerPoint files to a channel and the
bot does the bookkeeping:

- **Channels are isolated** — each channel has its own documents, versions and comments; nothing is shared
  between channels, even when two channels use the same file name.
- **Versions** — every upload becomes `v1`, `v2`, … of a named document; the number is picked automatically.
- **Diffs** — `/hw compare` posts a GitHub-style red/green comparison of two versions as a **PDF**.
- **Review comments** — `/hw comment` adds a numbered comment (`#1`, `#2`, …). Comments that are still open
  **roll over into the next version's to-do list**, and the bot records who resolved each one and in which version.

Free to run (a Slack app costs nothing), uses Socket Mode so it needs **no public URL**, and ships as a Docker
image that already contains everything it needs (Chromium, LibreOffice, poppler, CJK fonts).

Supported files: `.docx` `.doc` `.pptx` `.ppt`

## What it looks like

Uploading a file starts a short exchange in a thread under the upload (only the uploader can press the buttons; everyone can read it):

```text
📎 @sam uploaded `essay-final.docx`

Which document is this?
🔴 Submitted this document before? Choose the existing document with the same name.
   Your file automatically becomes its next version (v2, v3, …).
🆕 Choose New document… only for a brand-new document.

[ Add as a new version of… ▾ ]   [ New document… ]   [ Not a submission ]
```

Lists are shown as tables (Slack's native table block), for example `/hw resolved essay`:

```text
✅ essay · 2 resolved

 #   Comment                            Raised in   Raised by   Status              Resolved by   Note
 #1  The introduction lacks a thesis.   v1          @sam        ✅ Resolved in v2   @alex         added in v2
 #2  Cite a source in paragraph 2.      v1          @sam        ✅ Resolved in v3   @kim          fixed in v3
```

Sample comparison PDFs are produced by `uv run python scripts/make_demo.py demo-output`.

## Quick start (Docker)

```bash
# 1. Create the Slack app from slack-app-manifest.json (see docs/deployment.md), install it, and collect two tokens.
cp .env.example .env            # put the two tokens in .env
mkdir -p data                   # your database and uploaded files live here (a normal folder next to the compose file)
docker compose up -d --build
docker compose run --rm hwbot --check     # optional self-check
```

Then `/invite @homework-bot` in a channel and upload a Word file. Step-by-step instructions, including creating
the Slack app: [docs/deployment.md](docs/deployment.md).

**Your data survives `docker compose down`.** The database and every uploaded file are stored in `./data` on the
host, not inside the container. The bot also writes verified database backups into `./data/backups` every day
(keeping 14); copy the folder to another machine now and then. See [docs/deployment.md](docs/deployment.md#backups-and-recovery).

## Commands

| Command | What it does |
|---|---|
| *(upload a file)* | Starts the submit flow: choose the document, confirm → new version |
| `/hw list [filename]` | All documents, or every version of one |
| `/hw compare <filename> [v1 v2]` | PDF of what changed (default: the latest two versions) |
| `/hw comment <filename> <text>` | Add comments to the latest version; separate several with `$` |
| `/hw todo [filename]` | Open comments (whole channel, or one document) |
| `/hw resolved [filename]` | Only the resolved comments: who resolved them, in which version, note |
| `/hw resolve <filename> <#> [note]` | Resolve comment number `#` (the 2 in `#2`) — anyone can; the bot records who |
| `/hw reopen <filename> <#> [note]` | Reopen a resolved comment |
| `/hw help` | Help |

Each command does one thing. `todo` and `resolved` without a name cover the whole channel; `<#>` is the number in their
tables. More detail, rules and the PDF report: [docs/usage.md](docs/usage.md).

## Documentation

| | |
|---|---|
| [docs/usage.md](docs/usage.md) | Everyday use: submitting, comments, the comparison report, rules |
| [docs/deployment.md](docs/deployment.md) | Slack app setup, Docker, administrators, data and backups, upgrading, configuration |
| [docs/architecture.md](docs/architecture.md) | How the code is organised and how a request flows through it |
| [docs/security.md](docs/security.md) | Robustness and security design, and how it is tested |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Symptoms and fixes |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup, tests, CI |

## Development

```bash
uv sync
uv run pytest --cov          # coverage gate: 95 %
```

Needs Python ≥ 3.12 and [uv](https://docs.astral.sh/uv/); tests that render PDFs need Chrome/Chromium,
LibreOffice and poppler and are skipped when those are missing. The same suite runs in CI inside the Docker
`test` stage. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
