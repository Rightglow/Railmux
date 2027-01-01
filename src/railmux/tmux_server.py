"""Fail-closed routing for Railmux's dedicated tmux server."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping, MutableMapping, Sequence

from railmux import cursor_index


DEFAULT_SOCKET_LABEL = "railmux"
SOCKET_LABEL_ENV = "RAILMUX_TMUX_LABEL"
HISTORY_SOURCE_OPTION = "@railmux_history_source_v1"
TRANSCRIPT_SOURCE_OPTION = "@railmux_transcript_source_v1"
HISTORY_PROVIDER_OPTION = "@railmux_history_provider_v1"
_LABEL_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9-]{1,256}\Z")
_HISTORY_SOURCE_SCHEMA = 1
_TRANSCRIPT_SOURCE_SCHEMA = 1
_MAX_TRANSCRIPT_SOURCE_BYTES = 8192
_CONTINUATION_TAIL_BYTES = 4096
_MAX_CONTINUATION_HOPS = 8
_DEFAULT_DISCOVERY_TIMEOUT = 2.0
_WINDOWS_DISCOVERY_TIMEOUT = 5.0


class TmuxServerError(RuntimeError):
    """The dedicated tmux target is invalid or not safely addressable."""


class TmuxServerUnresponsive(TmuxServerError):
    """The dedicated tmux socket exists but did not answer promptly."""


class TmuxClientServerMismatch(TmuxServerError):
    """The selected tmux client cannot communicate with the live server."""


@dataclass(frozen=True)
class TmuxServerTarget:
    socket_path: str
    server_pid: int


@dataclass(frozen=True)
class TranscriptSource:
    """One bounded, provider-owned transcript locator stamped by Railmux."""

    provider: str
    session_id: str
    path: Path


def target_argv(target: TmuxServerTarget, *args: str) -> list[str]:
    """Address one already-discovered server by its exact socket path."""
    if not target.socket_path or target.server_pid <= 0:
        raise TmuxServerError("invalid tmux server target")
    return ["tmux", "-S", target.socket_path, *args]


def _discover_label_target(
    label: str,
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> TmuxServerTarget | None:
    """Resolve *label* without allowing the caller's ``TMUX`` to redirect it."""
    try:
        result = subprocess.run(
            ["tmux", "-L", label, "display-message", "-p",
             "#{socket_path} #{pid}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
            env=None if env is None else dict(env),
        )
    except subprocess.TimeoutExpired as exc:
        raise TmuxServerUnresponsive(
            f"the tmux server '{label}' is not responding; run 'railmux "
            "doctor' for diagnostics or 'railmux config' to check the "
            "selected tmux"
        ) from exc
    except OSError:
        return None
    stderr = result.stderr.strip().lower()
    mismatch = (
        "server version is too old for client" in stderr
        or "client version is too old for server" in stderr
        or "protocol version mismatch" in stderr
    )
    if mismatch:
        raise TmuxClientServerMismatch(
            "the selected tmux client is incompatible with the existing "
            "Railmux tmux server; choose a matching executable with 'railmux "
            "config' (existing sessions were left untouched)"
        )
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    # tmux 2.7 under the C locale sanitizes a literal tab in formatted output
    # to ``_``. A final ASCII space remains stable; split from the right so a
    # valid socket path containing spaces is preserved verbatim.
    fields = raw.rsplit(" ", 1)
    if len(fields) != 2 or not fields[0]:
        raise TmuxServerError(
            "tmux returned an invalid server identity; run 'railmux doctor' "
            "for diagnostics or 'railmux config' to check the selected tmux"
        )
    try:
        server_pid = int(fields[1])
    except ValueError as exc:
        raise TmuxServerError(
            "tmux returned an invalid server identity; run 'railmux doctor' "
            "for diagnostics or 'railmux config' to check the selected tmux"
        ) from exc
    if server_pid <= 0:
        raise TmuxServerError(
            "tmux returned an invalid server identity; run 'railmux doctor' "
            "for diagnostics or 'railmux config' to check the selected tmux"
        )
    return TmuxServerTarget(fields[0], server_pid)


def socket_label(env: Mapping[str, str] | None = None) -> str:
    """Return a safe non-default socket label.

    The environment override exists for isolated tests and intentionally
    separate Railmux instances.  It can never opt back into tmux's shared
    ``default`` socket.
    """
    source = os.environ if env is None else env
    label = source.get(SOCKET_LABEL_ENV, DEFAULT_SOCKET_LABEL)
    if not _LABEL_RE.fullmatch(label) or label == "default":
        raise TmuxServerError(
            f"{SOCKET_LABEL_ENV} must be 1-64 ASCII letters, digits, '.', "
            "'_' or '-', and must not be 'default'"
        )
    return label


def tmux_argv(*args: str, env: Mapping[str, str] | None = None) -> list[str]:
    """Build an argv that can never fall back to tmux's default socket."""
    return ["tmux", "-L", socket_label(env), *args]


def client_feature_args(features: Sequence[str]) -> list[str]:
    """Return a bounded tmux client ``-T`` feature override.

    Features are selected only from Railmux-owned terminal evidence.  Keep
    validation here because this fragment is inserted before the tmux command,
    where an accidental option-shaped value would otherwise change parsing.
    """
    if not features:
        return []
    if any(
        not isinstance(feature, str)
        or re.fullmatch(r"[a-z][a-z0-9-]{0,31}", feature) is None
        for feature in features
    ):
        raise TmuxServerError("invalid tmux client feature")
    return ["-T", ",".join(dict.fromkeys(features))]


def current_socket_path(env: Mapping[str, str] | None = None) -> str | None:
    """Parse the exact socket path from tmux's ``TMUX`` environment value."""
    source = os.environ if env is None else env
    raw = source.get("TMUX")
    if not raw:
        return None
    fields = raw.rsplit(",", 2)
    if len(fields) != 3 or not fields[0]:
        return None
    return fields[0]


def current_target(
    env: Mapping[str, str] | None = None,
) -> TmuxServerTarget | None:
    """Parse the exact server endpoint inherited by the current tmux pane."""
    source = os.environ if env is None else env
    raw = source.get("TMUX")
    if not raw:
        return None
    fields = raw.rsplit(",", 2)
    if len(fields) != 3 or not fields[0]:
        return None
    try:
        server_pid = int(fields[1])
    except ValueError:
        return None
    if server_pid <= 0:
        return None
    return TmuxServerTarget(fields[0], server_pid)


def startup_timeout(env: Mapping[str, str] | None = None) -> float:
    """Allow MSYS2 time to classify a stale socket on lookup and creation."""
    from railmux.provider_paths import running_in_windows_wrapper

    if running_in_windows_wrapper(os.environ if env is None else env):
        return _WINDOWS_DISCOVERY_TIMEOUT
    return _DEFAULT_DISCOVERY_TIMEOUT


def discover_target(
    *,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> TmuxServerTarget | None:
    """Resolve the live dedicated server without starting a new server.

    MSYS2 tmux can need slightly more than two seconds to classify an
    abandoned AF_UNIX pathname as having no live server.  Give only the
    managed Windows wrapper enough time to receive that authoritative result;
    explicit watchdog probes retain their caller-selected bounds.
    """
    if timeout is None:
        timeout = startup_timeout(env)
    return _discover_label_target(socket_label(env), timeout=timeout, env=env)


def discover_legacy_target(
    *,
    timeout: float = 1.0,
    env: Mapping[str, str] | None = None,
) -> TmuxServerTarget | None:
    """Resolve tmux's historical ``default`` server without starting it."""
    return _discover_label_target("default", timeout=timeout, env=env)


def target_is_live(
    target: TmuxServerTarget,
    *,
    timeout: float = 1.0,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Revalidate an immutable server identity through its exact socket."""
    try:
        raw = subprocess.check_output(
            target_argv(target, "display-message", "-p", "#{pid}"),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            env=None if env is None else dict(env),
        ).strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return raw == str(target.server_pid)


def target_has_session(
    target: TmuxServerTarget,
    session_id: str,
    *,
    timeout: float = 1.0,
) -> bool:
    """Check one immutable session identity on one immutable server."""
    if not session_id.startswith("$") or not session_id[1:].isdigit():
        return False
    try:
        raw = subprocess.check_output(
            target_argv(
                target, "display-message", "-t", session_id, "-p",
                "#{pid} #{session_id}",
            ),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        ).strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return raw == f"{target.server_pid} {session_id}"


def target_session_id(
    target: TmuxServerTarget,
    session_name: str,
    *,
    timeout: float = 0.5,
    client_pid: int | None = None,
) -> str | None:
    """Resolve an exact session, optionally requiring our client to be attached."""
    if not session_name or "\t" in session_name or "\n" in session_name:
        return None
    if client_pid is not None and client_pid <= 0:
        return None
    command = "list-sessions" if client_pid is None else "list-clients"
    prefix = "#{pid} " if client_pid is None else "#{pid} #{client_pid} "
    expected = f"{target.server_pid} "
    if client_pid is not None:
        expected += f"{client_pid} "
    try:
        output = subprocess.check_output(
            target_argv(
                target, command, "-F", prefix + "#{session_id} #{session_name}",
            ),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    matches: list[str] = []
    for line in output.splitlines():
        if not line.startswith(expected):
            continue
        session_id, _, name = line[len(expected):].partition(" ")
        if name == session_name and session_id.startswith("$") and session_id[1:].isdigit():
            matches.append(session_id)
    return matches[0] if len(matches) == 1 else None


def encode_history_source(
    target: TmuxServerTarget,
    session_id: str,
    *,
    legacy: bool,
) -> str | None:
    """Encode a non-authoritative locator for a nested display's history."""
    if (
        target.server_pid <= 0
        or not session_id.startswith("$")
        or not session_id[1:].isdigit()
    ):
        return None
    return json.dumps(
        {
            "schema_version": _HISTORY_SOURCE_SCHEMA,
            "scope": "legacy" if legacy else "dedicated",
            "server_pid": target.server_pid,
            "session_id": session_id,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _codex_rollout_name_matches(name: str, session_id: str) -> bool:
    """A thread's rollout, including a later ``<thread>_<segment>`` file."""
    if name.startswith("rollout-") and name.endswith(f"-{session_id}.jsonl"):
        return True
    match = _CODEX_SEGMENT_RE.fullmatch(name)
    return match is not None and match.group(1) == session_id


def encode_transcript_source(
    provider: str,
    session_id: str,
    path: Path,
) -> str | None:
    """Encode an exact transcript hint for a displayed managed agent pane."""
    raw_path = str(path)
    valid_name = _transcript_name_matches(provider, session_id, path)
    if (
        provider not in {"claude", "codex", "cursor"}
        or not _SESSION_ID_RE.fullmatch(session_id)
        or not path.is_absolute()
        or not valid_name
        or len(raw_path) > 4096
    ):
        return None
    return json.dumps(
        {
            "schema_version": _TRANSCRIPT_SOURCE_SCHEMA,
            "provider": provider,
            "session_id": session_id,
            "path": raw_path,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def decode_transcript_source(raw: str) -> TranscriptSource | None:
    """Decode a transcript locator without opening its untrusted path."""
    if not isinstance(raw, str) or not raw or len(
        raw.encode("utf-8", errors="replace")
    ) > (
        _MAX_TRANSCRIPT_SOURCE_BYTES
    ):
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {
        "schema_version", "provider", "session_id", "path",
    }:
        return None
    provider = payload.get("provider")
    session_id = payload.get("session_id")
    raw_path = payload.get("path")
    if (
        payload.get("schema_version") != _TRANSCRIPT_SOURCE_SCHEMA
        or provider not in {"claude", "codex", "cursor"}
        or not isinstance(session_id, str)
        or not _SESSION_ID_RE.fullmatch(session_id)
        or not isinstance(raw_path, str)
        or not raw_path
        or len(raw_path) > 4096
    ):
        return None
    path = Path(raw_path)
    valid_name = _transcript_name_matches(provider, session_id, path)
    if not path.is_absolute() or not valid_name:
        return None
    return TranscriptSource(provider, session_id, path)


def _transcript_name_matches(provider: str, session_id: str, path: Path) -> bool:
    if provider == "codex":
        return _codex_rollout_name_matches(path.name, session_id)
    if provider == "cursor":
        return path.is_absolute() and cursor_index.transcript_path_matches(
            path, session_id, cursor_index.home())
    return provider == "claude" and path.name == f"{session_id}.jsonl"


def _open_owned_regular_file(path: Path) -> int | None:
    """Open a same-user regular file without following the final symlink."""
    flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = -1
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_size < 0
    ):
        os.close(fd)
        return None
    return fd


def _claude_continuation_id(fd: int) -> str | None:
    """Return the successor session named by a final ``continued-in`` record.

    Claude Code can move a live conversation to a new session file, copying
    the full history and ending the old file with one ``continued-in``
    record. Only that exact final record is trusted.
    """
    try:
        size = os.fstat(fd).st_size
        tail = os.pread(
            fd,
            min(size, _CONTINUATION_TAIL_BYTES),
            max(0, size - _CONTINUATION_TAIL_BYTES),
        )
    except OSError:
        return None
    lines = tail.rstrip(b"\n").rsplit(b"\n", 1)
    if b"continued-in" not in lines[-1]:
        return None
    try:
        record = json.loads(lines[-1])
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("type") != "continued-in":
        return None
    successor = record.get("continuedInSessionId")
    if not isinstance(successor, str) or not _SESSION_ID_RE.fullmatch(successor):
        return None
    return successor


def open_transcript_source(raw: str) -> tuple[TranscriptSource, int] | None:
    """Open an exact same-user transcript without following the final symlink.

    A Claude transcript that was continued in another session resolves to the
    newest same-directory successor, so history keeps following the live pane.
    """
    source = decode_transcript_source(raw)
    if source is None:
        return None
    fd = _open_owned_regular_file(source.path)
    if fd is None:
        return None
    if source.provider != "claude":
        return source, fd
    seen = {source.session_id}
    for _ in range(_MAX_CONTINUATION_HOPS):
        successor = _claude_continuation_id(fd)
        if successor is None or successor in seen:
            break
        path = source.path.with_name(f"{successor}.jsonl")
        next_fd = _open_owned_regular_file(path)
        if next_fd is None:
            break
        os.close(fd)
        fd = next_fd
        source = TranscriptSource(source.provider, successor, path)
        seen.add(successor)
    return source, fd


_CODEX_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_CODEX_SEGMENT_RE = re.compile(
    r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-"
    rf"({_CODEX_UUID})(?:_{_CODEX_UUID})?\.jsonl\Z"
)
_CODEX_SEGMENT_LIMIT = 64


def codex_segment_thread(path: Path) -> str | None:
    """Thread identity shared by the initial rollout and numbered segments."""
    match = _CODEX_SEGMENT_RE.fullmatch(path.name)
    return match.group(1) if match is not None else None


def codex_earlier_segments(path: Path) -> list[Path]:
    """Older same-thread rollout segments of a Codex rollout, oldest first.

    Codex continues a long thread in ``rollout-<time>-<thread>_<segment>``
    files, possibly under later date directories; each holds only its own
    turns. Only files of the exact thread under the same sessions root and
    named before *path* qualify.
    """
    match = _CODEX_SEGMENT_RE.fullmatch(path.name)
    if match is None or len(path.parents) < 4:
        return []
    root = path.parents[3]
    try:
        candidates = sorted(
            candidate
            for candidate in root.glob(f"*/*/*/rollout-*-{match.group(1)}*.jsonl")
            if codex_segment_thread(candidate) == match.group(1)
            and candidate.name < path.name
        )
    except OSError:
        return []
    return candidates[-_CODEX_SEGMENT_LIMIT:]


def open_owned_transcript_file(path: Path) -> int | None:
    """Open one more transcript file under the same safety rules."""
    return _open_owned_regular_file(path)


def resolve_history_pane(
    raw: str,
    *,
    timeout: float = 0.5,
) -> tuple[TmuxServerTarget, str] | None:
    """Resolve a nested source and its sole live pane with one session probe."""
    if not raw or len(raw) > 256:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {
        "schema_version", "scope", "server_pid", "session_id",
    }:
        return None
    scope = payload.get("scope")
    server_pid = payload.get("server_pid")
    session_id = payload.get("session_id")
    if (
        payload.get("schema_version") != _HISTORY_SOURCE_SCHEMA
        or scope not in ("dedicated", "legacy")
        or not isinstance(server_pid, int)
        or isinstance(server_pid, bool)
        or server_pid <= 0
        or not isinstance(session_id, str)
        or not session_id.startswith("$")
        or not session_id[1:].isdigit()
    ):
        return None
    try:
        target = (
            discover_legacy_target(timeout=timeout)
            if scope == "legacy"
            else discover_target(timeout=timeout)
        )
    except TmuxServerError:
        return None
    if target is None or target.server_pid != server_pid:
        return None
    pane_id = target_single_pane_id(target, session_id, timeout=timeout)
    if pane_id is None:
        return None
    return target, pane_id


def target_single_pane_id(
    target: TmuxServerTarget,
    session_id: str,
    *,
    timeout: float = 0.5,
) -> str | None:
    """Return the sole live pane of an exact target session, fail closed."""
    if not session_id.startswith("$") or not session_id[1:].isdigit():
        return None
    try:
        output = subprocess.check_output(
            target_argv(
                target, "list-panes", "-s", "-t", session_id, "-F",
                "#{pid} #{session_id} #{pane_id} #{pane_dead}",
            ),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    panes: list[str] = []
    for line in output.splitlines():
        fields = line.split(" ")
        if len(fields) != 4 or fields[:2] != [str(target.server_pid), session_id]:
            return None
        pane_id, dead = fields[2:]
        if (
            dead != "0"
            or not pane_id.startswith("%")
            or not pane_id[1:].isdigit()
        ):
            return None
        panes.append(pane_id)
    return panes[0] if len(panes) == 1 else None


def kill_target_session(
    target: TmuxServerTarget,
    session_id: str,
    *,
    timeout: float = 2.0,
) -> bool:
    """Kill exactly one revalidated session on an explicitly chosen server."""
    if not target_has_session(target, session_id, timeout=timeout):
        return False
    try:
        subprocess.run(
            target_argv(target, "kill-session", "-t", session_id),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return not target_has_session(target, session_id, timeout=timeout)


def is_current_server(target: TmuxServerTarget | None = None) -> bool:
    """Whether ``TMUX`` addresses the same Unix socket as the dedicated server."""
    current = current_socket_path()
    if current is None:
        return False
    resolved = discover_target() if target is None else target
    if resolved is None:
        return False
    try:
        return Path(current).samefile(resolved.socket_path)
    except OSError:
        # Identity must be proven.  A matching basename or unresolved path is
        # insufficient because a foreign ``tmux -S .../railmux`` can spoof it.
        return False


def exec_environment(
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Copy the environment for nesting into the dedicated tmux server."""
    result = dict(os.environ if env is None else env)
    result.pop("TMUX", None)
    result.pop("TMUX_PANE", None)
    return result


def sync_server_environment(
    target: TmuxServerTarget,
    env: Mapping[str, str] | None = None,
    *,
    timeout: float = 1.0,
) -> bool:
    """Synchronize the bounded runtime environment on one proven server.

    Existing provider processes are intentionally untouched. This affects only
    future panes and tmux run-shell helpers on Railmux's dedicated server.
    """
    source = os.environ if env is None else env
    argv = target_argv(target)
    for name in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = source.get(name)
        if name != "LC_ALL":
            argv.append(";")
        argv.extend(["set-environment", "-g"])
        if value is None:
            argv.extend(["-u", name])
        elif value.endswith(";"):
            # tmux interprets a trailing semicolon as a command separator.
            return False
        else:
            argv.extend([name, value])
    try:
        subprocess.run(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return True


@contextmanager
def scoped_target_environment(
    target: TmuxServerTarget,
    env: MutableMapping[str, str] | None = None,
) -> Iterator[None]:
    """Temporarily route legacy bare tmux helpers to one proven target.

    This is used only by the single-threaded CLI before ``exec`` so the
    interrupted-swap repair can run on the dedicated server without touching
    the caller's server.
    """
    target_env = os.environ if env is None else env
    saved = {name: target_env.get(name) for name in ("TMUX", "TMUX_PANE")}
    target_env["TMUX"] = f"{target.socket_path},{target.server_pid},0"
    target_env.pop("TMUX_PANE", None)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                target_env.pop(name, None)
            else:
                target_env[name] = value


def launcher_argv(
    launch_prefix: Sequence[str],
    forwarded_args: Sequence[str],
    *,
    client_features: Sequence[str] = (),
) -> list[str]:
    """Build the only supported entry into the dedicated Railmux workspace.

    The dedicated server's inherited status line stays off.  ``App.run`` turns
    it on at session scope only after the managed UI is ready, so tmux cannot
    expose its stock status line underneath the startup/restoration surface.
    Keeping the baseline global also makes early failures and soft-quit shells
    clean without requiring a child process to repair partially-started UI.
    """
    return tmux_argv(
        *client_feature_args(client_features),
        "start-server",
        ";",
        "set-option",
        "-g",
        "status",
        "off",
        ";",
        "new-session",
        "-A",
        "-s",
        "railmux",
        *launch_prefix,
        "--inside-tmux",
        *forwarded_args,
    )


_MANAGED_WINDOWS_SESSION_ENV = (
    "RAILMUX_WINDOWS_RUNTIME",
    "RAILMUX_MSYS2_RUNTIME_ID",
    "RAILMUX_MSYS2_APP_ID",
)
_MANAGED_WINDOWS_SESSION_VALUE_RE = re.compile(
    r"[A-Za-z0-9_.-]{1,128}\Z"
)


def _managed_windows_session_environment_args(
    env: Mapping[str, str] | None,
) -> list[str]:
    """Return bounded, non-secret tmux ``new-session -e`` arguments.

    A detached outer session can be created by an existing dedicated server
    whose inherited environment belongs to an older Railmux app layer. Pass
    only the three independently verified managed-runtime identity hints to
    the new pane; provider credentials and the rest of the caller environment
    must remain outside tmux metadata.
    """
    if env is None or env.get("RAILMUX_WINDOWS_RUNTIME") != "msys2":
        return []
    result: list[str] = []
    for name in _MANAGED_WINDOWS_SESSION_ENV:
        value = env.get(name)
        if (not isinstance(value, str)
                or _MANAGED_WINDOWS_SESSION_VALUE_RE.fullmatch(value) is None):
            continue
        result.extend(["-e", f"{name}={value}"])
    return result


def _initial_session_size_args(
    initial_size: tuple[int, int] | None,
) -> list[str]:
    """Return bounded tmux dimensions for a newly created detached window."""
    if not isinstance(initial_size, tuple) or len(initial_size) != 2:
        return []
    width, height = initial_size
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or not 0 < width <= 65535
        or not 0 < height <= 65535
    ):
        return []
    return ["-x", str(width), "-y", str(height)]


def ensure_detached_launcher_session(
    target: TmuxServerTarget,
    launch_prefix: Sequence[str],
    forwarded_args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    initial_size: tuple[int, int] | None = None,
    timeout: float = 5.0,
) -> str | None:
    """Create the outer UI detached on one already-proven server.

    Managed Windows uses this only when a proven existing server has no outer
    UI, commonly because Soft Quit left provider sessions alive in another
    Terminal Services session.  A new tmux client can then reject
    ``new-session -A`` before the outer session exists, so the server-origin
    terminal bridge has no immutable session to attach.

    An exact pre/post server-PID check fences the mutation.  A concurrent
    launcher may win the create race; resolving one exact resulting session is
    success regardless of this client's ``new-session`` return code.
    """
    existing = target_session_id(target, "railmux", timeout=0.5)
    if existing is not None:
        return existing
    if not launch_prefix or not target_is_live(target, timeout=1.0, env=env):
        return None
    try:
        subprocess.run(
            target_argv(
                target,
                "new-session",
                "-d",
                "-s",
                "railmux",
                *_initial_session_size_args(initial_size),
                *_managed_windows_session_environment_args(env),
                *launch_prefix,
                "--inside-tmux",
                *forwarded_args,
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=None if env is None else dict(env),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not target_is_live(target, timeout=1.0, env=env):
        return None
    return target_session_id(target, "railmux", timeout=1.0)
