"""Display-only SSH metadata scoped to each live private tmux client."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import subprocess
from typing import Iterator

from railmux import __version__, tmux_server
from railmux.fast_display_protocol import PROTOCOL_VERSION, VERSION_LABEL


@dataclass(frozen=True)
class Connection:
    client: str
    helper: str
    protocol: int


def _tmux(*args: str) -> list[str]:
    try:
        return subprocess.check_output(
            tmux_server.tmux_argv(*args), stderr=subprocess.DEVNULL,
            timeout=0.3, text=True,
        ).splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError, tmux_server.TmuxServerError):
        return []


def client_options(session: str) -> dict[int, str]:
    """Map exact attached PIDs to display option names, empty on older tmux."""
    # A killed helper can leave an option behind. Ignore it unless the same
    # session still has this exact attach process and creation time.
    rows = _tmux("list-clients", "-F", "#{session_id} #{client_pid} #{client_created}")
    result = {}
    for row in rows:
        parts = row.split()
        if len(parts) not in (2, 3) or parts[0] != session:
            continue
        pid = parts[1]
        if not pid.isdecimal() or len(pid) > 20:
            continue
        created = parts[2] if len(parts) == 3 else ""
        result[int(pid)] = (
            f"@railmux_ssh_{pid}_{created}" if created.isdecimal() and len(created) <= 20 else ""
        )
    return result


@contextmanager
def advertised(session: str, name: str, client: str) -> Iterator[None]:
    if name:
        value = f"{client} {__version__} {PROTOCOL_VERSION}"
        _tmux("set-option", "-t", session, name, value)
    try:
        yield
    finally:
        if name:
            _tmux("set-option", "-u", "-t", session, name)


def snapshot(session: str) -> list[Connection]:
    """Read only matching metadata at Options open, never on refresh ticks."""
    args: list[str] = []
    for name in client_options(session).values():
        if not name:
            continue
        if args:
            args.append(";")
        args.extend(["show-options", "-qv", "-t", session, name])
    result = []
    for row in _tmux(*args) if args else ():
        fields = row.split()
        if len(fields) != 3:
            continue
        client, helper, protocol = fields
        if ((client == "unknown" or VERSION_LABEL.fullmatch(client))
                and VERSION_LABEL.fullmatch(helper)
                and protocol.isdecimal() and len(protocol) <= 5 and 1 <= int(protocol) <= 65535):
            result.append(Connection(client, helper, int(protocol)))
    return result
