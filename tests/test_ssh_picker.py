import json
import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest
import urwid

from railmux import fast_display_client as client
from railmux import ssh_picker as picker
from railmux.fast_display_protocol import ScreenUpdate, UpdateKind, encode_update


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(picker, "default_config_path", lambda: tmp_path / "config.toml")
    return tmp_path / "ssh-hosts.json"


def test_history_is_bounded_private_and_deduplicated(history):
    history.write_text("bad json")
    assert picker.recent_hosts() == []
    history.write_text(json.dumps([
        None, "-bad", "host arg", "a\nb", "ssh://user:password@host", "lab", "lab",
        *(f"box-{i}" for i in range(20)),
    ]))
    assert picker._update_hosts("box-3")
    assert picker._update_hosts("user@2001:db8::1")
    saved = json.loads(history.read_text())
    assert saved == picker.recent_hosts()
    assert len(saved) == 20
    assert saved[:4] == ["user@2001:db8::1", "box-3", "lab", "box-0"]
    assert saved[-1] == "box-17"
    assert history.stat().st_mode & 0o077 == 0


def _select(dialog, *keys):
    size = (40, 12)
    for key in keys:
        dialog.render(size, focus=True)
        dialog.keypress(size, key)
    with pytest.raises(urwid.ExitMainLoop):
        dialog.keypress(size, "enter")
    return dialog.result


def test_empty_history_and_retry_leave_address_editable(history):
    dialog = picker.HostPicker()
    dialog.keypress((40, 12), "down")
    for char in "-bad":
        dialog.keypress((40, 12), char)
    dialog.keypress((40, 12), "enter")
    assert dialog.result is None
    assert _select(dialog, "home", "delete") == "bad"
    assert _select(picker.HostPicker("lab", "Failed"), "2") == "lab2"
    assert not history.exists()


def test_picker_default_type_to_replace_edit_forget_and_cancel(history):
    history.write_text('["latest", "lab"]')
    assert _select(picker.HostPicker()) == "latest"
    assert _select(picker.HostPicker(), *"new") == "new"
    assert _select(picker.HostPicker(), "down", "tab", "2") == "lab2"
    assert _select(picker.HostPicker(), "delete") == "lab"
    assert picker.recent_hosts() == ["lab"]
    assert _select(picker.HostPicker(), "delete", "down", *"work") == "work"
    assert picker.recent_hosts() == []
    dialog = picker.HostPicker()
    with pytest.raises(urwid.ExitMainLoop):
        dialog.keypress((40, 12), "esc")
    assert dialog.result is None


def test_noninteractive_requires_host_before_opening_picker(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        client.main([])
    assert stopped.value.code == 2
    assert "provide HOST" in capsys.readouterr().err
    assert client.parse_args(["lab"]).destination == "lab"


def test_picker_retry_preserves_options_but_not_probed_platform(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("railmux.launch_notes.maybe_show_launch_notes", lambda **kw: False)
    choose = MagicMock(side_effect=["old", "new"])
    remember = MagicMock()
    monkeypatch.setattr(client, "choose_host", choose)
    monkeypatch.setattr(client, "remember_host", remember)
    options = ["--no-mouse", "--ssh-args=-p 2222", "--fps", "30"]

    def connect(args, *, on_first_frame):
        assert args.raw_argv == (args.destination, *options)
        assert args.ssh_arg == ["-p", "2222"]
        assert not hasattr(args, "_selected_remote_launch_mode")
        if args.destination == "old":
            args._selected_remote_launch_mode = "direct"
            raise client.ProbeError("offline")
        on_first_frame(args.destination)
        raise client.ProbeError("established connection lost")

    monkeypatch.setattr(client, "run", connect)
    assert client.main(options) == 2
    choose.assert_called_with("old", "offline", mouse=False)
    remember.assert_called_once_with("new")


@pytest.mark.parametrize("valid", [False, True])
def test_only_first_painted_frame_records_host(monkeypatch, valid):
    # A real selector, PTY and binary stream exercise the attach/paint boundary.
    def frame(seq, width):
        return encode_update(ScreenUpdate(
            UpdateKind.KEYFRAME, seq, width, 12, 0, 0, True,
            tuple((i, b"hello") for i in range(12)),
        ))

    wire = frame(1, 41)
    if valid:
        wire += frame(2, 40) + frame(3, 40)
    remember = MagicMock()
    monkeypatch.setattr(client, "SshDisplayRecorder", MagicMock())
    monkeypatch.setattr(client, "load_config", lambda: MagicMock(history_lines=2000))
    monkeypatch.setattr(client.shutil, "which", lambda name: "ssh")
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((40, 12)))
    master, slave = os.openpty()
    try:
        with os.fdopen(slave, "r") as terminal, subprocess.Popen(
            [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({wire!r})"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as process:
            monkeypatch.setattr(sys, "stdin", terminal)
            monkeypatch.setattr(sys, "stdout", MagicMock())
            monkeypatch.setattr(client, "prepare_remote_process", lambda *a, **kw: process)
            args = client.parse_args(["lab", "--no-mouse", "--no-reconnect"])
            if valid:
                assert client.run(args, on_first_frame=remember) == 0
                remember.assert_called_once_with("lab")
            else:
                with pytest.raises(client.ProbeError, match="before its first frame"):
                    client.run(args, on_first_frame=remember)
                remember.assert_not_called()
    finally:
        os.close(master)
