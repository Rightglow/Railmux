"""Thin wrappers around the tmux CLI.

Railmux uses tmux to host detached agents and their display panes. All tmux
interaction goes through this module so error handling and command shape stay
consistent.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

from railmux import tmux_server
from railmux.runtime_config import TMUX_BINARY_ENV


@dataclass(frozen=True)
class ServerSnapshot:
    """Session and pane identities captured by one tmux server query."""

    sessions: frozenset[str]
    panes: frozenset[str]
    session_pids: tuple[tuple[str, int], ...] = ()
    pane_titles: tuple[tuple[str, str, str], ...] = ()

    def pane_pid_for(self, session_name: str) -> int | None:
        """Return the first pane PID captured for *session_name*."""
        for name, pid in self.session_pids:
            if name == session_name:
                return pid
        return None

    def pane_title_for(self, pane_id: str) -> str | None:
        """Return one live pane's terminal title from this same snapshot."""
        titles = {
            title for _session_name, candidate, title in self.pane_titles
            if candidate == pane_id
        }
        return next(iter(titles)) if len(titles) == 1 else None

    def pane_title_for_session(self, session_name: str) -> str | None:
        """Return the title of a single-live-pane provider session."""
        matches = [
            title for candidate, _pane_id, title in self.pane_titles
            if candidate == session_name
        ]
        return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class PaneIdentity:
    """Stable identity and current location of one tmux pane."""

    pane_id: str
    pane_pid: int
    session_name: str
    session_id: str
    window_id: str
    dead: bool
    width: int
    height: int
    # Diagnostic only. Topology snapshots do not request exit information.
    exit_failure: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class SelectionPaneState:
    """Copy-mode and Railmux selection markers for one tmux pane."""

    pane_id: str
    in_mode: bool
    selection_key: str | None
    peer_pane_id: str | None
    frozen_by: str | None


@dataclass(frozen=True)
class TermuxTapRoute:
    """Fail-closed local prompt route published for a tmux mouse binding."""

    pane_id: str
    window_id: str
    cursor_y: int
    pane_height: int
    in_mode: bool
    dead: bool
    frozen_by: str | None


@dataclass(frozen=True)
class SessionTopology:
    """Exact session shape used by the de-nested display safety gate."""

    session_name: str
    session_id: str
    attached_clients: int
    window_ids: tuple[str, ...]
    panes: tuple[PaneIdentity, ...]

    @property
    def single_live_pane(self) -> PaneIdentity | None:
        if (len(self.window_ids) == 1 and len(self.panes) == 1
                and not self.panes[0].dead):
            return self.panes[0]
        return None


@dataclass(frozen=True)
class TmuxStateSnapshot:
    """One coherent server-wide identity and marker observation.

    ``tmux list-panes -a`` can project the owning session, immutable IDs,
    geometry, and selected window options in one client invocation.  Keeping
    that observation together matters on MSYS2, where repeatedly starting the
    tmux client is materially more expensive than it is on Linux, but it also
    closes avoidable gaps between otherwise independent safety queries.
    """

    topologies: tuple[SessionTopology, ...]
    panes: tuple[PaneIdentity, ...]
    window_options: tuple[tuple[str, str, str | None], ...] = ()

    def topology(self, session_name: str) -> SessionTopology | None:
        matches = [
            topology for topology in self.topologies
            if topology.session_name == session_name
        ]
        return matches[0] if len(matches) == 1 else None

    def pane(self, pane_id: str) -> PaneIdentity | None:
        matches = [pane for pane in self.panes if pane.pane_id == pane_id]
        if not matches:
            return None
        first = matches[0]
        physical = (
            first.pane_pid,
            first.window_id,
            first.dead,
            first.width,
            first.height,
        )
        if any(
            (
                pane.pane_pid,
                pane.window_id,
                pane.dead,
                pane.width,
                pane.height,
            ) != physical
            for pane in matches[1:]
        ):
            return None
        return first

    def window_option(self, window_id: str, name: str) -> str | None:
        values = {
            value for window, option, value in self.window_options
            if window == window_id and option == name
        }
        return next(iter(values)) if len(values) == 1 else None


def has_tmux() -> bool:
    """True if tmux is installed and on PATH."""
    return shutil.which("tmux") is not None


@lru_cache(maxsize=8)
def _tmux_version_for_authority(
    authority: tuple[str, str],
) -> tuple[int, int]:
    """Resolve one client/server authority without crossing cache identities."""
    inside_server = bool(authority[0])
    argv = (
        ["tmux", "display-message", "-p", "#{version}"]
        if inside_server
        else ["tmux", "-V"]
    )
    try:
        out = subprocess.check_output(
            argv,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        UnicodeError,
    ):
        return (0, 0)
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def tmux_version() -> tuple[int, int]:
    """Return the effective tmux server/client version, failing closed."""
    authority = (
        os.environ.get("TMUX", ""),
        os.environ.get(TMUX_BINARY_ENV, "tmux"),
    )
    return _tmux_version_for_authority(authority)


# Preserve the established test/repair hook while the cache itself is keyed by
# the effective authority instead of one process-global client version.
tmux_version.cache_clear = _tmux_version_for_authority.cache_clear  # type: ignore[attr-defined]


def enable_clipboard_passthrough() -> None:
    """Force-enable OSC 52 clipboard passthrough so selected text reaches the
    user's *local* system clipboard.

    Railmux runs a nested tmux (the display pane attaches an agent session),
    and over SSH the only channel that can reach the real
    terminal's clipboard is the OSC 52 escape sequence. ``set-clipboard on``
    turns that on, but tmux only emits OSC 52 when the terminal's terminfo
    advertises the ``Ms`` capability — many capable terminals (iTerm2, kitty,
    WezTerm, Alacritty, foot, Windows Terminal, …) don't advertise it. This
    force-declares ``Ms`` globally so the drag-select → copy path works
    regardless of terminfo. Idempotent (only appends the override once).
    """
    try:
        cur = subprocess.check_output(
            ["tmux", "show-options", "-gv", "terminal-overrides"],
            stderr=subprocess.DEVNULL,
        ).decode()
    except (subprocess.CalledProcessError, FileNotFoundError):
        cur = ""
    if "Ms=" in cur:
        return
    try:
        subprocess.check_call(
            ["tmux", "set-option", "-ga", "terminal-overrides",
             r",*:Ms=\E]52;%p1%s;%p2%s\007"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass


def copy_to_clipboard(text: str) -> bool:
    """Ask tmux to copy bounded UTF-8 text to the attached terminal.

    ``set-buffer -w`` emits OSC 52 through tmux's clipboard capability. The
    ordinary client delivers it directly; Railmux's fast SSH helper recognizes
    the same bounded sequence and handles it on the local machine.
    """
    if not isinstance(text, str) or not text or "\x00" in text:
        return False
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if len(encoded) > 64 * 1024:
        return False
    try:
        subprocess.check_call(
            ["tmux", "set-buffer", "-w", "--", text],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def in_tmux() -> bool:
    """True if the current process is running inside tmux."""
    return os.environ.get("TMUX") is not None


def server_snapshot() -> ServerSnapshot | None:
    """Return session names and pane IDs that still own live processes.

    None means the snapshot was unavailable or malformed. Callers can then
    fall back to targeted probes instead of treating a transient tmux failure
    as an empty server and pruning live state. A ``remain-on-exit`` pane is a
    diagnostic shell corpse, not a running provider, so it is deliberately
    excluded together with a session that contains no other live pane.
    """
    if not in_tmux():
        return None
    try:
        out = subprocess.check_output(
            [
                "tmux", "list-panes", "-a", "-F",
                "#{session_name}\t#{pane_id}\t#{pane_pid}\t#{pane_dead}"
                "\t#{q:pane_title}",
            ],
            stderr=subprocess.DEVNULL,
        ).decode()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None

    sessions: set[str] = set()
    panes: set[str] = set()
    session_pids: dict[str, int] = {}
    pane_titles: list[tuple[str, str, str]] = []
    for line in out.splitlines():
        fields = line.split("\t", 4)
        if (len(fields) != 5 or not fields[0] or not fields[1]
                or not fields[3]):
            return None
        session_name, pane_id, raw_pid, pane_dead, raw_title = fields
        if raw_title:
            try:
                decoded = shlex.split(raw_title)
            except ValueError:
                return None
            if len(decoded) != 1:
                return None
            pane_title = decoded[0]
        else:
            pane_title = ""
        if pane_dead not in {"0", "1"}:
            return None
        if pane_dead == "1":
            # tmux 3.8 renders pane_pid as empty for a dead remain-on-exit
            # pane. It is excluded from this live snapshot, so no PID is
            # required here.
            continue
        try:
            pane_pid = int(raw_pid)
        except ValueError:
            return None
        if pane_pid <= 0:
            return None
        sessions.add(session_name)
        panes.add(pane_id)
        session_pids.setdefault(session_name, pane_pid)
        pane_titles.append((session_name, pane_id, pane_title))
    return ServerSnapshot(
        frozenset(sessions),
        frozenset(panes),
        tuple(sorted(session_pids.items())),
        tuple(sorted(pane_titles)),
    )


def process_has_child(pid: int) -> bool | None:
    """Whether *pid* currently has at least one direct child process."""
    try:
        result = subprocess.run(
            ["pgrep", "-P", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def capture_pane_visible(target: str) -> list[str] | None:
    """Capture only the current visible viewport of one tmux pane or session."""
    if not target:
        return None
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-p", "-t", target],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=0.5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.splitlines()


def break_pane_detached(pane_id: str) -> str | None:
    """Move *pane_id* into a detached background window and return its window id."""
    try:
        out = subprocess.check_output(
            ["tmux", "break-pane", "-d", "-P", "-F", "#{window_id}",
             "-s", pane_id],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        return out or None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def join_pane_left(
    source_pane_id: str,
    target_pane_id: str,
    width: int,
) -> bool:
    """Dock *source_pane_id* back onto the full-height left edge of *target_pane_id*."""
    args = [
        "tmux", "join-pane", "-h", "-b", "-f",
        "-l", str(max(12, int(width))),
        "-s", source_pane_id,
        "-t", target_pane_id,
    ]
    try:
        subprocess.check_call(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def set_window_pane_border_status(target: str, enabled: bool) -> bool:
    """Toggle top pane breadcrumb headers on *target*'s tmux window.

    Uses the pane-local ``@railmux_header`` user option so Railmux never
    clobbers provider OSC ``pane_title`` metadata, and unsets both window
    options cleanly with ``-u`` when disabled or tearing down.
    """
    try:
        if enabled:
            fmt = (
                "#{?pane_active,"
                "#[fg=colour82,bold] #{?#{!=:#{@railmux_header},},#{@railmux_header},#{pane_title}} #[default],"
                "#[fg=colour245] #{?#{!=:#{@railmux_header},},#{@railmux_header},#{pane_title}} #[default]}"
            )
            subprocess.check_call(
                ["tmux", "set-window-option", "-t", target,
                 "pane-border-status", "top", ";",
                 "set-window-option", "-t", target,
                 "pane-border-format", fmt],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            subprocess.check_call(
                ["tmux", "set-window-option", "-u", "-t", target,
                 "pane-border-status", ";",
                 "set-window-option", "-u", "-t", target,
                 "pane-border-format"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def set_pane_title(pane_id: str, title: str) -> bool:
    """Set Railmux's ``@railmux_header`` pane option shown in top border headers."""
    try:
        subprocess.check_call(
            ["tmux", "set-option", "-p", "-t", pane_id, "@railmux_header", title],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def ring_session_bell(session_name: str) -> bool:
    """Write a non-blocking BEL (``\\x07``) to every attached outer client tty.

    Works identically for direct terminal attachments and ``railmux ssh``
    (whose attached client tty is the fast-display server's PTY slave, which
    forwards ``OutputKind.BELL`` to the user's local terminal).
    """
    if not session_name:
        return False
    try:
        out = subprocess.check_output(
            ["tmux", "list-clients", "-t", session_name, "-F", "#{client_tty}"],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    rung = False
    flags = os.O_WRONLY | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_NONBLOCK", 0)
    for raw_tty in out.decode("utf-8", errors="replace").splitlines():
        tty = raw_tty.strip()
        if not tty.startswith("/dev/"):
            continue
        try:
            fd = os.open(tty, flags)
            try:
                os.write(fd, b"\x07")
                rung = True
            finally:
                os.close(fd)
        except OSError:
            continue
    return rung


def session_has_child(session_name: str) -> bool | None:
    """Whether the Claude process has live child processes.

    Returns ``None`` when the probe cannot determine the answer.

    Children == Claude is actively executing a tool (bash, curl, pip, …), not
    waiting for approval (approval prompts run inside Claude's own Node.js
    process and spawn nothing).  Used to tell a running tool from a blocked one.

    Requires procps-ng >= 3.3.12 (``pgrep -P <pid>`` with no pattern).  On
    older pgrep the probe is unavailable, so callers fall back to the JSONL
    time heuristic.  Exit status 1 is the only definitive "no children"
    result; command/setup errors return ``None``.
    """
    try:
        pid = subprocess.check_output(
            ["tmux", "list-panes", "-t", session_name, "-F", "#{pane_pid}"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        if not pid:
            return None
        return process_has_child(int(pid))
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None


# Older, unsegmented rollout names can have a nonstandard timestamp.
_ROLLOUT_UUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$"
)


def rollout_uuid_from_path(path: Path) -> str | None:
    """Return the thread UUID, never the suffix of a continuation file."""
    if "_" in path.stem:
        return tmux_server.codex_segment_thread(path)
    match = _ROLLOUT_UUID_RE.search(path.name)
    return match.group(1) if match is not None else None


def pane_pid_for_session(session_name: str) -> int | None:
    """Return the first pane's PID for *session_name*, or None.

    railmux launches each agent as its own detached session with a single pane,
    so the first pane PID is the login+interactive shell hosting the agent (the
    real codex is a descendant of it — see :func:`descendant_pids`)."""
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-t", session_name, "-F", "#{pane_pid}"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    if not out:
        return None
    try:
        return int(out.splitlines()[0])
    except ValueError:
        return None


def proc_fs_available() -> bool:
    """True when a Linux-style ``/proc`` with fd symlinks is present.

    MSYS2 projects a ``/proc`` tree, but it cannot enumerate file descriptors
    held by the native Windows Codex process with Linux semantics. Treat only
    Linux procfs as rollout-correlation authority; macOS and managed Windows
    use the existing fenced single-candidate fallback.
    """
    return sys.platform.startswith("linux") and os.path.isdir("/proc")


def descendant_pids(pid: int) -> list[int]:
    """All transitive descendant PIDs of *pid* (breadth-first via ``pgrep -P``).

    The real codex process is a grandchild of the pane PID (the pane runs
    ``$SHELL -li -c 'exec codex …'``), so a single ``pgrep -P`` is not enough.
    Returns an empty list on error or when there are no descendants. Never
    raises."""
    seen: list[int] = []
    visited = {pid}
    frontier = [pid]
    while frontier:
        nxt: list[int] = []
        for p in frontier:
            try:
                res = subprocess.run(
                    ["pgrep", "-P", str(p)],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    check=False,
                )
            except OSError:
                continue
            if res.returncode != 0:
                continue
            for tok in res.stdout.decode(errors="ignore").split():
                try:
                    child = int(tok)
                except ValueError:
                    continue
                if child not in visited:
                    visited.add(child)
                    seen.append(child)
                    nxt.append(child)
        frontier = nxt
    return seen


def session_process_ids(session_name: str) -> tuple[int, ...]:
    """Snapshot the pane process and all of its current descendants.

    Capturing this before ``kill-session`` lets destructive cleanup wait until
    the agent writer has actually exited instead of assuming tmux's command
    return means every child has finished its shutdown writes.
    """
    pid = pane_pid_for_session(session_name)
    if pid is None:
        return ()
    return (pid, *descendant_pids(pid))


def wait_for_processes_exit(pids: tuple[int, ...], timeout: float = 2.0,
                            poll_interval: float = 0.02) -> bool:
    """Wait briefly for a captured process set to disappear.

    Returns False on timeout. Permission errors count as "still alive"; other
    lookup errors count as gone. The bounded wait is normally only one poll but
    protects session files from a late Claude/Codex shutdown flush.
    """
    if not pids:
        return True
    deadline = time.monotonic() + timeout
    remaining = set(pids)
    while remaining:
        for pid in list(remaining):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                remaining.remove(pid)
            except PermissionError:
                pass
            except OSError:
                remaining.remove(pid)
        if not remaining:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)
    return True


def open_rollout_uuids_for_pid(pid: int, sessions_dir: Path) -> set[str]:
    """Return logical thread IDs, even when the writer rotated files."""
    return {
        thread for path in _open_jsonl_paths(pid, sessions_dir)
        if (thread := rollout_uuid_from_path(path)) is not None
    }


def process_tree_has_rollout(pid: int, sessions_dir: Path, path: Path) -> bool:
    """Check the exact segment, since several files can share a thread ID."""
    target = Path(os.path.realpath(path))
    if target in _open_jsonl_paths(pid, sessions_dir):
        return True
    return any(target in _open_jsonl_paths(child, sessions_dir) for child in descendant_pids(pid))


def codex_writer_segment(pid: int, path: Path) -> Path | None:
    """Find a unique same-thread writer on the pane itself, never a child tool."""
    thread = tmux_server.codex_segment_thread(path)
    if not thread or len(path.parents) < 4 or not proc_fs_available():
        return None
    root = Path(os.path.realpath(path.parents[3]))
    matches = {
        candidate for candidate in _open_jsonl_paths(pid, root, writable_only=True)
        if tmux_server.codex_segment_thread(candidate) == thread
        and len(candidate.parents) >= 4 and candidate.parents[3] == root
    }
    return next(iter(matches)) if len(matches) == 1 else None


def _open_jsonl_paths(
    pid: int, sessions_dir: Path, *, writable_only: bool = False,
) -> set[Path]:
    """Paths of ``*.jsonl`` rollout files under *sessions_dir* that *pid* holds
    open, read from ``/proc/<pid>/fd/*``.

    Returns an empty set when the process is gone, ``/proc`` fd access is denied,
    or nothing matches. Never raises — correlation is strictly best-effort."""
    fd_dir = os.path.join("/proc", str(pid), "fd")
    try:
        fds = os.listdir(fd_dir)
    except OSError:
        return set()
    root = os.path.realpath(sessions_dir)
    paths: set[Path] = set()
    for fd in fds:
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        if not target.endswith(".jsonl"):
            continue
        if writable_only:
            try:
                with open(f"/proc/{pid}/fdinfo/{fd}", "rb") as info:
                    flags = re.search(rb"^flags:\s*([0-7]+)$", info.read(4096), re.M)
                if not flags or (int(flags[1], 8) & os.O_ACCMODE) == os.O_RDONLY:
                    continue
            except OSError:
                continue
        real = os.path.realpath(target)
        # Fence to the codex sessions dir so an unrelated open .jsonl elsewhere
        # can never be mistaken for a rollout.
        if real != root and not real.startswith(root + os.sep):
            continue
        paths.add(Path(real))
    return paths


def process_tree_rollout_ids(
    pid: int, sessions_dir: Path,
) -> set[str] | None:
    """Rollout UUIDs held by *pid* or any of its descendants.

    ``None`` means the platform has no procfs and therefore cannot provide the
    correlation.  An empty set means the probe ran but found no open rollout.
    Keeping this process-rooted form separate from :func:`session_rollout_ids`
    lets callers inspect a real pane after the swap display transport has moved
    it out of its detached home session.
    """
    if not proc_fs_available():
        return None
    ids: set[str] = set()
    for process_id in (pid, *descendant_pids(pid)):
        ids |= open_rollout_uuids_for_pid(process_id, sessions_dir)
    return ids


def _socket_inodes_for_pid(pid: int) -> set[str]:
    """Inode numbers of the sockets *pid* holds open, as decimal strings."""
    fd_dir = os.path.join("/proc", str(pid), "fd")
    try:
        fds = os.listdir(fd_dir)
    except OSError:
        return set()
    inodes: set[str] = set()
    for fd in fds:
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[len("socket:["):-1])
    return inodes


def _unix_socket_peers(inodes: set[str]) -> set[str]:
    """Peer inodes of the connected unix sockets among *inodes*.

    procfs does not expose unix socket peers, so this asks ``ss``. Each line
    ends with ``<local addr> <local inode> <peer addr> <peer inode>``.
    """
    if not inodes:
        return set()
    try:
        res = subprocess.run(
            ["ss", "-x", "-a", "-H"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False, timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    peers: set[str] = set()
    for line in res.stdout.decode(errors="ignore").splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        local, peer = fields[-3], fields[-1]
        if local in inodes and peer.isdigit() and peer != "0":
            peers.add(peer)
    return peers


def daemon_rollout_ids(pid: int, sessions_dir: Path) -> set[str] | None:
    """Rollout UUIDs held by the Codex app-server that *pid*'s tree talks to.

    Newer Codex TUIs hand their threads to a shared ``codex app-server``
    daemon, which then holds every client's rollout open while the pane's own
    process holds none. Only daemons connected to this process tree over a
    unix socket count, and the result covers all of that daemon's threads, so
    callers must still fence it to rollouts that are new and unclaimed.
    ``None`` means procfs is unavailable.
    """
    if not proc_fs_available():
        return None
    tree = {pid, *descendant_pids(pid)}
    local: set[str] = set()
    for process_id in tree:
        local |= _socket_inodes_for_pid(process_id)
    peers = _unix_socket_peers(local)
    if not peers:
        return set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return set()
    uid = os.getuid()
    ids: set[str] = set()
    for entry in entries:
        if not entry.isdigit() or int(entry) in tree:
            continue
        try:
            if os.stat(f"/proc/{entry}").st_uid != uid:
                continue
            argv = Path(f"/proc/{entry}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"app-server" not in argv:
            continue
        if _socket_inodes_for_pid(int(entry)) & peers:
            ids |= open_rollout_uuids_for_pid(int(entry), sessions_dir)
    return ids


def process_tree_has_exact_arg(pid: int, expected: str) -> bool | None:
    """Whether *pid* or a descendant has an argv element equal to *expected*.

    This reads NUL-delimited ``/proc/<pid>/cmdline`` directly instead of
    searching a rendered shell command, so prefixes, substrings, quoting, and
    unrelated environment text cannot count as identity evidence. ``None``
    means procfs is unavailable; inaccessible or exited processes simply do
    not provide positive evidence.
    """
    if not proc_fs_available():
        return None
    try:
        expected_bytes = expected.encode()
    except UnicodeEncodeError:
        return False
    for process_id in (pid, *descendant_pids(pid)):
        try:
            argv = Path(f"/proc/{process_id}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if expected_bytes in argv:
            return True
    return False


def session_process_has_exact_arg(
    session_name: str, expected: str,
) -> bool | None:
    """Apply :func:`process_tree_has_exact_arg` to a detached session pane."""
    if not proc_fs_available():
        return None
    pid = pane_pid_for_session(session_name)
    if pid is None:
        return False
    return process_tree_has_exact_arg(pid, expected)


def session_rollout_ids(session_name: str, sessions_dir: Path) -> set[str] | None:
    """Correlate *session_name*'s pane to the rollout UUID(s) its codex process
    currently holds open under *sessions_dir* (#12).

    This is the exact child→rollout link: railmux launched the placeholder in
    this tmux session, the codex running in its pane holds its OWN rollout
    ``*.jsonl`` open, and that file's UUID is the placeholder's real session_id.

    Returns:
      * ``None`` only when correlation is UNAVAILABLE on this PLATFORM (no
        procfs, e.g. macOS) — the caller may then fall back to the heuristic;
      * a set of UUIDs (possibly EMPTY) when procfs IS available. An empty set
        means "correlation ran but codex hasn't opened its rollout fd yet (or
        the pane pid isn't up yet)" — a TRANSIENT state; the caller must WAIT
        for the next tick, NOT fall back (falling back could bind an unrelated
        rollout that appeared first — the staggered race, #12).

    Never raises."""
    # Platform gate first: only a missing procfs is a true (permanent)
    # unavailability. A not-yet-ready pane pid on a procfs system is transient.
    if not proc_fs_available():
        return None
    pid = pane_pid_for_session(session_name)
    if pid is None:
        return set()  # transient: pane not up yet → caller waits, not fallback
    return process_tree_rollout_ids(pid, sessions_dir)


def current_pane_id() -> str | None:
    """Return the tmux pane id of the current process, or None."""
    if not in_tmux():
        return None
    try:
        out = subprocess.check_output(
            ["tmux", "display-message", "-p", "#{pane_id}"],
            stderr=subprocess.DEVNULL,
        )
        return out.decode().strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def current_session_name() -> str | None:
    """Return the name of the tmux session we're in, or None."""
    if not in_tmux():
        return None
    try:
        out = subprocess.check_output(
            ["tmux", "display-message", "-p", "#{session_name}"],
            stderr=subprocess.DEVNULL,
        )
        return out.decode().strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def current_session_id() -> str | None:
    """Return the immutable tmux session ID for the current pane."""
    try:
        out = subprocess.check_output(
            ["tmux", "display-message", "-p", "#{session_id}"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return out or None


def pane_identity(pane_id: str) -> PaneIdentity | None:
    """Return identity and current location for *pane_id*.

    Unlike UI-only helpers this intentionally works outside tmux. Startup
    recovery runs before the CLI attaches to (or creates) its outer session.
    """
    fmt = (
        "#{pane_id}\t#{pane_pid}\t#{session_name}\t#{session_id}\t"
        "#{window_id}\t#{pane_dead}\t#{pane_width}\t#{pane_height}"
        "\t#{pane_dead_status}\t#{pane_dead_signal}"
    )
    try:
        raw = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", pane_id, fmt],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        fields = raw.split("\t")
        if not 8 <= len(fields) <= 10 or fields[5] not in ("0", "1"):
            return None
        dead = fields[5] == "1"
        failure = None
        if dead:
            for label, value in zip(("status", "signal"), fields[8:]):
                if re.fullmatch(r"[1-9][0-9]{0,2}", value):
                    failure = f"{label} {value}"
        # tmux 3.8 leaves ``pane_pid`` empty after a pane dies. Keep zero as
        # an internal dead-pane sentinel so callers can still identify and
        # reap the exact remain-on-exit pane; live panes retain positive PIDs.
        pane_pid = 0 if dead and not fields[1] else int(fields[1])
        if pane_pid < 0 or (not dead and pane_pid == 0):
            return None
        return PaneIdentity(
            pane_id=fields[0],
            pane_pid=pane_pid,
            session_name=fields[2],
            session_id=fields[3],
            window_id=fields[4],
            dead=dead,
            width=int(fields[6]),
            height=int(fields[7]),
            exit_failure=failure,
        )
    except (OSError, subprocess.CalledProcessError, UnicodeError, ValueError):
        return None


_WINDOW_OPTION_RE = re.compile(r"@[A-Za-z0-9_.-]+\Z")


def _tmux_state_snapshot(
    window_options: tuple[str, ...],
    *,
    session_name: str | None,
    commands: tuple[tuple[str, ...], ...] = (),
) -> TmuxStateSnapshot | None:
    if any(not _WINDOW_OPTION_RE.fullmatch(name) for name in window_options):
        return None
    fields = (
        "#{session_name}",
        "#{session_id}",
        "#{session_attached}",
        "#{window_id}",
        "#{pane_id}",
        "#{pane_pid}",
        "#{pane_dead}",
        "#{pane_width}",
        "#{pane_height}",
        *(f"#{{{name}}}" for name in window_options),
    )
    argv = ["tmux"]
    for command in commands:
        argv.extend((*command, ";"))
    argv.append("list-panes")
    if session_name is None:
        argv.append("-a")
    else:
        argv.extend(("-s", "-t", session_name))
    argv.extend(("-F", "\t".join(fields)))
    try:
        text = subprocess.check_output(
            argv, stderr=subprocess.DEVNULL).decode().rstrip("\n")
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    if not text:
        return None

    grouped: dict[
        tuple[str, str], dict[str, object]
    ] = {}
    physical_panes: dict[tuple[str, str], PaneIdentity] = {}
    option_values: dict[tuple[str, str], str | None] = {}
    expected = 9 + len(window_options)
    try:
        for raw in text.splitlines():
            values = raw.split("\t")
            if len(values) != expected:
                return None
            (
                actual_name,
                session_id,
                attached_raw,
                window_id,
                pane_id,
                pane_pid_raw,
                dead_raw,
                width_raw,
                height_raw,
                *options_raw,
            ) = values
            if (
                not actual_name
                or not session_id
                or not window_id
                or not pane_id
                or dead_raw not in {"0", "1"}
            ):
                return None
            attached = int(attached_raw)
            dead = dead_raw == "1"
            pane_pid = (
                0 if dead and not pane_pid_raw else int(pane_pid_raw)
            )
            pane = PaneIdentity(
                pane_id=pane_id,
                pane_pid=pane_pid,
                session_name=actual_name,
                session_id=session_id,
                window_id=window_id,
                dead=dead,
                width=int(width_raw),
                height=int(height_raw),
            )
            if (attached < 0
                    or (pane.dead and pane.pane_pid < 0)
                    or (not pane.dead and pane.pane_pid <= 0)
                    or pane.width <= 0 or pane.height <= 0):
                return None
            key = (actual_name, session_id)
            group = grouped.setdefault(
                key,
                {"attached": attached, "windows": {}, "panes": {}},
            )
            if group["attached"] != attached:
                return None
            windows = group["windows"]
            panes = group["panes"]
            assert isinstance(windows, dict) and isinstance(panes, dict)
            windows[window_id] = None
            previous = panes.get(pane_id)
            if previous is not None and previous != pane:
                return None
            panes[pane_id] = pane
            physical_key = (pane_id, window_id)
            physical_previous = physical_panes.get(physical_key)
            if physical_previous is not None and (
                physical_previous.pane_pid != pane.pane_pid
                or physical_previous.dead != pane.dead
                or physical_previous.width != pane.width
                or physical_previous.height != pane.height
            ):
                return None
            physical_panes[physical_key] = pane
            for name, value in zip(window_options, options_raw):
                option_key = (window_id, name)
                decoded = value or None
                if (
                    option_key in option_values
                    and option_values[option_key] != decoded
                ):
                    return None
                option_values[option_key] = decoded
    except (TypeError, ValueError):
        return None

    topologies: list[SessionTopology] = []
    for (actual_name, session_id), group in grouped.items():
        windows = group["windows"]
        panes = group["panes"]
        assert isinstance(windows, dict) and isinstance(panes, dict)
        topologies.append(SessionTopology(
            session_name=actual_name,
            session_id=session_id,
            attached_clients=int(group["attached"]),
            window_ids=tuple(windows),
            panes=tuple(panes.values()),
        ))
    return TmuxStateSnapshot(
        topologies=tuple(topologies),
        panes=tuple(physical_panes.values()),
        window_options=tuple(
            (window, name, value)
            for (window, name), value in option_values.items()
        ),
    )


def tmux_state_snapshot(
    window_options: tuple[str, ...] = (),
) -> TmuxStateSnapshot | None:
    """Capture every live session/pane and selected markers in one query."""
    return _tmux_state_snapshot(window_options, session_name=None)


def session_topology(session_name: str) -> SessionTopology | None:
    """Return one exact topology using a single tmux client invocation."""
    snapshot = _tmux_state_snapshot((), session_name=session_name)
    if snapshot is None or len(snapshot.topologies) != 1:
        return None
    return snapshot.topologies[0]


def run_command_queue(commands: tuple[tuple[str, ...], ...]) -> bool:
    """Run an ordered tmux command queue; tmux stops at the first failure."""
    if not commands or any(not command for command in commands):
        return False
    argv = ["tmux"]
    for index, command in enumerate(commands):
        if index:
            argv.append(";")
        argv.extend(command)
    try:
        subprocess.check_call(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def _guarded_window_command(
    guards: tuple[tuple[str, str, str], ...],
    commands: tuple[tuple[str, ...], ...],
) -> tuple[str, ...]:
    """Build a queue that runs only while every window marker owns its transaction.

    The transaction token is an opaque lowercase hex UUID generated by
    Railmux. A false guard performs no mutation. The caller verifies the
    resulting topology separately.
    """
    if (
        not guards
        or not commands
        or any(
            not re.fullmatch(r"[0-9a-f]{16,64}", token)
            or not _WINDOW_OPTION_RE.fullmatch(name)
            for _window, name, token in guards
        )
    ):
        return ()
    command = " ; ".join(shlex.join(list(item)) for item in commands)
    for window, name, token in reversed(guards):
        pattern = f'*"transaction_id":"{token}"*'
        condition = f"#{{m:{pattern},#{{{name}}}}}"
        command = shlex.join([
            "if-shell", "-F", "-t", window,
            condition, command, "run-shell 'exit 1'",
        ])
    return tuple(shlex.split(command))


def run_guarded_window_transaction(
    guards: tuple[tuple[str, str, str], ...],
    commands: tuple[tuple[str, ...], ...],
) -> bool:
    return run_command_queue((_guarded_window_command(guards, commands),))


def swap_and_snapshot(
    commands: tuple[tuple[str, ...], ...],
    window_options: tuple[str, ...],
    *,
    guards: tuple[tuple[str, str, str], ...] | None = None,
) -> TmuxStateSnapshot | None:
    """Read the post-swap topology in the same tmux client as the move."""
    if guards is not None:
        commands = (_guarded_window_command(guards, commands),)
    if not commands or not all(commands):
        return None
    snapshot = _tmux_state_snapshot(window_options, session_name=None, commands=commands)
    if snapshot is None:
        # A failed queue can still have moved a pane. Retry only the read.
        return tmux_state_snapshot(window_options)
    return snapshot


def detached_single_pane_start_command(
    session_name: str,
    *,
    session_id: str,
    pane_id: str,
) -> str | None:
    """Return a detached session's immutable launch command after revalidation.

    This is intentionally narrower than a general pane query.  It is used only
    to migrate pre-marker Railmux agent sessions, so a name match is not enough:
    the session must still be detached, contain exactly one live pane, and have
    the same immutable tmux session/pane identities observed by discovery.
    """
    topology = session_topology(session_name)
    pane = topology.single_live_pane if topology is not None else None
    if (topology is None or topology.attached_clients != 0 or pane is None
            or topology.session_id != session_id
            or pane.session_id != session_id or pane.pane_id != pane_id):
        return None
    try:
        command = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", pane_id,
             "#{pane_start_command}"],
            stderr=subprocess.DEVNULL,
        ).decode().rstrip("\n")
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    # Close the query race: the immutable objects must still identify the same
    # live pane after reading its command.  Width/height may legitimately move.
    current = pane_identity(pane_id)
    if (not command or current is None or current.dead
            or current.pane_id != pane.pane_id
            or current.pane_pid != pane.pane_pid
            or current.session_id != pane.session_id
            or current.window_id != pane.window_id):
        return None
    return command


def session_ids() -> frozenset[str] | None:
    """Return all immutable tmux session IDs, including outside tmux."""
    try:
        text = subprocess.check_output(
            ["tmux", "list-sessions", "-F", "#{session_id}"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    return frozenset(line for line in text.splitlines() if line)


def session_has_window(session_name: str, window_id: str) -> bool:
    try:
        text = subprocess.check_output(
            ["tmux", "list-windows", "-t", session_name, "-F", "#{window_id}"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return False
    return window_id in text.splitlines()


def list_panes() -> list[str]:
    """Return list of pane ids in the current window."""
    if not in_tmux():
        return []
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-F", "#{pane_id}"],
            stderr=subprocess.DEVNULL,
        )
        text = out.decode().strip()
        return text.splitlines() if text else []
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []


def pane_size(pane_id: str) -> tuple[int, int] | None:
    """Return ``(width, height)`` for an outer display pane."""
    try:
        out = subprocess.check_output(
            [
                "tmux", "display-message", "-p", "-t", pane_id,
                "#{pane_width}\t#{pane_height}",
            ],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        raw_width, raw_height = out.split("\t", 1)
        width, height = int(raw_width), int(raw_height)
        if width <= 0 or height <= 0:
            return None
        return width, height
    except (OSError, subprocess.CalledProcessError, UnicodeError, ValueError):
        return None


def window_size(pane_id: str) -> tuple[int, int] | None:
    """Return the drawable outer-window size containing *pane_id*.

    This is deliberately different from :func:`pane_size`: a process running
    in Railmux's sidebar sees only that pane's TTY dimensions, while layout
    suitability depends on the full tmux window shared by the sidebar and
    agent workspace.
    """
    try:
        out = subprocess.check_output(
            [
                "tmux", "display-message", "-p", "-t", pane_id,
                "#{window_width}\t#{window_height}",
            ],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        raw_width, raw_height = out.split("\t", 1)
        width, height = int(raw_width), int(raw_height)
        if width <= 0 or height <= 0:
            return None
        return width, height
    except (OSError, subprocess.CalledProcessError, UnicodeError, ValueError):
        return None


def use_smallest_window_size(pane_id: str) -> bool:
    """Keep a shared Railmux window within every attached client's viewport.

    tmux before 2.9 already uses the smallest attached client and does not
    expose ``window-size``. Newer releases default to activity-sensitive sizing,
    so set the option only on this managed window.
    """
    if tmux_version() < (2, 9):
        return True
    try:
        subprocess.check_call(
            [
                "tmux", "set-window-option", "-t", pane_id,
                "window-size", "smallest",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def resize_session_window(session_name: str, width: int, height: int) -> bool:
    """Pre-size a detached agent window before a nested client attaches.

    Detached tmux sessions commonly start at 80x24. Attaching one directly to a
    differently-sized outer pane sends an immediate resize to the agent TUI,
    which can replay/reflow a long Codex transcript visibly. Matching the inner
    window first makes the subsequent attach size-stable.
    """
    if width <= 0 or height <= 0:
        return False
    try:
        subprocess.check_call(
            [
                "tmux", "resize-window", "-t", session_name,
                "-x", str(width), "-y", str(height),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def session_attached_count(session_name: str) -> int | None:
    """Number of clients attached to *session_name*, or None on probe failure."""
    try:
        out = subprocess.check_output(
            [
                "tmux", "display-message", "-p", "-t", session_name,
                "#{session_attached}",
            ],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        count = int(out)
        return count if count >= 0 else None
    except (OSError, subprocess.CalledProcessError, UnicodeError, ValueError):
        return None


def wait_session_detached(session_name: str, timeout: float = 1.0) -> bool:
    """Wait for all clients to detach from *session_name*."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if session_attached_count(session_name) == 0:
            return True
        time.sleep(0.02)
    return session_attached_count(session_name) == 0


def swap_panes(source_pane: str, target_pane: str) -> bool:
    """Swap two panes without changing either window's active pane.

    ``swap-pane`` normally follows one of the moved panes and can therefore
    undo a mouse click that just focused the Railmux sidebar.  Display focus is
    owned by the caller's explicit ``select-pane`` path, so every transport
    swap uses ``-d`` to preserve the current active panes.
    """
    try:
        subprocess.check_call(
            ["tmux", "swap-pane", "-d", "-s", source_pane, "-t", target_pane],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def create_grouped_session(name: str, target_session: str) -> bool:
    """Create a detached session sharing *target_session*'s windows.

    A grouped session adds no pane or PTY. It is the second owner that keeps a
    display window alive if the original outer session is killed directly.
    """
    try:
        subprocess.check_call(
            ["tmux", "new-session", "-d", "-t", target_session, "-s", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def set_session_user_option(
    target_session: str, name: str, value: str | None,
) -> bool:
    args = ["tmux", "set-option", "-t", target_session]
    if value is None:
        args.extend(["-u", name])
    else:
        args.extend([name, value])
    try:
        subprocess.check_call(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def show_session_user_option(target_session: str, name: str) -> str | None:
    try:
        value = subprocess.check_output(
            ["tmux", "show-options", "-v", "-t", target_session, name],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    return value or None


def fit_session_to_pane(session_name: str, pane_id: str) -> bool:
    """Best-effort size synchronization used immediately before attach.

    Only detached sessions are resized. An independently attached client owns
    its current dimensions and must not be disrupted merely because Railmux is
    about to become another client.
    """
    if session_attached_count(session_name) != 0:
        return False
    size = pane_size(pane_id)
    return bool(size and resize_session_window(session_name, *size))


def split_window_h(cmd: str = "", target: str | None = None,
                   size_percent: int | None = None,
                   size_cells: int | None = None,
                   detached: bool = False) -> str | None:
    """Create a horizontal split (new pane to the right). Returns the new pane id.

    `size_percent` sets the new (right) pane's width as a percentage of the
    parent pane. E.g. size_percent=70 → Railmux on the left at 30%, agent
    pane on the right at 70%.
    `size_cells` sets its exact width and is mutually exclusive with
    `size_percent`.
    """
    if not in_tmux():
        return None
    if size_percent is not None and size_cells is not None:
        return None
    args = ["tmux", "split-window", "-h", "-P", "-F", "#{pane_id}"]
    if detached:
        args.append("-d")
    if size_cells is not None:
        args.extend(["-l", str(max(1, size_cells))])
    elif size_percent is not None:
        # `-l <N>%` is only understood by tmux >= 3.1. Older tmux (e.g. 2.7,
        # shipped on many stable distros) rejects it with "size invalid" and
        # the split silently fails, so the agent pane never opens. Fall back
        # to the pre-3.1 `-p <N>` percentage flag there.
        if tmux_version() >= (3, 1):
            args.extend(["-l", f"{size_percent}%"])
        else:
            args.extend(["-p", str(size_percent)])
    if target:
        args.extend(["-t", target])
    if cmd:
        args.append(cmd)
    try:
        out = subprocess.check_output(args, stderr=subprocess.DEVNULL)
        return out.decode().strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def split_window_v(cmd: str = "", target: str | None = None,
                   size_percent: int | None = None,
                   detached: bool = False) -> str | None:
    """Create a vertical split (new pane below). Returns the new pane id."""
    if not in_tmux():
        return None
    args = ["tmux", "split-window", "-v", "-P", "-F", "#{pane_id}"]
    if detached:
        args.append("-d")
    if size_percent is not None:
        if tmux_version() >= (3, 1):
            args.extend(["-l", f"{size_percent}%"])
        else:
            args.extend(["-p", str(size_percent)])
    if target:
        args.extend(["-t", target])
    if cmd:
        args.append(cmd)
    try:
        out = subprocess.check_output(args, stderr=subprocess.DEVNULL)
        return out.decode().strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def create_dual_pane_layout(
    primary_cmd: str,
    secondary_cmd: str,
    *,
    target: str,
    layout: str,
    agent_width: int,
    secondary_extent: int,
) -> tuple[str, str] | None:
    """Create an exact two-pane agent skeleton in one tmux command queue.

    The first split establishes the final sidebar width.  The second splits
    that new agent region and the last command returns focus to *target*.
    Keeping the geometry changes in one queue lets tmux repaint an attached
    client from the completed topology instead of exposing each intermediate
    split during workspace restore.
    """
    if (not in_tmux()
            or layout not in {"side-by-side", "stacked"}
            or agent_width < 1
            or secondary_extent < 1):
        return None
    secondary_flag = "-h" if layout == "side-by-side" else "-v"
    args = [
        "tmux",
        "split-window", "-h", "-P", "-F",
        "railmux-primary:#{pane_id}",
        "-l", str(agent_width),
        "-t", target,
        primary_cmd,
        ";",
        "split-window", secondary_flag, "-P", "-F",
        "railmux-secondary:#{pane_id}",
        "-l", str(secondary_extent),
        secondary_cmd,
        ";",
        "select-pane", "-t", target,
    ]
    try:
        result = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None

    created: dict[str, str] = {}
    for line in result.stdout.splitlines():
        label, separator, pane_id = line.partition(":")
        if (separator and label in {"railmux-primary", "railmux-secondary"}
                and re.fullmatch(r"%[0-9]+", pane_id)):
            created[label] = pane_id
    primary = created.get("railmux-primary")
    secondary = created.get("railmux-secondary")
    if (result.returncode == 0 and primary is not None
            and secondary is not None and primary != secondary):
        return primary, secondary

    # A later command can fail after the first empty surface was created.
    # Remove only pane IDs emitted by this exact queue, then restore the
    # controller focus so the ordinary sequential fallback starts cleanly.
    for pane_id in set(created.values()):
        kill_pane(pane_id)
    select_pane(target)
    return None


def respawn_pane(pane_id: str, cmd: str) -> bool:
    """Replace the running command in `pane_id` with `cmd`. -k kills any existing process."""
    try:
        subprocess.check_call(
            ["tmux", "respawn-pane", "-k", "-t", pane_id, cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def kill_pane(pane_id: str) -> bool:
    try:
        subprocess.check_call(
            ["tmux", "kill-pane", "-t", pane_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def local_window_option(name: str) -> tuple[bool, str | None]:
    """Return an explicitly-set current-window option.

    The boolean distinguishes a successful empty result (the option is
    inherited) from a failed tmux query.  This lets temporary UI treatments
    restore inheritance with ``set-window-option -u`` instead of pinning the
    current global value as a new local override.
    """
    if not in_tmux():
        return False, None
    try:
        value = subprocess.check_output(
            ["tmux", "show-window-options", "-v", name],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        return True, value or None
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return False, None


def set_window_option(name: str, value: str | None) -> bool:
    """Set or unset *name* on the current window.

    Used by railmux to enable a visible border highlight on the active tmux
    pane (so the agent pane lights up the same way Railmux's Urwid panes do
    when focused) without leaking the setting into the user's other windows.
    ``None`` removes the local override and restores inheritance.
    """
    if not in_tmux():
        return False
    args = ["tmux", "set-window-option"]
    if value is None:
        args.extend(["-u", name])
    else:
        args.extend([name, value])
    try:
        subprocess.check_call(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def set_window_border_styles(inactive: str, active: str) -> bool:
    """Set inactive and active border styles in one window-scoped tmux call."""
    if not in_tmux():
        return False
    try:
        subprocess.check_call(
            [
                "tmux", "set-window-option", "pane-border-style", inactive,
                ";", "set-window-option", "pane-active-border-style", active,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def window_border_styles() -> tuple[bool, tuple[str, str] | None]:
    """Return the effective inactive and active border styles in one query."""
    if not in_tmux():
        return False, None
    try:
        value = subprocess.check_output(
            [
                "tmux", "display-message", "-p",
                "#{pane-border-style}\t#{pane-active-border-style}",
            ],
            stderr=subprocess.DEVNULL,
        ).decode().rstrip("\n")
        inactive, active = value.split("\t", 1)
        return True, (inactive, active)
    except (
        OSError,
        subprocess.CalledProcessError,
        UnicodeError,
        ValueError,
    ):
        return False, None


def set_window_border_style(value: str) -> bool:
    """Paint active and inactive border segments with one continuous colour."""
    return set_window_border_styles(value, value)


def select_pane(pane_id: str) -> bool:
    try:
        subprocess.check_call(
            ["tmux", "select-pane", "-t", pane_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def active_pane_id(target: str) -> str | None:
    """Return the active pane in *target*'s window."""
    if not in_tmux():
        return None
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-t", target, "-F",
             "#{?pane_active,#{pane_id},}"],
            stderr=subprocess.DEVNULL,
        ).decode()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    active = [line for line in out.splitlines() if line]
    return active[0] if len(active) == 1 else None


def last_pane_id(target: str) -> str | None:
    """Return the previously active pane in *target*'s window."""
    if not in_tmux():
        return None
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-t", target, "-F",
             "#{?pane_last,#{pane_id},}"],
            stderr=subprocess.DEVNULL,
        ).decode()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    previous = [line for line in out.splitlines() if line]
    return previous[0] if len(previous) == 1 else None


def toggle_pane_zoom(pane_id: str) -> bool:
    """Toggle tmux zoom for one explicit pane."""
    try:
        subprocess.check_call(
            ["tmux", "resize-pane", "-Z", "-t", pane_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def resize_pane(pane_id: str, direction: str, amount: int) -> bool:
    """Resize a pane. direction is -L/-R/-U/-D (tmux flags)."""
    try:
        subprocess.check_call(
            ["tmux", "resize-pane", "-t", pane_id, direction, str(amount)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def resize_pane_width(pane_id: str, width: int) -> bool:
    """Set one pane to an exact positive width in cells."""
    if width <= 0:
        return False
    try:
        subprocess.check_call(
            ["tmux", "resize-pane", "-t", pane_id, "-x", str(width)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def resize_pane_height(pane_id: str, height: int) -> bool:
    """Set one pane to an exact positive height in cells."""
    if height <= 0:
        return False
    try:
        subprocess.check_call(
            ["tmux", "resize-pane", "-t", pane_id, "-y", str(height)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def pane_alive(pane_id: str) -> bool:
    """True if the pane id still exists in any window."""
    if not in_tmux():
        return False
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-a", "-F", "#{pane_id}"],
            stderr=subprocess.DEVNULL,
        )
        text = out.decode().strip()
        ids = text.splitlines() if text else []
        return pane_id in ids
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def pane_process_alive(pane_id: str) -> bool:
    """True only while *pane_id* exists and its child process is still live."""
    if not in_tmux():
        return False
    try:
        result = subprocess.run(
            ["tmux", "display-message", "-p", "-t", pane_id, "#{pane_dead}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1,
        )
        return result.returncode == 0 and result.stdout.strip() == "0"
    except (subprocess.SubprocessError, OSError):
        return False


def session_pane_id(session_name: str) -> str | None:
    """Return the first pane id in *session_name*.

    Each detached agent session currently owns one pane. Keeping this lookup
    here makes the distinction between the outer display pane and the inner
    agent pane explicit for mouse/copy-mode handling.
    """
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-t", session_name, "-F", "#{pane_id}"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return out.splitlines()[0] if out else None


def start_scroll_agent(session_name: str, cmd: str) -> str | None:
    """Start a detached scroll-coalescing agent and return its pane id."""
    try:
        out = subprocess.check_output(
            ["tmux", "new-session", "-d", "-P", "-F", "#{pane_id}",
             "-s", session_name, cmd],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        return out or None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def set_scroll_agent_target(agent_pane_id: str, target_pane_id: str) -> bool:
    """Tell a running scroll agent which inner provider pane is visible."""
    try:
        subprocess.check_call(
            ["tmux", "send-keys", "-l", "-t", agent_pane_id,
             f"T{target_pane_id}\n"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def set_window_user_option(target_window: str, name: str, value: str | None) -> bool:
    """Set or unset a user option on *target_window*.

    Railmux's detached agent sessions contain one pane per window, so a window
    marker is equivalent to a pane marker for this feature. Unlike pane-scoped
    options (``set-option -p``), window user options work on tmux 2.7.
    """
    args = ["tmux", "set-window-option", "-t", target_window]
    if value is None:
        args.extend(["-u", name])
    else:
        args.extend([name, value])
    try:
        subprocess.check_call(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def show_window_user_option(target_window: str, name: str) -> str | None:
    try:
        value = subprocess.check_output(
            ["tmux", "show-window-options", "-v", "-t", target_window, name],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    return value or None


def list_window_user_options(names: tuple[str, ...]) -> list[tuple[str, ...]] | None:
    """Return window IDs plus selected user-option values server-wide.

    Linked windows may be listed once per owning session; callers should dedupe
    identical records by window/transaction identity.
    """
    if not names:
        return []
    fmt = "\t".join(("#{window_id}", *(f"#{{{name}}}" for name in names)))
    try:
        text = subprocess.check_output(
            ["tmux", "list-windows", "-a", "-F", fmt],
            stderr=subprocess.DEVNULL,
        ).decode().rstrip("\n")
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    rows: list[tuple[str, ...]] = []
    for line in text.splitlines():
        fields = tuple(line.split("\t"))
        if len(fields) != len(names) + 1:
            return None
        rows.append(fields)
    return rows


def set_pane_user_option(target_pane: str, name: str,
                         value: str | None) -> bool:
    """Set a pane-local user option (available in tmux 3.0 and newer)."""
    if tmux_version() < (3, 0):
        return False
    args = ["tmux", "set-option", "-p", "-t", target_pane]
    if value is None:
        args.extend(["-u", name])
    else:
        args.extend([name, value])
    try:
        subprocess.check_call(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def pane_user_option(target_pane: str, name: str) -> str | None:
    """Read one pane-local user option, returning ``None`` when unavailable."""
    try:
        value = subprocess.check_output(
            ["tmux", "show-options", "-pv", "-t", target_pane, name],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    return value or None


def unset_pane_user_option_if_value(target_pane: str, name: str,
                                    expected: str) -> bool:
    """Unset a pane option only when Railmux still owns its exact value."""
    try:
        current = subprocess.check_output(
            ["tmux", "show-options", "-pv", "-t", target_pane, name],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return False
    if current != expected:
        return False
    return set_pane_user_option(target_pane, name, None)


def selection_pane_state(pane_id: str) -> SelectionPaneState | None:
    """Read one pane's selection state with a single tmux query."""
    fmt = (
        "#{pane_id}\t#{pane_in_mode}\t"
        f"#{{{RAILMUX_SELECTION_KEY_OPTION}}}\t"
        f"#{{{RAILMUX_SELECTION_PEER_OPTION}}}\t"
        f"#{{{RAILMUX_SELECTION_FROZEN_OPTION}}}"
    )
    try:
        raw = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", pane_id, fmt],
            stderr=subprocess.DEVNULL,
        ).decode().rstrip("\n")
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    return _parse_selection_pane_state(raw)


def list_selection_pane_states() -> tuple[SelectionPaneState, ...] | None:
    """Read selection state for every pane using one tmux process."""
    fmt = (
        "#{pane_id}\t#{pane_in_mode}\t"
        f"#{{{RAILMUX_SELECTION_KEY_OPTION}}}\t"
        f"#{{{RAILMUX_SELECTION_PEER_OPTION}}}\t"
        f"#{{{RAILMUX_SELECTION_FROZEN_OPTION}}}"
    )
    try:
        text = subprocess.check_output(
            ["tmux", "list-panes", "-a", "-F", fmt],
            stderr=subprocess.DEVNULL,
        ).decode().rstrip("\n")
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    rows: list[SelectionPaneState] = []
    for line in text.splitlines():
        row = _parse_selection_pane_state(line)
        if row is None:
            return None
        rows.append(row)
    return tuple(rows)


def cleanup_stale_selection_markers(live_panes: frozenset[str]) -> None:
    """Release markers whose exact Railmux controller pane is gone."""
    if tmux_version() < (3, 0):
        return
    states = list_selection_pane_states()
    if states is None:
        return
    for state in states:
        if (state.frozen_by is not None
                and _SELECTION_KEY_RE.fullmatch(state.frozen_by)
                and state.frozen_by.split(":", 1)[0] not in live_panes):
            release_selection_peer(state.pane_id, state.frozen_by)
        key = state.selection_key
        if (key is None or not _SELECTION_KEY_RE.fullmatch(key)
                or key.split(":", 1)[0] in live_panes):
            continue
        unset_pane_user_option_if_value(
            state.pane_id, RAILMUX_SELECTION_KEY_OPTION, key)
        if state.peer_pane_id is not None:
            unset_pane_user_option_if_value(
                state.pane_id, RAILMUX_SELECTION_PEER_OPTION,
                state.peer_pane_id)


def _parse_selection_pane_state(raw: str) -> SelectionPaneState | None:
    fields = raw.split("\t")
    if len(fields) != 5 or not fields[0].startswith("%"):
        return None
    if fields[1] not in {"0", "1"}:
        return None
    return SelectionPaneState(
        pane_id=fields[0],
        in_mode=fields[1] == "1",
        selection_key=fields[2] or None,
        peer_pane_id=fields[3] or None,
        frozen_by=fields[4] or None,
    )


_PANE_ID_RE = re.compile(r"^%\d+$")
_WINDOW_ID_RE = re.compile(r"^@\d+$")
_SELECTION_KEY_RE = re.compile(r"^%\d+:(?:primary|secondary)$")


def termux_tap_route(pane_id: str) -> TermuxTapRoute | None:
    """Return one live pane-relative cursor route for local Termux taps."""
    if tmux_version() < (3, 0) or not _PANE_ID_RE.fullmatch(pane_id):
        return None
    fmt = (
        "#{pane_id}\t#{window_id}\t#{cursor_y}\t#{pane_height}\t"
        "#{pane_in_mode}\t#{pane_dead}\t"
        f"#{{{RAILMUX_SELECTION_FROZEN_OPTION}}}"
    )
    try:
        raw = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", pane_id, fmt],
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        ).rstrip("\n")
        fields = raw.split("\t")
        if len(fields) != 7:
            return None
        actual_pane, window_id, cursor, height, in_mode, dead, frozen = fields
        cursor_y = int(cursor)
        pane_height = int(height)
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        UnicodeError,
        ValueError,
    ):
        return None
    if (
        actual_pane != pane_id
        or not _WINDOW_ID_RE.fullmatch(window_id)
        or pane_height <= 0
        or not 0 <= cursor_y < pane_height
        or in_mode not in {"0", "1"}
        or dead not in {"0", "1"}
    ):
        return None
    return TermuxTapRoute(
        pane_id=actual_pane,
        window_id=window_id,
        cursor_y=cursor_y,
        pane_height=pane_height,
        in_mode=in_mode == "1",
        dead=dead == "1",
        frozen_by=frozen or None,
    )


def publish_termux_tap_route(
    target_window: str,
    route: TermuxTapRoute,
    workspace_size: tuple[int, int],
) -> bool:
    """Atomically publish rows first and pane authority last."""
    if (
        not _WINDOW_ID_RE.fullmatch(target_window)
        or not _PANE_ID_RE.fullmatch(route.pane_id)
        or route.window_id != target_window
    ):
        return False
    width, height = workspace_size
    if width <= 0 or height <= 0:
        return False
    rows = tuple(
        min(route.pane_height - 1, max(0, route.cursor_y + offset))
        for offset in (-1, 0, 1)
    )
    commands: list[str] = [
        "tmux", "set-window-option", "-t", target_window,
        RAILMUX_TERMUX_TAP_ROW_OPTIONS[0], str(rows[0]),
    ]
    for name, value in (
        (RAILMUX_TERMUX_TAP_ROW_OPTIONS[1], str(rows[1])),
        (RAILMUX_TERMUX_TAP_ROW_OPTIONS[2], str(rows[2])),
        (RAILMUX_TERMUX_TAP_WIDTH_OPTION, str(width)),
        (RAILMUX_TERMUX_TAP_HEIGHT_OPTION, str(height)),
        (RAILMUX_TERMUX_TAP_PANE_OPTION, route.pane_id),
    ):
        commands.extend([
            ";", "set-window-option", "-t", target_window, name, value,
        ])
    try:
        subprocess.check_call(
            commands,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def clear_termux_tap_route(
    target_window: str,
    *,
    expected_pane: str | None = None,
) -> bool:
    """Clear only this App's published tap authority from one window."""
    if not _WINDOW_ID_RE.fullmatch(target_window):
        return False
    if expected_pane is not None and show_window_user_option(
        target_window, RAILMUX_TERMUX_TAP_PANE_OPTION
    ) != expected_pane:
        return False
    names = (
        RAILMUX_TERMUX_TAP_PANE_OPTION,
        *RAILMUX_TERMUX_TAP_ROW_OPTIONS,
        RAILMUX_TERMUX_TAP_WIDTH_OPTION,
        RAILMUX_TERMUX_TAP_HEIGHT_OPTION,
    )
    commands = [
        "tmux", "set-window-option", "-u", "-t", target_window, names[0]
    ]
    for name in names[1:]:
        commands.extend([
            ";", "set-window-option", "-u", "-t", target_window, name,
        ])
    try:
        subprocess.check_call(
            commands,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def termux_tap_armed_value(target_window: str) -> str | None:
    if not _WINDOW_ID_RE.fullmatch(target_window):
        return None
    return show_window_user_option(
        target_window, RAILMUX_TERMUX_TAP_ARMED_OPTION
    )


def restore_termux_tap_mouse(
    target_window: str,
    *,
    expected_armed: str | None = None,
) -> bool:
    """Disarm one matching handoff and restore the session mouse option."""
    if not _WINDOW_ID_RE.fullmatch(target_window):
        return False
    if expected_armed is not None and (
        termux_tap_armed_value(target_window) != expected_armed
    ):
        return False
    try:
        subprocess.check_call(
            [
                "tmux", "set-option", "-t", target_window, "mouse", "on",
                ";", "set-window-option", "-u", "-t", target_window,
                RAILMUX_TERMUX_TAP_ARMED_OPTION,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def reassert_termux_tap_mouse(target_window: str) -> bool:
    """Force Termux to observe a fresh DEC mouse disable/enable pair."""
    if not _WINDOW_ID_RE.fullmatch(target_window):
        return False
    try:
        subprocess.check_call(
            [
                "tmux", "set-option", "-t", target_window, "mouse", "off",
                ";", "set-option", "-t", target_window, "mouse", "on",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def freeze_selection_peer(peer_pane_id: str, selection_key: str) -> bool:
    """Freeze a sibling's display unless it is already user-controlled."""
    if (not _PANE_ID_RE.fullmatch(peer_pane_id)
            or not _SELECTION_KEY_RE.fullmatch(selection_key)):
        return False
    condition = (
        "#{&&:#{==:#{pane_in_mode},0},"
        "#{||:"
        f"#{{==:#{{{RAILMUX_SELECTION_FROZEN_OPTION}}},}},"
        f"#{{==:#{{{RAILMUX_SELECTION_FROZEN_OPTION}}},{selection_key}}}"
        "}}"
    )
    action = (
        f"set-option -p -t {peer_pane_id} "
        f"{RAILMUX_SELECTION_FROZEN_OPTION} '{selection_key}' ; "
        f"copy-mode -t {peer_pane_id}"
    )
    try:
        subprocess.check_call(
            ["tmux", "if-shell", "-F", "-t", peer_pane_id,
             condition, action],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def release_selection_peer(peer_pane_id: str, selection_key: str) -> bool:
    """Resume only a sibling frozen by this exact Railmux selection."""
    if (not _PANE_ID_RE.fullmatch(peer_pane_id)
            or not _SELECTION_KEY_RE.fullmatch(selection_key)):
        return False
    condition = (
        f"#{{==:#{{{RAILMUX_SELECTION_FROZEN_OPTION}}},{selection_key}}}"
    )
    action = (
        f"if-shell -F -t {peer_pane_id} '#{{pane_in_mode}}' "
        f"'send-keys -X -t {peer_pane_id} cancel' '' ; "
        f"set-option -p -u -t {peer_pane_id} "
        f"{RAILMUX_SELECTION_FROZEN_OPTION}"
    )
    try:
        subprocess.check_call(
            ["tmux", "if-shell", "-F", "-t", peer_pane_id,
             condition, action],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def wait_window_user_option(target_window: str, name: str, value: str,
                            timeout: float = 1.0) -> bool:
    """Wait until a tmux window user option reaches *value*."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            current = subprocess.check_output(
                ["tmux", "show-window-options", "-v", "-t", target_window, name],
                stderr=subprocess.DEVNULL,
            ).decode().strip()
            if current == value:
                return True
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass
        time.sleep(0.02)
    return False


_SCROLL_TABLES = ("copy-mode", "copy-mode-vi")
_SCROLL_KEYS = ("WheelUpPane", "WheelDownPane")
ScrollBindingBackup = dict[tuple[str, str], Optional[str]]
RootWheelBindingBackup = dict[str, Optional[str]]
RootFunctionBindingBackup = dict[str, Optional[str]]
RootRightClickBindingBackup = dict[str, Optional[str]]
RootStatusClickBindingBackup = dict[str, Optional[str]]
RootTermuxTapBindingBackup = dict[str, Optional[str]]
PrefixTargetBindingBackup = dict[str, Optional[str]]
_ROOT_WHEEL_KEYS = ("WheelUpPane", "WheelDownPane")
_ROOT_WHEEL_MARKER = "railmux-wheel-forward-v1"
_ROOT_FUNCTION_KEYS = ("F8", "F9")
_ROOT_FUNCTION_MARKER = "railmux-function-forward-v1"
_ROOT_RIGHT_CLICK_KEY = "MouseDown3Pane"
_ROOT_RIGHT_CLICK_MARKER = "railmux-right-click-forward-v1"
_ROOT_STATUS_CLICK_KEY = "MouseDown1Status"
_ROOT_STATUS_CLICK_MARKER = "railmux-status-pane-v1"
_ROOT_TERMUX_TAP_KEY = "MouseDown1Pane"
_ROOT_TERMUX_TAP_MARKER = "railmux-termux-tap-v1"
STATUS_ACTION_MODE = "railmux-mode"
STATUS_ACTION_LAYOUT = "railmux-layout"
STATUS_ACTION_COPY = "railmux-copy"
STATUS_ACTION_SIDEBAR = "railmux-sidebar"
STATUS_ACTION_RUNNING = "railmux-running"
STATUS_ACTION_PAGE_SIDEBAR = "railmux-page-r"
STATUS_ACTION_PAGE_PRIMARY = "railmux-page-1"
STATUS_ACTION_PAGE_SECONDARY = "railmux-page-2"
_ROOT_STATUS_ACTION_KEYS = {
    STATUS_ACTION_MODE: "MouseDown1Control0",
    STATUS_ACTION_LAYOUT: "MouseDown1Control1",
    STATUS_ACTION_COPY: "MouseDown1Control2",
    STATUS_ACTION_SIDEBAR: "MouseDown1Control3",
    STATUS_ACTION_RUNNING: "MouseDown1Control4",
}
_ROOT_STATUS_CLICK_KEYS = (
    _ROOT_STATUS_CLICK_KEY,
    *_ROOT_STATUS_ACTION_KEYS.values(),
)
_STATUS_ACTIONS = frozenset({
    STATUS_ACTION_MODE,
    STATUS_ACTION_LAYOUT,
    STATUS_ACTION_COPY,
    STATUS_ACTION_SIDEBAR,
    STATUS_ACTION_RUNNING,
    STATUS_ACTION_PAGE_SIDEBAR,
    STATUS_ACTION_PAGE_PRIMARY,
    STATUS_ACTION_PAGE_SECONDARY,
})
_PREFIX_TARGET_KEY = "Tab"
_PREFIX_TARGET_MARKER = "railmux-target-toggle-v1"
RAILMUX_CONTROLLER_OPTION = "@railmux_controller_pane"
RAILMUX_TARGET_OPTION = "@railmux_target_pane"
RAILMUX_HISTORY_GENERATION_OPTION = "@railmux_history_generation_v1"
# A confirmed branch transition prefixes the opaque SSH history cache epoch.
# Plain generations use native pane history; only this explicit marker permits
# the canonical transcript fallback that removes an abandoned rewind suffix.
# Only the provider-rollback-gated v3 marker authorizes transcript-backed Codex
# scrolling.  Released v1/v2 markers used rollout-shape heuristics, but Codex
# also creates identical parent/child rollouts for ordinary continuation and
# compaction.  Versioning makes both over-broad markers fail back to raw pane
# history on upgrade without touching provider files.
RAILMUX_CANONICAL_HISTORY_PREFIX = "canonical-v3:"
RAILMUX_LEGACY_CANONICAL_HISTORY_PREFIXES = (
    "canonical:",
    "canonical-v2:",
)
# tmux names function keys only through F12. Private restore routes use
# canonical xterm sequences in literal mode, so they cannot be confused with
# user input forwarded to an agent pane.
RAILMUX_HISTORY_RESTORE_KEYS = {
    "primary": ("F23", "\x1b[42~"),
    "secondary": ("F24", "\x1b[43~"),
}
# Compact status clicks must reach the controller before pane focus changes so
# it can park the visible provider, switch the zoomed page, and resume the new
# provider as one transaction.  tmux names keys only through F12, therefore
# these private routes use canonical xterm sequences in literal mode.
RAILMUX_COMPACT_PAGE_KEYS = {
    STATUS_ACTION_PAGE_SIDEBAR: ("F13", "\x1b[25~"),
    STATUS_ACTION_PAGE_PRIMARY: ("F14", "\x1b[26~"),
    STATUS_ACTION_PAGE_SECONDARY: ("F15", "\x1b[28~"),
}
RAILMUX_SELECTION_KEY_OPTION = "@railmux_selection_key"
RAILMUX_SELECTION_PEER_OPTION = "@railmux_selection_peer"
RAILMUX_SELECTION_FROZEN_OPTION = "@railmux_selection_frozen_by"
RAILMUX_TERMUX_TAP_PANE_OPTION = "@railmux_termux_tap_pane"
RAILMUX_TERMUX_TAP_ROW_OPTIONS = (
    "@railmux_termux_tap_row0",
    "@railmux_termux_tap_row1",
    "@railmux_termux_tap_row2",
)
RAILMUX_TERMUX_TAP_WIDTH_OPTION = "@railmux_termux_tap_width"
RAILMUX_TERMUX_TAP_HEIGHT_OPTION = "@railmux_termux_tap_height"
RAILMUX_TERMUX_TAP_ARMED_OPTION = "@railmux_termux_tap_armed"
_SELECTION_HOOK_MARKER = "railmux-selection-hook-v1"


def status_pane_ranges_supported() -> bool:
    """Whether tmux can target a pane from a status-format mouse range.

    User status ranges and ``mouse_status_range`` were added in tmux 3.4.
    Older servers keep the compact keyboard navigation but receive no status
    mouse wrapper and no range markup.
    """
    return tmux_version() >= (3, 4)


def status_pane_range(pane_id: str, content: str) -> str:
    """Make *content* a clickable status range targeting *pane_id*.

    The pane ID is deliberately strict because this string becomes tmux
    format syntax.  Callers may include their own style sequences in content.
    Unsupported tmux versions return the content unchanged.
    """
    if not re.fullmatch(r"%[0-9]+", pane_id):
        raise ValueError(f"invalid tmux pane id: {pane_id!r}")
    if not status_pane_ranges_supported():
        return content
    # A pane range sets ``mouse_status_range`` to only the literal ``pane``;
    # ``=`` still resolves to the pane geometrically below the status cell,
    # not to X. A user range preserves the strict pane ID as its argument, so
    # the managed binding can select a pane-targeted status control explicitly.
    # Compact page navigation uses controller actions instead so parking,
    # resuming, and zooming remain one ordered transaction.
    #
    # Status strings also pass through tmux's strftime expansion.  Escape the
    # pane-ID percent sign so IDs such as ``%76`` are not parsed as padding
    # syntax before they become ``mouse_status_range``.  ``%%76`` renders and
    # reports as the intended literal ``%76``.
    escaped_pane_id = pane_id.replace("%", "%%", 1)
    return f"#[range=user|{escaped_pane_id}]{content}#[norange]"


def status_action_range(action: str, content: str) -> str:
    """Make *content* a clickable Railmux status-bar action.

    The action vocabulary is intentionally closed: the selected value is later
    expanded inside a tmux ``run-shell`` binding, so accepting arbitrary text
    here would turn display content into shell input.
    """
    if action not in _STATUS_ACTIONS or len(action.encode("utf-8")) > 15:
        raise ValueError(f"invalid Railmux status action: {action!r}")
    if not status_pane_ranges_supported():
        return content
    # tmux 3.7 gives control ranges distinct root-table mouse keys. Using those
    # keys avoids routing fixed actions through the generic user-range
    # dispatcher and provides deterministic bindings on the 3.7b version
    # bundled by the managed Windows runtime.
    key = _ROOT_STATUS_ACTION_KEYS.get(action)
    if tmux_version() >= (3, 7) and key is not None:
        index = key.removeprefix("MouseDown1Control")
        return f"#[range=control|{index}]{content}#[norange]"
    return f"#[range=user|{action}]{content}#[norange]"


def _tmux_shell_executable() -> str:
    """Return the configured tmux for commands evaluated by run-shell."""
    return shlex.quote(os.environ.get(TMUX_BINARY_ENV, "tmux"))


def _select_pane_preserving_zoom_shell(target: str) -> str:
    """Return shell source selecting *target* without losing window zoom."""
    tmux = _tmux_shell_executable()
    if tmux_version() >= (3, 1):
        return f"{tmux} select-pane -Z -t {shlex.quote(target)}"
    quoted = shlex.quote(target)
    # select-pane before 3.1 has no -Z and switching to a different pane
    # unzooms the window. tmux 2.7 briefly reports a stale zoomed flag after
    # the select, so a post-select probe cannot decide whether to restore it.
    # Prefix-Tab always changes pane; when the pre-select window was zoomed,
    # reapply zoom unconditionally to the newly selected explicit target.
    zoom_probe = (
        f"{tmux} display-message -p -t {quoted} "
        "'#{window_zoomed_flag}'"
    )
    return (
        f"railmux_was_zoomed=$({zoom_probe}); "
        f"{tmux} select-pane -t {quoted} || exit; "
        'if [ "$railmux_was_zoomed" = 1 ]; then '
        f"{tmux} resize-pane -Z -t {quoted}; fi"
    )


def prepare_selection_mode_hook() -> int | None:
    """Return a free pane-mode hook index without disturbing user hooks."""
    if tmux_version() < (3, 0):
        return None
    try:
        text = subprocess.check_output(
            ["tmux", "show-hooks", "-g", "pane-mode-changed"],
            stderr=subprocess.DEVNULL,
        ).decode()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    used = {
        int(match.group(1))
        for match in re.finditer(r"^pane-mode-changed\[(\d+)\]", text, re.M)
    }
    return next((index for index in range(9000, 9100) if index not in used), None)


_HOOK_READ_FAILED = object()


def _read_selection_mode_hook(index: int) -> str | None | object:
    name = f"pane-mode-changed[{index}]"
    try:
        text = subprocess.check_output(
            ["tmux", "show-hooks", "-g", name],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return _HOOK_READ_FAILED
    return None if text == name or not text else text


def selection_mode_hook_is_absent_or_owned(index: int, token: str) -> bool:
    hook = _read_selection_mode_hook(index)
    if hook is _HOOK_READ_FAILED:
        return False
    return hook is None or (
        isinstance(hook, str)
        and _SELECTION_HOOK_MARKER in hook and token in hook)


def selection_mode_hook_owned_by(index: int, token: str) -> bool:
    hook = _read_selection_mode_hook(index)
    return bool(
        isinstance(hook, str)
        and _SELECTION_HOOK_MARKER in hook and token in hook)


def set_selection_mode_hook(index: int, token: str) -> bool:
    """Install the guarded hook that reconciles Railmux-marked panes."""
    helper = (
        f"{shlex.quote(sys.executable)} -m railmux.selection_isolation "
        f"--pane #{{pane_id}} "
        f"--lease-token {_SELECTION_HOOK_MARKER}-{token}"
    )
    predicate = (
        "#{||:"
        f"#{{!=:#{{{RAILMUX_SELECTION_KEY_OPTION}}},}},"
        f"#{{!=:#{{{RAILMUX_SELECTION_FROZEN_OPTION}}},}}"
        "}"
    )
    escaped_helper = helper.replace("\\", "\\\\").replace('"', '\\"')
    command = (
        f"if-shell -F '{predicate}' "
        f"'run-shell -b \"{escaped_helper}\"' ''"
    )
    try:
        subprocess.check_call(
            ["tmux", "set-hook", "-g", f"pane-mode-changed[{index}]",
             command],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def restore_selection_mode_hook(index: int, token: str) -> bool:
    """Remove only the exact global hook owned by this shared lease."""
    if not selection_mode_hook_owned_by(index, token):
        return False
    try:
        subprocess.check_call(
            ["tmux", "set-hook", "-gu", f"pane-mode-changed[{index}]"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def _read_key_binding(table: str, key: str) -> str | None:
    """Return a binding as replayable tmux config, or None when unbound."""
    try:
        text = subprocess.check_output(
            # tmux 2.7 cannot filter list-keys by an individual key, so read
            # the table and select the binding ourselves.
            ["tmux", "list-keys", "-T", table],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    pattern = re.compile(
        rf"^bind-key\s+(?:-r\s+)?-T\s+{re.escape(table)}\s+"
        rf"{re.escape(key)}(?:\s|$)"
    )
    return next((line for line in text.splitlines() if pattern.match(line)), None)


def read_scroll_bindings() -> ScrollBindingBackup:
    """Capture the four wheel bindings changed by scroll coalescing."""
    return {
        (table, key): _read_key_binding(table, key)
        for table in _SCROLL_TABLES
        for key in _SCROLL_KEYS
    }


def _bindings_are_tmux_defaults(backup: ScrollBindingBackup) -> bool:
    """Only wrap stock bindings; custom bindings must remain untouched."""
    for (table, key), binding in backup.items():
        direction = "scroll-up" if key == "WheelUpPane" else "scroll-down"
        pattern = re.compile(
            rf"^bind-key\s+-T\s+{re.escape(table)}\s+{re.escape(key)}\s+"
            # tmux 2.7 prints the command separator as ``;`` while newer
            # releases escape it as ``\;`` in list-keys output. Both spellings
            # describe the same stock binding and are replayable by Railmux.
            rf"select-pane\s+\\?;\s+send-keys\s+-X\s+-N\s+\d+\s+"
            rf"{direction}$"
        )
        if binding is None or not pattern.match(" ".join(binding.split())):
            return False
    return True


def prepare_scroll_bindings() -> ScrollBindingBackup | None:
    """Validate capabilities and return bindings safe to wrap.

    tmux 2.7 is the oldest supported implementation of the copy-mode command
    shape used here. User-customized bindings are deliberately rejected.
    """
    if tmux_version() < (2, 7):
        return None
    backup = read_scroll_bindings()
    if not _bindings_are_tmux_defaults(backup):
        return None
    return backup if scroll_lines_per_event(backup) > 0 else None


def scroll_lines_per_event(backup: ScrollBindingBackup) -> int:
    """Extract tmux's configured/default wheel distance from a backup."""
    counts: set[int] = set()
    for binding in backup.values():
        if binding:
            match = re.search(r"\bsend-keys\s+-X\s+-N\s+(\d+)\b", binding)
            if match:
                counts.add(int(match.group(1)))
    return counts.pop() if len(counts) == 1 else 0


def _scroll_binding_owned_by(
    agent_pane_id: str, key: str, binding: str | None,
) -> bool:
    """Whether one live copy-mode binding targets this exact helper pane."""
    direction = "U" if key == "WheelUpPane" else "D"
    return bool(
        binding
        and "#{@railmux_scroll_agent}" in binding
        and f"send-keys -t {agent_pane_id} {direction}" in binding
    )


def scroll_bindings_owned_by(agent_pane_id: str) -> bool:
    """True when all active wrappers still point at this manager's agent."""
    return all(
        _scroll_binding_owned_by(agent_pane_id, key, binding)
        for (_table, key), binding in read_scroll_bindings().items()
    )


def _binding_command(binding: str) -> str:
    """Extract a list-keys binding body for use as an if-shell branch."""
    match = re.match(r"^bind-key\s+(?:-r\s+)?-T\s+\S+\s+\S+\s+(.*)$", binding)
    if not match:
        raise ValueError(f"unrecognized tmux binding: {binding}")
    return match.group(1).replace(r"\;", ";")


def read_root_wheel_bindings() -> RootWheelBindingBackup:
    """Capture root-table wheel bindings changed by sidebar forwarding."""
    return {key: _read_key_binding("root", key) for key in _ROOT_WHEEL_KEYS}


def _root_wheel_bindings_are_defaults(
    backup: RootWheelBindingBackup,
) -> bool:
    """Accept only tmux's stock root wheel behavior.

    Root bindings affect every window on the server.  A user-customized wheel
    command therefore disables Railmux forwarding instead of being embedded in
    a wrapper whose command grammar may change across supported tmux versions.
    """
    down = backup.get("WheelDownPane")
    if down is not None:
        return False
    up = backup.get("WheelUpPane")
    if up is None:
        return False
    try:
        body = " ".join(_binding_command(up).split())
    except ValueError:
        return False
    return (
        "mouse_any_flag" in body
        # tmux 3.2 serializes its stock command with the accepted ``send``
        # alias, while newer releases print the canonical ``send-keys`` name.
        and re.search(r"\bsend(?:-keys)?\s+-M\b", body) is not None
        and "copy-mode -e" in body
        and _ROOT_WHEEL_MARKER not in body
    )


def prepare_root_wheel_bindings() -> RootWheelBindingBackup | None:
    """Return stock root wheel bindings when they are safe to wrap."""
    if tmux_version() < (2, 7):
        return None
    backup = read_root_wheel_bindings()
    return backup if _root_wheel_bindings_are_defaults(backup) else None


def set_root_wheel_forwarding(
    backup: RootWheelBindingBackup,
    token: str,
) -> bool:
    """Preserve terminal-native wheel behavior under shared ownership.

    The literal marker makes crash recovery able to distinguish Railmux's
    wrapper from a binding the user installed while Railmux was running.
    Mouse-aware panes receive the original report, while non-mouse-aware panes
    retain the exact stock fallback (including native copy-mode on wheel-up).
    A live wheel must never be converted into Railmux's transcript Preview.
    """
    marker = f"{_ROOT_WHEEL_MARKER}-{token}"
    mouse_condition = (
        "#{&&:#{mouse_any_flag},"
        f"#{{==:{marker},{marker}}}}}"
    )
    try:
        for key in _ROOT_WHEEL_KEYS:
            binding = backup.get(key)
            fallback = _binding_command(binding) if binding is not None else ""
            args = [
                "tmux", "bind-key", "-T", "root", key,
                "if-shell", "-F", "-t", "=", mouse_condition,
                "send-keys -M",
            ]
            if fallback:
                args.append(fallback)
            subprocess.check_call(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError):
        return False
    return True


def root_wheel_bindings_owned_by(token: str) -> bool:
    """Whether both live root bindings are this manager's wrappers."""
    marker = f"{_ROOT_WHEEL_MARKER}-{token}"
    return all(
        binding is not None
        and marker in binding
        and "mouse_any_flag" in binding
        and "send-keys -M" in binding
        for binding in read_root_wheel_bindings().values()
    )


def root_wheel_bindings_are_current(token: str) -> bool:
    """Whether the owned wrapper preserves native live-pane scrolling."""
    bindings = read_root_wheel_bindings()
    up = bindings.get("WheelUpPane")
    marker = f"{_ROOT_WHEEL_MARKER}-{token}"
    return (
        all(
            binding is not None
            and marker in binding
            and "mouse_any_flag" in binding
            and "send-keys -M" in binding
            for binding in bindings.values()
        )
        and up is not None
        and "copy-mode -e" in up
        # Reject the 0.3.3 wrapper during a soft upgrade. It routed live wheel
        # input through private F21/F22 keys into transcript Preview.
        and "@railmux_history_preview_v1" not in up
        and r"\033[35~" not in up
        and r"\033[36~" not in up
        and "\x1b[35~" not in up
        and "\x1b[36~" not in up
    )


def root_wheel_binding_is_original_or_owned(
    key: str,
    binding: str | None,
    original: str | None,
    token: str,
) -> bool:
    """Crash-recovery guard for an interrupted two-binding install."""
    if binding == original:
        return True
    marker = f"{_ROOT_WHEEL_MARKER}-{token}"
    return bool(binding and marker in binding and "send-keys -M" in binding)


def restore_root_wheel_bindings(
    backup: RootWheelBindingBackup,
    *,
    token: str,
) -> None:
    """Restore only bindings still owned by *token*.

    A user may reload tmux configuration while Railmux is open.  Per-key
    ownership checks ensure teardown never overwrites that newer choice.
    """
    current = read_root_wheel_bindings()
    marker = f"{_ROOT_WHEEL_MARKER}-{token}"
    for key in _ROOT_WHEEL_KEYS:
        live = current.get(key)
        if live is None or marker not in live:
            continue
        original = backup.get(key)
        try:
            if original is None:
                subprocess.check_call(
                    ["tmux", "unbind-key", "-T", "root", key],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            else:
                fd, path = tempfile.mkstemp(
                    prefix="railmux-root-wheel-", suffix=".conf")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(original + "\n")
                    subprocess.check_call(
                        ["tmux", "source-file", path],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                finally:
                    os.unlink(path)
        except (OSError, subprocess.CalledProcessError, FileNotFoundError):
            pass


def read_root_function_bindings() -> RootFunctionBindingBackup:
    return {key: _read_key_binding("root", key) for key in _ROOT_FUNCTION_KEYS}


def prepare_root_function_bindings() -> RootFunctionBindingBackup | None:
    if tmux_version() < (2, 7):
        return None
    backup = read_root_function_bindings()
    if any(binding and _ROOT_FUNCTION_MARKER in binding
           for binding in backup.values()):
        return None
    return backup


def set_root_function_forwarding(
    backup: RootFunctionBindingBackup, token: str,
) -> bool:
    """Route F8/F9 to the controller option in Railmux windows only."""
    marker = f"{_ROOT_FUNCTION_MARKER}-{token}"
    condition = (
        "#{&&:#{!=:#{@railmux_controller_pane},},"
        f"#{{==:{marker},{marker}}}}}"
    )
    try:
        for key in _ROOT_FUNCTION_KEYS:
            original = backup.get(key)
            fallback = (
                _binding_command(original)
                if original is not None else f"send-keys {key}"
            )
            # if-shell parses its selected branch a second time.  Leaving the
            # option format bare would make that parser treat ``#`` as the
            # start of a comment and reduce this to ``send-keys -t``.  Let
            # run-shell expand the quoted format before invoking tmux again.
            forward = (
                f'run-shell "{_tmux_shell_executable()} send-keys -t '
                f"'#{{@railmux_controller_pane}}' {key}"
                '"'
            )
            subprocess.check_call(
                [
                    "tmux", "bind-key", "-T", "root", key,
                    "if-shell", "-F", condition,
                    forward,
                    fallback,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError):
        return False
    return True


def root_function_bindings_owned_by(token: str) -> bool:
    marker = f"{_ROOT_FUNCTION_MARKER}-{token}"
    return all(
        binding is not None
        and marker in binding
        and RAILMUX_CONTROLLER_OPTION in binding
        for binding in read_root_function_bindings().values()
    )


def root_function_binding_is_original_or_owned(
    key: str,
    binding: str | None,
    original: str | None,
    token: str,
) -> bool:
    if binding == original:
        return True
    marker = f"{_ROOT_FUNCTION_MARKER}-{token}"
    return bool(binding and marker in binding and key in binding)


def restore_root_function_bindings(
    backup: RootFunctionBindingBackup, *, token: str,
) -> None:
    """Restore per-key originals only while the transaction still owns them."""
    current = read_root_function_bindings()
    marker = f"{_ROOT_FUNCTION_MARKER}-{token}"
    for key in _ROOT_FUNCTION_KEYS:
        live = current.get(key)
        if live is None or marker not in live:
            continue
        original = backup.get(key)
        try:
            if original is None:
                subprocess.check_call(
                    ["tmux", "unbind-key", "-T", "root", key],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                fd, path = tempfile.mkstemp(
                    prefix="railmux-root-function-", suffix=".conf")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(original + "\n")
                    subprocess.check_call(
                        ["tmux", "source-file", path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                finally:
                    os.unlink(path)
        except (OSError, subprocess.CalledProcessError, FileNotFoundError):
            pass


def read_root_right_click_binding() -> RootRightClickBindingBackup:
    """Capture the root-table binding that owns right-click routing."""
    return {
        _ROOT_RIGHT_CLICK_KEY:
        _read_key_binding("root", _ROOT_RIGHT_CLICK_KEY),
    }


def prepare_root_right_click_binding() -> RootRightClickBindingBackup | None:
    """Return a replayable right-click binding safe for a scoped wrapper."""
    if tmux_version() < (2, 7):
        return None
    backup = read_root_right_click_binding()
    binding = backup[_ROOT_RIGHT_CLICK_KEY]
    if binding and _ROOT_RIGHT_CLICK_MARKER in binding:
        return None
    if binding is not None:
        try:
            _binding_command(binding)
        except ValueError:
            return None
    return backup


def set_root_right_click_forwarding(
    backup: RootRightClickBindingBackup, token: str,
) -> bool:
    """Forward sidebar right-click and suppress tmux menus over agent panes.

    tmux's stock left-click binding selects the pane under the pointer before
    forwarding the mouse event.  Right-click normally opens tmux's own menu,
    and merely unbinding it leaves an unfocused Railmux sidebar unable to receive
    the event. This wrapper gives the mouse-aware controller pane the same
    select-and-forward behavior, consumes the gesture over sibling agent panes,
    and replays the exact prior binding in every other window.
    """
    marker = f"{_ROOT_RIGHT_CLICK_MARKER}-{token}"
    railmux_window = (
        "#{&&:"
        "#{!=:#{@railmux_controller_pane},},"
        f"#{{==:{marker},{marker}}}}}"
    )
    if tmux_version() >= (3, 0):
        railmux_action = (
            'if-shell -F -t = "#{mouse_any_flag}" '
            '{ select-pane -t = ; send-keys -M } '
            '{ run-shell "true" }'
        )
    else:
        # Braced command groups are not executable by tmux 2.7. Preserve the
        # older quoted branch grammar through the outer if-shell's second
        # parsing pass; this is the same shape used by tmux 2.7's stock mouse
        # binding, with its menu-producing false branch replaced by a no-op.
        railmux_action = (
            'if-shell -F -t = "#{mouse_any_flag}" '
            '"select-pane -t=; send-keys -M" '
            '"run-shell \\"true\\""'
        )
    original = backup.get(_ROOT_RIGHT_CLICK_KEY)
    try:
        fallback = (
            _binding_command(original)
            if original is not None else 'run-shell "true"'
        )
        subprocess.check_call(
            [
                "tmux", "bind-key",
                "-T", "root", _ROOT_RIGHT_CLICK_KEY,
                "if-shell", "-F", "-t", "=", railmux_window,
                railmux_action,
                fallback,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError):
        return False


def root_right_click_binding_owned_by(token: str) -> bool:
    marker = f"{_ROOT_RIGHT_CLICK_MARKER}-{token}"
    binding = read_root_right_click_binding().get(_ROOT_RIGHT_CLICK_KEY)
    return bool(
        binding
        and marker in binding
        and RAILMUX_CONTROLLER_OPTION in binding
        and "select-pane -t =" in binding
        and "send-keys -M" in binding
    )


def root_right_click_binding_is_original_or_owned(
    binding: str | None,
    original: str | None,
    token: str,
) -> bool:
    if binding == original:
        return True
    marker = f"{_ROOT_RIGHT_CLICK_MARKER}-{token}"
    return bool(binding and marker in binding)


def restore_root_right_click_binding(
    backup: RootRightClickBindingBackup, *, token: str,
) -> None:
    """Restore right-click only while the live wrapper is still ours."""
    live = read_root_right_click_binding().get(_ROOT_RIGHT_CLICK_KEY)
    marker = f"{_ROOT_RIGHT_CLICK_MARKER}-{token}"
    if live is None or marker not in live:
        return
    original = backup.get(_ROOT_RIGHT_CLICK_KEY)
    try:
        if original is None:
            subprocess.check_call(
                ["tmux", "unbind-key", "-T", "root",
                 _ROOT_RIGHT_CLICK_KEY],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            fd, path = tempfile.mkstemp(
                prefix="railmux-root-right-click-", suffix=".conf")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(original + "\n")
                subprocess.check_call(
                    ["tmux", "source-file", path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            finally:
                os.unlink(path)
    except (OSError, subprocess.CalledProcessError, FileNotFoundError):
        pass


def read_root_termux_tap_binding() -> RootTermuxTapBindingBackup:
    """Capture the stock left-click binding used for local Termux handoff."""
    return {
        _ROOT_TERMUX_TAP_KEY:
        _read_key_binding("root", _ROOT_TERMUX_TAP_KEY),
    }


def prepare_root_termux_tap_binding() -> RootTermuxTapBindingBackup | None:
    """Return only a stock left-click binding that is safe to wrap.

    ``mouse_pane`` and pane-relative ``mouse_y`` became format variables in
    tmux 3.0.  Older supported servers retain their exact stock binding and
    simply do not offer the optional local Termux touch handoff.
    """
    if tmux_version() < (3, 0):
        return None
    backup = read_root_termux_tap_binding()
    binding = backup[_ROOT_TERMUX_TAP_KEY]
    if binding is None or _ROOT_TERMUX_TAP_MARKER in binding:
        return None
    try:
        body = " ".join(
            _binding_command(binding).replace("\\;", ";").split()
        )
    except ValueError:
        return None
    if body not in {
        "select-pane -t = ; send-keys -M",
        "select-pane -t= ; send-keys -M",
    }:
        return None
    return backup


def _root_termux_tap_condition(token: str) -> str:
    """Return the fail-closed, arithmetic-free prompt click predicate."""
    marker = f"{_ROOT_TERMUX_TAP_MARKER}-{token}"
    row0, row1, row2 = RAILMUX_TERMUX_TAP_ROW_OPTIONS
    pane_value = "#{" + RAILMUX_TERMUX_TAP_PANE_OPTION + "}"
    armed_value = "#{" + RAILMUX_TERMUX_TAP_ARMED_OPTION + "}"
    row_values = tuple("#{" + option + "}" for option in (row0, row1, row2))
    row_match = (
        "#{||:"
        "#{||:#{==:#{mouse_y}," + row_values[0] + "},"
        "#{==:#{mouse_y}," + row_values[1] + "}},"
        "#{==:#{mouse_y}," + row_values[2] + "}}"
    )
    condition = (
        "#{&&:"
        "#{&&:#{!=:" + pane_value + ",},"
        "#{==:#{mouse_pane}," + pane_value + "}},"
        "#{&&:" + row_match + ","
        "#{==:" + armed_value + ",}},"
        f"#{{==:{marker},{marker}}}}}"
    )
    return condition


def set_root_termux_tap_forwarding(
    backup: RootTermuxTapBindingBackup,
    token: str,
    *,
    timeout: float = 8.0,
) -> bool:
    """Yield one authoritative local prompt tap to Termux's native input.

    The App publishes a target pane and three accepted pane-relative rows.
    Every other click replays tmux's exact stock binding.  A matched press is
    deliberately consumed: forwarding a press before disabling mouse can
    strand a provider in a drag when its release becomes a native Android
    touch.  The background nonce watchdog is independent of the App process.
    """
    marker = f"{_ROOT_TERMUX_TAP_MARKER}-{token}"
    condition = _root_termux_tap_condition(token)
    tmux = _tmux_shell_executable()
    pane = "#{mouse_pane}"
    window = "#{window_id}"
    width = f"#{{{RAILMUX_TERMUX_TAP_WIDTH_OPTION}}}"
    height = f"#{{{RAILMUX_TERMUX_TAP_HEIGHT_OPTION}}}"
    select = _select_pane_preserving_zoom_shell(pane)
    armed = RAILMUX_TERMUX_TAP_ARMED_OPTION
    script = (
        f"{select}; "
        f"railmux_touch_nonce={shlex.quote(marker)}-$$; "
        f"railmux_touch_value=\"$railmux_touch_nonce:{width}:{height}\"; "
        f"{tmux} set-window-option -t {shlex.quote(window)} {armed} "
        '"$railmux_touch_value" || exit; '
        f"{tmux} set-option -t {shlex.quote(window)} mouse off || "
        f"{{ {tmux} set-window-option -u -t {shlex.quote(window)} {armed}; "
        "exit; }; "
        f"{tmux} display-message -t {shlex.quote(window)} "
        + shlex.quote("Tap the prompt again to open the keyboard")
        + "; "
        f"sleep {max(1.0, float(timeout)):g}; "
        f"railmux_touch_live=$({tmux} show-window-options -v -t "
        f"{shlex.quote(window)} {armed} 2>/dev/null); "
        'if [ "$railmux_touch_live" = "$railmux_touch_value" ]; then '
        f"{tmux} set-option -t {shlex.quote(window)} mouse on && "
        f"{tmux} set-window-option -u -t {shlex.quote(window)} {armed}; fi; "
        f": {marker}"
    )
    original = backup.get(_ROOT_TERMUX_TAP_KEY)
    try:
        fallback = (
            _binding_command(original)
            if original is not None else 'run-shell "true"'
        )
        subprocess.check_call(
            [
                "tmux", "bind-key", "-T", "root", _ROOT_TERMUX_TAP_KEY,
                "if-shell", "-F", "-t", "=", condition,
                f"run-shell -b {shlex.quote(script)}",
                fallback,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError):
        return False


def root_termux_tap_binding_owned_by(token: str) -> bool:
    marker = f"{_ROOT_TERMUX_TAP_MARKER}-{token}"
    binding = read_root_termux_tap_binding().get(_ROOT_TERMUX_TAP_KEY)
    return bool(
        binding
        and marker in binding
        and RAILMUX_TERMUX_TAP_PANE_OPTION in binding
        and RAILMUX_TERMUX_TAP_ARMED_OPTION in binding
        and "mouse_y" in binding
    )


def root_termux_tap_binding_is_original_or_owned(
    binding: str | None,
    original: str | None,
    token: str,
) -> bool:
    if binding == original:
        return True
    marker = f"{_ROOT_TERMUX_TAP_MARKER}-{token}"
    return bool(binding and marker in binding)


def restore_root_termux_tap_binding(
    backup: RootTermuxTapBindingBackup,
    *,
    token: str,
) -> None:
    """Restore stock left-click only while the live wrapper is still ours."""
    live = read_root_termux_tap_binding().get(_ROOT_TERMUX_TAP_KEY)
    marker = f"{_ROOT_TERMUX_TAP_MARKER}-{token}"
    if live is None or marker not in live:
        return
    original = backup.get(_ROOT_TERMUX_TAP_KEY)
    try:
        if original is None:
            subprocess.check_call(
                ["tmux", "unbind-key", "-T", "root", _ROOT_TERMUX_TAP_KEY],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            fd, path = tempfile.mkstemp(
                prefix="railmux-root-termux-tap-", suffix=".conf"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(original + "\n")
                subprocess.check_call(
                    ["tmux", "source-file", path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            finally:
                os.unlink(path)
    except (OSError, subprocess.CalledProcessError, FileNotFoundError):
        pass


def read_root_status_click_binding() -> RootStatusClickBindingBackup:
    """Capture every root binding used by status ranges and controls."""
    return {
        key: _read_key_binding("root", key)
        for key in _ROOT_STATUS_CLICK_KEYS
    }


def _status_click_backup_replayable(
    backup: RootStatusClickBindingBackup,
) -> bool:
    if set(backup) != set(_ROOT_STATUS_CLICK_KEYS):
        return False
    for binding in backup.values():
        if binding is None:
            continue
        try:
            _binding_command(binding)
        except ValueError:
            return False
    return True


def prepare_root_status_click_binding() -> RootStatusClickBindingBackup | None:
    """Return a replayable status-click binding, or decline management."""
    if not status_pane_ranges_supported():
        return None
    backup = read_root_status_click_binding()
    if any(
        binding and _ROOT_STATUS_CLICK_MARKER in binding
        for binding in backup.values()
    ):
        return None
    return backup if _status_click_backup_replayable(backup) else None


def upgrade_root_status_click_binding(
    previous: RootStatusClickBindingBackup,
    token: str,
) -> RootStatusClickBindingBackup | None:
    """Expand a prior-version status-click lease without losing user bindings.

    Versions 5-8 saved only MouseDown1Status; versions 9-10 saved
    MouseDown1Status plus MouseDown1Control0..2. Before installing additional
    control keys, verify every previously saved key is still either original
    or Railmux-owned, keep all prior backups, and capture only newly added keys.
    """
    prev_keys = set(previous)
    if (
        _ROOT_STATUS_CLICK_KEY not in prev_keys
        or not prev_keys.issubset(_ROOT_STATUS_CLICK_KEYS)
    ):
        return None
    current = read_root_status_click_binding()
    for key in prev_keys:
        if not root_status_click_binding_is_original_or_owned(
            current.get(key),
            previous.get(key),
            token,
        ):
            return None
    upgraded = dict(current)
    for key, saved in previous.items():
        upgraded[key] = saved
    return upgraded if _status_click_backup_replayable(upgraded) else None


def _status_click_fallback(binding: str | None) -> str:
    return _binding_command(binding) if binding is not None else 'run-shell "true"'


def _set_root_status_control_forwarding(
    backup: RootStatusClickBindingBackup,
    token: str,
) -> None:
    if tmux_version() < (3, 7):
        return
    marker = f"{_ROOT_STATUS_CLICK_MARKER}-{token}"
    action_keys = {
        STATUS_ACTION_MODE: "F5",
        STATUS_ACTION_LAYOUT: "F7",
        STATUS_ACTION_COPY: "F6",
        STATUS_ACTION_SIDEBAR: "F9",
        STATUS_ACTION_RUNNING: "F10",
    }
    condition = (
        "#{&&:"
        f"#{{!=:#{{{RAILMUX_CONTROLLER_OPTION}}},}},"
        f"#{{==:{marker},{marker}}}}}"
    )
    for action, key in _ROOT_STATUS_ACTION_KEYS.items():
        dispatch = (
            f"run-shell \"{_tmux_shell_executable()} send-keys -t "
            f"'#{{{RAILMUX_CONTROLLER_OPTION}}}' {action_keys[action]} "
            '2>/dev/null || :"'
        )
        subprocess.check_call(
            [
                "tmux", "bind-key", "-T", "root", key,
                "if-shell", "-F", condition, dispatch,
                _status_click_fallback(backup.get(key)),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def set_root_status_click_forwarding(
    backup: RootStatusClickBindingBackup, token: str,
) -> bool:
    """Dispatch Railmux user ranges and replay all other status clicks."""
    if not status_pane_ranges_supported():
        return False
    if not _status_click_backup_replayable(backup):
        return False
    marker = f"{_ROOT_STATUS_CLICK_MARKER}-{token}"
    condition = (
        "#{&&:"
        "#{m/r:^(%[0-9]+|railmux-(mode|layout|copy|sidebar|running|page-[r12]))$,"
        "#{mouse_status_range}},"
        "#{!=:#{@railmux_controller_pane},},"
        f"#{{==:{marker},{marker}}}}}"
    )
    original = backup.get(_ROOT_STATUS_CLICK_KEY)
    try:
        fallback = _status_click_fallback(original)
        dispatch = (
            'run-shell "case \'#{mouse_status_range}\' in '
            f'%*) {_tmux_shell_executable()} select-pane -Z -t '
            "'#{mouse_status_range}' ;; "
            f'{STATUS_ACTION_MODE}) {_tmux_shell_executable()} send-keys -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' F5 ;; '
            f'{STATUS_ACTION_LAYOUT}) {_tmux_shell_executable()} send-keys -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' F7 ;; '
            f'{STATUS_ACTION_COPY}) {_tmux_shell_executable()} send-keys -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' F6 ;; '
            f'{STATUS_ACTION_SIDEBAR}) {_tmux_shell_executable()} send-keys -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' F9 ;; '
            f'{STATUS_ACTION_RUNNING}) {_tmux_shell_executable()} send-keys -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' F10 ;; '
            f'{STATUS_ACTION_PAGE_SIDEBAR}) '
            f'{_tmux_shell_executable()} send-keys -l -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' -- '
            f'{shlex.quote(RAILMUX_COMPACT_PAGE_KEYS[STATUS_ACTION_PAGE_SIDEBAR][1])} ;; '
            f'{STATUS_ACTION_PAGE_PRIMARY}) '
            f'{_tmux_shell_executable()} send-keys -l -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' -- '
            f'{shlex.quote(RAILMUX_COMPACT_PAGE_KEYS[STATUS_ACTION_PAGE_PRIMARY][1])} ;; '
            f'{STATUS_ACTION_PAGE_SECONDARY}) '
            f'{_tmux_shell_executable()} send-keys -l -t '
            f'\'#{{{RAILMUX_CONTROLLER_OPTION}}}\' -- '
            f'{shlex.quote(RAILMUX_COMPACT_PAGE_KEYS[STATUS_ACTION_PAGE_SECONDARY][1])} ;; '
            # The pane can disappear before tmux dispatches the click. On a
            # failed run-shell tmux would display the full dispatch command.
            'esac 2>/dev/null || :"'
        )
        subprocess.check_call(
            [
                "tmux", "bind-key", "-T", "root", _ROOT_STATUS_CLICK_KEY,
                # A user status range deliberately has no implicit pane target.
                # Supplying ``-t =`` worked by fallback on tmux 3.4 but makes
                # tmux 3.7 reject the command before evaluating the range.
                "if-shell", "-F", condition,
                dispatch,
                fallback,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _set_root_status_control_forwarding(backup, token)
        return True
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError):
        # A later control-key write can fail after MouseDown1Status was
        # installed. Restore only bindings bearing this lease's marker.
        restore_root_status_click_binding(backup, token=token)
        return False


def root_status_click_binding_owned_by(token: str) -> bool:
    marker = f"{_ROOT_STATUS_CLICK_MARKER}-{token}"
    current = read_root_status_click_binding()
    binding = current.get(_ROOT_STATUS_CLICK_KEY)
    base_owned = bool(
        binding and marker in binding
        and RAILMUX_CONTROLLER_OPTION in binding
        and "mouse_status_range" in binding
        and "select-pane -Z -t" in binding
    )
    if not base_owned or tmux_version() < (3, 7):
        return base_owned
    return all(
        (binding := current.get(key)) is not None
        and marker in binding
        and RAILMUX_CONTROLLER_OPTION in binding
        for key in _ROOT_STATUS_ACTION_KEYS.values()
    )


def root_status_click_binding_is_original_or_owned(
    binding: str | None,
    original: str | None,
    token: str,
) -> bool:
    if binding == original:
        return True
    marker = f"{_ROOT_STATUS_CLICK_MARKER}-{token}"
    return bool(binding and marker in binding)


def restore_root_status_click_binding(
    backup: RootStatusClickBindingBackup, *, token: str,
) -> None:
    """Restore status bindings only while each live wrapper is still ours."""
    live = read_root_status_click_binding()
    marker = f"{_ROOT_STATUS_CLICK_MARKER}-{token}"
    for key in _ROOT_STATUS_CLICK_KEYS:
        current = live.get(key)
        if current is None or marker not in current:
            continue
        original = backup.get(key)
        try:
            if original is None:
                subprocess.check_call(
                    ["tmux", "unbind-key", "-T", "root", key],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                fd, path = tempfile.mkstemp(
                    prefix="railmux-root-status-click-", suffix=".conf")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(original + "\n")
                    subprocess.check_call(
                        ["tmux", "source-file", path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                finally:
                    os.unlink(path)
        except (OSError, subprocess.CalledProcessError, FileNotFoundError):
            pass


def read_prefix_target_binding() -> PrefixTargetBindingBackup:
    """Capture the prefix-Tab binding used for Sidebar/Target toggling."""
    return {_PREFIX_TARGET_KEY: _read_key_binding("prefix", _PREFIX_TARGET_KEY)}


def _prefix_target_note() -> str | None:
    """Return Prefix-Tab's descriptive note without its rendered key prefix."""
    if tmux_version() < (3, 2):
        return None
    try:
        raw = subprocess.check_output(
            ["tmux", "list-keys", "-N", "-T", "prefix", "-1",
             _PREFIX_TARGET_KEY],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    fields = raw.split(None, 2)
    return fields[2] if len(fields) == 3 else None


def _tmux_38_default_prefix_target(binding: str, note: str | None) -> bool:
    """Whether *binding* is tmux 3.8's annotated stock Prefix-Tab action."""
    if tmux_version() < (3, 8) or note != "Switch to a window":
        return False
    try:
        command = tuple(shlex.split(_binding_command(binding)))
    except ValueError:
        return False
    return command == (
        "new-pane", "-E", "-X", "0", "-Y", "0", "-x", "75%", "-y",
        "30%", ";", "move-pane", "-P", "bottom-centre", ";",
        "switch-mode", "-kw",
    )


def prepare_prefix_target_binding() -> PrefixTargetBindingBackup | None:
    if tmux_version() < (2, 7):
        return None
    backup = read_prefix_target_binding()
    binding = backup[_PREFIX_TARGET_KEY]
    if binding and _PREFIX_TARGET_MARKER in binding:
        return None
    # A server-global wrapper cannot preserve repeat semantics only outside
    # Railmux. Preserve tmux 3.8's known stock note explicitly; leave unknown
    # annotated user bindings untouched rather than risking lossy restoration.
    note: str | None = None
    if binding is not None:
        if re.match(r"^bind-key\s+-r\b", binding):
            return None
        try:
            _binding_command(binding)
        except ValueError:
            return None
        if tmux_version() >= (3, 2):
            note = _prefix_target_note()
            if note and not _tmux_38_default_prefix_target(binding, note):
                return None
    return {**backup, "Tab.note": note}


def set_prefix_target_binding(
    backup: PrefixTargetBindingBackup, token: str,
) -> bool:
    """Toggle directly between a Railmux controller and its Target pane.

    Prefix Tab is server-global, so the outer condition limits Railmux's
    behavior to windows carrying our controller option. Other windows replay
    the exact previous binding, or remain a no-op when Tab was unbound.
    """
    marker = f"{_PREFIX_TARGET_MARKER}-{token}"
    condition = (
        "#{&&:#{!=:#{@railmux_controller_pane},},"
        f"#{{==:{marker},{marker}}}}}"
    )
    try:
        original = backup.get(_PREFIX_TARGET_KEY)
        fallback = (
            _binding_command(original)
            if original is not None else 'run-shell "true"'
        )
        # if-shell parses its selected command again. Keep every tmux format
        # inside run-shell's quoted payload so a leading # cannot become a
        # comment. Pane IDs are Railmux-owned values (%N); an empty Target
        # intentionally does nothing, and a stale Target makes select-pane
        # fail without moving focus.
        target_select = _select_pane_preserving_zoom_shell(
            "#{@railmux_target_pane}")
        controller_select = _select_pane_preserving_zoom_shell(
            "#{@railmux_controller_pane}")
        toggle_script = (
            "if [ '#{pane_id}' = '#{@railmux_controller_pane}' ]; then "
            "if [ -n '#{@railmux_target_pane}' ]; then "
            f"{target_select}; fi; "
            f"else {controller_select} || "
            f"{_tmux_shell_executable()} send-keys -t '#{{@railmux_controller_pane}}' F9; fi; "
            f": {marker}"
        )
        toggle = f'run-shell {shlex.quote(toggle_script)}'
        subprocess.check_call(
            [
                "tmux", "bind-key", "-T", "prefix", _PREFIX_TARGET_KEY,
                "if-shell", "-F", condition, toggle, fallback,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError):
        return False


def prefix_target_binding_owned_by(token: str) -> bool:
    marker = f"{_PREFIX_TARGET_MARKER}-{token}"
    binding = read_prefix_target_binding().get(_PREFIX_TARGET_KEY)
    return bool(
        binding
        and marker in binding
        and RAILMUX_CONTROLLER_OPTION in binding
        and RAILMUX_TARGET_OPTION in binding
    )


def prefix_target_binding_is_original_or_owned(
    binding: str | None,
    original: str | None,
    token: str,
) -> bool:
    if binding == original:
        return True
    marker = f"{_PREFIX_TARGET_MARKER}-{token}"
    return bool(binding and marker in binding)


def restore_prefix_target_binding(
    backup: PrefixTargetBindingBackup, *, token: str,
) -> None:
    """Restore prefix Tab only while the live binding is still ours."""
    live = read_prefix_target_binding().get(_PREFIX_TARGET_KEY)
    marker = f"{_PREFIX_TARGET_MARKER}-{token}"
    if live is None or marker not in live:
        return
    original = backup.get(_PREFIX_TARGET_KEY)
    try:
        if original is None:
            subprocess.check_call(
                ["tmux", "unbind-key", "-T", "prefix", _PREFIX_TARGET_KEY],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            fd, path = tempfile.mkstemp(
                prefix="railmux-prefix-target-", suffix=".conf")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    note = backup.get("Tab.note")
                    restored = original
                    if note:
                        restored = original.replace(
                            "bind-key",
                            f"bind-key -N {shlex.quote(note)}",
                            1,
                        )
                    fh.write(restored + "\n")
                subprocess.check_call(
                    ["tmux", "source-file", path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            finally:
                os.unlink(path)
    except (OSError, subprocess.CalledProcessError, FileNotFoundError):
        pass


def unset_window_user_option_if_value(
    target: str, name: str, expected: str,
) -> bool:
    """Unset a window option only if it still contains our exact value."""
    try:
        current = subprocess.check_output(
            ["tmux", "show-window-options", "-v", "-t", target, name],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        if current != expected:
            return False
        subprocess.check_call(
            ["tmux", "set-window-option", "-u", "-t", target, name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return False


def _set_scroll_bindings(agent_pane_id: str,
                         backup: ScrollBindingBackup) -> bool:
    """Point managed copy-mode wheel events at *agent_pane_id*."""
    try:
        for table in _SCROLL_TABLES:
            for key in _SCROLL_KEYS:
                binding = backup.get((table, key))
                if binding is None:
                    return False
                direction = "U" if key == "WheelUpPane" else "D"
                accelerated = f"send-keys -t {agent_pane_id} {direction}"
                fallback = _binding_command(binding)
                subprocess.check_call(
                    ["tmux", "bind-key", "-T", table, key,
                     "if-shell", "-F", "-t", "=", "#{@railmux_scroll_agent}",
                     accelerated, fallback],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    return True


def install_scroll_bindings(agent_pane_id: str) -> ScrollBindingBackup | None:
    """Install copy-mode wheel bindings that coalesce railmux pane scrolling.

    Root-table mouse handling is deliberately untouched: the outer tmux keeps
    forwarding mouse events to its nested tmux client, and mouse-aware agent
    applications keep receiving their events normally. Only once the inner
    agent pane is in tmux copy-mode do these bindings redirect wheel deltas to
    the persistent coalescing agent named by ``@railmux_scroll_agent``.

    The previous bindings are returned so the caller can restore user config.
    """
    backup = prepare_scroll_bindings()
    if backup is None:
        return None

    if not _set_scroll_bindings(agent_pane_id, backup):
        restore_scroll_bindings(backup)
        return None
    return backup


def rebind_scroll_agent(agent_pane_id: str,
                        backup: ScrollBindingBackup) -> bool:
    """Update installed bindings after an agent pane is recreated."""
    return _set_scroll_bindings(agent_pane_id, backup)


def restore_scroll_bindings(backup: ScrollBindingBackup) -> None:
    """Restore bindings returned by :func:`install_scroll_bindings`."""
    configured = [
        # tmux 2.7 list-keys omits the backslash on the command separator.
        # Reinsert it only for the stock select-pane/send-keys sequence before
        # replaying the line as config; otherwise source-file binds only the
        # first command and executes the second immediately.
        re.sub(
            r"(\bselect-pane)\s+;\s+(send-keys\b)",
            r"\1 \\; \2",
            binding,
        )
        for binding in backup.values()
        if binding
    ]
    if configured:
        path = None
        try:
            # tmux 2.7 source-file does not document stdin ("-") support.
            # A short-lived 0600 config file is portable across supported tmux.
            fd, path = tempfile.mkstemp(prefix="railmux-scroll-", suffix=".conf")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(configured) + "\n")
            subprocess.check_call(
                ["tmux", "source-file", path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.CalledProcessError, FileNotFoundError):
            pass
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    for (table, key), binding in backup.items():
        if binding is None:
            try:
                subprocess.check_call(
                    ["tmux", "unbind-key", "-T", table, key],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except (subprocess.CalledProcessError, FileNotFoundError):
                pass


def restore_owned_scroll_bindings(
    agent_pane_id: str,
    backup: ScrollBindingBackup,
) -> None:
    """Restore only wrappers still owned by *agent_pane_id*.

    A user may reload tmux configuration while Railmux is open. Copy-mode key
    tables are server-global, so teardown must preserve every binding changed
    after Railmux installed its wrapper while still removing the other wrappers
    before their helper pane is killed.
    """
    current = read_scroll_bindings()
    owned = {
        binding_key: backup.get(binding_key)
        for binding_key, binding in current.items()
        if binding_key in backup and _scroll_binding_owned_by(
            agent_pane_id, binding_key[1], binding)
    }
    if owned:
        restore_scroll_bindings(owned)


def _single_line_error(text: str, limit: int = 500) -> str:
    """Make subprocess output safe and compact for a one-line UI error bar."""
    clean = " ".join(
        "".join(ch if ch.isprintable() else " " for ch in text).split()
    )
    if len(clean) > limit:
        return clean[:limit - 1] + "…"
    return clean


def _detached_size_args(initial_size: tuple[int, int] | None) -> list[str]:
    if not (
        isinstance(initial_size, tuple)
        and len(initial_size) == 2
        and all(
            isinstance(value, int)
            and not isinstance(value, bool)
            and 0 < value <= 65535
            for value in initial_size
        )
    ):
        return []
    return ["-x", str(initial_size[0]), "-y", str(initial_size[1])]


def _configure_agent_session(target: str) -> None:
    """Apply presentation settings in one best-effort tmux client."""
    run_command_queue((
        ("set-option", "-t", target, "mouse", "on"),
        ("set-option", "-t", target, "set-clipboard", "on"),
        ("set-option", "-t", target, "status", "off"),
    ))


def new_detached_session(
    name: str,
    cmd: str,
    env: dict[str, str] | None = None,
    initial_size: tuple[int, int] | None = None,
) -> tuple[bool, str | None]:
    """Create a detached tmux session running `cmd` for a background agent.

    Returns ``(True, None)`` on success, ``(False, reason)`` on failure where
    *reason* is a human-readable error string (e.g. "claude: command not found").

    *env* entries are passed to tmux via ``-e KEY=VALUE`` so they land in the
    session environment (inherited by the launched process). railmux uses this
    only for the NON-secret ``CODEX_HOME``; provider API keys are deliberately
    never passed here (tmux RETAINS ``-e`` values in the session environment,
    queryable via ``tmux show-environment``, so ``-e`` would leak a secret just
    as much as embedding it — see App._codex_env). The launched Codex runs under
    a login+interactive shell that sources the user's profile and loads the key
    the normal way.

    A validated *initial_size* is supplied before the child starts, avoiding a
    second full-screen reflow when the detached pane is first displayed.

    ``-e`` on ``new-session`` requires tmux >= 3.2, so we gate on the detected
    version rather than blindly retrying without env on ANY failure — a broad
    retry would silently mask unrelated launch errors. On older tmux the env is
    dropped (callers also carry non-secret values like CODEX_HOME in the command
    string as a fallback); a genuine failure on a capable tmux surfaces as a
    ``(False, reason)`` instead of being swallowed by the fallback path.
    """
    # `new-session -e KEY=VALUE` was added in tmux 3.2 (not 3.0/3.1).
    use_env = bool(env) and tmux_version() >= (3, 2)
    args = ["tmux", "new-session", "-d"]
    args.extend(_detached_size_args(initial_size))
    if use_env and env:
        for k, v in env.items():
            args.extend(["-e", f"{k}={v}"])
    args.extend(["-s", name, cmd])

    # Create the session, capturing stderr on failure.
    try:
        subprocess.check_call(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        return False, "tmux: command not found"
    except subprocess.CalledProcessError as e:
        if isinstance(e.stderr, bytes):
            raw_err = e.stderr.decode("utf-8", errors="replace")
        else:
            raw_err = str(e.stderr or "")
        err = _single_line_error(raw_err)
        if not err:
            err = f"tmux new-session failed (exit {e.returncode})"
        return False, err
    except OSError as e:
        return False, _single_line_error(f"tmux new-session failed: {e}")

    _configure_agent_session(name)

    # Health check: did the agent command exit immediately?
    # This catches "claude: command not found", "claude --resume <bad-id>",
    # codex CLI crashes, etc. — cases where tmux creates the session
    # successfully but the command inside dies before the user sees anything.
    try:
        dead = subprocess.run(
            ["tmux", "list-panes", "-t", name, "-F", "#{pane_dead}"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=2,
        )
        if dead.returncode != 0:
            # With tmux's default ``remain-on-exit off``, an immediately
            # failing command destroys its only pane (and usually its session),
            # so there is no dead pane left to report as ``1``.  Distinguish
            # that high-confidence launch failure from a transient list-panes
            # error while an otherwise healthy session still exists.
            if not session_exists(name):
                return False, (
                    "agent command exited immediately "
                    "(tmux session disappeared)"
                )
            return True, None
        if dead.stdout.strip() == "1":
            capture = subprocess.run(
                ["tmux", "capture-pane", "-t", name, "-p", "-S", "-20"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=2,
            )
            pane_content = capture.stdout.strip() if capture.returncode == 0 else ""
            # Clean up the dead session — it can never recover.
            subprocess.run(
                ["tmux", "kill-session", "-t", name],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if pane_content:
                lines = [ln.strip() for ln in pane_content.splitlines()
                         if ln.strip()]
                detail = _single_line_error("; ".join(lines[-3:]))
                reason = "agent command failed: " + (
                    detail if detail else "exited immediately")
            else:
                reason = "agent command exited immediately (no output)"
            return False, reason
    except (subprocess.SubprocessError, OSError):
        pass  # health check itself failed; assume the session is ok

    return True, None


def create_detached_holder(
    name: str,
    env: dict[str, str] | None = None,
    initial_size: tuple[int, int] | None = None,
) -> tuple[PaneIdentity | None, str | None]:
    """Create a short-lived inert session so identity can be marked first.

    The finite holder closes the only unmarked crash window: if the creator
    dies between ``new-session`` and ``set-option``, tmux removes the holder
    automatically instead of retaining an unowned process indefinitely. A
    validated *initial_size* becomes the provider's first PTY geometry when
    the holder is respawned.
    """
    use_env = bool(env) and tmux_version() >= (3, 2)
    args = ["tmux", "new-session", "-d"]
    args.extend(_detached_size_args(initial_size))
    if use_env and env:
        for key, value in env.items():
            args.extend(["-e", f"{key}={value}"])
    args.extend(["-s", name, "sleep 30"])
    try:
        subprocess.check_call(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except FileNotFoundError:
        return None, "tmux: command not found"
    except subprocess.CalledProcessError as exc:
        raw = (exc.stderr.decode("utf-8", errors="replace")
               if isinstance(exc.stderr, bytes) else str(exc.stderr or ""))
        return None, _single_line_error(raw) or (
            f"tmux new-session failed (exit {exc.returncode})")
    except OSError as exc:
        return None, _single_line_error(f"tmux new-session failed: {exc}")

    topology = session_topology(name)
    pane = topology.single_live_pane if topology is not None else None
    if pane is None:
        kill_session(name)
        return None, "created tmux session has no unique live pane"
    _configure_agent_session(pane.session_id)
    return pane, None


def exact_pane_alive(identity: PaneIdentity) -> bool:
    current = pane_identity(identity.pane_id)
    return bool(
        current is not None
        and not current.dead
        and current.session_id == identity.session_id
        and current.session_name == identity.session_name
    )


def kill_session_identity(identity: PaneIdentity) -> bool:
    """Kill an exact immutable tmux session, never a reused session name."""
    current = pane_identity(identity.pane_id)
    if (current is None
            or current.session_id != identity.session_id
            or current.session_name != identity.session_name):
        return False
    try:
        subprocess.check_call(
            ["tmux", "kill-session", "-t", identity.session_id],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def kill_pane_identity(identity: PaneIdentity) -> bool:
    """Kill one exact pane, including a verified remain-on-exit corpse."""
    current = pane_identity(identity.pane_id)
    if (
        current is None
        or current.pane_pid != identity.pane_pid
        or current.session_id != identity.session_id
        or current.session_name != identity.session_name
        or current.window_id != identity.window_id
        or current.dead != identity.dead
    ):
        return False
    try:
        subprocess.check_call(
            ["tmux", "kill-pane", "-t", identity.pane_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def start_detached_holder(
    identity: PaneIdentity, cmd: str,
) -> tuple[bool, str | None]:
    """Replace an exactly identified, already-marked holder with provider."""
    if not exact_pane_alive(identity):
        return False, "marked tmux holder disappeared before provider start"
    try:
        # Enable this only after the caller has durably marked the holder. An
        # unmarked holder must self-reap when its finite sleep exits. This is a
        # window option on the single-pane holder and works on tmux 2.7.
        subprocess.check_call(
            ["tmux", "set-window-option", "-t", identity.pane_id,
             "remain-on-exit", "on"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        kill_session_identity(identity)
        return False, "tmux could not enable provider launch diagnostics"
    if not respawn_pane(identity.pane_id, cmd):
        kill_session_identity(identity)
        return False, "tmux could not start the provider in the marked pane"

    # Port the legacy immediate-exit diagnosis to the two-step launch path.
    try:
        dead = subprocess.run(
            ["tmux", "display-message", "-p", "-t", identity.pane_id,
             "#{pane_dead}"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=2,
        )
        if dead.returncode == 0 and dead.stdout.strip() == "1":
            capture = subprocess.run(
                ["tmux", "capture-pane", "-t", identity.pane_id,
                 "-p", "-S", "-20"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=2,
            )
            lines = [line.strip() for line in capture.stdout.splitlines()
                     if line.strip()] if capture.returncode == 0 else []
            kill_session_identity(identity)
            detail = _single_line_error("; ".join(lines[-3:]))
            return False, "agent command failed: " + (
                detail or "exited immediately")
        if dead.returncode != 0 and not exact_pane_alive(identity):
            return False, "agent command exited immediately"
        subprocess.run(
            ["tmux", "set-window-option", "-t", identity.pane_id,
             "remain-on-exit", "off"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        # A diagnostic failure cannot authorize a different pane; retain the
        # exact identity and let normal liveness polling make the next decision.
        if not exact_pane_alive(identity):
            return False, "provider pane disappeared during launch"
    return True, None


def session_exists(name: str) -> bool:
    try:
        subprocess.check_call(
            ["tmux", "has-session", "-t", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def kill_session(name: str) -> bool:
    try:
        subprocess.check_call(
            ["tmux", "kill-session", "-t", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
