from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from railmux import devin_index, prompt_search
from railmux.prompt_search import PromptSource, load_prompts


def write_rows(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def cursor_turn(text, role="user"):
    return {"role": role, "message": {"content": [{"type": "text", "text": text}]}}


def test_cursor_search_only_user_queries_cache_refresh_and_missing_history(tmp_path, monkeypatch):
    path = tmp_path / "chat.jsonl"
    source = PromptSource("cursor", "chat", path)
    write_rows(path, cursor_turn("<timestamp>injected</timestamp>"),
               cursor_turn("<user_info>hidden</user_info>\n<user_query>修改\n光标</user_query>"),
               cursor_turn("assistant only", "assistant"), cursor_turn("<system_reminder>hidden"),
               cursor_turn("first\x1b[31m\tsecond\u202e"))
    history = load_prompts(source)
    assert history.lines == ("修改 光标", "first [31m second")
    assert history.match(("修改", "second")) is None
    with monkeypatch.context() as patch:
        patch.setattr(prompt_search, "_inputs", lambda *_: pytest.fail("re-read unchanged file"))
        assert load_prompts(source) is history
    with path.open("a") as stream:
        stream.write("bad json\n" + json.dumps(cursor_turn("newest")) + "\n")
    assert load_prompts(source).match(("newest",)) == (1, "newest")
    path.unlink()
    assert load_prompts(source) is None


def test_claude_uses_only_current_branch_and_text_blocks(tmp_path):
    path = tmp_path / "log.jsonl"

    def turn(uuid, parent, content, **flags):
        return {"uuid": uuid, "parentUuid": parent, "type": "user", **flags,
                "message": {"role": "user", "content": content}}

    write_rows(path, turn("a", None, "opening"),
               {"type": "assistant", "uuid": "b", "parentUuid": "a", "message": {"content": "answer"}},
               turn("old", "b", "abandoned"), turn("c", "b", "hidden", isMeta=True),
               turn("d", "c", [{"type": "tool_result", "content": "noise"},
                               {"type": "text", "text": "follow"}, {"type": "text", "text": "up"}]),
               turn("e", "d", "agent", isSidechain=True))
    assert load_prompts(PromptSource("claude", "id", path)).lines == ("opening", "follow up")


@pytest.mark.parametrize("kind", ["response_item", "item_completed", "user_message"])
def test_codex_user_turns_filter_context_and_apply_rollback(tmp_path, kind):
    path = tmp_path / "rollout.jsonl"

    def turn(text):
        if kind == "response_item":
            return {"type": kind, "payload": {"type": "message", "role": "user",
                                              "content": [{"type": "input_text", "text": text}]}}
        if kind == "user_message":
            return {"type": "event_msg", "payload": {"type": kind, "message": text}}
        return {"type": "event_msg", "payload": {"type": kind, "item": {
            "type": "UserMessage", "content": [{"type": "text", "text": text}]}}}

    write_rows(path, turn("# AGENTS.md instructions"), turn("<environment_context>hidden"),
               turn("hidden\n## My request for Codex:\nchange label"), turn("rewound"),
               {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}},
               {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                      "content": [{"type": "output_text", "text": "no"}]}},
               turn("replacement"))
    assert load_prompts(PromptSource("codex", "id", path)).lines == ("change label", "replacement")


def test_devin_prefers_json_then_reads_only_the_requested_db_session(tmp_path, monkeypatch):
    monkeypatch.setattr(devin_index, "lease_root", lambda: tmp_path)
    path = tmp_path / "transcripts" / "a.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"steps": [
        {"source": "user", "message": "<system_info>hidden"},
        {"source": "agent", "message": "answer"},
        {"source": "user", "message": "my question"},
    ]}))
    a, b = (PromptSource("devin", key, Path()) for key in ("a", "b"))
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as db:
        db.execute("CREATE TABLE message_nodes (row_id INTEGER PRIMARY KEY, session_id, chat_message)")
        for key, role, text in [("a", "user", "first"), ("b", "user", "other"), ("a", "assistant", "no")]:
            db.execute("INSERT INTO message_nodes(session_id,chat_message) VALUES (?,?)",
                       (key, json.dumps({"role": role, "content": text})))
        db.commit()
    assert load_prompts(a).lines == ("my question",)
    path.unlink()
    assert load_prompts(a).lines == ("first",)
    assert load_prompts(b).lines == ("other",)


def test_bounded_read_keeps_opening_and_tail_without_joining_fragments(tmp_path, monkeypatch):
    path = tmp_path / "chat.jsonl"
    monkeypatch.setattr(prompt_search, "_MAX_FILE", 1024)
    write_rows(path, cursor_turn("opening"), cursor_turn("X" * 4000, "assistant"),
               cursor_turn("middle"), cursor_turn("last"))
    source = PromptSource("cursor", "id", path)
    assert load_prompts(source).lines == ("opening", "middle", "last")
    monkeypatch.setattr(prompt_search, "_MAX_TEXT", 12)
    write_rows(path, cursor_turn("opening"), cursor_turn("middle"), cursor_turn("last"))
    assert load_prompts(source).lines == ("opening", "last")
