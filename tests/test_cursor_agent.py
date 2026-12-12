import hashlib
import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing, nullcontext
from unittest.mock import MagicMock

import pytest

from railmux import cursor_index, fast_display_server, orphan_marker, tmux_ctl, tmux_server
from railmux.config import load_config
from railmux.modes import CURSOR_MODE, DEFAULT_MODE_REGISTRY
from railmux.provider_adapter import adapter_for
from railmux.restart_state import OuterTmuxIdentity
from railmux.ui.app import App, _Running

CHAT = "188b5389-5701-421f-86db-d4be8f126032"
OTHER = "6be56284-a901-437a-81d1-698051d85222"


def make_chat(root, cwd, chat_id, *, transcript=True, workspace_key=None):
    key = workspace_key or hashlib.md5(str(cwd).encode(), usedforsecurity=False).hexdigest()
    database = root / "chats" / key / chat_id / "store.db"
    database.parent.mkdir(parents=True)
    content = f"<user_info>\nWorkspace Path: {cwd}\n</user_info>\n<user_query>Prompt</user_query>"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("create table blobs (id text primary key, data blob)")
        connection.execute("insert into blobs values (?, ?)", ("1", json.dumps({
            "role": "user", "content": content,
        }).encode()))
    database.with_name("meta.json").write_text('{"hasConversation":true,"title":"Test chat"}')
    if transcript:
        path = root / "projects" / "workspace" / "agent-transcripts" / chat_id / f"{chat_id}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "role": "user", "message": {"content": [{"type": "text", "text": content}]},
        }) + "\n")
    return database


def test_index_only_lists_verified_cli_chats_and_expires_cached_busy(tmp_path, monkeypatch):
    root = tmp_path / ".cursor"
    cwd = tmp_path / "workspace with spaces"
    db = make_chat(root, cwd, CHAT)
    make_chat(root, cwd, OTHER, workspace_key="a" * 32)
    ide_chat = "12566721-e652-48d9-bbb5-36df3739139e"
    path = root / "projects" / "workspace" / "agent-transcripts" / ide_chat / f"{ide_chat}.jsonl"
    path.parent.mkdir()
    path.write_text("{}\n")

    index = cursor_index.CursorIndex(root)
    index.snapshot = index.scan()
    assert tuple(index.snapshot) == (CHAT,)
    row = index.snapshot[CHAT]
    assert row.title == "Test chat"
    assert row.jsonl_path.name == f"{CHAT}.jsonl"
    assert row.project.real_path == cwd
    assert row.last_user_message == "Prompt"
    assert row.status == "busy"
    assert index.projects()[0].session_count == 1

    monkeypatch.setattr(cursor_index.time, "time", lambda: row.last_mtime + 121)
    assert index.scan()[CHAT].status == "idle"
    assert db.is_file()


def test_launch_and_resume_use_only_cursor_cli_and_validate_ids(tmp_path, monkeypatch):
    binary = tmp_path / "bin" / "cursor-agent"
    binary.parent.mkdir()
    binary.touch(mode=0o700)
    generic = tmp_path / "bin" / "agent"
    generic.symlink_to(binary)
    monkeypatch.setenv("PATH", str(binary.parent))
    conf = tmp_path / "config.toml"
    conf.write_text('[cursor]\nbinary="agent"\n[interaction]\ncursor_history="native"\n')
    app = App.__new__(App)
    app._config = load_config(conf)
    resolved = app._configured_mode_binary(CURSOR_MODE)
    assert app._config.cursor_history == "native"
    assert DEFAULT_MODE_REGISTRY.for_tmux_name("cu-session") is CURSOR_MODE
    assert resolved == str(binary)
    adapter = adapter_for("cursor")
    assert adapter.build_new(app, resolved, tmp_path) == ([str(binary)], None)
    assert cursor_index.command(resolved, CHAT) == [str(binary), "--resume", CHAT]
    with pytest.raises(ValueError):
        cursor_index.command(resolved, "--force")
    generic.unlink()
    binary.unlink()
    generic.touch(mode=0o700)
    assert cursor_index.resolve_command("agent") == ""


@pytest.mark.skipif(not tmux_ctl.proc_fs_available(), reason="requires Linux procfs")
def test_new_pane_ownership_needs_its_own_store_descriptor(tmp_path, monkeypatch):
    root = tmp_path / ".cursor"
    cwd = tmp_path / "workspace"
    database = make_chat(root, cwd, CHAT)
    make_chat(root, cwd, OTHER)
    index = cursor_index.CursorIndex(root)
    index.snapshot = index.scan()
    monkeypatch.setattr(cursor_index, "home", lambda: root)
    project = index.projects()[0]
    key, name = "__new__-123456-1", "cu-new---123456-1"
    marker = orphan_marker.Marker(
        "cursor", key, name, "$4", "%8",
        OuterTmuxIdentity("a" * 64, 4, "%1", "$1", "@1"),
        cwd, time.time(), "b" * 32, "unresolved",
    )
    running = _Running(
        key, name, "workspace/(new)", project, placeholder_path=cwd,
        created_at=marker.created_at, session_type="cursor", orphan=marker,
    )
    app = App.__new__(App)
    app._running = {key: running}
    app._cursor_index = index
    app._renames = MagicMock()
    app._renames.get.return_value = None
    app._exact_running_pane = lambda _r: tmux_ctl.PaneIdentity(
        "%8", os.getpid(), name, "$4", "@4", False, 80, 24,
    )
    monkeypatch.setattr(tmux_ctl, "descendant_pids", lambda _pid: ())
    app._write_orphan_marker = MagicMock(return_value=True)
    app._stamp_running = MagicMock()
    app._record_session_lease_result = MagicMock()
    app._ensure_running_session_lease = MagicMock(return_value=True)

    app._resolve_placeholders([project])
    assert tuple(app._running) == (key,)
    app._write_orphan_marker.assert_not_called()

    with database.open("rb"):
        app._resolve_placeholders([project])
    assert tuple(app._running) == (key,)

    with database.open("rb+"):
        app._resolve_placeholders([project])
    assert tuple(app._running) == (CHAT,)
    assert app._running[CHAT].orphan == marker.resolved(CHAT)
    app._ensure_running_session_lease.assert_called_once()


@pytest.mark.parametrize(
    ("history_size", "alternate", "policy", "writer", "saved"), [
        (0, True, "local", None, True),
        (0, True, "local", OTHER, False),
        (2, True, "local", None, False),
        (0, False, "local", None, False),
        (0, True, "native", None, False),
    ],
)
def test_cursor_managed_history_only_falls_back_on_empty_alternate_screen(
    tmp_path, monkeypatch, history_size, alternate, policy, writer, saved,
):
    root = tmp_path / ".cursor"
    make_chat(root, tmp_path / "workspace", CHAT)
    other_database = make_chat(root, tmp_path / "workspace", OTHER, transcript=False)
    path, = root.glob("projects/*/agent-transcripts/*/*.jsonl")
    monkeypatch.setattr(cursor_index, "home", lambda: root)
    locator = tmux_server.encode_transcript_source("cursor", CHAT, path)
    assert locator is not None
    foreign = tmp_path / f"{CHAT}.jsonl"
    foreign.write_text(path.read_text())
    assert tmux_server.encode_transcript_source("cursor", CHAT, foreign) is None
    anchor = "This exact later answer is also visible in the live viewport."
    with path.open("a") as target:
        target.write(json.dumps({
            "role": "assistant", "message": {
                "content": [{"type": "text", "text": f"**Early reply**\n{anchor}"}],
            },
        }) + "\n")

    def tmux_output(argv, **_kwargs):
        if "list-panes" in argv:
            return (
                "$4 @1 0 1 %1 101 0 0 30 18 0 0 0     9001 %1 \n"
                f"$4 @1 0 0 %8 108 31 0 80 2 {history_size} {int(alternate)} 0"
                f"  {locator}   9001 %1 cursor\n"
            )
        timeline = argv[-1].split()[0]
        styled = b"\x1b[38;2;31;89;211molder live row\n" if history_size else b""
        return styled + (
            f"{anchor}\ninput box\n{timeline} {history_size} 2 {int(alternate)} {os.getpid()}\n"
        ).encode()

    server = fast_display_server
    monkeypatch.setattr(subprocess, "check_output", tmux_output)
    monkeypatch.setattr(server, "_terminal_history_policies", lambda: ("native", "local", policy))
    monkeypatch.setattr(tmux_ctl, "descendant_pids", lambda _pid: ())
    pyte = server._extended_pyte(__import__("pyte"))
    if writer and not tmux_ctl.proc_fs_available():
        pytest.skip("requires Linux procfs")
    with other_database.open("rb+") if writer else nullcontext():
        snapshots = server.capture_history_batch(pyte, "$4", 7, 100).snapshots
    snapshot, = snapshots
    assert snapshot.transcript_backed is saved
    assert any(b"Early reply" in line for line in snapshot.lines) is saved
    assert not any(b"Workspace Path:" in line for line in snapshot.lines)
    if policy == "native":
        assert snapshot.mouse_forwardable
        assert not any(snapshot.lines)
    else:
        assert anchor.encode() in snapshot.lines[-2]
        assert sum(anchor.encode() in line for line in snapshot.lines) == 1
    if history_size:
        assert b"older live row" in snapshot.lines[0]
        decoded = pyte.Screen(60, 1)
        pyte.ByteStream(decoded).feed(snapshot.lines[0])
        assert decoded.buffer[0][0].fg == "1f59d3"
