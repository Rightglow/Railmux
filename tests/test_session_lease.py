from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from railmux import session_lease, tmux_ctl
from railmux.models import Project, SessionMeta
from railmux.ui import app as app_mod
from railmux.ui.app import App, _Running
from railmux.ui.running_pane import RunningEntry, _RunningRow
from railmux.ui.workspace import AgentWorkspace


def test_locked_lease_reports_owner_and_refuses_second_claim(tmp_path) -> None:
    first = session_lease.acquire(tmp_path, "claude", ("session-a",))
    try:
        owner = session_lease.active_owner(
            tmp_path, "claude", ("session-a",))
        assert owner is not None
        assert owner.provider == "claude"
        assert owner.session_id == "session-a"
        with pytest.raises(session_lease.LeaseConflict):
            session_lease.acquire(tmp_path, "claude", ("session-a",))
    finally:
        first.close()


def test_claim_flushes_owner_record_before_return(monkeypatch, tmp_path) -> None:
    fsync = MagicMock()
    monkeypatch.setattr(session_lease.os, "fsync", fsync)

    claim = session_lease.acquire(tmp_path, "claude", ("session-a",))
    try:
        fsync.assert_called_once_with(claim.files[0][2])
    finally:
        claim.close()


def test_unlocked_stale_record_is_not_an_active_lease(tmp_path) -> None:
    claim = session_lease.acquire(tmp_path, "codex", ("rollout-a",))
    path = claim.files[0][1]
    claim.close()

    assert path.exists()
    assert session_lease.active_owner(
        tmp_path, "codex", ("rollout-a",)) is None


def test_mode_masking_filesystem_can_still_host_a_safe_lease(
    monkeypatch, tmp_path,
) -> None:
    directory = tmp_path / session_lease.LEASE_DIRECTORY
    directory.mkdir(mode=0o700)
    directory.chmod(0o777)
    monkeypatch.setattr(session_lease.Path, "chmod", lambda *_args: None)

    claim = session_lease.acquire(tmp_path, "claude", ("session-a",))
    try:
        assert session_lease.active_owner(
            tmp_path, "claude", ("session-a",)) is not None
    finally:
        claim.close()
    assert directory.stat().st_mode & 0o077


def test_lease_directory_symlink_is_rejected(tmp_path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / session_lease.LEASE_DIRECTORY).symlink_to(
        target, target_is_directory=True)

    with pytest.raises(session_lease.LeaseError, match="unsafe"):
        session_lease.acquire(tmp_path, "claude", ("session-a",))


def _fake_ps(monkeypatch, comm: str, ppid: str = "100") -> MagicMock:
    monkeypatch.setattr(
        session_lease.Path, "read_text",
        MagicMock(side_effect=OSError("no procfs")),
    )

    def ps(argv, **_kwargs):
        field = argv[4]
        value = {"comm=": comm, "ppid=": ppid}[field]
        return f"Tue Aug  4 12:00:00 2026 {value}"

    check = MagicMock(side_effect=ps)
    monkeypatch.setattr(session_lease.subprocess, "check_output", check)
    return check


def test_fallback_process_token_survives_launcher_execve(monkeypatch) -> None:
    # Codex's npm launcher execve()s Node into the native binary: same pid,
    # start time and parent, different command name.
    _fake_ps(monkeypatch, "node")
    token = session_lease.process_start_token(42)
    _fake_ps(monkeypatch, "codex")

    assert token is not None
    assert session_lease._process_matches(42, token)
    _fake_ps(monkeypatch, "codex", ppid="101")
    assert not session_lease._process_matches(42, token)


def test_fallback_process_token_accepts_legacy_command_token(
    monkeypatch,
) -> None:
    _fake_ps(monkeypatch, "claude")
    legacy = session_lease._ps_token(42, "ps", "comm")

    assert legacy is not None and legacy.startswith("ps:")
    assert session_lease._process_matches(42, legacy)
    _fake_ps(monkeypatch, "other")
    assert not session_lease._process_matches(42, legacy)


def test_active_owner_lock_service_error_fails_closed(
    monkeypatch, tmp_path,
) -> None:
    claim = session_lease.acquire(tmp_path, "claude", ("session-a",))
    claim.close()

    def unavailable(*_args):
        raise OSError("locking disabled")

    monkeypatch.setattr(session_lease.fcntl, "flock", unavailable)
    with pytest.raises(session_lease.LeaseError, match="locking is unavailable"):
        session_lease.active_owner(tmp_path, "claude", ("session-a",))


def test_acquire_retries_a_transient_probe_collision(monkeypatch, tmp_path) -> None:
    owner = session_lease.LeaseOwner(
        "claude", "session-a", "remote", "probe")
    claim = MagicMock()
    attempts = iter((session_lease.LeaseConflict(owner), claim))

    def acquire_once(*_args):
        result = next(attempts)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(session_lease, "_acquire_once", acquire_once)
    monkeypatch.setattr(session_lease.time, "sleep", lambda _seconds: None)

    assert session_lease.acquire(
        tmp_path, "claude", ("session-a",)) is claim


def test_codex_alias_claim_is_all_or_nothing(tmp_path) -> None:
    parent = session_lease.acquire(tmp_path, "codex", ("parent",))
    try:
        with pytest.raises(session_lease.LeaseConflict):
            session_lease.acquire(
                tmp_path, "codex", ("child", "parent"))
        assert session_lease.active_owner(
            tmp_path, "codex", ("child",)) is None
    finally:
        parent.close()


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires procfs")
def test_holder_keeps_lease_after_parent_detaches(tmp_path) -> None:
    pane = subprocess.Popen(["sleep", "30"])
    claim = session_lease.acquire(tmp_path, "claude", ("session-a",))
    try:
        assert session_lease.start_holder(
            claim, pane_id="%9", pane_pid=pane.pid)
        owner = session_lease.active_owner(
            tmp_path, "claude", ("session-a",))
        assert owner is not None
        assert owner.pane_id == "%9"
        assert owner.pane_pid == pane.pid
        assert session_lease.owner_matches_pane(owner, "%9", pane.pid)
    finally:
        pane.terminate()
        pane.wait(timeout=3)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if session_lease.active_owner(
                tmp_path, "claude", ("session-a",)) is None:
            break
        time.sleep(0.05)
    assert session_lease.active_owner(
        tmp_path, "claude", ("session-a",)) is None


def test_hold_cli_rejects_missing_inherited_lease_fd() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "railmux.session_lease",
            "hold",
            "--provider",
            "claude",
            "--instance",
            "test",
            "--pane-id",
            "%1",
            "--pane-pid",
            str(os.getpid()),
            "--process-start",
            session_lease.process_start_token(os.getpid()) or "missing",
            "--lease",
            "session-a:999999",
        ],
        capture_output=True,
        check=False,
        timeout=3,
    )

    assert result.returncode != 0
    assert result.stdout == b""


def test_start_holder_rejects_a_changed_supplied_process_birth(
    monkeypatch,
) -> None:
    claim = MagicMock()
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: "new-birth")
    popen = MagicMock()
    monkeypatch.setattr(session_lease.subprocess, "Popen", popen)

    assert not session_lease.start_holder(
        claim, pane_id="%9", pane_pid=42, process_start="old-birth")

    claim.close.assert_called_once_with()
    popen.assert_not_called()


def test_start_holder_requires_lock_verification_after_parent_detaches(
    monkeypatch,
) -> None:
    claim = MagicMock(
        root=Path("/provider"),
        provider="claude",
        instance="instance-a",
        files=(("session-a", Path("/lease"), 9),),
    )
    stream = MagicMock()
    stream.readline.return_value = b"ready\n"
    process = MagicMock(stdout=stream)
    process.wait.return_value = 0
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: "birth-42")
    monkeypatch.setattr(
        session_lease.subprocess, "Popen", MagicMock(return_value=process))
    selector = MagicMock()
    selector.select.return_value = [(stream, object())]
    monkeypatch.setattr(
        session_lease.selectors, "DefaultSelector",
        MagicMock(return_value=selector),
    )
    monkeypatch.setattr(session_lease, "active_owner", lambda *_args: None)

    result = session_lease.start_holder(
        claim, pane_id="%9", pane_pid=42, process_start="birth-42")

    assert not result
    assert result.category == "holder-lock-verification-failed"
    claim.detach.assert_called_once_with()
    claim.close.assert_not_called()
    process.terminate.assert_called_once_with()


def test_managed_windows_holder_uses_bounded_cold_start_window(monkeypatch) -> None:
    claim = MagicMock(
        root=Path("/provider"),
        provider="codex",
        instance="instance-a",
        files=(("session-a", Path("/lease"), 9),),
    )
    stream = MagicMock()
    process = MagicMock(stdout=stream)
    process.poll.return_value = None
    process.wait.return_value = 0
    monkeypatch.setenv("RAILMUX_WINDOWS_RUNTIME", "msys2")
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: "birth-42"
    )
    monkeypatch.setattr(
        session_lease.subprocess, "Popen", MagicMock(return_value=process)
    )
    selector = MagicMock()
    selector.select.return_value = []
    monkeypatch.setattr(
        session_lease.selectors,
        "DefaultSelector",
        MagicMock(return_value=selector),
    )

    result = session_lease.start_holder(
        claim, pane_id="%9", pane_pid=42, process_start="birth-42"
    )

    assert not result
    assert result.category == "holder-did-not-become-ready"
    selector.select.assert_called_once_with(
        session_lease._WINDOWS_READY_TIMEOUT_S
    )
    claim.close.assert_called_once_with()


def test_holder_reports_child_exit_before_ready(monkeypatch) -> None:
    claim = MagicMock(
        root=Path("/provider"),
        provider="codex",
        instance="instance-a",
        files=(("session-a", Path("/lease"), 9),),
    )
    stream = MagicMock()
    process = MagicMock(stdout=stream)
    process.poll.return_value = 2
    process.wait.return_value = 2
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: "birth-42"
    )
    monkeypatch.setattr(
        session_lease.subprocess, "Popen", MagicMock(return_value=process)
    )
    selector = MagicMock()
    selector.select.return_value = []
    monkeypatch.setattr(
        session_lease.selectors,
        "DefaultSelector",
        MagicMock(return_value=selector),
    )

    result = session_lease.start_holder(
        claim, pane_id="%9", pane_pid=42, process_start="birth-42"
    )

    assert not result
    assert result.category == "holder-process-exited-before-ready"
    claim.close.assert_called_once_with()


def test_app_waits_for_exact_new_pane_birth_before_transferring_lease(
    monkeypatch,
) -> None:
    app = App.__new__(App)
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, "cc-session-a", "$9", "@9", False, 80, 24)
    claim = MagicMock()
    tokens = iter((None, "birth-42"))
    monkeypatch.setattr(tmux_ctl, "pane_identity", lambda _pane: pane)
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: next(tokens))
    monkeypatch.setattr(app_mod.time, "sleep", lambda _seconds: None)
    transfer = MagicMock(return_value=True)
    monkeypatch.setattr(session_lease, "start_holder", transfer)

    assert app._start_session_lease_holder(claim, pane)
    transfer.assert_called_once_with(
        claim, pane_id="%9", pane_pid=42, process_start="birth-42")
    claim.close.assert_not_called()


def test_managed_windows_waits_for_stable_provider_birth(monkeypatch) -> None:
    app = App.__new__(App)
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, "cx-session-a", "$9", "@9", False, 80, 24
    )
    claim = MagicMock()
    clock = [0.0]
    monkeypatch.setattr(app_mod, "running_in_windows_wrapper", lambda: True)
    monkeypatch.setattr(tmux_ctl, "pane_identity", lambda _pane: pane)
    monkeypatch.setattr(app_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        app_mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(
        session_lease,
        "process_start_token",
        lambda _pid: "shell-birth" if clock[0] < 0.1 else "node-birth",
    )
    transfer = MagicMock(return_value=True)
    monkeypatch.setattr(session_lease, "start_holder", transfer)

    assert app._start_session_lease_holder(claim, pane)
    transfer.assert_called_once_with(
        claim, pane_id="%9", pane_pid=42, process_start="node-birth"
    )
    assert clock[0] >= app_mod._SESSION_LEASE_WINDOWS_IDENTITY_STABLE_S


def test_app_lease_wait_fails_closed_if_new_pane_identity_changes(
    monkeypatch,
) -> None:
    app = App.__new__(App)
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, "cc-session-a", "$9", "@9", False, 80, 24)
    replaced = tmux_ctl.PaneIdentity(
        "%9", 43, "cc-session-a", "$9", "@9", False, 80, 24)
    claim = MagicMock()
    monkeypatch.setattr(tmux_ctl, "pane_identity", lambda _pane: replaced)
    token = MagicMock()
    monkeypatch.setattr(session_lease, "process_start_token", token)
    transfer = MagicMock()
    monkeypatch.setattr(session_lease, "start_holder", transfer)

    assert not app._start_session_lease_holder(claim, pane)
    claim.close.assert_called_once_with()
    token.assert_not_called()
    transfer.assert_not_called()


def test_running_entry_reacquires_after_its_holder_lock_disappears(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project,
        session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl",
        title="Shared conversation",
        message_count=2,
        token_total=3,
        last_mtime=1.0,
        session_type="claude",
    )
    running = _Running(
        key="session-a",
        tmux_name="cc-session-a",
        label="tmp/Shared conversation",
        project=project,
        session_type="claude",
        lease_session_ids=frozenset({"session-a"}),
    )
    pane = tmux_ctl.PaneIdentity(
        pane_id="%9",
        pane_pid=os.getpid(),
        session_name=running.tmux_name,
        session_id="$9",
        window_id="@9",
        dead=False,
        width=80,
        height=24,
    )
    app = App.__new__(App)
    app._claude_home = tmp_path
    app._codex_real_pane_identity = MagicMock(return_value=pane)
    claim = MagicMock(session_ids=("session-a",))
    acquire = MagicMock(return_value=claim)
    monkeypatch.setattr(session_lease, "active_owner", lambda *_args: None)
    monkeypatch.setattr(session_lease, "acquire", acquire)
    start_holder = MagicMock(return_value=True)
    monkeypatch.setattr(session_lease, "start_holder", start_holder)
    token = "birth-local"
    monkeypatch.setattr(tmux_ctl, "pane_identity", lambda _pane: pane)
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: token)

    assert not app._ensure_running_session_lease(running, session)
    assert running.lease_session_ids == frozenset()

    assert running.lease_repair_thread is not None
    running.lease_repair_thread.join(timeout=1.0)

    owner = session_lease.LeaseOwner(
        "claude", "session-a", session_lease._bounded_host(), "local",
        pane_id=pane.pane_id, pane_pid=pane.pane_pid, process_start=token,
    )
    monkeypatch.setattr(
        session_lease, "active_owner", lambda *_args: owner)
    assert app._ensure_running_session_lease(running, session)

    acquire.assert_called_once_with(tmp_path, "claude", ["session-a"])
    start_holder.assert_called_once_with(
        claim, pane_id=pane.pane_id, pane_pid=pane.pane_pid,
        process_start=token)


def test_codex_repair_freezes_anchor_across_index_generation_change(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", Path(), 1, 1.0)
    session = SessionMeta(
        project=project,
        session_id="parent",
        jsonl_path=tmp_path / "parent.jsonl",
        title="Shared",
        message_count=1,
        token_total=1,
        last_mtime=1.0,
        session_type="codex",
    )
    running = _Running(
        key="parent",
        tmux_name="cx-parent",
        label="tmp/Shared",
        project=project,
        session_type="codex",
    )
    pane = tmux_ctl.PaneIdentity(
        "%9", os.getpid(), running.tmux_name, "$9", "@9", False, 80, 24
    )
    token = session_lease.process_start_token(pane.pane_pid)
    assert token is not None
    owner = session_lease.LeaseOwner(
        "codex",
        "parent",
        session_lease._bounded_host(),
        "local",
        pane_id=pane.pane_id,
        pane_pid=pane.pane_pid,
        process_start=token,
    )
    app = App.__new__(App)
    app._config = MagicMock()
    app._config.resolved_codex_home.return_value = tmp_path
    app._codex_real_pane_identity = MagicMock(return_value=pane)
    app._session_lease_ids = MagicMock(side_effect=(
        frozenset({"parent", "child"}),
        frozenset({"new-index-member"}),
    ))
    claim = MagicMock(session_ids=("child", "parent"))
    monkeypatch.setattr(session_lease, "active_owner", lambda *_args: None)
    monkeypatch.setattr(session_lease, "acquire", lambda *_args: claim)
    app._start_session_lease_holder = MagicMock(
        return_value=session_lease.HolderStartResult.success()
    )

    assert not app._ensure_running_session_lease(running, session)
    assert running.lease_anchor_ids == frozenset({"parent", "child"})
    assert running.lease_session_ids == frozenset()
    assert running.lease_repair_thread is not None
    running.lease_repair_thread.join(timeout=1.0)

    monkeypatch.setattr(session_lease, "active_owner", lambda *_args: owner)
    assert app._ensure_running_session_lease(running, session)
    assert running.lease_warning is None
    assert running.lease_session_ids == frozenset({"parent", "child"})


def test_running_lease_repair_failure_is_observed_without_fake_alias(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project, session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl", title="Shared",
        message_count=1, token_total=1, last_mtime=1.0,
        session_type="claude",
    )
    running = _Running(
        key="session-a", tmux_name="cc-session-a", label="tmp/Shared",
        project=project, session_type="claude",
    )
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, running.tmux_name, "$9", "@9", False, 80, 24)
    app = App.__new__(App)
    app._claude_home = tmp_path
    app._codex_real_pane_identity = MagicMock(return_value=pane)
    claim = MagicMock(session_ids=("session-a",))
    monkeypatch.setattr(session_lease, "active_owner", lambda *_args: None)
    monkeypatch.setattr(session_lease, "acquire", lambda *_args: claim)
    monkeypatch.setattr(
        app, "_start_session_lease_holder",
        MagicMock(return_value=session_lease.HolderStartResult.failure(
            "holder-did-not-become-ready")),
    )

    assert not app._ensure_running_session_lease(running, session)
    assert running.lease_session_ids == frozenset()
    assert running.lease_warning is None
    assert running.lease_repair_thread is not None
    running.lease_repair_thread.join(timeout=1.0)

    assert not app._ensure_running_session_lease(running, session)
    assert running.lease_session_ids == frozenset()
    assert running.lease_warning == "session lease holder did not become ready"


def test_running_lease_repair_exception_releases_reserving_claim(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project, session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl", title="Shared",
        message_count=1, token_total=1, last_mtime=1.0,
        session_type="claude",
    )
    running = _Running(
        key="session-a", tmux_name="cc-session-a", label="tmp/Shared",
        project=project, session_type="claude",
    )
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, running.tmux_name, "$9", "@9", False, 80, 24)
    app = App.__new__(App)
    app._claude_home = tmp_path
    app._codex_real_pane_identity = MagicMock(return_value=pane)
    claim = MagicMock(session_ids=("session-a",))
    monkeypatch.setattr(session_lease, "active_owner", lambda *_args: None)
    monkeypatch.setattr(session_lease, "acquire", lambda *_args: claim)
    monkeypatch.setattr(
        app, "_start_session_lease_holder",
        MagicMock(side_effect=RuntimeError("private provider detail")),
    )

    assert not app._ensure_running_session_lease(running, session)
    assert running.lease_repair_thread is not None
    running.lease_repair_thread.join(timeout=1.0)
    assert not app._ensure_running_session_lease(running, session)

    claim.close.assert_called_once_with()
    assert running.lease_warning == "session lease holder could not be started"
    assert "private provider detail" not in running.lease_warning


def test_running_lease_repair_catches_base_exception_and_closes_claim(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project, session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl", title="Shared",
        message_count=1, token_total=1, last_mtime=1.0,
        session_type="claude",
    )
    running = _Running(
        key="session-a", tmux_name="cc-session-a", label="tmp/Shared",
        project=project, session_type="claude",
    )
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, running.tmux_name, "$9", "@9", False, 80, 24)
    app = App.__new__(App)
    app._claude_home = tmp_path
    app._codex_real_pane_identity = MagicMock(return_value=pane)
    claim = MagicMock(session_ids=("session-a",))
    monkeypatch.setattr(session_lease, "active_owner", lambda *_args: None)
    monkeypatch.setattr(session_lease, "acquire", lambda *_args: claim)
    monkeypatch.setattr(
        app, "_start_session_lease_holder",
        MagicMock(side_effect=KeyboardInterrupt()),
    )

    assert not app._ensure_running_session_lease(running, session)
    assert running.lease_repair_thread is not None
    running.lease_repair_thread.join(timeout=1.0)
    assert not app._ensure_running_session_lease(running, session)

    claim.close.assert_called_once_with()
    assert running.lease_warning == "session lease holder could not be started"


def test_stuck_lease_repair_becomes_visible_without_fake_protection(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project, session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl", title="Shared",
        message_count=1, token_total=1, last_mtime=1.0,
        session_type="claude",
    )
    running = _Running(
        key="session-a", tmux_name="cc-session-a", label="tmp/Shared",
        project=project, session_type="claude",
        lease_repair_thread=MagicMock(), lease_repair_started_at=10.0,
    )
    running.lease_repair_thread.is_alive.return_value = True
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, running.tmux_name, "$9", "@9", False, 80, 24)
    app = App.__new__(App)
    app._claude_home = tmp_path
    app._codex_real_pane_identity = MagicMock(return_value=pane)
    app._set_status = MagicMock()
    monkeypatch.setattr(app_mod.time, "monotonic", lambda: 19.0)

    protected = app._ensure_running_session_lease(running, session)
    app._record_session_lease_result(running, protected)

    assert not protected
    assert running.lease_session_ids == frozenset()
    assert running.lease_warning == "session lease holder is still starting"
    assert "still starting" in app._set_status.call_args.args[0]


def test_pending_repair_resets_warning_dedupe_for_same_failure() -> None:
    running = _Running(
        key="session-a", tmux_name="cc-session-a", label="tmp/Shared",
        lease_warning=None,
    )
    app = App.__new__(App)
    app._session_lease_warnings = {
        running.tmux_name: "session lease holder did not become ready",
    }
    app._set_status = MagicMock()

    app._record_session_lease_result(running, False)
    running.lease_warning = "session lease holder did not become ready"
    app._record_session_lease_result(running, False)

    app._set_status.assert_called_once()
    assert "did not become ready" in app._set_status.call_args.args[0]


def test_running_lease_failure_stays_visible_on_its_row(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project, session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl", title="Shared",
        message_count=1, token_total=1, last_mtime=1.0,
        session_type="claude",
    )
    running = _Running(
        key="session-a", tmux_name="cc-session-a", label="tmp/Shared",
        project=project, session_type="claude",
    )
    app = App.__new__(App)
    app._claude_home = tmp_path
    app._codex_real_pane_identity = MagicMock(return_value=None)
    app._set_status = MagicMock()

    clock = MagicMock(return_value=1.0)
    monkeypatch.setattr(app_mod.time, "monotonic", clock)
    assert not app._ensure_running_session_lease(running, session)
    app._record_session_lease_result(running, False)
    app._set_status.assert_not_called()
    assert not running.lease_session_ids

    clock.return_value = 2.1
    assert not app._ensure_running_session_lease(running, session)
    app._record_session_lease_result(running, False)
    row = _RunningRow(RunningEntry(
        running.tmux_name, running.label,
        lease_warning=running.lease_warning))

    assert "Cannot verify agent pane" in app._set_status.call_args.args[0]
    assert "Cross-host" not in app._set_status.call_args.args[0]
    assert "⚠ Cannot verify agent pane" in (
        row.render((96,)).text[0].decode())


def test_codex_rewind_keeps_one_stable_holder_anchor(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", Path(), 1, 1.0)
    session = SessionMeta(
        project=project, session_id="child",
        jsonl_path=tmp_path / "child.jsonl", title="Shared",
        message_count=1, token_total=1, last_mtime=1.0,
        session_type="codex", forked_from_id="parent",
    )
    running = _Running(
        key="child", tmux_name="cx-child", label="tmp/Shared",
        project=project, session_type="codex",
        lease_session_ids=frozenset({"parent"}),
    )
    pane = tmux_ctl.PaneIdentity(
        pane_id="%9", pane_pid=os.getpid(), session_name=running.tmux_name,
        session_id="$9", window_id="@9", dead=False, width=80, height=24,
    )
    token = session_lease.process_start_token(pane.pane_pid)
    assert token is not None
    owner = session_lease.LeaseOwner(
        "codex", "parent", session_lease._bounded_host(), "local",
        pane_id=pane.pane_id, pane_pid=pane.pane_pid, process_start=token,
    )
    app = App.__new__(App)
    app._config = MagicMock()
    app._config.resolved_codex_home.return_value = tmp_path
    app._codex_index = MagicMock()
    app._codex_index.lineage_ids.return_value = {"parent", "child"}
    app._codex_real_pane_identity = MagicMock(return_value=pane)
    active = MagicMock(return_value=owner)
    monkeypatch.setattr(session_lease, "active_owner", active)
    acquire = MagicMock()
    monkeypatch.setattr(session_lease, "acquire", acquire)

    assert app._ensure_running_session_lease(running, session)

    active.assert_called_once_with(tmp_path, "codex", ("parent",))
    acquire.assert_not_called()
    assert running.lease_session_ids == frozenset({"parent"})


def test_launch_closes_claim_when_new_tmux_topology_never_appears(
    monkeypatch, tmp_path,
) -> None:
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._running = {}
    app._session_name = MagicMock(return_value="cc-session-a")
    app._shellify = MagicMock(return_value="claude --resume session-a")
    app._ensure_detached_agent = MagicMock(return_value=(True, None))
    app._set_status = MagicMock()
    claim = MagicMock(session_ids=("session-a",))
    monkeypatch.setattr(app_mod.tmux_ctl, "session_exists", lambda _name: False)
    monkeypatch.setattr(app_mod.tmux_ctl, "session_topology", lambda _name: None)
    killed = MagicMock()
    monkeypatch.setattr(app_mod.tmux_ctl, "kill_session", killed)
    monkeypatch.setattr(app_mod.time, "sleep", lambda _seconds: None)

    assert not app._launch(
        "session-a", ["claude"], tmp_path, "tmp/Shared", None,
        lease_claim=claim)

    claim.close.assert_called_once_with()
    killed.assert_called_once_with("cc-session-a")
    assert "provider exited or its pane could not be observed" in (
        app._set_status.call_args.args[0])
    assert "session history was not changed" not in (
        app._set_status.call_args.args[0])


def test_launch_distinguishes_unpublished_provider_pane(
    monkeypatch, tmp_path,
) -> None:
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._running = {}
    app._session_name = MagicMock(return_value="cc-session-a")
    app._shellify = MagicMock(return_value="claude --resume session-a")
    app._ensure_detached_agent = MagicMock(return_value=(True, None))
    app._set_status = MagicMock()
    claim = MagicMock(session_ids=("session-a",))
    exists = iter((False, True, False))
    monkeypatch.setattr(
        app_mod.tmux_ctl, "session_exists", lambda _name: next(exists))
    monkeypatch.setattr(app_mod.tmux_ctl, "session_topology", lambda _name: None)
    monkeypatch.setattr(app_mod.tmux_ctl, "kill_session", MagicMock())
    monkeypatch.setattr(app_mod.time, "sleep", lambda _seconds: None)

    assert not app._launch(
        "session-a", ["claude"], tmp_path, "tmp/Shared", None,
        lease_claim=claim)

    assert "provider pane could not be observed" in (
        app._set_status.call_args.args[0])
    assert "no duplicate writer" not in app._set_status.call_args.args[0]


def test_launch_reports_provider_exit_without_exposing_pane_output(
    monkeypatch, tmp_path,
) -> None:
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._running = {}
    app._session_name = MagicMock(return_value="cx-session-a")
    app._shellify = MagicMock(return_value="private provider output")
    app._ensure_detached_agent = MagicMock(return_value=(True, None))
    app._set_status = MagicMock()
    claim = MagicMock(session_ids=("session-a",))
    dead = tmux_ctl.PaneIdentity(
        "%9", 42, "cx-session-a", "$9", "@9", True, 80, 24)
    topology = tmux_ctl.SessionTopology(
        "cx-session-a", "$9", 0, ("@9",), (dead,))
    monkeypatch.setattr(app_mod.tmux_ctl, "session_exists", lambda _name: False)
    monkeypatch.setattr(
        app_mod.tmux_ctl, "session_topology", lambda _name: topology)
    monkeypatch.setattr(app_mod.tmux_ctl, "kill_session", MagicMock())

    assert not app._launch(
        "session-a", ["codex"], tmp_path, "tmp/Shared", None,
        session_type="codex", lease_claim=claim)

    status = app._set_status.call_args.args[0]
    assert "provider exited during startup" in status
    assert "private provider output" not in status


def test_launch_reports_holder_failure_category(monkeypatch, tmp_path) -> None:
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._running = {}
    app._session_name = MagicMock(return_value="cc-session-a")
    app._shellify = MagicMock(return_value="claude --resume session-a")
    app._ensure_detached_agent = MagicMock(return_value=(True, None))
    app._set_status = MagicMock()
    claim = MagicMock(session_ids=("session-a",))
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, "cc-session-a", "$9", "@9", False, 80, 24)
    topology = tmux_ctl.SessionTopology(
        "cc-session-a", "$9", 0, ("@9",), (pane,))
    monkeypatch.setattr(app_mod.tmux_ctl, "session_exists", lambda _name: False)
    monkeypatch.setattr(
        app_mod.tmux_ctl, "session_topology", lambda _name: topology)
    monkeypatch.setattr(
        app_mod.tmux_ctl, "kill_session_identity", MagicMock(return_value=True))
    monkeypatch.setattr(app_mod.tmux_ctl, "pane_identity", lambda _pane: None)
    starts = iter(("birth-42", None))
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: next(starts))
    app._start_session_lease_holder = MagicMock(
        return_value=session_lease.HolderStartResult.failure(
            "holder-process-start-failed"))

    assert not app._launch(
        "session-a", ["claude"], tmp_path, "tmp/Shared", None,
        lease_claim=claim)

    status = app._set_status.call_args.args[0]
    assert "lease holder process could not start" in status
    assert "cross-host session lease could not be kept alive" not in status
    assert "do not resume" not in status


def test_launch_warns_when_failed_holder_cleanup_cannot_be_confirmed(
    monkeypatch, tmp_path,
) -> None:
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._running = {}
    app._session_name = MagicMock(return_value="cc-session-a")
    app._shellify = MagicMock(return_value="claude --resume session-a")
    app._ensure_detached_agent = MagicMock(return_value=(True, None))
    app._set_status = MagicMock()
    claim = MagicMock(session_ids=("session-a",))
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, "cc-session-a", "$9", "@9", False, 80, 24)
    topology = tmux_ctl.SessionTopology(
        "cc-session-a", "$9", 0, ("@9",), (pane,))
    monkeypatch.setattr(app_mod.tmux_ctl, "session_exists", lambda _name: False)
    monkeypatch.setattr(
        app_mod.tmux_ctl, "session_topology", lambda _name: topology)
    monkeypatch.setattr(
        app_mod.tmux_ctl, "kill_session_identity", MagicMock(return_value=False))
    monkeypatch.setattr(app_mod.tmux_ctl, "pane_identity", lambda _pane: pane)
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: "birth-42")
    monkeypatch.setattr(app_mod.time, "sleep", lambda _seconds: None)
    app._start_session_lease_holder = MagicMock(
        return_value=session_lease.HolderStartResult.failure(
            "holder-process-start-failed"))

    assert not app._launch(
        "session-a", ["claude"], tmp_path, "tmp/Shared", None,
        lease_claim=claim)

    status = app._set_status.call_args.args[0]
    assert "cleanup could not be confirmed" in status
    assert "do not resume this session on another host" in status
    assert app._running == {}


def test_failed_launch_cleanup_needs_provider_birth_proof(monkeypatch) -> None:
    app = App.__new__(App)
    pane = tmux_ctl.PaneIdentity(
        "%9", 42, "cc-session-a", "$9", "@9", False, 80, 24)
    monkeypatch.setattr(
        app_mod.tmux_ctl, "kill_session_identity", MagicMock(return_value=True))
    monkeypatch.setattr(app_mod.tmux_ctl, "pane_identity", lambda _pane: None)
    monkeypatch.setattr(
        session_lease, "process_start_token", lambda _pid: None)

    assert not app._confirm_failed_launch_cleanup(pane)


def test_resume_releases_claim_when_launch_double_does_not_take_it(
    monkeypatch, tmp_path,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project, session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl", title="Shared",
        message_count=1, token_total=1, last_mtime=1.0,
        session_type="claude",
    )
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._config = MagicMock(claude_binary="claude")
    app._claude_home = tmp_path
    app._launch = MagicMock(return_value=False)
    app._set_status = MagicMock()
    claim = MagicMock()
    monkeypatch.setattr(session_lease, "acquire", MagicMock(return_value=claim))

    app._warn_missing_mode_binary = MagicMock(return_value=False)
    assert not app._launch_resume(session)
    claim.close.assert_called_once_with()


@pytest.mark.parametrize("same_process", [True, False])
def test_local_resume_conflict_only_suggests_running_for_a_live_owner(
    monkeypatch, tmp_path, same_process,
):
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._config = MagicMock(claude_binary="claude")
    app._claude_home = tmp_path
    app._launch = MagicMock()
    app._set_status = MagicMock()
    app._warn_missing_mode_binary = MagicMock(return_value=False)
    session = SessionMeta(
        project=Project(tmp_path, "-tmp", tmp_path / "project", 1, 1.0),
        session_id="session-a", jsonl_path=tmp_path / "session-a.jsonl",
        title="Shared", message_count=1, token_total=1, last_mtime=1.0, session_type="claude",
    )
    owner = session_lease.LeaseOwner(
        "claude", "session-a", session_lease._bounded_host(), "instance", "%9", 42, "birth",
    )
    monkeypatch.setattr(session_lease, "acquire", MagicMock(side_effect=session_lease.LeaseConflict(owner)))
    monkeypatch.setattr(session_lease, "process_start_token", lambda _: "birth" if same_process else "new")
    monkeypatch.setattr(tmux_ctl, "pane_identity", lambda _: tmux_ctl.PaneIdentity(
        "%9", 42, "cc-session-a", "$9", "@9", False, 80, 24))
    assert not app._launch_resume(session)
    app._launch.assert_not_called()
    message, level = app._set_status.call_args.args
    assert ("Check Running" in message) == same_process
    assert level == ("warn" if same_process else "error")


def test_delete_refuses_a_fresh_remote_lease(monkeypatch, tmp_path) -> None:
    app = App.__new__(App)
    app._running = {}
    app._delete_lock = threading.Lock()
    app._delete_thread = None
    app._delete_result = None
    app._loop = None
    app._claude_home = tmp_path
    app._set_status = MagicMock()
    remote = session_lease.LeaseOwner(
        "claude", "session-a", "computelab-303", "remote")
    monkeypatch.setattr(
        session_lease, "acquire",
        MagicMock(side_effect=session_lease.LeaseConflict(remote)),
    )

    app._cleanup_session(
        session_id="session-a", jsonl_path=tmp_path / "session-a.jsonl",
        label="Shared", session_type="claude")

    assert app._delete_thread is None
    assert "computelab-303" in app._set_status.call_args.args[0]
    assert app._set_status.call_args.args[1] == "error"


def test_codex_delete_checks_every_alias_after_matching_local_owner(
    monkeypatch, tmp_path,
) -> None:
    pane = tmux_ctl.PaneIdentity(
        pane_id="%9", pane_pid=os.getpid(), session_name="cx-session-a",
        session_id="$9", window_id="@9", dead=False, width=80, height=24,
    )
    token = session_lease.process_start_token(pane.pane_pid)
    assert token is not None
    local = session_lease.LeaseOwner(
        "codex", "alias-a", session_lease._bounded_host(), "local",
        pane_id=pane.pane_id, pane_pid=pane.pane_pid, process_start=token,
    )
    remote = session_lease.LeaseOwner(
        "codex", "alias-b", "computelab-303", "remote")
    running = _Running(
        key="session-a", tmux_name=pane.session_name, label="tmp/Shared",
        session_type="codex",
    )
    app = App.__new__(App)
    app._running = {"session-a": running}
    app._delete_lock = threading.Lock()
    app._delete_thread = None
    app._delete_result = None
    app._loop = None
    app._config = MagicMock()
    app._config.resolved_codex_home.return_value = tmp_path
    app._codex_lineage_ids = MagicMock(return_value={"alias-a", "alias-b"})
    app._return_agent_before_kill = MagicMock(return_value=True)
    app._set_status = MagicMock()
    monkeypatch.setattr(app_mod.tmux_ctl, "session_exists", lambda _name: True)
    monkeypatch.setattr(app_mod.tmux_ctl, "session_process_ids", lambda _name: ())
    monkeypatch.setattr(
        app_mod.tmux_ctl, "session_topology",
        lambda _name: SimpleNamespace(single_live_pane=pane),
    )
    monkeypatch.setattr(
        session_lease, "acquire",
        MagicMock(side_effect=session_lease.LeaseConflict(local)),
    )
    monkeypatch.setattr(
        session_lease, "active_owner",
        lambda _root, _provider, ids: local if ids == ("alias-a",) else remote,
    )

    app._cleanup_session(
        session_id="session-a", label="Shared", session_type="codex")

    assert app._delete_thread is None
    assert "computelab-303" in app._set_status.call_args.args[0]


@pytest.mark.parametrize("provider", ("claude", "codex"))
def test_resume_refuses_active_cross_host_lease(
    monkeypatch, tmp_path, provider,
) -> None:
    project = Project(tmp_path, "-tmp", tmp_path / "claude-project", 1, 1.0)
    session = SessionMeta(
        project=project,
        session_id="session-a",
        jsonl_path=tmp_path / "session-a.jsonl",
        title="Shared conversation",
        message_count=2,
        token_total=3,
        last_mtime=1.0,
        session_type=provider,
    )
    app = App.__new__(App)
    app._workspace = AgentWorkspace()
    app._claude_home = tmp_path / ".claude"
    app._config = MagicMock(
        claude_binary="claude",
        codex_binary="codex",
    )
    app._config.resolved_codex_home.return_value = tmp_path / ".codex"
    app._codex_index = MagicMock()
    app._codex_index.lineage_ids.return_value = {"session-a", "parent-a"}
    app._launch = MagicMock(return_value=True)
    app._set_status = MagicMock()
    app._codex_yolo_enabled = MagicMock(return_value=False)
    app._codex_env = MagicMock(return_value={"CODEX_HOME": str(tmp_path / ".codex")})
    lookup = MagicMock()
    monkeypatch.setattr(tmux_ctl, "pane_identity", lookup)
    monkeypatch.setattr(
        "railmux.ui.app.session_lease.acquire",
        MagicMock(side_effect=session_lease.LeaseConflict(
            session_lease.LeaseOwner(
                provider, "session-a", "other-host", "remote", "%9", 42, "birth"))),
    )

    app._warn_missing_mode_binary = MagicMock(return_value=False)
    assert not app._launch_resume(session)

    app._launch.assert_not_called()
    lookup.assert_not_called()
    app._set_status.assert_called_with("Open on other-host", "error")
    # Leave space for compact navigation and the status-right trailing cell.
    _, width = app_mod._compact_tmux_status_left(
        True, "Codex", app_mod.WorkspacePage.SIDEBAR, (None, None, None), 36,
        layout_indicator="▣",
    )
    assert width + len(app._set_status.call_args.args[0]) + 1 <= 36
