"""All user-facing Slack text. Pure functions: easy to test, easy to reword.

Layout conventions (Slack mrkdwn): a short headline with an emoji, a dimmed one-line context
(`_..._`), then a native table for anything list-like (see ``rich.py``; each table message also
carries a plain-text rendering as a fallback). Document names are never bold, so they can be
copied straight into a command.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Sequence

from .db import Comment, Document, Event
from .rich import EMPTY, Rich, User, with_table
from .service import CompareResult, DocDetail, DocSummary, SubmitResult
from .textutil import clip, slack_escape

LIMIT = 2900  # a Slack section holds at most 3000 characters; stay under
_ID_RE = re.compile(r"[^A-Za-z0-9]")
DOT = " · "


def mention(user_id: str) -> str:
    return f"<@{_ID_RE.sub('', user_id)}>"


def when(ts: int) -> str:
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"<!date^{int(ts)}^{{date_short_pretty}} {{time}}|{iso}>"


def size_text(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def code(text: str) -> str:
    """Inline code, safe for arbitrary text (no backticks / mentions can break out)."""
    return "`" + slack_escape(text).replace("`", "'") + "`"


def quote(text: str, limit: int = 400) -> str:
    """A block quote of user text: escaped, truncated, every line prefixed."""
    return "\n".join("> " + line for line in slack_escape(clip(text, limit)).splitlines() or [""])


def context(*parts: str) -> str:
    """A dimmed one-line summary: ``_a · b · c_`` (empty parts are skipped)."""
    return "_" + DOT.join(p for p in parts if p) + "_"


def fit(lines: Sequence[str], limit: int = LIMIT) -> str:
    """Join ``lines`` with newlines but never exceed ``limit`` characters.

    A single over-long line (a long quoted comment) is shortened with an ellipsis rather than dropped.
    """
    out: list[str] = []
    used = 0
    budget = limit - 60
    for i, line in enumerate(lines):
        if used + len(line) + 1 > budget:
            room = budget - used - 1
            if room > 200:
                out.append(line[:room].rstrip() + "…")
                if i + 1 < len(lines):
                    out.append(f"\n_… {plural(len(lines) - i - 1, 'more line')} not shown_")
            else:
                out.append(f"\n_… {plural(len(lines) - i, 'more line')} not shown_")
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


def _utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _kind(doc: Document) -> str:
    return "Word" if doc.kind == "word" else "PowerPoint"


def help_text() -> Rich:
    rows = [
        ["Upload a file", "Submit a new version. In the thread pick the document (same name = next version) or New document…", "just attach a .docx / .pptx"],
        ["/hw list [filename]", "All documents, or every version of one", "/hw list essay"],
        ["/hw compare <filename> [v1 v2]", "PDF of what changed (default: the latest two versions)", "/hw compare essay v1 v3"],
        ["/hw comment <filename> <text>", "Add comments to the latest version. Separate several with $ (a comment may have several lines)", "/hw comment essay Add a thesis $ Cite a source in paragraph 2"],
        ["/hw todo [filename]", "Comments still open (one document, or every document)", "/hw todo essay"],
        ["/hw resolved [filename]", "Comments already resolved: who resolved them, in which version, note (one document, or every document)", "/hw resolved essay"],
        ["/hw resolve <filename> <#> [note]", "Resolve comment number <#> (the number after # in /hw todo). Anyone can", "/hw resolve essay 2 fixed in v3"],
        ["/hw reopen <filename> <#> [note]", "Reopen a resolved comment", "/hw reopen essay 2 still wrong"],
    ]
    return with_table(
        ["📚 *Homework bot*"], ["Command", "What it does", "Example"], rows,
        foot="&lt;filename&gt; = your file name without .docx/.pptx, as shown in /hw list  ·  &lt;#&gt; = comment number, the 2 in #2 (find it with /hw todo)  ·  .docx .doc .pptx .ppt",
    )


# -- switching the bot on and off in a channel (administrators only; students never see these commands) -------
def not_enabled(is_admin: bool) -> str:
    """The private answer to any command in a channel where the bot is off. Only an administrator is told the command."""
    text = "🔒 This bot is not enabled in this channel. Please ask an administrator to turn it on."
    return text + " Run /hw enable to turn it on." if is_admin else text


def not_admin() -> str:
    return "Only an administrator can do that."


def channel_enabled(user_id: str) -> str:
    return f"✅ Bot enabled in this channel by {mention(user_id)}. Upload a Word or PowerPoint file to start, or send /hw help."


def channel_disabled(user_id: str) -> str:
    return f"🔒 Bot disabled in this channel by {mention(user_id)}. Nothing is deleted; an administrator can turn it back on."


def already_enabled() -> str:
    return "The bot is already enabled in this channel."


def already_disabled() -> str:
    return "The bot is already disabled in this channel."


def submit_instructions(name: str) -> str:
    return fit([
        "📎 *How to submit*",
        "Slack slash commands cannot carry files, so upload the file in this channel instead. "
        "I will reply in a thread and ask which document it belongs to.",
        f"_Shortcut:_ write {code('hw submit ' + name)} as the message of the upload.",
    ])


def _open_rows(comments: Sequence[Comment]) -> list[list]:
    return [[f"#{c.idx}", c.text, f"v{c.created_in_version}", User(c.author_id)] for c in comments]


def submit_ok(result: SubmitResult) -> "str | Rich":
    v, d = result.version, result.doc
    lines = [
        f"✅ {d.name}  ·  *v{v.version} received*",
        context(mention(v.submitted_by), code(v.original_filename), size_text(v.size)),
    ]
    if result.is_new_doc:
        lines.append("First version of this document.")
    else:
        lines.append(f"See what changed since v{v.version - 1}: `/hw compare {d.name}`")
    if not result.open_comments:
        return fit(lines)
    n = len(result.open_comments)
    lines += ["", f"📝 *{plural(n, 'comment')} from earlier versions {'is' if n == 1 else 'are'} still open*"]
    return with_table(lines, ["#", "Comment", "Raised in", "Raised by"], _open_rows(result.open_comments))


def doc_list(items: Sequence[DocSummary]) -> "str | Rich":
    if not items:
        return fit([
            "📂 *No documents yet*",
            "Nobody has submitted a document in this channel. Upload a Word or PowerPoint file to start.",
        ])
    rows = [
        [s.doc.name, _kind(s.doc), f"v{s.latest.version}", str(s.open_count) if s.open_count else EMPTY,
         User(s.latest.submitted_by), _utc(s.latest.submitted_at)]
        for s in items
    ]
    return with_table(
        [f"📂 *Documents in this channel*  {context(plural(len(items), 'document'))}"],
        ["File name", "Type", "Latest", "Open comments", "Last by", "Updated"], rows,
        foot="Use the file name in commands, e.g. /hw list " + items[0].doc.name,
    )


def doc_versions(detail: DocDetail) -> "str | Rich":
    d = detail.doc
    open_n = sum(c.is_open for c in detail.comments)
    rows = []
    for v in detail.versions:
        raised = sum(c.created_in_version == v.version for c in detail.comments)
        fixed = sum(c.resolved_in_version == v.version for c in detail.comments)
        notes = [t for t in (f"{raised} raised" if raised else "", f"{fixed} resolved" if fixed else "") if t]
        rows.append([f"v{v.version}", v.original_filename, size_text(v.size), User(v.submitted_by),
                     _utc(v.submitted_at), " · ".join(notes) or EMPTY])
    head = [f"📄 {d.name}  ·  {_kind(d)}", context(f"created by {mention(d.owner_id)}",
                                                  plural(len(detail.versions), "version"), f"{open_n} open")]
    return with_table(head, ["Version", "File", "Size", "Submitted by", "When", "Comments"], rows, keep_last=True)


def todo_list(detail: DocDetail) -> "str | Rich":
    if not detail.comments:
        return f"🎉 {detail.doc.name} has no open comments."
    head = [f"🔸 {detail.doc.name}  ·  *{len(detail.comments)} open*"]
    foot = f"Resolve one with /hw resolve {detail.doc.name} &lt;#&gt;"
    # A reopened comment shows who reopened it (and their note) instead of the earlier resolver.
    reopens = {c.idx: _last_event(detail.events.get(c.idx, []), "reopen") for c in detail.comments}
    reopens = {i: ev for i, ev in reopens.items() if ev is not None}
    header = ["#", "Comment", "Raised in", "Raised by"]
    rows = _open_rows(detail.comments)
    if reopens:
        header += ["Reopened by", "Note"]
        for row, c in zip(rows, detail.comments):
            ev = reopens.get(c.idx)
            row += [User(ev.actor_id), ev.note or EMPTY] if ev else [EMPTY, EMPTY]
    return with_table(head, header, rows, foot=foot)


MAX_DOCS_IN_TODO = 4  # Slack accepts only 5 replies per slash command: 4 documents + one note


def todo_all(details: Sequence[DocDetail]) -> "list[str | Rich]":
    """One message per document (Slack allows a single table per message)."""
    if not details:
        return ["🎉 There are no open comments on any document in this channel."]
    out: list[str | Rich] = [todo_list(d) for d in details[:MAX_DOCS_IN_TODO]]
    if len(details) > MAX_DOCS_IN_TODO:
        rest = ", ".join(d.doc.name for d in details[MAX_DOCS_IN_TODO:][:20])
        out.append(f"_… {len(details) - MAX_DOCS_IN_TODO} more documents have open comments: {rest}. Use `/hw todo <filename>`._")
    return out


def resolved_all(items: Sequence[tuple[DocDetail, dict[int, list[Event]]]]) -> "list[str | Rich]":
    """One message per document that has resolved comments."""
    if not items:
        return ["No comment has been resolved yet in this channel."]
    out: list[str | Rich] = [comment_history(d, ev, only_resolved=True) for d, ev in items[:MAX_DOCS_IN_TODO]]
    if len(items) > MAX_DOCS_IN_TODO:
        rest = ", ".join(d.doc.name for d, _ in items[MAX_DOCS_IN_TODO:][:20])
        out.append(f"_… {len(items) - MAX_DOCS_IN_TODO} more documents have resolved comments: {rest}. Use `/hw resolved <filename>`._")
    return out


def _last_event(events: Sequence[Event], action: str) -> "Event | None":
    """The newest event of ``action`` that is not followed by an opposite one (resolve <-> reopen)."""
    for ev in reversed(events):
        if ev.action == action:
            return ev
        if ev.action != "create":
            return None
    return None


def _last_note(events: Sequence[Event]) -> str:
    ev = _last_event(events, "resolve")
    return ev.note if ev else ""


def comment_history(detail: DocDetail, events: dict[int, list[Event]], only_resolved: bool = False) -> "str | Rich":
    if not detail.comments:
        return (f"{detail.doc.name} has no resolved comments yet." if only_resolved
                else f"💬 {detail.doc.name} has no comments yet.")
    open_n = sum(c.is_open for c in detail.comments)
    rows = []
    for c in detail.comments:
        resolver = User(c.resolved_by) if c.resolved_by else EMPTY
        status = "🔸 Open" if c.is_open else f"✅ Resolved in v{c.resolved_in_version}"
        note = EMPTY if c.is_open else (_last_note(events.get(c.idx, [])) or EMPTY)
        rows.append([f"#{c.idx}", c.text, f"v{c.created_in_version}", User(c.author_id), status, resolver, note])
    shown = {c.idx for c in detail.comments}
    reopened_ = [f"#{i}" for i, evs in sorted(events.items()) if i in shown and any(e.action == "reopen" for e in evs)]
    foot = f"↻ Reopened at least once: {', '.join(reopened_)}" if reopened_ else ""
    if only_resolved:
        head = [f"✅ {detail.doc.name}  ·  *{len(detail.comments)} resolved*"]
    else:
        head = [f"💬 {detail.doc.name}  ·  *all comments*",
                context(plural(len(detail.comments), "comment"), f"{open_n} open", f"{len(detail.comments) - open_n} resolved")]
    return with_table(head, ["#", "Comment", "Raised in", "Raised by", "Status", "Resolved by", "Note"], rows, foot=foot)


def comments_added(doc: Document, comments: Sequence[Comment], actor: str) -> "str | Rich":
    first = comments[0]
    ctx = context(f"v{first.created_in_version}", f"from {mention(actor)}", f"for {mention(doc.owner_id)}")
    if len(comments) == 1:
        return fit([f"💬 *New comment #{first.idx}*  ·  {doc.name}", ctx, quote(first.text, 2000)])
    head = [f"💬 *{len(comments)} new comments*  ·  {doc.name}", ctx]
    return with_table(head, ["#", "Comment"], [[f"#{c.idx}", c.text] for c in comments])


def comment_added(doc: Document, c: Comment, actor: str) -> "str | Rich":
    return comments_added(doc, [c], actor)


def resolved(doc: Document, c: Comment, actor: str, note: str) -> str:
    lines = [
        f"✅ *Comment #{c.idx} resolved*  ·  {doc.name}",
        context(f"in v{c.resolved_in_version}", f"by {mention(actor)}", f"raised in v{c.created_in_version}"),
        quote(c.text, 300),
    ]
    if note:
        lines.append(f"_Note:_ {slack_escape(clip(note, 500))}")
    return fit(lines)


def reopened(doc: Document, c: Comment, actor: str, note: str) -> str:
    lines = [
        f"🔁 *Comment #{c.idx} reopened*  ·  {doc.name}",
        context(f"by {mention(actor)}", f"raised in v{c.created_in_version}"),
        quote(c.text, 300),
    ]
    if note:
        lines.append(f"_Note:_ {slack_escape(clip(note, 500))}")
    return fit(lines)


def compare_comment(r: CompareResult, actor: str) -> str:
    lines = [
        f"📄 {r.doc.name}  ·  *v{r.old_version} → v{r.new_version}*",
        context(f"compared by {mention(actor)}"),
        r.summary,
    ]
    if r.open_count == 0:
        lines += ["", f"✅ No earlier comments are still open as of v{r.new_version}."]
        return fit(lines)
    lines += ["", f"📝 *Comments still open as of v{r.new_version}*"]
    if r.open_old:
        lines.append(f"• {r.open_old} raised in v{r.old_version} (what this revision should have fixed)")
    if r.open_mid:
        lines.append(f"• {r.open_mid} raised in the versions in between")
    if r.open_prev:
        lines.append(f"• {r.open_prev} raised before v{r.old_version}")
    lines.append(f"Details are on the first page of the PDF, or use `/hw todo {r.doc.name}`.")
    return fit(lines)


MAX_LISTED_DOCS = 12


def picker_text(uploader: str, filename: str, docs: Sequence[DocSummary] = ()) -> str:
    lines = [
        f"📎 {mention(uploader)} uploaded {code(clip(filename, 100))}",
        "",
        "*Which document is this?*",
        "🔴 *Submitted this document before?* Choose the existing document with the *same name*. "
        "Your file automatically becomes its next version (v2, v3, …).",
        "🆕 Choose *New document…* only for a brand-new document.",
    ]
    if docs:
        lines += ["", "_Existing documents of this type:_"]
        for d in docs[:MAX_LISTED_DOCS]:
            lines.append(f"• {d.doc.name}  ·  latest v{d.latest.version}")
        if len(docs) > MAX_LISTED_DOCS:
            lines.append(f"_… and {len(docs) - MAX_LISTED_DOCS} more in the list_")
    return fit(lines)


def confirm_text(uploader: str, filename: str, summary: DocSummary) -> str:
    d, n = summary.doc, summary.latest.version
    return fit([
        f"📎 {code(clip(filename, 100))}  →  {d.name}",
        context(f"created by {mention(d.owner_id)}", f"currently *v{n}*"),
        f"This file will become *v{n + 1}*, submitted by {mention(uploader)}. Confirm?",
    ])
