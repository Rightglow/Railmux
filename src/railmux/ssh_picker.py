"""Local destination selection. Never save SSH options or remote state."""
from __future__ import annotations

import fcntl
import json
import re
from threading import Thread

import urwid

from railmux.atomic_file import atomic_write_text
from railmux.config import default_config_path


_LIMIT = 20
_PALETTE = [
    ("title", "white,bold", "default", "bold"),
    ("focus", "white,bold", "dark green", "standout"),
    ("hint", "light gray", "default"),
    ("warning", "yellow,bold", "default", "bold"),
]


def valid_destination(value: object) -> bool:
    """Accept a single alias, host or [user@]address, not shell/SSH syntax."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and not value.startswith("-")
        and re.fullmatch(r"([\w.+\\-]+@)?[\w.:%\[\]-]+", value) is not None
    )


def recent_hosts() -> list[str]:
    path = default_config_path().with_name("ssh-hosts.json")
    try:
        with path.open(encoding="utf-8") as stream:
            saved = json.loads(stream.read(65536))
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(saved, list):
        return []
    return list(dict.fromkeys(item for item in saved if valid_destination(item)))[:_LIMIT]


def _update_hosts(host: str, *, forget: bool = False) -> bool:
    path = default_config_path().with_name("ssh-hosts.json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if forget else 0))
            hosts = recent_hosts()
            if host in hosts:
                hosts.remove(host)
            if not forget:
                hosts.insert(0, host)
            atomic_write_text(path, json.dumps(hosts[:_LIMIT], ensure_ascii=False) + "\n")
    except OSError:
        return False
    return True


def remember_host(host: str) -> None:
    # A slow home directory must not stall keyboard input or display heartbeats.
    if valid_destination(host):
        try:
            Thread(target=_update_hosts, args=(host,), daemon=True).start()
        except RuntimeError:
            pass  # History is optional, even when a worker cannot be started.


class _HostList(urwid.ListBox):
    def selectable(self) -> bool:
        return bool(self.body)


class _HostButton(urwid.Button):
    button_left = urwid.Text("")
    button_right = urwid.Text("›")


class HostPicker(urwid.WidgetWrap):
    _ADDRESS = 1
    _RECENT = 3

    def __init__(self, previous: str = "", error: str = "") -> None:
        self.result: str | None = None
        self.hosts = recent_hosts()
        self.address = urwid.Edit(" Host  ", previous, wrap="clip")
        self.notice = urwid.Text("", wrap="ellipsis")
        self.listbox = _HostList(urwid.SimpleFocusListWalker([]))
        self.hint = urwid.Text("")
        self.panel = urwid.Pile([
            ("pack", urwid.Text(("title", " Railmux  /  SSH"))),
            ("pack", urwid.AttrMap(self.address, None, "focus")),
            ("pack", self.notice),
            self.listbox,
            ("pack", urwid.Text(("hint", " Enter Retry   Esc Cancel" if error else
                                 " Enter Connect   Esc Cancel"))),
            ("pack", self.hint),
        ])
        height = min(12, 6 + len(self.hosts))
        super().__init__(urwid.Overlay(
            self.panel, urwid.SolidFill(), align="center", valign="middle",
            width=62, height=height,
        ))
        self._refresh()
        if error:
            self.notice.set_text(("warning", error.splitlines()[0]))
        elif self.hosts:
            self.panel.focus_position = self._RECENT

    def _refresh(self) -> None:
        message = (
            f" Recent ({len(self.hosts)}) · Type to use a new host"
            if self.hosts else " SSH alias, hostname, IP or user@host"
        )
        self.notice.set_text(("hint", message))
        self.hint.set_text(("hint", " List: ↑↓ Move   Tab Edit   Del Forget" if self.hosts else ""))
        self.listbox.body[:] = [
            urwid.AttrMap(_HostButton(host, self._connect, host), None, "focus")
            for host in self.hosts
        ]
        if self.hosts:
            self.listbox.focus_position = 0
        self.panel.focus_position = self._ADDRESS

    def _connect(self, _button: urwid.Button | None, host: str) -> None:
        if not valid_destination(host):
            self.notice.set_text(("warning", " Use one host, no options or spaces"))
            return
        self.result = host
        raise urwid.ExitMainLoop()

    def keypress(self, size, key):
        if key == "esc":
            raise urwid.ExitMainLoop()
        if key in ("ctrl c", "ctrl d"):
            raise KeyboardInterrupt
        if self.panel.focus_position == self._RECENT and self.hosts:
            index = self.listbox.focus_position
            host = self.hosts[index]
            if key == "delete":
                if not _update_hosts(host, forget=True):
                    self.notice.set_text(("warning", " Could not update recent hosts"))
                    return
                self.hosts.remove(host)
                self._refresh()
                if self.hosts:
                    self.listbox.focus_position = min(index, len(self.hosts) - 1)
                    self.panel.focus_position = self._RECENT
                return
            if key == "tab" or len(key) == 1:
                self.panel.focus_position = self._ADDRESS
                self.address.set_edit_text(host if key == "tab" else "")
                self.address.set_edit_pos(len(self.address.edit_text))
                if key == "tab":
                    return
        elif key == "enter":
            self._connect(None, self.address.edit_text.strip())
            return
        elif key == "tab" and self.hosts:
            self.panel.focus_position = self._RECENT
            return
        return super().keypress(size, key)


def choose_host(previous: str = "", error: str = "", *, mouse: bool = True) -> str | None:
    picker = HostPicker(previous, error)
    urwid.MainLoop(picker, palette=_PALETTE, handle_mouse=mouse).run()
    return picker.result
