"""Local destination selection. Never save SSH options or remote state."""
from __future__ import annotations

import fcntl
import json
import re
from threading import Thread

import urwid

from railmux.atomic_file import atomic_write_text
from railmux.config import default_config_path
from railmux.terminal_status import DEEP_GRASS_GREEN, GRASS_GREEN


_LIMIT = 20
_PALETTE = [
    ("title", "light green,bold", "default", "bold", f"{GRASS_GREEN},bold", "default"),
    ("focus", "white,bold", "dark green", "standout", "#ffffff,bold", DEEP_GRASS_GREEN),
    ("hint", "light gray", "default", "", "#b8b8b8", "default"),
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


def _valid_name(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 48 and value.isprintable()


def _history() -> tuple[list[str], dict[str, str], list[str]]:
    path = default_config_path().with_name("ssh-hosts.json")
    try:
        with path.open(encoding="utf-8") as stream:
            saved = json.loads(stream.read(65536))
    except (OSError, ValueError, RecursionError):
        return [], {}, []
    if not isinstance(saved, list):
        return [], {}, []
    # Keep destinations as strings so previous pickers can still read them.
    hosts = list(dict.fromkeys(item for item in saved if valid_destination(item)))[:_LIMIT]
    metadata = saved[-1] if saved and isinstance(saved[-1], dict) else {}
    names = metadata.get("names")
    favorites = metadata.get("favorites", [])
    pinned = list(dict.fromkeys(h for h in favorites if h in hosts)) if isinstance(favorites, list) else []
    labels = {host: names[host].strip() for host in hosts
              if isinstance(names, dict) and _valid_name(names.get(host)) and names[host].strip()}
    return hosts, labels, pinned[:_LIMIT - 1]


def recent_hosts() -> list[str]:
    return _history()[0]


def _update_hosts(
    host: str, *, forget: bool = False, name: str | None = None, favorite: bool | None = None,
) -> bool:
    if not valid_destination(host) or (name is not None and not _valid_name(name)):
        return False
    path = default_config_path().with_name("ssh-hosts.json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            interactive = forget or name is not None or favorite is not None
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if interactive else 0))
            hosts, names, pinned = _history()
            if interactive and host not in hosts:
                return False
            if favorite is not None:
                if favorite and host not in pinned:
                    if len(pinned) >= _LIMIT - 1:
                        return False  # reserve one slot for the latest successful connection
                    pinned.append(host)
                elif not favorite and host in pinned:
                    pinned.remove(host)
            elif name is not None:
                names[host] = name.strip()
            else:
                if host in hosts:
                    hosts.remove(host)
                if forget:
                    if host in pinned:
                        pinned.remove(host)
                else:
                    hosts.insert(0, host)
            if len(hosts) > _LIMIT:
                hosts.remove(next(h for h in reversed(hosts) if h not in pinned))
            names = {h: n for h, n in names.items() if h in hosts and n}
            saved = [*hosts, {"names": names, "favorites": pinned}] if names or pinned else hosts
            atomic_write_text(path, json.dumps(saved, ensure_ascii=False) + "\n")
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
        self._renaming: int | None = None
        self._name = urwid.Edit(" Name  ", wrap="clip")
        self._rename_notice = urwid.Text("", wrap="ellipsis")
        self.address = urwid.Edit(" Host  ", previous, wrap="clip")
        self.notice = urwid.Text("", wrap="ellipsis")
        self.listbox = _HostList(urwid.SimpleFocusListWalker([]))
        self.hint = urwid.Text("", wrap="ellipsis")
        self.panel = urwid.Pile([
            ("pack", urwid.Text(("title", " Railmux  /  SSH"))),
            ("pack", urwid.AttrMap(self.address, None, "focus")),
            ("pack", self.notice),
            self.listbox,
            ("pack", urwid.Text(("hint", " Enter Retry   Esc Cancel" if error else
                                 " Enter Connect   Esc Cancel"))),
            ("pack", self.hint),
        ])
        self._content = urwid.WidgetPlaceholder(self.panel)
        super().__init__(urwid.Overlay(
            self._content, urwid.SolidFill(), align="center", valign="middle",
            width=("relative", 100), height=("relative", 100),
        ))
        self._bounds = (0, 0)
        self._refresh()
        if error:
            self.notice.set_text(("warning", error.splitlines()[0]))
        elif self.hosts:
            self.panel.focus_position = self._RECENT

    def render(self, size, focus=False):
        bounds = (min(62, size[0]), min(size[1], 12, 6 + len(self.hosts)))
        if self._bounds != bounds:
            self._bounds = bounds
            self._w.set_overlay_parameters("center", bounds[0], "middle", bounds[1])
            self._set_hint()
        return super().render(size, focus)

    def _set_hint(self) -> None:
        width = self._bounds[0]
        if width >= 50:
            hint = " F2 Rename   F3 ★ Favorite   Tab Edit   Del Forget"
        elif width >= 36:
            hint = " F2 Name  F3 ★  Tab Edit  Del Forget"
        else:
            hint = " F2 Name F3 ★ Tab Edit Del"
        self.hint.set_text(("hint", hint if self.hosts else ""))

    def _refresh(self) -> None:
        recent, self.names, self.pinned = _history()
        self.hosts = self.pinned + [h for h in recent if h not in self.pinned]
        message = (
            " ↑↓ Select · Type a new host"
            if self.hosts else " SSH alias, hostname, IP or user@host"
        )
        self.notice.set_text(("hint", message))
        self._set_hint()
        buttons = []
        for host in self.hosts:
            label = f"{self.names[host]} · {host}" if host in self.names else host
            if host in self.pinned:
                label = "★ " + label
            buttons.append(urwid.AttrMap(_HostButton(label, self._connect, host), None, "focus"))
        self.listbox.body[:] = buttons
        if self.hosts:
            self.listbox.focus_position = 0
        self.panel.focus_position = self._ADDRESS

    def _focus_host(self, host: str, index: int) -> None:
        if self.hosts:
            self.listbox.focus_position = (self.hosts.index(host) if host in self.hosts
                                           else min(index, len(self.hosts) - 1))
            self.panel.focus_position = self._RECENT

    def _rename(self, index: int) -> None:
        host = self.hosts[index]
        self._renaming = index
        self._name.set_edit_text(self.names.get(host, ""))
        self._name.set_edit_pos(len(self._name.edit_text))
        self._rename_notice.set_text(("hint", " Leave blank to clear"))
        self._content.original_widget = urwid.Filler(urwid.Pile([
            urwid.Text(("title", " Local display name")),
            urwid.Text(" " + host, wrap="ellipsis"),
            urwid.AttrMap(self._name, None, "focus"),
            self._rename_notice,
            urwid.Text(("hint", " Enter Save   Esc Cancel")),
        ]))

    def _connect(self, _button: urwid.Button | None, host: str) -> None:
        if not valid_destination(host):
            self.notice.set_text(("warning", " Use one host, no options or spaces"))
            return
        self.result = host
        raise urwid.ExitMainLoop()

    def keypress(self, size, key):
        if key in ("ctrl c", "ctrl d"):
            raise KeyboardInterrupt
        if self._renaming is not None:
            index = self._renaming
            host = self.hosts[index]
            if key == "enter":
                name = self._name.edit_text.strip()
                if not _valid_name(name):
                    self._rename_notice.set_text(("warning", " Use up to 48 printable characters"))
                    return
                if not _update_hosts(host, name=name):
                    self._rename_notice.set_text(("warning", " Could not rename host"))
                    return
                self._refresh()
            elif key != "esc":
                return super().keypress(size, key)
            self._renaming = None
            self._content.original_widget = self.panel
            self._focus_host(host, index)
            return
        if key == "esc":
            raise urwid.ExitMainLoop()
        if self.panel.focus_position == self._RECENT and self.hosts:
            index = self.listbox.focus_position
            host = self.hosts[index]
            if key == "f2":
                self._rename(index)
                return
            if key in ("f3", "delete"):
                favorite = host not in self.pinned if key == "f3" else None
                if favorite and len(self.pinned) >= _LIMIT - 1:
                    self.notice.set_text(("warning", " Unstar a host first"))
                    return
                if not _update_hosts(host, forget=key == "delete", favorite=favorite):
                    self.notice.set_text(("warning", " Could not update recent hosts"))
                    return
                self._refresh()
                self._focus_host(host, index)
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
    loop = urwid.MainLoop(picker, palette=_PALETTE, handle_mouse=mouse)
    loop.screen.set_terminal_properties(colors=2**24)
    loop.run()
    return picker.result
