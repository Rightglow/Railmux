from __future__ import annotations

import json
import re

from railmux.codex_transcript import (
    CODEX_BLUE,
    CODEX_BOLD_ACCENT,
    CODEX_CODE,
    CODEX_GREEN,
    CODEX_LIST_BULLET,
    CODEX_LIST_NUMBER,
    CODEX_QUOTE_PINK,
    CODEX_TABLE_HEADER,
    CODEX_TABLE_SEP,
    CODEX_USER_BG,
    render_codex_native,
)
from railmux.transcript import CLAUDE_ACCENT, UNDERLINE

_STYLE = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;;[^\x1b]*\x1b\\")


def _item(item: dict) -> dict:
    return {"type": "event_msg", "payload": {"type": "item_completed", "item": item}}


def _user(text: str) -> dict:
    return _item({"type": "UserMessage", "content": [{"type": "text", "text": text}]})


def _agent(text: str) -> dict:
    return _item({"type": "AgentMessage", "content": [{"type": "Text", "text": text}]})


def _render(records: list[dict], width: int | None = 60) -> list[str]:
    lines = [json.dumps(record, ensure_ascii=False) + "\n" for record in records]
    text = "".join(render_codex_native(lines, width))
    return [_STYLE.sub("", row) for row in text.splitlines()]


def test_codex_items_render_like_the_codex_tui() -> None:
    rows = _render([
        {"type": "session_meta", "payload": {"cwd": "/w", "cli_version": "0.166.0"}},
        _user("<environment_context>noise</environment_context>"),
        _user("fix the bug"),
        _item({"type": "CommandExecution", "command": ["/bin/bash", "-lc", "cat a.py"],
               "parsed_cmd": [{"type": "read", "name": "a.py", "path": "/w/a.py"}]}),
        _item({"type": "CommandExecution", "command": ["/bin/bash", "-lc", "rg foo"],
               "parsed_cmd": [{"type": "search", "query": "foo", "path": "/w/src"}]}),
        _item({"type": "CommandExecution",
               "command": ["/bin/bash", "-lc", "pytest -q\necho done"],
               "parsed_cmd": [{"type": "unknown", "cmd": "pytest -q"}],
               "aggregated_output": "1\n2\n3\n4\n5\n6\n", "exit_code": 1}),
        _item({"type": "FileChange", "status": "completed", "changes": {
            "/w/a.py": {"type": "update", "unified_diff": "@@\n-x\n+y\n+z\n"},
            "/w/b.py": {"type": "add", "content": "one\ntwo\n"}}}),
        _agent("Done.\n\n> quoted"),
        {"type": "event_msg", "payload": {"type": "task_complete", "duration_ms": 71000}},
    ])

    assert rows[1:3] == [">_ OpenAI Codex (v0.166.0)", "   /w"]
    assert "noise" not in "\n".join(rows)
    assert "› fix the bug" in rows
    explored = rows.index("• Explored")
    assert rows[explored + 1:explored + 3] == [
        "  └ Read a.py", "    Search foo in src"]
    ran = rows.index("• Ran pytest -q …")
    assert rows[ran + 1:ran + 5] == ["  └ 1", "    2", "    … +3 lines", "    6"]
    assert "• Edited 2 files (+4 -1)" in rows
    assert "  └ a.py (+2 -1)" in rows
    assert "• Done." in rows
    assert "  > quoted" in rows
    assert rows[-1].startswith("  Worked for 1m 11s")


def test_codex_rollback_drops_rewound_turns() -> None:
    rows = _render([
        _user("first"), _agent("one"),
        _user("second"), _agent("two"),
        {"type": "event_msg",
         "payload": {"type": "thread_rolled_back", "num_turns": 1}},
        _user("again"), _agent("three"),
    ])

    text = "\n".join(rows)
    assert "› first" in rows and "• one" in rows
    assert "second" not in text and "two" not in text
    assert "› again" in rows and "• three" in rows


def test_codex_desktop_question_replies_show_the_quoted_questions_and_answers() -> None:
    first = {"questionItemId": "one", "question": "Use staging?", "answer": "Yes."}
    second = {"questionItemId": "two", "question": "With tracing?", "answer": "Enable it."}
    single = (
        "<send_user_message_question_reply>\n"
        + json.dumps(first)
        + "\n</send_user_message_question_reply>"
    )
    batch = (
        "# Context from my IDE setup:\nIgnored context\n## My request for Codex:\n"
        "<send_user_message_question_reply>" + json.dumps([first, second])
        + "</send_user_message_question_reply>"
    )
    broken = single.replace('"answer": "Yes."', '"answer": null')

    assert _render([_user(single)], None) == ["", "› > Use staging?", "  ", "  Yes."]
    assert _render([_user(batch)], None) == [
        "", "› > Use staging?", "  ", "  Yes.", "  ", "  > With tracing?",
        "  ", "  Enable it.",
    ]
    assert "\n".join(row.strip() for row in _render([_user(broken)], None)) == "\n› " + broken
    assert "› Quoted: <send_user_message_question_reply>" in _render([
        _user("Quoted: " + single),
    ], None)


def test_codex_links_stay_visible_and_clickable_when_wrapped() -> None:
    url = "https://example.com/" + "x" * 70
    lines = [json.dumps(_agent(f"打开网页 ([页面]({url}))。")) + "\n"]
    styled = "".join(render_codex_native(lines, 40))

    assert f"\x1b]8;;{url}\x1b\\" in styled
    visible = [_STYLE.sub("", row) for row in styled.splitlines()]
    assert all(len(row) <= 40 for row in visible)
    assert "".join(row.strip() for row in visible).count(url) == 1


def test_codex_quote_keeps_its_bar_on_wrapped_rows() -> None:
    rows = _render([_agent("> " + "word " * 20)], width=30)

    quoted = [row for row in rows if "word" in row]
    assert len(quoted) > 1
    assert all(row.startswith(("• > ", "  > ")) for row in quoted)


def test_rollout_without_items_falls_back_to_model_messages() -> None:
    rows = _render([
        {"type": "response_item", "payload": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "old question"}]}},
        {"type": "response_item", "payload": {
            "type": "function_call", "name": "shell", "call_id": "c1",
            "arguments": json.dumps({"command": ["bash", "-lc", "ls"]})}},
        {"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "c1", "output": "a\nb"}},
        {"type": "response_item", "payload": {
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "old answer"}]}},
    ])

    assert "› old question" in rows
    assert rows[rows.index("• Ran ls") + 1] == "  └ a"
    assert "• old answer" in rows


def test_item_rollouts_ignore_duplicate_model_items() -> None:
    rows = _render([
        {"type": "response_item", "payload": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "question"}]}},
        _user("question"),
    ])

    assert rows.count("› question") == 1


def test_codex_cjk_text_breaks_between_characters() -> None:
    text = "后，NVFP4 Conv 仍更快，而 WinoVAE 的整网优势很大程度来自周边算子融合。" * 3
    rows = [row for row in _render([_agent(text)], width=40) if row.strip()]

    assert len(rows) > 2
    for row in rows[:-1]:
        width = sum(2 if ord(char) > 0x2e80 else 1 for char in row)
        assert width >= 37, row
    assert not any(row.lstrip(" •").startswith(("，", "。")) for row in rows)


def test_codex_detail_rows_never_exceed_the_pane_width() -> None:
    rows = _render([
        {"type": "session_meta", "payload": {"cwd": "/very/long/" + "d" * 80}},
        _item({"type": "McpToolCall", "server": "slack", "tool": "read_thread",
               "arguments": {"channel_id": "C" * 80},
               "result": {"content": [{"type": "text", "text": "x" * 90}]}}),
        _item({"type": "CommandExecution", "command": "echo " + "y" * 90,
               "parsed_cmd": [{"type": "unknown"}], "aggregated_output": "z" * 90}),
    ], width=40)

    assert rows and all(len(row) <= 40 for row in rows)
    assert all(not row or row.startswith((" ", "•", ">")) for row in rows)


def test_codex_links_retain_full_targets_in_text_tables_and_wrapped_code():
    from railmux.fast_display_server import _extended_pyte, _wrap_transcript_rows

    explicit = "https://example.com/reference_(preview)/one"
    angled = "https://example.com/reference_(angle)/two"
    table = "https://example.com/table_(row)/three"
    fenced = "https://example.com/fenced/release/with/a/very/long/path?q=term#fragment"
    text = "\n".join([
        f"See [documentation]({explicit}) and [another](<{angled}>).",
        "",
        "| Reference | Status |",
        "| --- | --- |",
        f"| [Link]({table}) | current |",
        "",
        "```text",
        fenced,
        "```",
    ])
    record = {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "AgentMessage", "content": [{"type": "Text", "text": text}]}}}
    projected = "".join(render_codex_native([json.dumps(record)], width=34))
    rows, _, _ = _wrap_transcript_rows(_extended_pyte(__import__("pyte")), projected, 34)

    def linked_rows(url: str) -> int:
        sequence = f"\x1b]8;;{url}\x1b\\".encode()
        return sum(sequence in row for row in rows)

    assert all(linked_rows(url) for url in (explicit, angled, table))
    assert linked_rows(fenced) >= 2


def test_codex_inline_code_and_quote_use_codex_colors_not_claude_purple() -> None:
    from railmux.fast_display_server import _extended_pyte, _wrap_transcript_rows

    records = [
        {"type": "session_meta", "payload": {"cwd": "/w", "cli_version": "0.167.0"}},
        _agent(
            "# Section\n\n"
            "- **PR `#21831` Review**：see `codex_transcript.py` and [docs](https://example.com/a)\n"
            "1. ordered item\n\n"
            "> quoted `code` stays pink\n"
            "> 1. quoted numbered\n\n"
            "```diff\n"
            "- untouched fenced minus\n"
            "1. untouched fenced number\n"
            "```\n\n"
            "| File | Note |\n"
            "| --- | --- |\n"
            "| `app.py` | ok |"
        ),
    ]
    projected = "".join(
        render_codex_native([json.dumps(r, ensure_ascii=False) + "\n" for r in records], width=70)
    )

    assert CLAUDE_ACCENT not in projected
    assert f"{CODEX_CODE}codex_transcript.py\033[39m" in projected
    assert f"{CODEX_CODE}app.py\033[39m" in projected
    assert f"\033[1m{CODEX_BOLD_ACCENT}Section\033[0m" in projected
    assert (
        f"\033[1m{CODEX_BOLD_ACCENT}PR \033[22m{CODEX_CODE}#21831"
        f"\033[1m{CODEX_BOLD_ACCENT} Review\033[22m\033[39m"
    ) in projected
    assert f"{UNDERLINE}{CODEX_BLUE}\033]8;;https://example.com/a\033\\" in projected
    assert f"{CODEX_LIST_BULLET}•\033[39m " in projected
    assert f"{CODEX_LIST_NUMBER}1.\033[39m ordered item" in projected
    assert (
        f"{CODEX_QUOTE_PINK}> quoted {CODEX_CODE}code{CODEX_QUOTE_PINK} stays pink\033[0m"
    ) in projected
    assert (
        f"{CODEX_QUOTE_PINK}> {CODEX_LIST_NUMBER}1.{CODEX_QUOTE_PINK} quoted numbered\033[0m"
    ) in projected
    assert "  - untouched fenced minus" in projected
    assert "  1. untouched fenced number" in projected

    rows, _dropped, _total = _wrap_transcript_rows(
        _extended_pyte(__import__("pyte")), projected, 70
    )
    joined = b"\n".join(rows)
    assert CODEX_CODE.encode() in joined
    assert CODEX_QUOTE_PINK.encode() in joined
    assert CLAUDE_ACCENT.encode() not in joined


def test_codex_pre_0167_keeps_plain_bold_while_using_codex_code_green() -> None:
    records = [
        {"type": "session_meta", "payload": {"cwd": "/w", "cli_version": "0.162.1"}},
        _agent("**Heading** with `inline_code`\n\n- legacy item\n1. legacy num\n\n> quoted `code` stays green"),
    ]
    projected = "".join(
        render_codex_native([json.dumps(r, ensure_ascii=False) + "\n" for r in records], width=60)
    )

    assert CLAUDE_ACCENT not in projected
    assert CODEX_BOLD_ACCENT not in projected
    assert CODEX_QUOTE_PINK not in projected
    assert CODEX_LIST_BULLET not in projected
    assert CODEX_LIST_NUMBER not in projected
    assert "\033[1mHeading\033[22m" in projected
    assert f"{CODEX_CODE}inline_code\033[39m" in projected
    assert "  - legacy item" in projected
    assert f"{CODEX_GREEN}> quoted {CODEX_CODE}code{CODEX_GREEN} stays green\033[0m" in projected


def test_codex_user_messages_render_with_gray_background_and_full_width_padding() -> None:
    from railmux.fast_display_server import _extended_pyte, _wrap_transcript_rows

    records = [
        {"type": "session_meta", "payload": {"cwd": "/w", "cli_version": "0.167.0"}},
        _user("Check https://example.com/a please\nSecond line"),
    ]
    projected = "".join(
        render_codex_native([json.dumps(r, ensure_ascii=False) + "\n" for r in records], width=60)
    )
    assert f"{CODEX_USER_BG}\033[1m\033[2m›\033[22m Check " in projected
    assert f"{CODEX_USER_BG}  Second line\033[0m" in projected

    rows, _dropped, _total = _wrap_transcript_rows(
        _extended_pyte(__import__("pyte")), projected, 60
    )
    bg_rows = [row for row in rows if CODEX_USER_BG.encode() in row]
    assert len(bg_rows) == 2
    for row in bg_rows:
        plain = _STYLE.sub("", row.decode("utf-8"))
        assert len(plain) == 60


def test_codex_tui_parity_tables_rules_tasks_strikethrough_and_prompt_extraction() -> None:
    from railmux.transcript import STRIKETHROUGH, STRIKETHROUGH_OFF

    records = [
        {"type": "session_meta", "payload": {"cwd": "/w", "cli_version": "0.167.0"}},
        _user("Hidden context block\n## My request for Codex:\nCheck the table and tasks"),
        _agent(
            "Keep ~~deprecated~~ and *emphasized* text.\n\n"
            "---\n\n"
            "- [ ] pending task\n"
            "- [x] finished task\n\n"
            "```md\n"
            "- [ ] literal fenced task\n"
            "---\n"
            "```\n\n"
            "| Owner | Status |\n"
            "| --- | --- |\n"
            "| Yiyun | Migrated H3 to Modeling V2 with SM100 fusion and ongoing runtime work. |\n"
            "| Kanghwan | Checkpoint loader merged; Rubin recipe PR pending. |"
        ),
    ]
    projected = "".join(
        render_codex_native([json.dumps(r, ensure_ascii=False) + "\n" for r in records], width=76)
    )
    plain_rows = [_STYLE.sub("", row) for row in projected.splitlines()]

    assert not any("Hidden context block" in row for row in plain_rows)
    assert any("› Check the table and tasks" in row for row in plain_rows)

    assert f"{STRIKETHROUGH}deprecated{STRIKETHROUGH_OFF}" in projected
    assert "\033[3memphasized\033[23m" in projected
    assert "  ———" in plain_rows
    assert any("  ☐ pending task" in row for row in plain_rows)
    assert any("  ☑ finished task" in row for row in plain_rows)
    assert any("  - [ ] literal fenced task" in row for row in plain_rows)

    assert f"\033[1m{CODEX_TABLE_HEADER}Owner" in projected
    assert f"{CODEX_TABLE_SEP}━" in projected
    assert f"{CODEX_TABLE_SEP}─" in projected
    assert any("━━━" in row and "  " in row for row in plain_rows)
    assert any("───" in row and "  " in row for row in plain_rows)
    assert not any("┌" in row or "Owner:" in row for row in plain_rows)
