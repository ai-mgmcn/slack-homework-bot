from __future__ import annotations

import pytest

from hwbot.commands import Command, parse_command, parse_submit_message
from hwbot.config import ConfigError, load_config
from hwbot.errors import UsageError
from hwbot.textutil import (
    MAX_COMMENTS_PER_COMMAND, clean_optional, clean_text, clip, file_ext, normalize_name, parse_idx, parse_version,
    safe_filename, slack_escape, split_comments,
)


class TestTextutil:
    def test_normalize_name_ok_and_casefold(self):
        assert normalize_name("  Zhang-Thesis_1.v2 ") == ("Zhang-Thesis_1.v2", "zhang-thesis_1.v2")
        assert normalize_name("论文初稿")[0] == "论文初稿"  # CJK/Unicode regression: CJK names are allowed
        assert normalize_name("ＡＢＣ")[1] == "abc"  # full-width folds to ascii

    @pytest.mark.parametrize("bad", ["", "   ", "a b", "../etc", "-x", ".hidden", "x" * 65, "a/b", "<@U1>", "a\nb"])
    def test_normalize_name_rejects(self, bad):
        with pytest.raises(UsageError):
            normalize_name(bad)

    def test_normalize_name_none(self):
        with pytest.raises(UsageError):
            normalize_name(None)  # type: ignore[arg-type]

    # "v１" is a CJK/Unicode regression: full-width digits are normalised
    @pytest.mark.parametrize("tok,val", [("v2", 2), ("V10", 10), ("3", 3), ("v１", 1), (" v7 ", 7)])
    def test_parse_version_ok(self, tok, val):
        assert parse_version(tok) == val

    @pytest.mark.parametrize("tok", ["", "v", "vx", "v0", "v10000", "-1", "1.5", "v٣", "<b>"])
    def test_parse_version_bad(self, tok):
        with pytest.raises(UsageError):
            parse_version(tok)

    # "＃5" is a CJK/Unicode regression: full-width hash is normalised
    @pytest.mark.parametrize("tok,val", [("3", 3), ("#3", 3), ("##4", 4), ("＃5", 5)])
    def test_parse_idx_ok(self, tok, val):
        assert parse_idx(tok) == val

    @pytest.mark.parametrize("tok", ["", "#", "0", "x", "-2", "99999999", "#<!channel>"])
    def test_parse_idx_bad(self, tok):
        with pytest.raises(UsageError):
            parse_idx(tok)

    def test_clean_text(self):
        assert clean_text("  hi\x00 there\x07 ", 50, "x") == "hi there"
        assert clean_text("line1\nline2", 50, "x") == "line1\nline2"
        with pytest.raises(UsageError):
            clean_text("   \x00 ", 5, "comment text")
        with pytest.raises(UsageError, match="too long"):
            clean_text("abcdef", 5, "comment text")

    def test_clean_optional(self):
        assert clean_optional("  ", 5, "x") == ""
        assert clean_optional(None, 5, "x") == ""  # type: ignore[arg-type]
        assert clean_optional("ok", 5, "x") == "ok"
        with pytest.raises(UsageError):
            clean_optional("abcdefgh", 5, "x")

    def test_safe_filename_and_ext(self):
        assert safe_filename("C:\\a\\b/../evil\x00.docx") == "evil.docx"
        assert safe_filename("") == "unnamed"
        assert safe_filename(None) == "unnamed"  # type: ignore[arg-type]
        assert len(safe_filename("x" * 500)) == 120
        assert file_ext("Report.FINAL.DocX") == "docx"
        assert file_ext("noext") == ""
        assert file_ext("") == ""
        assert file_ext("dir.d/noext") == ""

    def test_clip_and_escape(self):
        assert clip("abc", 5) == "abc"
        assert clip("abcdef", 4) == "abc…"
        assert clip("abc", 0) == "…"
        assert slack_escape("<!channel> & <@U1>") == "&lt;!channel&gt; &amp; &lt;@U1&gt;"


class TestParseCommand:
    def test_empty_and_help(self):
        assert parse_command("") == Command("help")
        assert parse_command(None) == Command("help")  # type: ignore[arg-type]
        assert parse_command("  help ") == Command("help")
        assert parse_command("?") == Command("help")

    def test_list(self):
        assert parse_command("list") == Command("list")
        assert parse_command("ls thesis") == Command("list", doc="thesis")
        with pytest.raises(UsageError):
            parse_command("list a b")

    def test_single_name_commands(self):
        assert parse_command("submit thesis") == Command("submit", doc="thesis")
        assert parse_command("todo thesis").action == "todo"
        for action in ("submit",):
            with pytest.raises(UsageError):
                parse_command(action)
        for action in ("submit", "todo"):
            with pytest.raises(UsageError):
                parse_command(f"{action} a b")

    @pytest.mark.parametrize("old", ["comments thesis", "comments", "history thesis", "history"])
    def test_removed_commands_are_unknown(self, old):
        with pytest.raises(UsageError, match="Unknown command"):
            parse_command(old)

    def test_todo_without_a_name_means_the_whole_channel(self):
        assert parse_command("todo") == Command("todo")
        assert parse_command("todo   ") == Command("todo")
        assert parse_command("todo thesis") == Command("todo", doc="thesis")

    def test_compare(self):
        assert parse_command("compare t") == Command("compare", doc="t")
        assert parse_command("diff t v1 v3") == Command("compare", doc="t", version_a=1, version_b=3)
        assert parse_command("compare t 2 1") == Command("compare", doc="t", version_a=2, version_b=1)
        with pytest.raises(UsageError):
            parse_command("compare")
        with pytest.raises(UsageError):
            parse_command("compare t v1")
        with pytest.raises(UsageError, match="different"):
            parse_command("compare t v1 v1")
        with pytest.raises(UsageError):
            parse_command("compare t v1 vx")

    def test_comment(self):
        cmd = parse_command("comment thesis The second paragraph needs  a source <!channel>")
        assert cmd.doc == "thesis"
        assert cmd.text == "The second paragraph needs  a source <!channel>"  # kept verbatim, escaped only on output
        with pytest.raises(UsageError):
            parse_command("comment")

    def test_comment_with_only_a_name_is_a_usage_error(self):
        for text in ("comment thesis", "comment thesis    ", "COMMENT thesis", "comment bad!name"):
            with pytest.raises(UsageError, match="Usage"):
                parse_command(text)

    def test_comment_always_has_at_least_one_text(self):
        cmd = parse_command("comment thesis x")
        assert cmd.texts and cmd.text == cmd.texts[0]

    def test_resolve_reopen(self):
        assert parse_command("resolve thesis 3") == Command("resolve", doc="thesis", idx=3, text="")
        assert parse_command("done thesis #3 added the data") == Command("resolve", doc="thesis", idx=3, text="added the data")
        assert parse_command("reopen thesis 2 still wrong").action == "reopen"
        for bad in ("resolve", "reopen", "resolve thesis x", "resolve thesis 1 " + "n" * 600, "resolve bad!name 1"):
            with pytest.raises(UsageError):
                parse_command(bad)

    @pytest.mark.parametrize("action", ["resolve", "reopen"])
    def test_resolve_reopen_require_the_number(self, action):
        for text in (f"{action} thesis", f"{action} Thesis  "):
            with pytest.raises(UsageError, match="Usage"):
                parse_command(text)

    def test_unknown_command_is_escaped(self):
        with pytest.raises(UsageError) as exc:
            parse_command("<!channel> hi")
        assert "<!channel>" not in exc.value.message
        with pytest.raises(UsageError):
            parse_command("frobnicate x")

    def test_fullwidth_space_and_nfkc(self):
        assert parse_command("compare　thesis　v1　v2").version_b == 2  # CJK/Unicode regression: ideographic spaces

    def test_parse_submit_message(self):
        assert parse_submit_message("hw submit thesis") == "thesis"
        assert parse_submit_message("  HW   Submit   Thesis  ") == "Thesis"
        assert parse_submit_message("hw\u3000submit\u3000t1") == "t1"  # CJK/Unicode regression: ideographic spaces
        assert parse_submit_message("hw submit alice-thesis.v2") == "alice-thesis.v2"

    @pytest.mark.parametrize("text", [
        "submit thesis",             # the old trigger without the hw prefix must never fire
        "/hw submit thesis",         # a slash command: Slack would treat it as one, not as an upload message
        "please hw submit thesis", "here is my file", "", "hw", "hw help", "hw list", "submitting soon",
        "\u63d0\u4ea4 \u8bba\u6587",  # the old Chinese alias no longer exists
    ])
    def test_parse_submit_message_ignores_everything_else(self, text):
        assert parse_submit_message(text) is None

    def test_parse_submit_message_none(self):
        assert parse_submit_message(None) is None  # type: ignore[arg-type]

    @pytest.mark.parametrize("text", [
        "hw submit", "hw submit   ", "hw submit my essay", "hw submit alice thesis final",
        "hw submit thesis please", "hw submit ../../etc", "hw submit bad!name", "hw submit a/b",
    ])
    def test_malformed_submit_gets_a_hint_instead_of_silence(self, text):
        with pytest.raises(UsageError) as exc:
            parse_submit_message(text)
        assert "hw submit <filename>" in exc.value.message or "may only contain" in exc.value.message


class TestConfig:
    def test_defaults_without_tokens(self, tmp_path):
        cfg = load_config({"HW_DATA_DIR": str(tmp_path)}, require_tokens=False)
        assert cfg.max_upload_bytes == 25 * 1024 * 1024
        assert cfg.db_path.parent == tmp_path.resolve()
        assert cfg.blob_dir == tmp_path.resolve() / "store"
        assert cfg.chrome_no_sandbox is False

    def test_tokens_required(self):
        with pytest.raises(ConfigError, match="SLACK_BOT_TOKEN"):
            load_config({})
        with pytest.raises(ConfigError, match="SLACK_APP_TOKEN"):
            load_config({"SLACK_BOT_TOKEN": "xoxb-1"})
        cfg = load_config({"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1", "HW_CHROME_NO_SANDBOX": "1"})
        assert cfg.chrome_no_sandbox is True

    def test_numeric_validation(self):
        base = {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1"}
        assert load_config({**base, "HW_MAX_UPLOAD_MB": "5"}).max_upload_bytes == 5 * 1024 * 1024
        assert load_config({**base, "HW_MAX_UPLOAD_MB": " "}).max_upload_bytes == 25 * 1024 * 1024
        with pytest.raises(ConfigError, match="integer"):
            load_config({**base, "HW_MAX_UPLOAD_MB": "lots"})
        with pytest.raises(ConfigError, match="between"):
            load_config({**base, "HW_MAX_UPLOAD_MB": "0"})
        with pytest.raises(ConfigError, match="between"):
            load_config({**base, "HW_MAX_CONCURRENT_JOBS": "99"})

    def test_explicit_binaries_win(self):
        cfg = load_config({"HW_CHROME_BIN": "/x/chrome", "HW_SOFFICE_BIN": "/x/so", "HW_PDFTOPPM_BIN": "/x/pp"},
                          require_tokens=False)
        assert (cfg.chrome_bin, cfg.soffice_bin, cfg.pdftoppm_bin) == ("/x/chrome", "/x/so", "/x/pp")

    def test_which_finds_absolute_executable(self, tmp_path, monkeypatch):
        from hwbot import config

        exe = tmp_path / "chromium"
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        monkeypatch.setattr(config.shutil, "which", lambda name: None)
        assert config._which((str(exe),)) == str(exe)
        assert config._which(("nope-not-here",)) is None


class TestFreeTextIsPreserved:
    def test_chinese_punctuation_in_comments_is_not_normalised(self):
        # CJK/Unicode regression: full-width punctuation must reach the database untouched
        text = "第二段，需要（引用）来源：见《图1》！"
        assert parse_command(f"comment thesis {text}").text == text

    def test_chinese_punctuation_in_notes_is_not_normalised(self):
        # CJK/Unicode regression
        assert parse_command("resolve thesis 3 已补充，谢谢！").text == "已补充，谢谢！"

    def test_fullwidth_command_word_and_name_still_work(self):
        # CJK/Unicode regression: full-width command word and name still work, free text stays verbatim
        cmd = parse_command("ｃｏｍｍｅｎｔ　ｔｈｅｓｉｓ　内容，原样")
        assert (cmd.action, cmd.doc, cmd.text) == ("comment", "thesis", "内容，原样")


class TestSplitComments:
    def test_pieces_are_separated_at_every_dollar_sign(self):
        assert split_comments("one $ two $ three") == ["one", "two", "three"]
        assert split_comments("only one") == ["only one"]

    def test_a_piece_may_span_several_lines(self):
        assert split_comments("first\nsecond line $ other\n\nwith a blank line") == ["first\nsecond line", "other\n\nwith a blank line"]

    def test_escaped_dollar_stays_inside_the_comment(self):
        assert split_comments(r"costs \$5 $ second") == ["costs $5", "second"]
        assert split_comments(r"\$\$") == ["$$"]

    def test_empty_pieces_are_ignored(self):
        assert split_comments("$ a $$ b $ ") == ["a", "b"]
        assert split_comments("a$") == ["a"]

    @pytest.mark.parametrize("raw", ["", "   ", "$", " $ $ ", None])
    def test_nothing_left_is_an_error(self, raw):
        with pytest.raises(UsageError, match="cannot be empty"):
            split_comments(raw)  # type: ignore[arg-type]

    def test_too_many_comments(self):
        assert len(split_comments("$".join("x" * (i + 1) for i in range(MAX_COMMENTS_PER_COMMAND)))) == MAX_COMMENTS_PER_COMMAND
        with pytest.raises(UsageError, match="At most 20"):
            split_comments("$".join("x" for _ in range(MAX_COMMENTS_PER_COMMAND + 1)))

    def test_each_piece_has_its_own_length_limit(self):
        assert len(split_comments("a" * 2000 + " $ " + "b" * 2000)) == 2
        with pytest.raises(UsageError, match="too long"):
            split_comments("ok $ " + "c" * 2001)

    def test_control_characters_are_removed_and_text_is_trimmed(self):
        assert split_comments("  a\x00\x07b  $\n c \n") == ["ab", "c"]

    def test_unicode_is_preserved(self):  # CJK/Unicode regression
        assert split_comments("请补充来源 $ 結論が弱い 😀") == ["请补充来源", "結論が弱い 😀"]


class TestCommentCommandParsing:
    def test_single_comment(self):
        cmd = parse_command("comment thesis Needs a source")
        assert cmd.texts == ("Needs a source",) and cmd.text == "Needs a source"

    def test_several_comments_in_one_command(self):
        cmd = parse_command("comment thesis Add a thesis $ Cite a source in\nparagraph 2 $ Fix the title")
        assert cmd.doc == "thesis" and cmd.texts == ("Add a thesis", "Cite a source in\nparagraph 2", "Fix the title")
        assert cmd.text == "Add a thesis"

    def test_only_separators_is_a_usage_error(self):
        for bad in ("comment thesis $", "comment thesis $ $"):
            with pytest.raises(UsageError):
                parse_command(bad)

    def test_too_many_comments_is_a_usage_error(self):
        with pytest.raises(UsageError, match="At most"):
            parse_command("comment thesis " + "$".join("x" for _ in range(30)))

    def test_usage_text_mentions_the_dollar_separator(self):
        with pytest.raises(UsageError, match=r"`\$`"):
            parse_command("comment")


class TestResolvedCommand:
    def test_whole_channel_or_one_document(self):
        assert parse_command("resolved") == Command("resolved")
        assert parse_command("resolved   ") == Command("resolved")
        assert parse_command("resolved essay") == Command("resolved", doc="essay")
        assert parse_command("RESOLVED Essay").doc == "Essay"

    @pytest.mark.parametrize("bad", ["resolved a b", "resolved bad!name", "resolved " + "x" * 65])
    def test_bad_arguments_are_usage_errors(self, bad):
        with pytest.raises(UsageError):
            parse_command(bad)

    def test_usage_text(self):
        with pytest.raises(UsageError, match="resolved \\[filename\\]"):
            parse_command("resolved a b")


def test_actions_have_no_comments_or_history_command():
    from hwbot.commands import ACTIONS, USAGE

    assert "comments" not in ACTIONS and "history" not in ACTIONS
    assert set(USAGE) <= set(ACTIONS) and "resolved" in ACTIONS
