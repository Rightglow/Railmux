import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, nullcontext
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from railmux import (
    cursor_delete, cursor_index, fast_display_server, orphan_marker, session_lease, tmux_ctl,
    tmux_server,
)
from railmux.config import load_config
from railmux.modes import CODEX_MODE, CURSOR_MODE, DEFAULT_MODE_REGISTRY, DEVIN_MODE
from railmux.provider_adapter import adapter_for
from railmux.restart_state import OuterTmuxIdentity
from railmux.ui.app import App, _Running
from railmux.ui.running_pane import RunningSessionsPane
from railmux.ui.sessions_pane import SessionsPane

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


def test_workspace_revalidated_after_database_replacement(tmp_path):
    root = tmp_path / "cursor"
    db = make_chat(root, tmp_path, CHAT)
    index = cursor_index.CursorIndex(root)
    assert CHAT in index.scan()
    other = make_chat(tmp_path / "replacement", tmp_path / "other", CHAT)
    other.replace(db)
    assert CHAT not in index.scan()
    assert db.exists()


def test_cursor_internal_notifications_do_not_restart_finished_turn(delete_app):
    app, _ = delete_app
    index = app._cursor_index
    path = index.snapshot[CHAT].jsonl_path
    with path.open("a") as stream:
        for text in ("<timestamp>time</timestamp>", "<system_notification>updated"):
            stream.write(json.dumps({
                "role": "user", "message": {"content": [{"type": "text", "text": text}]},
            }) + "\n")
    row = index.scan()[CHAT]
    assert (row.last_user_message, row.message_count, row.status) == ("Prompt", 2, "idle")
    assert cursor_index.message_text({
        "role": "user", "message": {"content": [{"type": "text", "text":
            "<timestamp>time</timestamp><user_query>Actual query</user_query>"}]},
    }) == ("user", "Actual query")


@pytest.fixture
def delete_app(tmp_path, monkeypatch):
    if not tmux_ctl.proc_fs_available():
        pytest.skip("Cursor deletion requires Linux procfs")
    # Exercise real descriptor checks without depending on unrelated host processes.
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / str(os.getpid())).symlink_to("/proc/self")
    monkeypatch.setattr(cursor_delete, "_PROC", proc)
    root = tmp_path / ".cursor"
    monkeypatch.setattr(cursor_index, "home", lambda: root)
    db = make_chat(root, tmp_path, CHAT)
    db.with_name("prompt_history.json").write_text('["a saved CLI prompt"]')
    make_chat(root, tmp_path, OTHER, transcript=False)
    path, = root.glob("projects/*/agent-transcripts/*/*.jsonl")
    with path.open("a") as target:
        target.write(json.dumps({
            "role": "assistant", "message": {"content": [{"type": "text", "text": "Reply"}]},
        }) + "\n")
    app = App.__new__(App)
    app._cursor_index = cursor_index.CursorIndex(root)
    app._cursor_index.snapshot = app._cursor_index.scan()
    app._running = {}
    app._delete_lock = threading.Lock()
    app._delete_thread = None
    app._session_cache = MagicMock()
    app._sidebar = MagicMock(focus_position=1)
    app._sessions_pane = MagicMock()
    app._favorites = MagicMock()
    app._railmux_pane_id = None
    app._currently_focused_session_meta = lambda: app._cursor_index.snapshot[CHAT]
    app._set_status = MagicMock()
    app._close_modal = MagicMock()
    app._show_overlay = MagicMock()
    app._show_delete_confirm = MagicMock()
    app._redraw_focus_state_now = MagicMock()
    return app, db


def test_delete_cursor_confirmed_local_store_only(delete_app, monkeypatch):
    app, db = delete_app
    index = app._cursor_index
    snapshot = index.snapshot
    transcript = snapshot[CHAT].jsonl_path
    original = transcript.read_bytes()
    app._on_delete_session()
    modal = app._show_delete_confirm.call_args.args[0]
    assert "local Cursor" in modal._action
    assert "transcripts" in modal._detail and "cloud" in modal._detail
    modal.keypress((48, 14), "esc")
    assert not app._delete_pending() and db.is_file()

    app._open_session_context_menu(snapshot[CHAT])
    menu = app._show_overlay.call_args.args[0]
    assert b"Delete" in b"".join(menu.render((36, 16)).text)
    menu.keypress((36, 16), "end")
    menu.keypress((36, 16), "enter")
    assert app._show_delete_confirm.call_count == 2
    app._show_delete_confirm.call_args.args[0].keypress((48, 14), "y")
    app._delete_thread.join(timeout=3)
    assert not db.parent.exists()
    assert transcript.read_bytes() == original
    assert set(index.scan()) == {OTHER}
    assert index.snapshot is snapshot

    # Complete a stale, in-flight scan just after the UI publishes the delete.
    def stale_scan():
        assert app._consume_delete_result()
        return snapshot

    monkeypatch.setattr(index, "scan", stale_scan)
    index._refresh()
    assert set(index.snapshot) == {OTHER}
    assert "Deleted local Cursor" in app._set_status.call_args.args[0]
    app._session_cache.invalidate.assert_called_once()


def test_cursor_delete_metadata_only_wal_store(delete_app):
    app, db = delete_app
    other = db.parent.parent / OTHER / "store.db"
    with closing(sqlite3.connect(other)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    index = cursor_index.CursorIndex(app._cursor_index.root)
    app._cursor_index = index
    index.snapshot = index.scan()
    app._do_context_delete(index.snapshot[OTHER])
    app._show_delete_confirm.call_args.args[0].keypress((48, 14), "enter")
    app._delete_thread.join(timeout=3)
    assert app._consume_delete_result()
    assert not other.parent.exists() and db.is_file(), app._set_status.call_args
    assert set(index.snapshot) == {CHAT}


@pytest.mark.parametrize("key", [CHAT, cursor_index.placeholder_key(CHAT), "__new__-unbound"])
def test_cursor_started_during_confirmation_never_kills_or_deletes(delete_app, key):
    app, db = delete_app
    app._on_delete_session()
    row = app._cursor_index.snapshot[CHAT]
    running = _Running(key, "cu-chat", "Test", row.project, session_type="cursor")
    app._running[key] = running
    app._kill_tmux_session = MagicMock()
    app._show_delete_confirm.call_args.args[0].keypress((48, 14), "enter")
    assert "Stop" in app._set_status.call_args.args[0]
    assert not app._delete_pending() and db.is_file()
    app._kill_tmux_session.assert_not_called()
    # A separate Kill action remains stop-only.
    app._sidebar.focus_position = 2
    app._running_pane = RunningSessionsPane(MagicMock())
    app._running_pane.set_running([app._running_entry(running, CURSOR_MODE)])
    app._on_kill_session()
    app._kill_tmux_session.assert_called_once_with(running.tmux_name, running.label, None)
    assert not app._delete_pending() and db.is_file()


@pytest.fixture
def live_cursor(delete_app, monkeypatch):
    app, db = delete_app
    row = app._cursor_index.snapshot[CHAT]
    marker = orphan_marker.Marker(
        "cursor", "__new__-1", "cu-test", "$4", "%8",
        OuterTmuxIdentity("a" * 64, 4, "%1", "$1", "@1"),
        row.project.real_path, time.time(), "b" * 32, "resolved", CHAT,
    )
    pane = tmux_ctl.PaneIdentity("%8", 12345, "cu-test", "$4", "@2", False, 80, 24)
    topology = tmux_ctl.SessionTopology("cu-test", "$4", 0, ("@2",), (pane,))
    monkeypatch.setattr(tmux_ctl, "pane_identity", lambda _: pane)
    monkeypatch.setattr(tmux_ctl, "session_topology", lambda _: topology)
    monkeypatch.setattr(tmux_ctl, "show_session_user_option", lambda *_: orphan_marker.encode(marker))
    monkeypatch.setattr(tmux_ctl, "session_process_ids", lambda _: (pane.pane_pid,))
    monkeypatch.setattr(tmux_ctl, "descendant_pids", lambda _: ())
    monkeypatch.setattr(cursor_index, "open_chat_ids", lambda *_: {CHAT})
    monkeypatch.setattr(tmux_ctl, "kill_session_identity", MagicMock(return_value=True))
    monkeypatch.setattr(tmux_ctl, "exact_pane_alive", lambda _: False)
    monkeypatch.setattr(tmux_ctl, "wait_for_processes_exit", MagicMock(return_value=True))
    app._return_agent_before_kill = MagicMock(return_value=True)
    app._renames = MagicMock()
    app._renames.get.return_value = None
    running = _Running(CHAT, marker.tmux_name, "Demo", row.project, session_type="cursor", orphan=marker)
    app._running[CHAT] = running
    app._running_pane = RunningSessionsPane(MagicMock(), app._on_running_context_menu)
    app._running_pane.set_running([app._running_entry(running, CURSOR_MODE)])
    return app, db, pane


@pytest.mark.parametrize("entry", ["sessions", "running", "menu", "mouse"])
def test_cursor_delete_stops_exact_pane_and_keeps_transcript(live_cursor, entry):
    app, db, pane = live_cursor
    index = app._cursor_index
    row = index.snapshot[CHAT]
    index.snapshot[CHAT] = replace(row, status="busy")
    transcript = row.jsonl_path.read_bytes()
    if entry in ("menu", "mouse"):
        if entry == "mouse":
            pane_size = (48, 6)
            running = app._running_pane
            y = next(i for i, line in enumerate(running.render(pane_size).text) if b"Demo" in line)
            running.mouse_event(pane_size, "mouse press", 3, 5, y, True)
        else:
            app._on_running_context_menu(app._running_entry(app._running[CHAT], CURSOR_MODE))
        menu = app._show_overlay.call_args.args[0]
        size = tuple(app._show_overlay.call_args.kwargs[k] for k in ("width", "height"))
        labels = menu.render(size).text
        assert any(b"Kill" in line for line in labels)
        if entry == "mouse":
            y = next(i for i, line in enumerate(labels) if b"Delete" in line)
            menu.mouse_event(size, "mouse press", 1, 4, y, True)
        else:
            menu.keypress(size, "end")
            menu.keypress(size, "enter")
    else:
        app._sidebar.focus_position = 1 if entry == "sessions" else 2
        app._on_delete_session()
    modal = app._show_delete_confirm.call_args.args[0]
    assert "Stop" in modal._action and "prompt history" in modal._detail
    tmux_ctl.kill_session_identity.assert_not_called()
    modal.keypress((48, 14), "y")
    app._delete_thread.join(3)
    assert app._consume_delete_result()
    tmux_ctl.kill_session_identity.assert_called_once_with(pane)
    tmux_ctl.wait_for_processes_exit.assert_called_once()
    assert not db.parent.exists() and row.jsonl_path.read_bytes() == transcript
    assert CHAT not in app._running and set(index.snapshot) == {OTHER}
    assert session_lease.active_owner(index.root, "cursor", [CHAT]) is None


@pytest.mark.parametrize("change", [
    "cancel", "marker", "unbound", "writer", "unverified", "store", "foreign-lease", "timeout", "reopened",
])
def test_cursor_live_delete_preserves_history_on_uncertainty(live_cursor, monkeypatch, change):
    app, db, pane = live_cursor
    running = app._running[CHAT]
    app._on_delete_session()
    modal = app._show_delete_confirm.call_args.args[0]
    if change == "marker":
        running.orphan = replace(running.orphan, creation_token="c" * 32)
    elif change == "unbound":
        running.orphan = None
    elif change == "writer":
        monkeypatch.setattr(cursor_index, "open_chat_ids", lambda *_: {OTHER})
    elif change == "unverified":
        monkeypatch.setattr(cursor_index, "open_chat_ids", lambda *_: set())
    elif change == "store":
        db.with_name("prompt_history.json").write_text('["changed"]')
    elif change == "timeout":
        tmux_ctl.wait_for_processes_exit.return_value = False
    elif change == "reopened":
        def reopen(*args, **kwargs):
            db.with_name("prompt_history.json").write_text('["new message"]')
            return True
        tmux_ctl.wait_for_processes_exit.side_effect = reopen
    with (closing(session_lease.acquire(app._cursor_index.root, "cursor", [CHAT]))
          if change == "foreign-lease" else nullcontext()):
        modal.keypress((48, 14), "esc" if change == "cancel" else "y")
        if app._delete_thread is not None:
            app._delete_thread.join(3)
            assert app._consume_delete_result()
    if change in ("timeout", "reopened"):
        tmux_ctl.kill_session_identity.assert_called_once_with(pane)
    else:
        tmux_ctl.kill_session_identity.assert_not_called()
    assert db.exists() and CHAT in app._cursor_index.snapshot


@pytest.mark.skipif(os.getenv("RAILMUX_RUN_TMUX_INTEGRATION") != "1", reason="requires private tmux")
def test_live_cursor_delete_waits_for_real_writer_and_lease(delete_app, monkeypatch):
    app, db = delete_app
    row = app._cursor_index.snapshot[CHAT]
    root = app._cursor_index.root
    with tempfile.TemporaryDirectory() as private:
        socket = private + "/tmux"
        monkeypatch.setenv("TMUX", socket + ",0,0")
        monkeypatch.delenv("TMUX_PANE", raising=False)
        base = ["tmux", "-S", socket]
        worker = (
            "import subprocess, sys; f=open(sys.argv[1], 'rb+'); "
            "subprocess.check_call(['tmux', 'wait-for', '-S', 'ready']); input()"
        )
        name = "cu-fixture"
        pane_id = subprocess.check_output([
            *base, "-f", "/dev/null", "new-session", "-dP", "-F", "#{pane_id}", "-s", name,
            "exec " + shlex.join([sys.executable, "-c", worker, str(db)]),
        ], text=True).strip()
        try:
            subprocess.run([*base, "wait-for", "ready"], check=True, timeout=5)
            pane = tmux_ctl.pane_identity(pane_id)
            assert pane is not None and pane.session_name == name
            marker = orphan_marker.Marker(
                "cursor", "__new__-1", name, pane.session_id, pane_id,
                OuterTmuxIdentity("a" * 64, 4, "%1", "$1", "@1"),
                row.project.real_path, time.time(), "b" * 32, "resolved", CHAT,
            )
            assert tmux_ctl.set_session_user_option(
                pane.session_id, orphan_marker.OPTION_NAME, orphan_marker.encode(marker))
            claim = session_lease.acquire(root, "cursor", [CHAT])
            assert session_lease.start_holder(claim, pane_id=pane_id, pane_pid=pane.pane_pid)
            app._running[CHAT] = _Running(
                CHAT, name, "Demo", row.project, session_type="cursor", orphan=marker)
            app._return_agent_before_kill = MagicMock(return_value=True)
            app._on_delete_session()
            app._show_delete_confirm.call_args.args[0].keypress((48, 14), "enter")
            app._delete_thread.join(15)
            assert app._consume_delete_result()
            assert not db.parent.exists(), app._set_status.call_args
            assert row.jsonl_path.is_file() and not tmux_ctl.exact_pane_alive(pane)
            assert session_lease.active_owner(root, "cursor", [CHAT]) is None
        finally:
            subprocess.run([*base, "kill-server"], capture_output=True)


def test_cursor_lease_and_external_writer_veto_delete(delete_app):
    app, db = delete_app
    index = app._cursor_index
    row = index.snapshot[CHAT]
    with closing(session_lease.acquire(index.root, "cursor", [CHAT])):
        app._do_delete_session(row)
        assert not app._delete_pending() and db.is_file()
        assert "Delete refused" in app._set_status.call_args.args[0]
    with db.open("rb+"):
        app._do_delete_session(row)
        app._delete_thread.join(timeout=3)
        assert app._consume_delete_result()
    assert "chat is open" in app._set_status.call_args.args[0]
    assert db.is_file() and CHAT in index.snapshot
    assert session_lease.active_owner(index.root, "cursor", [CHAT]) is None


@pytest.mark.parametrize("change", [
    "duplicate", "replacement", "linked", "extra", "no-proc", "transcript", "lock", "prompt",
])
def test_cursor_delete_fails_closed_on_uncertain_store(delete_app, tmp_path, monkeypatch, change):
    app, db = delete_app
    index = app._cursor_index
    app._on_delete_session()
    if change == "duplicate":
        make_chat(index.root, tmp_path / "other", CHAT, transcript=False)
    elif change == "replacement":
        db.rename(tmp_path / "old")
        db.write_bytes((tmp_path / "old").read_bytes())
    elif change == "linked":
        db.parent.rename(tmp_path / "foreign")
        db.parent.symlink_to(tmp_path / "foreign")
    elif change == "extra":
        (db.parent / "unrelated").write_text("keep")
    elif change == "transcript":
        index.snapshot[CHAT].jsonl_path.write_text("changed\n")
    elif change == "prompt":
        db.with_name("prompt_history.json").write_text('["newer prompt"]')
    elif change == "lock":
        monkeypatch.setattr(cursor_delete.fcntl, "lockf", MagicMock(side_effect=BlockingIOError))
    elif change == "no-proc":
        cursor_delete._PROC.rename(tmp_path / "missing")
    app._show_delete_confirm.call_args.args[0].keypress((48, 14), "y")
    app._delete_thread.join(timeout=3)
    assert app._consume_delete_result()
    assert app._set_status.call_args.args[1] == "error"
    assert db.is_file() and db.with_name("meta.json").is_file()
    assert CHAT in index.snapshot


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
    monkeypatch.setattr(cursor_index, "create_chat", lambda _binary, _cwd: CHAT)
    assert adapter.build_new(app, resolved, tmp_path) == (
        [str(binary), "--resume", CHAT], None)
    assert app._prepare_new_session(CURSOR_MODE, tmp_path) == (
        cursor_index.placeholder_key(CHAT), [str(binary), "--resume", CHAT], None)
    assert cursor_index.command(resolved, CHAT) == [str(binary), "--resume", CHAT]
    with pytest.raises(ValueError):
        cursor_index.command(resolved, "--force")
    generic.unlink()
    binary.unlink()
    generic.touch(mode=0o700)
    assert cursor_index.resolve_command("agent") == ""


@pytest.mark.skipif(not tmux_ctl.proc_fs_available(), reason="requires the Linux launch path")
def test_create_chat_accepts_id_from_cli_that_stays_open(tmp_path):
    binary = tmp_path / "cursor-agent"
    binary.write_text(f"#!/bin/sh\nprintf '%s\\n' {CHAT}\nexec sleep 30\n")
    binary.chmod(0o700)
    assert cursor_index.create_chat(str(binary), tmp_path) == CHAT


@pytest.mark.skipif(not tmux_ctl.proc_fs_available(), reason="requires Linux procfs")
@pytest.mark.parametrize("allocated", [False, True])
def test_new_pane_promotion_uses_exact_identity(tmp_path, monkeypatch, allocated):
    root = tmp_path / ".cursor"
    cwd = tmp_path / "workspace"
    database = make_chat(root, cwd, CHAT)
    competing_database = make_chat(root, cwd, OTHER)
    transcript, = root.glob(f"projects/*/agent-transcripts/{CHAT}/{CHAT}.jsonl")
    with transcript.open("a") as target:
        target.write(json.dumps({
            "role": "assistant",
            "message": {"content": [{"type": "text", "text": "Saved reply"}]},
        }) + "\n")
    index = cursor_index.CursorIndex(root)
    index.snapshot = index.scan()
    monkeypatch.setattr(cursor_index, "home", lambda: root)
    project = index.projects()[0]
    key = cursor_index.placeholder_key(CHAT) if allocated else "__new__-123456-1"
    name = "cu-" + key.replace("_", "-")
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
    app._active_mode_key = "cursor"
    app._favorites = MagicMock()
    app._favorites.get_ids.return_value = set()
    app._with_remote_leases = lambda sessions: sessions
    app._sessions_pane = SessionsPane(on_select=lambda _session: None, provider_label="Cursor")

    def session_attributes():
        sessions = app._pane_sessions(project, refresh=False)
        app._show_mode_sessions(project, sessions)
        return {
            row.session.session_id: {
                attr for attr, _, _ in next(row.render((60,), focus=False).content())
            }
            for row in app._sessions_pane._walker
        }

    assert "live" not in session_attributes()[CHAT]
    app._exact_running_pane = lambda _r: tmux_ctl.PaneIdentity(
        "%8", os.getpid(), name, "$4", "@4", False, 80, 24,
    )
    monkeypatch.setattr(tmux_ctl, "descendant_pids", lambda _pid: ())
    app._write_orphan_marker = MagicMock(return_value=True)
    app._stamp_running = MagicMock()
    app._record_session_lease_result = MagicMock()
    app._ensure_running_session_lease = MagicMock(return_value=True)

    if allocated:
        # A concurrent chat in the same workspace cannot replace the ID
        # allocated for this pane, even when procfs denies descriptor access.
        with competing_database.open("rb+"):
            app._resolve_placeholders([project])
        assert tuple(app._running) == (key,)
        with monkeypatch.context() as tools:
            tools.setattr(tmux_ctl, "descendant_pids", lambda _pid: (os.getpid(),))
            tools.setattr(app, "_exact_running_pane", lambda _r: tmux_ctl.PaneIdentity(
                "%8", 0, name, "$4", "@4", False, 80, 24))
            with competing_database.open("rb+"):
                app._resolve_placeholders([project])
        assert tuple(app._running) == (key,)
        app._write_orphan_marker.assert_not_called()
        app._resolve_placeholders([project])
    else:
        # On reconnect the real pane may have swapped into the outer window.
        # Titles distinguish old launches but cannot establish chat identity.
        server = tmux_ctl.ServerSnapshot(
            frozenset({name, "railmux"}), frozenset({"%8", "%9"}),
            pane_titles=(("railmux", "%8", "Test chat"), (name, "%9", "Other chat")),
        )
        app._resolve_placeholders([project], server)
        assert tuple(app._running) == (key,)
        assert running.label == "workspace/? Test chat"
        assert "live" not in session_attributes()[CHAT]
        app._write_orphan_marker.assert_not_called()
        app._ensure_running_session_lease.assert_not_called()

        with database.open("rb"):
            app._resolve_placeholders([project])
        assert tuple(app._running) == (key,)
        with database.open("rb+"), competing_database.open("rb+"):
            app._resolve_placeholders([project])
        assert tuple(app._running) == (key,)

        # A read-only SQLite scan may write the WAL index. A tool launched by
        # this agent can even hold a writable chat store of its own.
        with database.with_name("store.db-shm").open("wb+"):
            app._resolve_placeholders([project])
        assert tuple(app._running) == (key,)
        with monkeypatch.context() as tools:
            tools.setattr(tmux_ctl, "descendant_pids", lambda _pid: (os.getpid(),))
            tools.setattr(app, "_exact_running_pane", lambda _r: tmux_ctl.PaneIdentity(
                "%8", 0, name, "$4", "@4", False, 80, 24))
            with database.open("rb+"):
                app._resolve_placeholders([project])
        assert tuple(app._running) == (key,)

        with database.open("rb+"):
            app._resolve_placeholders([project])
    assert tuple(app._running) == (CHAT,)
    assert app._running[CHAT].orphan == marker.resolved(CHAT)
    assert app._running[CHAT].label == "workspace/Test chat"
    assert not app._running[CHAT].is_placeholder
    attributes = session_attributes()
    assert {"live", "status_idle"} <= attributes[CHAT]
    assert "live" not in attributes[OTHER]
    app._ensure_running_session_lease.assert_called_once()
    app._running_action_valid = MagicMock(return_value=True)
    app._running_pane = MagicMock()
    app._railmux_pane_id = None
    app._open_session_context_menu = MagicMock()
    app._on_running_context_menu(app._running_entry(app._running[CHAT], CURSOR_MODE))
    app._open_session_context_menu.assert_called_once_with(index.snapshot[CHAT])


def test_running_all_aligns_titles_with_full_provider_names():
    running = _Running("session-id", "session", "workspace/Title")
    labels = [App._running_entry(running, mode, show_agent=True).label
              for mode in (CODEX_MODE, DEVIN_MODE, CURSOR_MODE)]

    assert labels == ["[Codex]  workspace/Title",
                      "[Devin]  workspace/Title",
                      "[Cursor] workspace/Title"]
    assert App._running_entry(running, CURSOR_MODE).label == "workspace/Title"


def test_cursor_panes_share_live_working_status_and_unread_transition(tmp_path, monkeypatch):
    root = tmp_path / ".cursor"
    cwd = tmp_path / "workspace"
    make_chat(root, cwd, CHAT)
    transcript, = root.glob(f"projects/*/agent-transcripts/{CHAT}/{CHAT}.jsonl")
    with transcript.open("a") as target:
        target.write(json.dumps({
            "role": "assistant", "message": {"content": [{"type": "text", "text": "Saved reply"}]},
        }) + "\n")
    index = cursor_index.CursorIndex(root)
    index.snapshot = index.scan()
    meta = index.snapshot[CHAT]
    assert meta.status == "idle"
    tmux_name = "cu-new---123456-1"
    marker = orphan_marker.Marker(
        "cursor", "__new__-123456-1", tmux_name, "$4", "%8",
        OuterTmuxIdentity("a" * 64, 4, "%1", "$1", "@1"),
        cwd, time.time(), "b" * 32, "resolved", CHAT,
    )
    running = _Running(CHAT, tmux_name, "workspace/Test chat", meta.project,
                       session_type="cursor", orphan=marker)
    output = [" ⠠⠜ Working", "Previous output", "More output", "Saved reply", ""]
    footer = ["  → Add a follow-up", "", "", "  Test model", "  /work/project"]
    capture = MagicMock(return_value=output + [" ⠀⠞ Working  1.15k tokens", ""] + footer)
    monkeypatch.setattr(tmux_ctl, "capture_pane_visible", capture)
    app = App.__new__(App)
    app._running = {CHAT: running}
    app._cursor_index = index
    app._active_mode_key = "cursor"
    app._renames = MagicMock()
    app._renames.get.return_value = None
    app._with_remote_leases = lambda sessions: sessions
    app._ensure_running_session_lease = MagicMock(return_value=True)
    app._record_session_lease_result = MagicMock()
    app._last_live_status = {}
    app._unread_finished = set()
    for method in ("_maybe_resort_running", "_render_running_pane", "_sidebar_is_hidden",
                   "_apply_tmux_bar", "_sync_pane_headers"):
        monkeypatch.setattr(app, method, MagicMock())

    def check(expected):
        app._update_running_pane()
        sessions = app._pane_sessions(meta.project, refresh=False)
        assert [session.status for session in sessions] == [expected]
        assert app._running_entry(running, CURSOR_MODE).status == expected

    check("busy")
    capture.assert_called_once_with(marker.tmux_pane_id)
    capture.return_value = output + footer  # old Working text is not live activity
    app._cursor_status_probe_cache.clear()
    check("done")
    app._mark_running_seen(tmux_name)
    check("idle")
    assert capture.call_count == 2


def test_cursor_live_probe_does_not_bind_or_unblock_placeholders(monkeypatch):
    app = App.__new__(App)
    running = _Running("__new__-1", "cu-new", "New", session_type="cursor")
    capture = MagicMock(return_value=[" ⠠⠜ Working", "  → draft", "  Model", "  /work"])
    monkeypatch.setattr(tmux_ctl, "capture_pane_visible", capture)
    app._update_unindexed_status(running, "cursor", None)
    assert running.status == "busy" and running.logical_session_id is None
    running.status = "blocked"
    app._update_unindexed_status(running, "cursor", None)
    assert running.status == "blocked"
    assert cursor_index.live_pane_status([" ⠠⠜ Working", "  → draft"]) is None
    assert cursor_index.live_pane_status(["Working", "  → draft", "  Model", "  /work"]) is None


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
