"""Remote half of the coalesced full-window SSH client.

This module deliberately attaches one real tmux client inside a private PTY.
tmux therefore remains the compositor and input authority for the Railmux
sidebar, borders, status line, and agent panes.  PTY output is consumed into a
headless terminal screen and only bounded latest-state frames cross SSH.

Several helpers may attach to the same managed window. On EOF or lease expiry,
each helper terminates only the exact tmux *client process* it created; it never
kills the session, panes, or agents. An explicit, locally confirmed replacement
path exists solely to recover older helpers which held the attach lock for life.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import termios
import threading
import time
from bisect import bisect_left
from collections import OrderedDict, deque
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Callable, Sequence

from railmux import (
    __version__,
    cursor_index,
    image_paste,
    local_open,
    restart_state,
    ssh_connections,
    tmux_ctl,
    tmux_health,
    tmux_server,
    windows_tmux_lifecycle,
)
from railmux import transcript as transcript_renderer
from railmux.codex_transcript import render_codex_native
from railmux.config import Config, ConfigError, default_config_path, load_config
from railmux.fast_display_protocol import (
    HistoryBatch,
    HistorySnapshot,
    InputKind,
    InputFrameDecoder,
    ImagePasteResult,
    MAX_HISTORY_LINES,
    PathKind,
    PathOpenResult,
    PathResult,
    PROTOCOL_VERSION,
    REMOTE_CONFIG_PROTOCOL,
    REMOTE_ATTACH_ACCEPTED,
    REMOTE_ATTACH_BUSY,
    REMOTE_HELLO_PREFIX,
    REMOTE_START,
    VERSIONED_START,
    VERSION_LABEL,
    RemoteExit,
    decode_claude_history_choice,
    decode_history_prefetch,
    decode_history_request,
    decode_image_begin,
    decode_image_chunk,
    decode_image_identity,
    decode_path_request,
    decode_path_open_request,
    encode_bell,
    encode_claude_history_policy_result,
    encode_clipboard_copy,
    encode_history_batch,
    encode_history_snapshot,
    encode_image_paste_result,
    encode_path_result,
    encode_path_open_result,
    encode_update,
)
from railmux.fast_display_history import (
    HistoryCaptureJob,
    HistoryCaptureWorker,
    _codex_prompt,
    codex_command_center_visible,
    codex_divider_offset,
    codex_dividers,
    codex_prompt_before,
    codex_side_chat_visible,
    render_codex_prompt,
)
from railmux.fast_display_input import _display_units, _display_width
from railmux.terminal_screen import (
    HyperlinkTrackingStream,
    Osc52ClipboardDecoder as _Osc52ClipboardDecoder,
    OscColorQueryResponder as _OscColorQueryResponder,
    ScreenState as _ScreenState,
    _safe_hyperlink,
    build_screen_update,
    extended_pyte as _extended_pyte,
    render_rows,
)
from railmux.ui.workspace import (
    COMPACT_ENTER_HEIGHT,
    COMPACT_ENTER_WIDTH,
    COMPACT_RESIZE_OPTION,
    COMPACT_RESIZE_SEQUENCE,
)
from railmux.settings import Settings
from railmux.provider_paths import provider_path
from railmux.runtime_config import (
    activate_runtime_environment,
    check_executable,
    check_utf8_locale,
)
from railmux.tool_panes import (
    TOOL_PANE_OPTION,
    is_tool_pane_marker,
    manager_for_session,
)


_COMPACT_PREPARE_TIMEOUT = 0.4
_COMPACT_TMUX_TIMEOUT = 0.15


class DisplayServerError(RuntimeError):
    """A bounded error safe to show through SSH stderr."""


class DisplayServerBusy(DisplayServerError):
    """The short attach mutex is held by a legacy or starting helper."""


def apply_claude_history_choice(
    policy: str,
    *,
    persistent: bool,
    current_override: str | None,
    settings: Settings | None = None,
) -> tuple[bool, str | None]:
    """Apply one remote history choice without losing a prior override."""
    applied = (
        (settings or Settings()).set_claude_history_policy(policy)
        if persistent
        else True
    )
    if not applied:
        return False, current_override
    # A persistent choice must leave the settings file authoritative so an
    # Options edit in the running Railmux UI takes effect on the next capture.
    return True, None if persistent else policy


def refresh_claude_history_override(
    current_override: str | None,
    persisted_at_choice: str | None,
    current_persisted: str,
) -> tuple[str | None, str | None]:
    """Clear a one-connection choice after Options changes its baseline."""
    if (
        current_override is not None
        and persisted_at_choice is not None
        and current_persisted != persisted_at_choice
    ):
        return None, None
    return current_override, persisted_at_choice


_WATCHDOG_INTERVAL = 5.0
_WATCHDOG_FAILURES = 3
_START_HANDSHAKE_TIMEOUT = 300.0
_ATTACH_LOCK_TIMEOUT = 2.0
_REPLACE_LOCK_TIMEOUT = 5.0
_CLIENT_LEASE_TIMEOUT = 45.0
_WINDOW_SIZE_ATTEMPTS = 3
# Leave generous headroom below both protocol byte ceilings after metadata,
# zlib framing, and viewport padding. An unusually wide, heavily styled
# scrollback may therefore return fewer lines than requested, which the client
# treats as the effective end instead of allowing the helper to fail.
_HISTORY_SNAPSHOT_RAW_BUDGET = 12 * 1024 * 1024


def _fast_dependency_ready() -> bool:
    """Return whether the installed SSH display dependency is usable."""
    try:
        import pyte
        from pyte import modes as _modes  # noqa: F401

        _extended_pyte(pyte)
    except (ImportError, AttributeError, TypeError):
        return False
    return True


def _emit_remote_hello(
    ready: bool,
    *,
    config_status: str = "valid",
    tmux_configured: bool = False,
    tmux_available: bool | None = None,
) -> None:
    """Describe compatibility before acquiring or attaching any tmux state."""
    payload = json.dumps(
        {
            "protocol": PROTOCOL_VERSION,
            "ready": ready,
            "tmux": (
                shutil.which("tmux") is not None
                if tmux_available is None
                else tmux_available
            ),
            "config_status": config_status,
            "tmux_configured": tmux_configured,
            "config_protocol": REMOTE_CONFIG_PROTOCOL,
            "platform": (
                "windows-msys2"
                if os.environ.get("RAILMUX_WINDOWS_RUNTIME") == "msys2"
                else "posix"
            ),
            "version": __version__,
            "versioned_start": True,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    sys.stdout.buffer.write(REMOTE_HELLO_PREFIX + payload + b"\n")
    sys.stdout.buffer.flush()


def _await_client_start(timeout: float = _START_HANDSHAKE_TIMEOUT) -> str | None:
    """Accept the exact legacy start or a bounded, versioned acknowledgement."""
    # Avoid buffered read-ahead into the binary stream, and apply the same
    # deadline even if a client stalls partway through the acknowledgement.
    fd = sys.stdin.buffer.fileno()
    deadline = time.monotonic() + timeout
    line = bytearray()
    while len(line) < len(VERSIONED_START) + 65:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            return None
        part = os.read(fd, 1)
        if not part:
            return None
        line.extend(part)
        if part == b"\n":
            break
    if line == REMOTE_START:
        return "unknown"
    if line.startswith(VERSIONED_START) and line.endswith(b"\n"):
        version = line[len(VERSIONED_START):-1].decode("ascii", errors="replace")
        if VERSION_LABEL.fullmatch(version):
            return version
    return None


@dataclass(frozen=True)
class _PaneGeometry:
    pane_id: str
    x: int
    y: int
    width: int
    height: int
    history_server: tmux_server.TmuxServerTarget | None = None
    history_pane_id: str | None = None
    mouse_forwardable: bool = False
    history_size: int = 0
    alternate_on: bool = False
    transcript_source: str | None = None
    transcript_backed: bool = False
    transcript_provider: str | None = None
    claude_history_policy: str = "ask"
    codex_history_policy: str = "native"
    history_generation: int = 0
    route_generation: int = 0
    canonical_history: bool = False
    native_history: bool = False
    codex_pane: bool = False
    devin_pane: bool = False
    cursor_pane: bool = False


@dataclass
class _PendingImageUpload:
    request_id: int
    pane_id: str
    generation: int
    total_bytes: int
    digest: bytes
    data: bytearray

    def append(self, offset: int, chunk: bytes) -> bool:
        if offset != len(self.data) or offset + len(chunk) > self.total_bytes:
            return False
        self.data.extend(chunk)
        return True


class _ImageUploadController:
    """One bounded in-order image transaction for an attached helper."""

    def __init__(self) -> None:
        self.pending: _PendingImageUpload | None = None

    def begin(self, session_id: str, data: bytes) -> ImagePasteResult | None:
        request_id, pane_id, generation, total_bytes, digest = decode_image_begin(data)
        if self.pending is not None:
            return ImagePasteResult(
                request_id,
                False,
                "warning",
                "Another image paste is still active",
            )
        route_valid = any(
            generation != 0
            and pane.pane_id == pane_id
            and pane.route_generation == generation
            for pane in _list_agent_panes(session_id, use_cache=False)
        )
        if not route_valid:
            return ImagePasteResult(
                request_id,
                False,
                "warning",
                "Image paste cancelled because the active agent pane changed",
            )
        self.pending = _PendingImageUpload(
            request_id,
            pane_id,
            generation,
            total_bytes,
            digest,
            bytearray(),
        )
        return None

    def chunk(self, data: bytes) -> ImagePasteResult | None:
        request_id, offset, chunk = decode_image_chunk(data)
        if (
            self.pending is not None
            and self.pending.request_id == request_id
            and self.pending.append(offset, chunk)
        ):
            return None
        if self.pending is not None and self.pending.request_id == request_id:
            self.pending = None
        return ImagePasteResult(
            request_id,
            False,
            "error",
            "Image upload was incomplete or out of order",
        )

    def cancel(self, data: bytes) -> None:
        request_id = decode_image_identity(data)
        if self.pending is not None and self.pending.request_id == request_id:
            self.pending = None

    def commit(self, session_id: str, data: bytes) -> ImagePasteResult:
        request_id = decode_image_identity(data)
        upload = self.pending
        self.pending = None
        if (
            upload is None
            or upload.request_id != request_id
            or len(upload.data) != upload.total_bytes
            or not secrets.compare_digest(
                hashlib.sha256(upload.data).digest(),
                upload.digest,
            )
        ):
            return ImagePasteResult(
                request_id,
                False,
                "error",
                "Image upload did not pass integrity validation",
            )
        return paste_image_into_pane(
            session_id,
            upload.request_id,
            upload.pane_id,
            upload.generation,
            bytes(upload.data),
        )


@dataclass(frozen=True)
class _TranscriptCacheEntry:
    identity: tuple[int, int, int, int]
    rows: tuple[bytes, ...]
    more_available: bool
    total_rows: int = 0
    timeline_stable: bool = True
    built_at: float = 0.0


@dataclass(frozen=True)
class _TranscriptFormatCacheEntry:
    identity: tuple[int, int, int, int]
    formatted: str
    truncated: bool


_TRANSCRIPT_CACHE: OrderedDict[tuple[str, int], _TranscriptCacheEntry] = OrderedDict()
_TRANSCRIPT_CACHE_LIMIT = 4
# Routing prefetches may reuse rows from a transcript that has since grown,
# but only briefly: the first wheel tick paints that prefetch, and a reply
# taller than the screen would otherwise lose its rows above the viewport.
_TRANSCRIPT_STALE_SECONDS = 2.0
_TRANSCRIPT_FORMAT_CACHE: OrderedDict[
    tuple[str, str, int | None], _TranscriptFormatCacheEntry
] = OrderedDict()
_TRANSCRIPT_FORMAT_CACHE_LIMIT = 2
_TRANSCRIPT_FORMAT_CACHE_MAX_CHARS = 4 * 1024 * 1024
_INFERRED_TRANSCRIPTS: OrderedDict[tuple[str, int], tuple[bool, str | None]] = (
    OrderedDict()
)
_INFERRED_TRANSCRIPT_LIMIT = 8
_PANE_GEOMETRY_CACHE: OrderedDict[
    tuple[str, str, str, str, str], tuple[float, tuple[_PaneGeometry, ...]]
] = OrderedDict()
_PANE_GEOMETRY_CACHE_LIMIT = 8
_PANE_GEOMETRY_CACHE_TTL = 0.25
_TRANSCRIPT_MAX_BYTES = 32 * 1024 * 1024
_SESSION_BINDING_OPTION = "@railmux_binding_v1"
_SWAP_OPTIONS = ("@railmux_swap_primary", "@railmux_swap_secondary")
_HISTORY_GENERATION_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _history_generation(marker: str, server_identity: str = "") -> int:
    """Map one validated provider UUID to a bounded opaque wire epoch."""
    generation_marker = f"{marker}@{server_identity}"
    if marker.startswith(tmux_ctl.RAILMUX_CANONICAL_HISTORY_PREFIX):
        marker = marker[len(tmux_ctl.RAILMUX_CANONICAL_HISTORY_PREFIX) :]
    if not _HISTORY_GENERATION_RE.fullmatch(marker):
        return 0
    return int.from_bytes(
        hashlib.blake2b(
            generation_marker.lower().encode("ascii"),
            digest_size=8,
            person=b"railmux-history",
        ).digest(),
        "big",
    )


def _route_generation(server_identity: str, pane_id: str) -> int:
    """Map one tmux server/pane birth identity to a nonzero wire epoch."""
    if not server_identity.isdigit() or re.fullmatch(r"%[0-9]+", pane_id) is None:
        return 0
    value = int.from_bytes(
        hashlib.blake2b(
            f"{server_identity}:{pane_id}".encode("ascii"),
            digest_size=8,
            person=b"railmux-route",
        ).digest(),
        "big",
    )
    return value or 1


def _tmux_output(*args: str) -> str:
    try:
        return subprocess.check_output(
            tmux_server.tmux_argv(*args),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        ).strip()
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise DisplayServerError("tmux command failed") from exc


def _try_session_id(session: str) -> str | None:
    """Resolve a named session without treating absence as a server failure."""
    try:
        value = subprocess.check_output(
            tmux_server.tmux_argv(
                "display-message", "-p", "-t", session, "#{session_id}"
            ),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0 if session.startswith("$") else tmux_server.startup_timeout(),
        ).strip()
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ):
        return None
    if not value.startswith("$") or not value[1:].isdigit():
        return None
    return value


def _session_controller_pane(session_id: str) -> str | None:
    """Return the unique live controller in an exact session-scoped snapshot.

    A swap keeper is a grouped tmux session sharing the Railmux window.  When
    that keeper exists, formatting ``#{session_id}`` with the shared pane as
    the target may report the keeper's ID even though the pane is also visible
    through the managed Railmux session.  Listing panes through the immutable
    managed session ID preserves the intended session scope and lets us check
    membership without confusing a healthy grouped window for identity drift.
    """
    try:
        snapshot = _tmux_output(
            "list-panes",
            "-t",
            session_id,
            "-F",
            "#{session_id}\t#{pane_id}\t#{pane_dead}\t"
            "#{@railmux_controller_pane}",
        )
    except DisplayServerError:
        return None

    panes: dict[str, bool] = {}
    controllers: set[str] = set()
    for row in snapshot.splitlines():
        parts = row.split("\t")
        if len(parts) != 4:
            return None
        row_session, pane_id, pane_dead, controller = parts
        if (
            row_session != session_id
            or not pane_id.startswith("%")
            or not pane_id[1:].isdigit()
            or pane_id in panes
            or pane_dead not in {"0", "1"}
            or not controller.startswith("%")
            or not controller[1:].isdigit()
        ):
            return None
        panes[pane_id] = pane_dead == "1"
        controllers.add(controller)

    if len(controllers) != 1:
        return None
    controller = next(iter(controllers))
    if controller not in panes or panes[controller]:
        return None
    return controller


def _live_controller(session_id: str) -> str | None:
    """Return the controller pane only when its managed identity is live."""
    return _session_controller_pane(session_id)


def _ensure_railmux_session(session: str, timeout: float = 15.0) -> str:
    """Return a session ID, starting the default Railmux session if absent."""
    session_id = _try_session_id(session)
    if session_id is not None:
        return session_id
    if session != "railmux":
        raise DisplayServerError(
            f"Railmux session is not available: {session}; only the default "
            "railmux session can be started automatically"
        )

    railmux_command = shlex.join(
        [
            sys.executable,
            "-m",
            "railmux",
            "--inside-tmux",
            "--no-scroll-coalescing",
        ]
    )
    try:
        result = subprocess.run(
            tmux_server.tmux_argv("new-session", "-d", "-s", session, railmux_command),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=tmux_server.startup_timeout(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DisplayServerError("could not start the Railmux tmux session") from exc

    # A concurrent client may have won the new-session race. In either case,
    # accept only the live session that can now be resolved by immutable ID.
    deadline = time.monotonic() + (1.0 if result.returncode else timeout)
    while time.monotonic() < deadline:
        session_id = _try_session_id(session)
        if session_id is not None and _live_controller(session_id) is not None:
            return session_id
        time.sleep(0.05)
    raise DisplayServerError("Railmux did not become ready after it was started")


def _validate_railmux(session: str) -> str:
    """Return the immutable managed session ID after conservative validation."""
    try:
        session_id = _tmux_output(
            "display-message", "-p", "-t", session, "#{session_id}"
        )
    except DisplayServerError as exc:
        raise DisplayServerError(
            f"Railmux session is not available: {session}"
        ) from exc
    if not session_id.startswith("$") or not session_id[1:].isdigit():
        raise DisplayServerError("tmux returned an invalid session identity")

    if _session_controller_pane(session_id) is None:
        raise DisplayServerError("the target is not a live managed Railmux window")

    return session_id


def _classify_remote_exit(session_id: str) -> RemoteExit:
    """Classify normal tmux-client exit without mutating any session state."""
    if _try_session_id(session_id) != session_id:
        return RemoteExit.HARD_QUIT
    if _live_controller(session_id) is not None:
        return RemoteExit.DETACHED
    return RemoteExit.SOFT_QUIT


def _classify_observed_exit(
    session_id: str,
    target: tmux_server.TmuxServerTarget,
) -> RemoteExit:
    """Distinguish an intentional hard quit from an abrupt tmux loss."""
    if tmux_health.soft_exit_intended(
        server_pid=target.server_pid, session_id=session_id
    ):
        return RemoteExit.SOFT_QUIT

    exit_kind = _classify_remote_exit(session_id)
    if exit_kind is not RemoteExit.HARD_QUIT:
        return exit_kind
    if tmux_health.consume_clean_exit(
        server_pid=target.server_pid, session_id=session_id
    ):
        return exit_kind
    tmux_health.record_incident(
        component="remote-display",
        reason="remote-display-server-exit",
        consecutive_failures=1,
    )
    raise DisplayServerError(
        "the managed tmux session disappeared unexpectedly; run "
        "'railmux doctor' for diagnostics"
    )


def _option_value(argv: list[str]) -> str:
    try:
        return subprocess.check_output(
            argv,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=0.5,
        ).strip()
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ):
        return ""


def _binding_transcript_source(raw: str) -> tuple[bool, str | None]:
    """Return whether a valid binding is Claude-owned and its exact locator."""
    if not raw or len(raw) > 8192:
        return False, None
    try:
        binding = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False, None
    if not isinstance(binding, dict):
        return False, None
    session_id = binding.get("key")
    tmux_name = binding.get("tmux_name")
    cwd = binding.get("cwd")
    if (
        binding.get("session_type") != "claude"
        or not isinstance(session_id, str)
        or not re.fullmatch(r"[A-Za-z0-9-]{1,256}", session_id)
        or session_id.startswith("__new__-")
        or not isinstance(tmux_name, str)
        or not tmux_name
        or not isinstance(cwd, str)
        or not Path(cwd).is_absolute()
    ):
        return False, None

    configured = binding.get("transcript_path")
    candidates: list[Path] = []
    if isinstance(configured, str) and configured:
        candidates.append(Path(configured))
    else:
        claude_root = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
        projects = claude_root / "projects"
        try:
            candidates.extend(projects.glob(f"*/{session_id}.jsonl"))
        except OSError:
            pass
    markers: set[str] = set()
    for path in candidates:
        marker = tmux_server.encode_transcript_source("claude", session_id, path)
        if marker is None:
            continue
        opened = tmux_server.open_transcript_source(marker)
        if opened is not None:
            os.close(opened[1])
            markers.add(marker)
    marker = next(iter(markers)) if len(markers) == 1 else None
    return marker is not None, marker


def _swap_binding_for_pane(
    session_id: str,
    window_id: str,
    pane_id: str,
    pane_pid: int,
) -> str:
    """Resolve an old displayed swap to its exact home-session binding."""
    matches: list[str] = []
    for option in _SWAP_OPTIONS:
        raw = _option_value(
            tmux_server.tmux_argv("show-window-options", "-v", "-t", window_id, option)
        )
        if not raw or len(raw) > 8192:
            continue
        try:
            state = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if (
            not isinstance(state, dict)
            or state.get("version") != 1
            or state.get("phase") != "displayed"
            or state.get("agent_pane_id") != pane_id
            or state.get("agent_pane_pid") != pane_pid
            or state.get("display_window_id") != window_id
            or state.get("outer_session_id") != session_id
        ):
            continue
        tmux_name = state.get("agent_tmux_name")
        if not isinstance(tmux_name, str) or not tmux_name:
            continue
        binding = _option_value(
            tmux_server.tmux_argv(
                "show-options",
                "-v",
                "-t",
                tmux_name,
                _SESSION_BINDING_OPTION,
            )
        )
        if binding:
            matches.append(binding)
    return matches[0] if len(matches) == 1 else ""


def _inferred_transcript_source(
    *,
    session_id: str,
    window_id: str,
    pane_id: str,
    pane_pid: int,
    history_server: tmux_server.TmuxServerTarget | None,
    history_pane_id: str | None,
) -> tuple[bool, str | None]:
    """Recover a pre-v10 Claude locator from exact Railmux-owned metadata."""
    cache_key = (pane_id, pane_pid)
    cached = _INFERRED_TRANSCRIPTS.get(cache_key)
    if cached is not None:
        _INFERRED_TRANSCRIPTS.move_to_end(cache_key)
        return cached
    if history_server is not None and history_pane_id is not None:
        binding = _option_value(
            tmux_server.target_argv(
                history_server,
                "show-options",
                "-v",
                "-t",
                history_pane_id,
                _SESSION_BINDING_OPTION,
            )
        )
    else:
        binding = _swap_binding_for_pane(session_id, window_id, pane_id, pane_pid)
    result = _binding_transcript_source(binding)
    if not result[0] or result[1] is not None:
        _INFERRED_TRANSCRIPTS[cache_key] = result
        _INFERRED_TRANSCRIPTS.move_to_end(cache_key)
        while len(_INFERRED_TRANSCRIPTS) > _INFERRED_TRANSCRIPT_LIMIT:
            _INFERRED_TRANSCRIPTS.popitem(last=False)
    return result


def _pane_at_pointer(
    session_id: str,
    x: int,
    y: int,
    *,
    claude_history_policy: str | None = None,
    use_cache: bool = False,
) -> _PaneGeometry | None:
    """Resolve a non-controller pane from 1-based client coordinates."""
    pointer_x, pointer_y = x - 1, y - 1
    for pane in _list_agent_panes(
        session_id,
        claude_history_policy=claude_history_policy,
        use_cache=use_cache,
    ):
        if (
            pane.x <= pointer_x < pane.x + pane.width
            and pane.y <= pointer_y < pane.y + pane.height
        ):
            return pane
    return None


_TERMINAL_HISTORY_SIGNATURE: tuple[int, int, int, int] | None = None
_TERMINAL_HISTORY_POLICIES = ("native", "local", "local")


def _terminal_history_policies() -> tuple[str, str, str]:
    """Reread provider policies together when the settings file changes."""
    global _TERMINAL_HISTORY_SIGNATURE, _TERMINAL_HISTORY_POLICIES
    try:
        info = os.stat(default_config_path())
        signature = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        signature = None
    if signature != _TERMINAL_HISTORY_SIGNATURE:
        _TERMINAL_HISTORY_POLICIES = Settings().terminal_history_policies()
        _TERMINAL_HISTORY_SIGNATURE = signature
    return _TERMINAL_HISTORY_POLICIES


def _list_agent_panes(
    session_id: str,
    *,
    claude_history_policy: str | None = None,
    use_cache: bool = False,
) -> tuple[_PaneGeometry, ...]:
    """Return one coherent, fail-closed generation of visible agent panes."""
    if claude_history_policy is None:
        claude_history_policy = Settings().claude_history_policy
    codex_history_policy, devin_history_policy, cursor_history_policy = _terminal_history_policies()
    cache_key = (session_id, claude_history_policy, codex_history_policy,
                 devin_history_policy, cursor_history_policy)
    now = time.monotonic()
    # A routing batch bypasses the gesture cache. Retire the old rectangle
    # before a subsequent deep request can reuse it after an F9 zoom.
    if not use_cache:
        _PANE_GEOMETRY_CACHE.pop(cache_key, None)
    cached = _PANE_GEOMETRY_CACHE.get(cache_key)
    if cached is not None and now - cached[0] <= _PANE_GEOMETRY_CACHE_TTL:
        _PANE_GEOMETRY_CACHE.move_to_end(cache_key)
        return cached[1]
    try:
        output = subprocess.check_output(
            tmux_server.tmux_argv(
                "list-panes",
                "-t",
                session_id,
                "-F",
                "#{session_id} #{window_id} #{window_zoomed_flag} "
                "#{pane_active} #{pane_id} #{pane_pid} #{pane_left} "
                "#{pane_top} #{pane_width} #{pane_height} "
                "#{history_size} #{alternate_on} #{mouse_any_flag} "
                f"#{{{tmux_server.HISTORY_SOURCE_OPTION}}} "
                f"#{{{tmux_server.TRANSCRIPT_SOURCE_OPTION}}} "
                f"#{{{tmux_ctl.RAILMUX_HISTORY_GENERATION_OPTION}}} "
                f"#{{{TOOL_PANE_OPTION}}} #{{pid}} "
                "#{@railmux_controller_pane} "
                f"#{{{tmux_server.HISTORY_PROVIDER_OPTION}}}",
            ),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return ()
    rows: list[tuple[bool, bool, _PaneGeometry]] = []
    seen: set[str] = set()
    controller: str | None = None
    for raw_row in output.splitlines():
        fields = raw_row.split(" ")
        if (
            len(fields) != 20
            or fields[0] != session_id
            or fields[2] not in ("0", "1")
            or fields[3] not in ("0", "1")
            or fields[11] not in ("0", "1")
            or fields[12] not in ("0", "1")
            or not fields[17].isdigit()
            or not fields[18].startswith("%")
            or not fields[18][1:].isdigit()
        ):
            return ()
        if controller is None:
            controller = fields[18]
        elif fields[18] != controller:
            return ()
        window_id = fields[1]
        pane_id = fields[4]
        try:
            pane_pid = int(fields[5])
            left, top, width, height = map(int, fields[6:10])
            history_size = int(fields[10])
        except ValueError:
            return ()
        if (
            pane_id in seen
            or not pane_id.startswith("%")
            or not pane_id[1:].isdigit()
            or not window_id.startswith("@")
            or not window_id[1:].isdigit()
            or pane_pid <= 0
            or left < 0
            or top < 0
            or width <= 0
            or height <= 0
            or history_size < 0
        ):
            return ()
        seen.add(pane_id)
        if is_tool_pane_marker(fields[16], outer_session_id=session_id):
            continue
        history_server = None
        history_pane_id = None
        marker = fields[13]
        if marker:
            source = tmux_server.resolve_history_pane(marker, timeout=0.25)
            if source is not None:
                history_server, history_pane_id = source
        transcript_marker = fields[14] or None
        transcript_locator = (
            tmux_server.decode_transcript_source(transcript_marker)
            if transcript_marker is not None
            else None
        )
        transcript_backed = transcript_locator is not None
        if not transcript_backed and fields[11] == "1" and fields[12] == "1":
            transcript_backed, transcript_marker = _inferred_transcript_source(
                session_id=session_id,
                window_id=window_id,
                pane_id=pane_id,
                pane_pid=pane_pid,
                history_server=history_server,
                history_pane_id=history_pane_id,
            )
        if transcript_backed and transcript_marker is not None:
            opened = tmux_server.open_transcript_source(transcript_marker)
            transcript_backed = opened is not None
            if opened is not None:
                transcript_locator = opened[0]
                os.close(opened[1])
        history_marker = fields[15]
        codex_pane = fields[19] == "codex" or (
            transcript_backed and transcript_locator is not None
            and transcript_locator.provider == "codex"
        )
        devin_pane = fields[19] == "devin"
        cursor_pane = fields[19] == "cursor"
        native_history = (
            devin_pane and devin_history_policy == "native"
            or cursor_pane and cursor_history_policy == "native"
        )
        route_server_identity = (
            str(history_server.server_pid)
            if history_server is not None
            else fields[17]
        )
        route_pane_id = history_pane_id or pane_id
        canonical_history = bool(
            transcript_backed
            and transcript_locator is not None
            and history_marker
            == (
                f"{tmux_ctl.RAILMUX_CANONICAL_HISTORY_PREFIX}"
                f"{transcript_locator.session_id}"
            )
        )
        history_identity = route_server_identity
        if (
            codex_pane and transcript_backed and transcript_locator is not None
            and (codex_history_policy == "local" or canonical_history)
            and "_" in transcript_locator.path.stem
            and tmux_server.codex_segment_thread(transcript_locator.path)
        ):
            # Segment rotation changes transcript row coordinates, not the
            # provider branch or the pane that receives input.
            history_identity += ":" + transcript_locator.path.name
        rows.append(
            (
                fields[2] == "1",
                fields[3] == "1",
                _PaneGeometry(
                    pane_id=pane_id,
                    x=left,
                    y=top,
                    width=width,
                    height=height,
                    history_server=history_server,
                    history_pane_id=history_pane_id,
                    mouse_forwardable=fields[12] == "1",
                    history_size=history_size,
                    alternate_on=fields[11] == "1",
                    transcript_source=transcript_marker,
                    transcript_backed=transcript_backed,
                    transcript_provider=(
                        transcript_locator.provider
                        if transcript_backed and transcript_locator is not None
                        else None
                    ),
                    claude_history_policy=claude_history_policy,
                    codex_history_policy=codex_history_policy if codex_pane else "native",
                    history_generation=(
                        # The exact pane birth is carried separately in
                        # route_generation. Invalidate this pane's overlay
                        # when its effective wheel policy changes.
                        (2 if native_history else 1) if devin_pane or cursor_pane
                        else _history_generation(history_marker, history_identity)
                    ),
                    route_generation=_route_generation(
                        route_server_identity,
                        route_pane_id,
                    ),
                    canonical_history=canonical_history,
                    native_history=native_history,
                    codex_pane=codex_pane,
                    devin_pane=devin_pane,
                    cursor_pane=cursor_pane,
                ),
            )
        )
    if (
        not rows
        or controller is None
        or controller not in seen
        or len({zoomed for zoomed, _active, _pane in rows}) != 1
    ):
        return ()
    active = [pane for _zoomed, is_active, pane in rows if is_active]
    if len(active) != 1:
        return ()
    if rows[0][0]:
        # tmux retains the old unzoomed geometry on hidden panes. Only the
        # active pane actually occupies the client when the window is zoomed.
        result = () if active[0].pane_id == controller else (active[0],)
    else:
        result = tuple(
            pane for _zoomed, _active, pane in rows if pane.pane_id != controller
        )
    if use_cache:
        _PANE_GEOMETRY_CACHE[cache_key] = (now, result)
        _PANE_GEOMETRY_CACHE.move_to_end(cache_key)
        while len(_PANE_GEOMETRY_CACHE) > _PANE_GEOMETRY_CACHE_LIMIT:
            _PANE_GEOMETRY_CACHE.popitem(last=False)
    return result


def _pane_current_path(pane: _PaneGeometry) -> str | None:
    """Read the real provider pane cwd for either display transport."""
    target_pane = pane.history_pane_id or pane.pane_id
    argv = (
        tmux_server.target_argv(
            pane.history_server,
            "display-message",
            "-p",
            "-t",
            target_pane,
            "#{pane_current_path}",
        )
        if pane.history_server is not None
        else tmux_server.tmux_argv(
            "display-message",
            "-p",
            "-t",
            target_pane,
            "#{pane_current_path}",
        )
    )
    try:
        current = subprocess.check_output(
            argv,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
        ).rstrip("\n")
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return (
        current if current and "\x00" not in current and "\n" not in current else None
    )


def _paste_provider_path(pane: _PaneGeometry, path: str) -> bool:
    """Bracket-paste one generated path into an exact provider pane."""
    if not path or "\x00" in path or "\r" in path or "\n" in path:
        return False
    target_pane = pane.history_pane_id or pane.pane_id
    buffer_name = f"railmux-image-{secrets.token_hex(8)}"
    argv = (
        tmux_server.target_argv
        if pane.history_server is not None
        else lambda _target, *args: tmux_server.tmux_argv(*args)
    )
    target = pane.history_server
    try:
        loaded = subprocess.run(
            argv(target, "load-buffer", "-b", buffer_name, "-"),
            input=path.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        if loaded.returncode != 0:
            return False
        pasted = subprocess.run(
            argv(
                target,
                "paste-buffer",
                "-d",
                "-p",
                "-b",
                buffer_name,
                "-t",
                target_pane,
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        return pasted.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        try:
            subprocess.run(
                argv(target, "delete-buffer", "-b", buffer_name),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=0.5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


def paste_image_into_pane(
    session_id: str,
    request_id: int,
    pane_id: str,
    generation: int,
    png_data: bytes,
) -> ImagePasteResult:
    """Validate one live route, store its PNG, and paste it without Enter."""
    if generation == 0:
        return ImagePasteResult(
            request_id,
            False,
            "warning",
            "Image paste is waiting for the agent session identity",
        )
    pane = next(
        (
            candidate
            for candidate in _list_agent_panes(session_id, use_cache=False)
            if candidate.pane_id == pane_id
            and candidate.route_generation == generation
        ),
        None,
    )
    if pane is None:
        return ImagePasteResult(
            request_id,
            False,
            "warning",
            "Image paste cancelled because the active agent pane changed",
        )
    try:
        path = image_paste.store_png(png_data)
        visible_path = image_paste.provider_path(path)
    except image_paste.ImagePasteError as exc:
        return ImagePasteResult(request_id, False, "error", str(exc))
    # Revalidate after filesystem work so a reused pane identity cannot receive
    # an attachment selected for an earlier provider generation.
    current = next(
        (
            candidate
            for candidate in _list_agent_panes(session_id, use_cache=False)
            if candidate.pane_id == pane_id
            and candidate.route_generation == generation
        ),
        None,
    )
    if current is None:
        return ImagePasteResult(
            request_id,
            False,
            "warning",
            "Image paste cancelled because the active agent pane changed",
        )
    if not _paste_provider_path(current, visible_path):
        return ImagePasteResult(
            request_id,
            False,
            "error",
            "Could not paste the image into the active agent",
        )
    return ImagePasteResult(
        request_id,
        True,
        "success",
        "Image pasted into the active agent input",
    )


def resolve_path_result(
    session_id: str,
    request_id: int,
    pane_id: str,
    raw_path: str,
    *,
    path_open_policy: str | None = None,
) -> PathResult:
    """Resolve one explicit click against a currently visible agent pane."""
    pane = next(
        (
            candidate
            for candidate in _list_agent_panes(session_id)
            if candidate.pane_id == pane_id
        ),
        None,
    )
    if pane is None:
        return PathResult(request_id, PathKind.UNAVAILABLE)
    current = _pane_current_path(pane)
    if current is None:
        return PathResult(request_id, PathKind.UNAVAILABLE)
    normalized_path = provider_path(raw_path)
    if str(normalized_path) == "~":
        candidate = Path.home()
    elif str(normalized_path).startswith("~/"):
        candidate = Path.home() / str(normalized_path)[2:]
    else:
        candidate = normalized_path
        if not candidate.is_absolute():
            candidate = Path(current) / candidate
    try:
        resolved = candidate.resolve(strict=True)
        info = resolved.stat()
    except (OSError, RuntimeError):
        return PathResult(request_id, PathKind.UNAVAILABLE)
    if stat.S_ISREG(info.st_mode):
        kind = PathKind.FILE
        access = os.R_OK
    elif stat.S_ISDIR(info.st_mode):
        kind = PathKind.DIRECTORY
        access = os.R_OK | os.X_OK
    else:
        kind = PathKind.OTHER
        access = os.R_OK
    text = str(resolved)
    if (
        not os.access(resolved, access)
        or not text
        or len(text.encode("utf-8")) > 4096
        or "\x00" in text
        or "\n" in text
        or "\r" in text
    ):
        return PathResult(request_id, PathKind.UNAVAILABLE)
    policy = path_open_policy or Settings().path_open_policy
    return PathResult(request_id, kind, text, policy)


def apply_path_open_request(
    session_id: str,
    request_id: int,
    pane_id: str,
    raw_path: str,
    policy: str,
    persistent: bool,
    line: int | None,
    column: int | None,
) -> PathOpenResult:
    """Revalidate and apply one explicit clicked-path destination choice."""
    resolved = resolve_path_result(
        session_id,
        request_id,
        pane_id,
        raw_path,
        path_open_policy=policy,
    )
    if resolved.kind is PathKind.UNAVAILABLE:
        return PathOpenResult(
            request_id,
            False,
            "warning",
            "Path is no longer available in this workspace",
        )
    if persistent and not Settings().set_path_open_policy(policy):
        return PathOpenResult(
            request_id,
            False,
            "error",
            "Could not save the clicked-path preference",
        )
    if policy == "external":
        return PathOpenResult(
            request_id,
            True,
            "success",
            "Opening remote path in a separate terminal",
        )
    manager = manager_for_session(session_id)
    slot = manager.slot_for_owner(pane_id) if manager is not None else None
    if manager is None or slot is None:
        return PathOpenResult(
            request_id,
            False,
            "warning",
            "Could not match the clicked agent to a managed tool pane",
        )
    path = Path(resolved.path)
    if (
        resolved.kind is PathKind.FILE
        and local_open.is_vim_text_path(resolved.path)
        and shutil.which("vim") is not None
    ):
        outcome = manager.open_viewer(
            slot,
            pane_id,
            resolved.path,
            line=line,
            column=column,
        )
    else:
        directory = path if resolved.kind is PathKind.DIRECTORY else path.parent
        outcome = manager.open_shell(slot, pane_id, directory)
        if (
            outcome.ok
            and resolved.kind is PathKind.FILE
            and local_open.is_vim_text_path(resolved.path)
        ):
            return PathOpenResult(
                request_id,
                True,
                "warning",
                (
                    "Vim is unavailable; selected the managed terminal "
                    "(an existing shell keeps its current directory)"
                ),
            )
    return PathOpenResult(
        request_id,
        outcome.ok,
        outcome.level,
        outcome.message,
    )


@dataclass(frozen=True)
class _PathResolveJob:
    session_id: str
    request_id: int
    pane_id: str
    raw_path: str


@dataclass(frozen=True)
class _PathOpenJob:
    session_id: str
    request_id: int
    pane_id: str
    raw_path: str
    policy: str
    persistent: bool
    line: int | None
    column: int | None


@dataclass(frozen=True)
class _ImagePasteJob:
    session_id: str
    request_id: int
    pane_id: str
    generation: int
    shortcut: bytes


@dataclass(frozen=True)
class LocalImagePasteResult:
    """One background Windows clipboard outcome plus fallback key authority."""

    result: ImagePasteResult
    shortcut: bytes
    passthrough: bool


class PathActionWorker:
    """Serialize slow semantic actions away from a display/PTY loop."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._job: _PathResolveJob | _PathOpenJob | _ImagePasteJob | None = None
        self._result: (
            PathResult | PathOpenResult | LocalImagePasteResult | None
        ) = None
        self._in_flight = False
        self._closed = False
        self._thread = threading.Thread(
            target=self._run,
            name="railmux-path-action",
            daemon=True,
        )
        self._thread.start()

    def submit_resolve(
        self,
        session_id: str,
        request_id: int,
        pane_id: str,
        raw_path: str,
    ) -> bool:
        with self._condition:
            if self._busy_unlocked():
                return False
            self._job = _PathResolveJob(
                session_id,
                request_id,
                pane_id,
                raw_path,
            )
            self._condition.notify()
            return True

    def submit(
        self,
        session_id: str,
        request_id: int,
        pane_id: str,
        raw_path: str,
        policy: str,
        persistent: bool,
        line: int | None,
        column: int | None,
    ) -> bool:
        with self._condition:
            if self._busy_unlocked():
                return False
            self._job = _PathOpenJob(
                session_id,
                request_id,
                pane_id,
                raw_path,
                policy,
                persistent,
                line,
                column,
            )
            self._condition.notify()
            return True

    def submit_image(
        self,
        session_id: str,
        request_id: int,
        pane_id: str,
        generation: int,
        shortcut: bytes,
    ) -> bool:
        with self._condition:
            if self._busy_unlocked():
                return False
            self._job = _ImagePasteJob(
                session_id,
                request_id,
                pane_id,
                generation,
                shortcut,
            )
            self._condition.notify()
            return True

    def drain(
        self,
    ) -> tuple[PathResult | PathOpenResult | LocalImagePasteResult, ...]:
        with self._condition:
            if self._result is None:
                return ()
            result = self._result
            self._result = None
            return (result,)

    @property
    def busy(self) -> bool:
        with self._condition:
            return self._busy_unlocked()

    def _busy_unlocked(self) -> bool:
        return (
            self._closed
            or self._job is not None
            or self._in_flight
            or self._result is not None
        )

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._job = None
            self._condition.notify()
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._job is None and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                job = self._job
                self._job = None
                self._in_flight = True
            assert job is not None
            try:
                if isinstance(job, _PathResolveJob):
                    result = resolve_path_result(
                        job.session_id,
                        job.request_id,
                        job.pane_id,
                        job.raw_path,
                    )
                elif isinstance(job, _PathOpenJob):
                    result = apply_path_open_request(
                        job.session_id,
                        job.request_id,
                        job.pane_id,
                        job.raw_path,
                        job.policy,
                        job.persistent,
                        job.line,
                        job.column,
                    )
                else:
                    try:
                        image = image_paste.read_clipboard_png()
                    except image_paste.ImagePasteError as exc:
                        result = LocalImagePasteResult(
                            ImagePasteResult(
                                job.request_id,
                                False,
                                "warning",
                                str(exc),
                            ),
                            job.shortcut,
                            True,
                        )
                    else:
                        if image is None:
                            result = LocalImagePasteResult(
                                ImagePasteResult(
                                    job.request_id,
                                    False,
                                    "info",
                                    "",
                                ),
                                job.shortcut,
                                True,
                            )
                        else:
                            result = LocalImagePasteResult(
                                paste_image_into_pane(
                                    job.session_id,
                                    job.request_id,
                                    job.pane_id,
                                    job.generation,
                                    image.data,
                                ),
                                job.shortcut,
                                False,
                            )
            except Exception:
                # A tool-pane command is a presentation operation. Keep an
                # unexpected subprocess/config failure out of the transport
                # loop and never turn it into provider or session mutation.
                if isinstance(job, _PathResolveJob):
                    result = PathResult(job.request_id, PathKind.UNAVAILABLE)
                elif isinstance(job, _PathOpenJob):
                    result = PathOpenResult(
                        job.request_id,
                        False,
                        "error",
                        "Could not complete path opening",
                    )
                else:
                    result = LocalImagePasteResult(
                        ImagePasteResult(
                            job.request_id,
                            False,
                            "warning",
                            "Could not read the image clipboard",
                        ),
                        job.shortcut,
                        True,
                    )
            with self._condition:
                self._in_flight = False
                if self._closed:
                    return
                self._result = result


def _render_history_lines(
    pyte: object,
    lines: Sequence[bytes],
    width: int,
) -> tuple[bytes, ...]:
    """Render physical tmux rows while retaining cross-row terminal style.

    ``tmux capture-pane -e`` is a terminal stream, not a collection of
    independently styled strings. In particular, tmux omits an SGR prefix
    when a row inherits the previous row's foreground, background, or text
    attributes. Keep one decoder alive for the ordered capture, but clear its
    one-row cell buffer between rows. :func:`render_rows` then makes every
    result independently paintable for the local history overlay.
    """
    screen = pyte.Screen(width, 1)
    stream = HyperlinkTrackingStream(screen, pyte.ByteStream(screen))
    rendered: list[bytes] = []
    for line in lines:
        screen.buffer[0].clear()
        screen.cursor.x = 0
        screen.cursor.y = 0
        stream.feed(line)
        rendered.append(render_rows(screen)[0])
    return tuple(rendered)


def _render_history_line(pyte: object, line: bytes, width: int) -> bytes:
    """Render one self-contained physical row with allowlisted SGR styling."""
    return _render_history_lines(pyte, (line,), width)[0]


def _read_transcript_tail(
    fd: int, budget: int | None = None, *, end: int | None = None,
) -> tuple[str, bool]:
    """Read a bounded, whole-record suffix from an already validated file."""
    size = os.fstat(fd).st_size
    if end is not None:
        size = min(size, end)
    limit = _TRANSCRIPT_MAX_BYTES if budget is None else min(budget, _TRANSCRIPT_MAX_BYTES)
    start = max(0, size - max(0, limit))
    if start == size:
        return "", size > 0
    # Inspect the preceding delimiter so an exact-fit record is retained.
    os.lseek(fd, max(0, start - 1), os.SEEK_SET)
    partial = start > 0 and os.read(fd, 1) != b"\n"
    chunks: list[bytes] = []
    remaining = size - start
    while remaining:
        chunk = os.read(fd, min(1024 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    raw = b"".join(chunks)
    if partial:
        newline = raw.find(b"\n")
        raw = b"" if newline < 0 else raw[newline + 1 :]
    return raw.decode("utf-8", errors="replace"), start > 0


def _sgr_reset_index(params: list[str]) -> int:
    """Return the last SGR reset index without mistaking 256/RGB 0 channels."""
    reset_at = -1
    index = 0
    while index < len(params):
        param = params[index]
        if param in ("", "0"):
            reset_at = index
            index += 1
        elif param in ("38", "48", "58") and index + 1 < len(params):
            mode = params[index + 1]
            if mode == "5":
                index += 3
            elif mode == "2":
                index += 5
            else:
                index += 2
        else:
            index += 1
    return reset_at


def _wrap_transcript_rows(
    pyte: object, text: str, width: int
) -> tuple[tuple[bytes, ...], bool, int]:
    """Wrap allowlisted transcript ANSI into independently paintable rows.

    SGR styles and HTTP(S) OSC 8 links are kept; a link that crosses a row
    break is closed at the row end and reopened on the next row, as
    :func:`render_rows` emits links for captured screen rows.
    """
    rows: deque[bytes] = deque(maxlen=MAX_HISTORY_LINES)
    row = bytearray(b"\033[0m")
    column = 0
    active: list[bytes] = []
    row_bg = b""
    link = b""
    dropped = False
    total_rows = 0

    def finish() -> None:
        nonlocal row, column, dropped, total_rows, row_bg
        total_rows += 1
        if len(rows) == rows.maxlen:
            dropped = True
        if row_bg and 0 < column < width:
            if link:
                row.extend(_LINK_END)
            row.extend(row_bg + b" " * (width - column))
            rows.append(bytes(row) + b"\033[0m")
        else:
            rows.append(bytes(row) + (_LINK_END if link else b"") + b"\033[0m")
        row = bytearray(b"\033[0m" + b"".join(active) + link)
        row_bg = b""
        for code in active:
            if code.startswith((b"\033[48;", b"\x1b[48;")):
                row_bg = code
        column = 0

    for match in re.finditer(
        r"\x1b\[[0-9;]*m|\x1b\]8;;([^\x1b]*)\x1b\\|[^\x1b]+", text
    ):
        token = match.group(0)
        if token.startswith("\x1b]"):
            target = match.group(1)
            if target and _safe_hyperlink(target.encode("utf-8")) is None:
                continue
            encoded = token.encode("utf-8")
            if link and target:
                row.extend(_LINK_END)
            if target:
                link = encoded
                row.extend(encoded)
            elif link:
                link = b""
                row.extend(_LINK_END)
            continue
        if token.startswith("\x1b["):
            encoded = token.encode("ascii")
            params = token[2:-1].split(";")
            reset_at = _sgr_reset_index(params)
            if reset_at >= 0:
                active.clear()
                remaining = params[reset_at + 1 :]
                if remaining:
                    rebuilt = f"\033[{';'.join(remaining)}m".encode("ascii")
                    active.append(rebuilt)
                    if column == 0 and remaining[0] == "48":
                        row_bg = rebuilt
            else:
                active.append(encoded)
                if column == 0 and params and params[0] == "48":
                    row_bg = encoded
                elif params and params[0] == "49":
                    row_bg = b""
            row.extend(encoded)
            continue
        for char in _display_units(token):
            if char == "\n":
                finish()
                continue
            if char == "\r":
                continue
            if char == "\t":
                spaces = 8 - column % 8
                for _ in range(spaces):
                    if column >= width:
                        finish()
                    row.extend(b" ")
                    column += 1
                continue
            cell_width = pyte.screens.wcwidth(char) if len(char) == 1 else _display_width(char)
            if cell_width < 0:
                continue
            if cell_width > 0 and column + cell_width > width:
                finish()
            row.extend(char.encode("utf-8"))
            column += max(0, cell_width)
    if column or len(row) > len(b"\033[0m" + b"".join(active) + link):
        finish()
    return tuple(rows), dropped, total_rows


_CODEX_SEGMENT_CACHE: OrderedDict[
    tuple[str, int, int], tuple[tuple[object, ...], str, bool]
] = OrderedDict()
_CODEX_SEGMENT_CACHE_LIMIT = 8


def _codex_record_at(fd: int, offset: int) -> dict:
    """Read one bounded record, without scanning the abandoned suffix."""
    with os.fdopen(fd, "rb", closefd=False) as stream:
        stream.seek(offset)
        line = stream.readline(1024 * 1024)
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return record if isinstance(record, dict) else {}


def _codex_ancestors(
    path: Path, stack: ExitStack,
) -> tuple[list[tuple[Path, int, tuple[int, int, int, int]]], bool]:
    """Follow explicit parent IDs and exclusive byte cuts, oldest kept first."""
    paths = tmux_server.codex_earlier_segments(path)
    thread = tmux_server.codex_segment_thread(path)
    opened = []
    head = {}
    if thread and "_" in path.stem:
        live = tmux_server.open_owned_transcript_file(path)
        if live is None:
            return [], True
        stack.callback(os.close, live)
        head = _codex_record_at(live, 0)
        if not head:
            return [], True
    while True:
        payload = head.get("payload")
        base = payload.get("history_base") if isinstance(payload, dict) else None
        if base is not None:
            if (not isinstance(base, dict) or head.get("type") != "session_meta"
                    or payload.get("id") != thread):
                return opened, True
            ordinal = base.get("end_ordinal_exclusive")
            end = base.get("end_byte_offset")
            if (type(ordinal) is not int or ordinal < 0 or head.get("ordinal") != ordinal
                    or type(end) is not int or end < 0):
                return opened, True
            if end == 0:
                return opened, False
            matches = [
                i for i, candidate in enumerate(paths)
                if (candidate.stem.split("_")[-1] if "_" in candidate.stem else thread)
                == base.get("thread_id")
            ]
            if len(matches) != 1:
                return opened, True
            paths = paths[:matches[0] + 1]
        elif not paths:
            return opened, False
        else:
            # Older Codex versions wrote sequential files without a base.
            end = None
        segment = paths.pop()
        fd = tmux_server.open_owned_transcript_file(segment)
        if fd is None:
            return opened, True
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        head = _codex_record_at(fd, 0)
        if end is not None:
            if (end > info.st_size or head.get("type") != "session_meta"
                    or not isinstance(head.get("payload"), dict)
                    or head["payload"].get("id") != thread):
                return opened, True
            os.lseek(fd, end - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n" or (
                end < info.st_size and _codex_record_at(fd, end).get("ordinal") != ordinal
            ):
                return opened, True
        else:
            end = info.st_size
        opened.insert(0, (segment, fd, (info.st_dev, info.st_ino, info.st_mtime_ns, end)))


def _codex_earlier_raw_segments(
    path: Path, budget: int,
) -> tuple[list[str], bool]:
    """Read earlier Codex rollout segments within *budget*, oldest first."""
    stack = ExitStack()
    try:
        opened, missing = _codex_ancestors(path, stack)
        chunks: list[str] = []
        truncated = False
        remaining = budget
        for _segment, fd, identity in reversed(opened):
            size = identity[3]
            raw, truncated = _read_transcript_tail(fd, remaining, end=size)
            if raw:
                chunks.append(raw)
            if truncated:
                break
            remaining -= size
        chunks.reverse()
        return chunks, truncated or missing
    except OSError:
        return [], True
    finally:
        stack.close()


def _codex_earlier_history(
    path: Path, width: int, budget: int,
) -> tuple[str, bool]:
    """Render a Codex thread's earlier rollout segments, newest kept first.

    Finished segments do not change, so their rendering is cached by the
    exact files it was built from.
    """
    stack = ExitStack()
    try:
        opened, missing = _codex_ancestors(path, stack)
        signature = (missing, tuple((str(item[0]), item[2]) for item in opened))
        # Reuse finished history as the live file grows, but never serve
        # a cached suffix larger than the current allowance.
        total_size = sum(item[2][3] for item in opened)
        if total_size <= budget:
            budget = total_size
        elif budget >= 1024 * 1024:
            budget -= budget % (1024 * 1024)
        key = (str(path), width, budget)
        cached = _CODEX_SEGMENT_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            _CODEX_SEGMENT_CACHE.move_to_end(key)
            return cached[1], cached[2]
        raw_segments: list[tuple[int, str]] = []
        truncated = False
        remaining = budget
        for index in range(len(opened) - 1, -1, -1):
            _segment, fd, identity = opened[index]
            raw, truncated = _read_transcript_tail(fd, remaining, end=identity[3])
            if raw:
                raw_segments.append((index, raw))
            if truncated:
                break
            remaining -= identity[3]
        raw_segments.reverse()
        truncated = truncated or missing
        has_later_rollback = any(
            '"thread_rolled_back"' in seg_raw for _idx, seg_raw in raw_segments[1:]
        )
        if has_later_rollback:
            combined = "".join(seg_raw for _idx, seg_raw in raw_segments)
            text = "".join(
                render_codex_native(
                    io.StringIO(combined),
                    width,
                    header=not truncated and bool(raw_segments) and raw_segments[0][0] == 0,
                )
            )
        else:
            text = "".join(
                "".join(render_codex_native(io.StringIO(seg_raw), width, header=idx == 0 and not truncated))
                for idx, seg_raw in raw_segments
            )
        _CODEX_SEGMENT_CACHE[key] = (signature, text, truncated)
        _CODEX_SEGMENT_CACHE.move_to_end(key)
        while len(_CODEX_SEGMENT_CACHE) > _CODEX_SEGMENT_CACHE_LIMIT:
            _CODEX_SEGMENT_CACHE.popitem(last=False)
        return text, truncated
    except OSError:
        return "", True
    finally:
        stack.close()


def _transcript_rows(
    pyte: object,
    marker: str,
    width: int,
    *,
    allow_stale: bool,
) -> _TranscriptCacheEntry | None:
    """Return a stable cumulative transcript suffix with an inode-aware cache."""
    opened = tmux_server.open_transcript_source(marker)
    if opened is None:
        return None
    source, fd = opened
    try:
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        key = (str(source.path), width)
        cached = _TRANSCRIPT_CACHE.get(key)
        if cached is not None and (
            cached.identity == identity
            or (
                allow_stale
                and bool(cached.rows)
                and time.monotonic() - cached.built_at < _TRANSCRIPT_STALE_SECONDS
            )
        ):
            _TRANSCRIPT_CACHE.move_to_end(key)
            return cached
        # Transcript projections are pre-wrapped to the pane.
        format_width = width
        format_key = (str(source.path), source.provider, format_width)
        formatted_entry = _TRANSCRIPT_FORMAT_CACHE.get(format_key)
        if formatted_entry is not None and formatted_entry.identity == identity:
            _TRANSCRIPT_FORMAT_CACHE.move_to_end(format_key)
            formatted = formatted_entry.formatted
            truncated = formatted_entry.truncated
        else:
            try:
                raw, truncated = _read_transcript_tail(fd)
            except OSError:
                return None
            if source.provider == "codex":
                budget = max(0, _TRANSCRIPT_MAX_BYTES - info.st_size)
                if '"thread_rolled_back"' in raw:
                    earlier_raw, earlier_truncated = _codex_earlier_raw_segments(
                        source.path, budget,
                    )
                    truncated = truncated or earlier_truncated
                    combined = "".join(earlier_raw) + raw
                    formatted = "".join(
                        render_codex_native(
                            io.StringIO(combined),
                            format_width,
                            header=not earlier_truncated,
                        )
                    )
                else:
                    earlier, earlier_truncated = _codex_earlier_history(
                        source.path,
                        format_width,
                        budget,
                    )
                    truncated = truncated or earlier_truncated
                    formatted = earlier + "".join(
                        render_codex_native(
                            io.StringIO(raw), format_width, header=not earlier)
                    )
            else:
                formatted = "".join(
                    transcript_renderer.format_transcript(
                        io.StringIO(raw),
                        source.provider,
                        claude_native=True,
                        width=format_width,
                    )
                )
            if len(formatted) <= _TRANSCRIPT_FORMAT_CACHE_MAX_CHARS:
                _TRANSCRIPT_FORMAT_CACHE[format_key] = _TranscriptFormatCacheEntry(
                    identity,
                    formatted,
                    truncated,
                )
                _TRANSCRIPT_FORMAT_CACHE.move_to_end(format_key)
                while (
                    len(_TRANSCRIPT_FORMAT_CACHE) > _TRANSCRIPT_FORMAT_CACHE_LIMIT
                ):
                    _TRANSCRIPT_FORMAT_CACHE.popitem(last=False)
            else:
                _TRANSCRIPT_FORMAT_CACHE.pop(format_key, None)
        rows, dropped, total_rows = _wrap_transcript_rows(pyte, formatted, width)
        entry = _TranscriptCacheEntry(
            identity,
            rows,
            truncated or dropped,
            total_rows,
            not truncated,
            time.monotonic(),
        )
        _TRANSCRIPT_CACHE[key] = entry
        _TRANSCRIPT_CACHE.move_to_end(key)
        while len(_TRANSCRIPT_CACHE) > _TRANSCRIPT_CACHE_LIMIT:
            _TRANSCRIPT_CACHE.popitem(last=False)
        return entry
    finally:
        os.close(fd)


_LINK_END = b"\033]8;;\033\\"
_OVERLAP_STYLE_RE = re.compile(
    rb"\x1b\[[0-9;]*m|\x1b\]8;;[^\x1b]*\x1b\\")
_OVERLAP_SPACE_RE = re.compile(r"\s+")
_OVERLAP_BULLET_RE = re.compile(r"^(\s*(?:[-*•◦▪☐☑](?=\s)\s*)+)")
_OVERLAP_ROW_TOKEN_RE = re.compile(_OVERLAP_STYLE_RE.pattern.decode("ascii") + r"|\s+|.")
_OVERLAP_ANCHOR_CHARS = 12
_OVERLAP_SINGLE_ANCHOR_CHARS = 24
_OVERLAP_SEARCH_SCREENS = 4
_OVERLAP_MIN_SEARCH_ROWS = 200


def _overlap_text(row: bytes) -> str:
    """Return a row's visible text without styling or any whitespace.

    The transcript and the provider wrap and indent the same message
    differently, so only the whitespace-free character stream is comparable.
    Leading unordered list bullets (``-``, ``*``, ``•``) are normalized so
    bullet-only differences do not break seam walk-back while preserving exact
    character counts for ``_clip_overlap_row()``.
    """
    text = _OVERLAP_STYLE_RE.sub(b"", row).decode("utf-8", errors="replace")
    text = _OVERLAP_BULLET_RE.sub(
        lambda match: "•" * sum(not char.isspace() for char in match.group(0)),
        text,
        count=1,
    )
    return _OVERLAP_SPACE_RE.sub("", text)


@dataclass(frozen=True)
class _TranscriptSeam:
    transcript_rows: int
    screen_rows: int = 0
    last_row_chars: int = 0


def _clip_overlap_row(row: bytes, count: int) -> bytes:
    """Keep the first count comparable characters and their terminal styles."""
    styled = row.decode("utf-8", errors="replace")
    for match in _OVERLAP_ROW_TOKEN_RE.finditer(styled):
        token = match[0]
        if token.startswith("\x1b") or token.isspace():
            continue
        count -= 1
        if count == 0:
            return styled[:match.end()].encode() + _LINK_END + b"\033[0m"
    return row


def _codex_wrapped_seam(
    haystack: str, row_starts: list[int], screen_texts: list[str], first: int,
) -> _TranscriptSeam | None:
    """Use projected rows for a verified mid-row overlap at the viewport top."""
    head = next((index for index, row in enumerate(screen_texts) if row), len(screen_texts))
    leading_rows = screen_texts[head:head + 2]
    evidence = "".join(leading_rows)
    if len(leading_rows) != 2 or not all(leading_rows) or len(evidence) < _OVERLAP_SINGLE_ANCHOR_CHARS:
        return None
    position = haystack.find(evidence)
    if position < 0 or haystack.find(evidence, position + 1) >= 0:
        return None
    boundary = bisect_left(row_starts, position)
    if boundary < len(row_starts) and row_starts[boundary] == position:
        return None
    # Prefer a whole projected row so wrapped links keep their destinations.
    # If the layouts never share a row boundary, keep only the exact prefix
    # of the final projected row. The first unmatched native row stays intact.
    last = None
    for index in range(head, len(screen_texts)):
        text = screen_texts[index]
        if not text:
            continue
        if not haystack.startswith(text, position):
            break
        position += len(text)
        boundary = bisect_left(row_starts, position)
        if position == len(haystack) or (
            boundary < len(row_starts) and row_starts[boundary] == position
        ):
            return _TranscriptSeam(first + boundary, index + 1)
        last = _TranscriptSeam(first + boundary, index + 1, position - row_starts[boundary - 1])
    return last


def _transcript_screen_seam(
    transcript_rows: Sequence[bytes],
    screen_rows: Sequence[bytes],
    *,
    codex_wrapping: bool = False,
) -> _TranscriptSeam:
    """Find where the transcript gives way to the live screen's content.

    Transcript-backed history appends the live viewport after the transcript,
    whose tail usually holds the same newest message. Locate the screen's
    text in the transcript tail through distinctive anchor rows: the largest
    group of anchors that agree on where the screen starts wins, so screen
    regions the transcript renders differently (such as a diff) cannot veto
    the match. A lone anchor must be long and unopposed. From the earliest agreeing anchor
    the cut walks back over screen rows that also precede it in the
    transcript; without a credible match every transcript row is kept.
    """
    total = len(transcript_rows)
    window = max(
        _OVERLAP_MIN_SEARCH_ROWS, _OVERLAP_SEARCH_SCREENS * len(screen_rows))
    first = max(0, total - window)
    row_starts: list[int] = []
    parts: list[str] = []
    offset = 0
    for row in transcript_rows[first:]:
        row_starts.append(offset)
        text = _overlap_text(row)
        parts.append(text)
        offset += len(text)
    haystack = "".join(parts)
    screen_texts = [_overlap_text(row) for row in screen_rows]
    if codex_wrapping:
        wrapped = _codex_wrapped_seam(haystack, row_starts, screen_texts, first)
        if wrapped is not None:
            return wrapped
    screen_offset = 0
    # (screen row, transcript position, anchor length, implied screen start, screen offset)
    anchors: list[tuple[int, int, int, int, int]] = []
    for index, text in enumerate(screen_texts):
        if len(text) >= _OVERLAP_ANCHOR_CHARS and haystack.count(text) == 1:
            position = haystack.index(text)
            anchors.append(
                (index, position, len(text), position - screen_offset, screen_offset))
        screen_offset += len(text)
    if not anchors:
        return _TranscriptSeam(total)

    def agreeing(anchor: tuple[int, int, int, int, int]) -> list:
        # Allow small rendering differences proportional to the on-screen span
        # between the two anchors, never to the haystack window offset.
        return [
            other for other in anchors
            if abs(other[3] - anchor[3]) <= 16 + abs(other[4] - anchor[4]) // 20
        ]

    group = max(
        (agreeing(anchor) for anchor in anchors),
        key=lambda members: (len(members), max(m[3] for m in members)),
    )
    if len(group) == 1 and (
        len(anchors) > 1 or group[0][2] < _OVERLAP_SINGLE_ANCHOR_CHARS
    ):
        return _TranscriptSeam(total)
    index, start, _length, _implied, _soff = min(group)
    unmatched_index = index
    for row_idx in range(index - 1, -1, -1):
        text = screen_texts[row_idx]
        if not text:
            unmatched_index = row_idx
            continue
        if start < len(text) or haystack[start - len(text):start] != text:
            break
        start -= len(text)
        unmatched_index = row_idx
    if unmatched_index > 0:
        unmatched_rows = [row for row in screen_texts[:unmatched_index] if row]
        if unmatched_rows:
            # Handle a live 2-column table row whose trailing cell matches the
            # transcript's vertical-table card immediately before the anchor.
            last_unmatched = unmatched_rows[-1]
            max_suffix = min(len(last_unmatched), start)
            suffix_len = 0
            while (
                suffix_len < max_suffix
                and haystack[start - suffix_len - 1] == last_unmatched[len(last_unmatched) - suffix_len - 1]
            ):
                suffix_len += 1
            if suffix_len >= _OVERLAP_ANCHOR_CHARS:
                start -= suffix_len
                remaining_prefix = last_unmatched[:-suffix_len]
                context_rows = unmatched_rows[:-1] + ([remaining_prefix] if remaining_prefix else [])
                # Walk back across preceding vertical-table `header: value`
                # rows whose header and value both appear on the live table top.
                row_pos = bisect_left(row_starts, start)
                if row_pos == len(row_starts) or row_starts[row_pos] > start:
                    row_pos -= 1
                while row_pos >= 0 and parts[row_pos]:
                    row_slice = haystack[row_starts[row_pos]:start]
                    if ":" not in row_slice:
                        break
                    hdr, val = row_slice.split(":", 1)
                    if not hdr or not any(hdr in ctx for ctx in context_rows):
                        break
                    if val and not any(val in ctx for ctx in context_rows):
                        break
                    start = row_starts[row_pos]
                    row_pos -= 1
    # Keep a whole row that starts before the screen unless the exact overlap
    # above established which characters are safe to deduplicate.
    keep = len(row_starts)
    for index, row_start in enumerate(row_starts):
        if row_start >= start:
            keep = index
            break
    # Drop trailing blank rows so the screen is not preceded by a gap.
    while keep and not parts[keep - 1]:
        keep -= 1
    return _TranscriptSeam(first + keep)


def _codex_pinned_prompt_matches(
    first_text: str, label: str, width: int, *, clipped_only: bool = False,
) -> bool:
    """Return True when *first_text* is Codex's pinned header for *label*."""
    if not first_text.startswith("› "):
        return False
    if not clipped_only:
        rendered = _OVERLAP_STYLE_RE.sub(
            b"", render_codex_prompt(label, width),
        ).decode("utf-8", errors="replace").rstrip()
        if first_text == rendered:
            return True
    # Transcript wrapping can introduce or drop spaces at CJK or long-token
    # wrap boundaries, so compare whitespace-free text like overlap matching.
    first_body = first_text[2:]
    compact_first = _OVERLAP_SPACE_RE.sub("", first_body)
    compact_label = _OVERLAP_SPACE_RE.sub("", label)
    if not compact_first or not compact_label:
        return False
    if compact_first == compact_label:
        return not clipped_only
    if first_body.endswith("…"):
        prefix = _OVERLAP_SPACE_RE.sub("", first_body[:-1])
        first_width = sum(_display_width(char) for char in first_text)
        margin = max(4, width // 10)
        if (
            prefix
            and first_width >= max(12, width - margin)
            and compact_label.startswith(prefix)
            and len(compact_label) > len(prefix)
        ):
            return True
    return False


def _codex_seam_without_pinned_prompt(
    transcript: Sequence[bytes], screen: Sequence[bytes], kept: int, width: int,
    *, codex_wrapping: bool,
) -> _TranscriptSeam | None:
    """Return the body seam when the first native row is a repeated prompt."""
    if len(screen) < 4 or width < 16:
        return None
    first = _OVERLAP_STYLE_RE.sub(b"", screen[0]).decode(
        "utf-8", errors="replace",
    ).rstrip()
    if not first.startswith("› "):
        return None
    # A real user row participates in the overlap and moves the seam. The
    # pinned row precedes the body in the viewport only (or can poison a
    # single-anchor seam match with a competing earlier anchor).
    body_seam = _transcript_screen_seam(
        transcript, screen[1:], codex_wrapping=codex_wrapping,
    )
    body_start = body_seam.transcript_rows
    unaligned = body_start == len(transcript) and not body_seam.screen_rows
    if codex_wrapping and (unaligned or kept == len(transcript)):
        # While a reply streams, its visible tail may not be persisted yet.
        # The complete pinned prompt can then win as the only anchor, cutting
        # away the recorded reply and exposing the previous turn's header.
        # A real one-line input has a gap before the reply. Require an
        # immediate continuation and a complete, latest single-row prompt.
        following = _OVERLAP_STYLE_RE.sub(b"", screen[1])
        if following.startswith(b"  ") and following.strip() and not first.endswith("…"):
            for index in range(len(transcript) - 1, -1, -1):
                prompt = _codex_prompt(transcript, index)
                if prompt is None:
                    continue
                end, label = prompt
                if (
                    end == index + 1 and first == "› " + label
                    and (unaligned or body_start <= index)
                    and (kept == len(transcript) or (
                        kept <= index and not any(map(_overlap_text, transcript[kept:index]))
                    ))
                    and any(map(_overlap_text, transcript[end:]))
                ):
                    # A body match in a previous turn cannot anchor this reply.
                    return _TranscriptSeam(len(transcript))
                break
    if unaligned and (not codex_wrapping or kept != body_start):
        return None
    # A mid-row seam can cover the start of the first projected body row.
    prompt_context_end = body_start - bool(body_seam.last_row_chars)
    label = codex_prompt_before(transcript, prompt_context_end)
    if not label or not _codex_pinned_prompt_matches(
        first, label, width, clipped_only=unaligned,
    ):
        return None
    if not unaligned and (kept == len(transcript) or body_start == kept):
        return body_seam
    # Even if a pinned prompt sat close enough to join the body anchor group,
    # any non-empty transcript body between that prompt and screen[1:] proves
    # screen[0] is a pinned header rather than a live user turn row.
    prompt_end = None
    for idx in range(prompt_context_end - 1, -1, -1):
        prompt = _codex_prompt(transcript, idx)
        if prompt is not None and prompt[0] <= prompt_context_end:
            prompt_end = prompt[0]
            break
    if prompt_end is None:
        return None
    if unaligned:
        # Live tool output can add rows or wrap differently, so its anchors
        # may preserve order without agreeing on a global splice. Recognize
        # only a clipped copy of the latest prompt backed by two distinct
        # body anchors, and leave the unaligned body intact.
        search_start = max(0, body_start - max(
            _OVERLAP_MIN_SEARCH_ROWS, _OVERLAP_SEARCH_SCREENS * len(screen),
        ))
        preceding = "".join(map(_overlap_text, transcript[search_start:prompt_end]))
        body = "".join(map(_overlap_text, transcript[max(search_start, prompt_end):body_start]))
        searchable = preceding + body
        earliest_end: int | None = None
        for row in screen[1:]:
            text = _overlap_text(row)
            if len(text) < _OVERLAP_ANCHOR_CHARS or searchable.count(text) != 1:
                continue
            start = searchable.index(text)
            if start < len(preceding):
                continue
            if earliest_end is not None and start >= earliest_end:
                return body_seam
            end = start + len(text)
            earliest_end = end if earliest_end is None else min(earliest_end, end)
        return None
    if body_seam.last_row_chars or any(
        _overlap_text(row) for row in transcript[prompt_end:prompt_context_end]
    ):
        return body_seam
    return None


_DEVIN_RULE_TOP_RE = re.compile(r"^─{10,}(?: .+ ─+)?$")
_DEVIN_BTW_HEADER_RE = re.compile(r"^─{10,} /btw\b.* ─+$")
_DEVIN_RULE_BOTTOM_RE = re.compile(r"^─{10,}$")
_DEVIN_TRUNCATED_RE = re.compile(
    r"^\[\.\.\. \d+ lines? truncated \(ctrl\+o to expand\) \.\.\.\]$"
)
_DEVIN_SPINNER_RE = re.compile(r"^[\u2800-\u28ff]+\s+(.+)$")
_DEVIN_SPINNER_VERBS = (
    "Thinking",
    "Typing",
    "Running tools",
    "Working",
    "Compacting",
    "Retrying connection",
    "Subagents running",
    "Answering a side question",
)
_DEVIN_STATUS_MARKERS = (
    "Context:",
    "Starting session…",
    "Starting session...",
    "ctrl+o details",
    "ctrl+o to expand edits",
    "alt+t thinking",
    " · bypass",
    " · normal",
    " · accept-edits",
    " · smart",
    " · plan",
    " · ask",
    " · autonomous",
    " · dangerous",
    " · auto",
)
_DEVIN_BTW_STATUS_MARKERS = (
    "esc back to chat",
    "↑↓ scroll/history",
    "↵ ask ·",
)


def _devin_plain_row(row: bytes) -> str:
    return _OVERLAP_STYLE_RE.sub(b"", row).decode("utf-8", errors="replace").rstrip()


def _is_devin_spinner_row(text: str) -> bool:
    stripped = text.strip()
    match = _DEVIN_SPINNER_RE.match(stripped)
    if match is None:
        return False
    detail = match.group(1)
    return (
        "(esc twice to interrupt)" in detail
        or any(detail.startswith(verb) for verb in _DEVIN_SPINNER_VERBS)
    )


def _is_devin_status_row(text: str) -> bool:
    return any(marker in text for marker in _DEVIN_STATUS_MARKERS)


def _is_devin_btw_status_row(text: str) -> bool:
    return any(marker in text for marker in _DEVIN_BTW_STATUS_MARKERS)


def _sanitize_devin_scrollback(
    scrollback: Sequence[bytes],
    height: int,
) -> tuple[bytes, ...]:
    """Remove transient Devin live-viewport frames that leaked into scrollback.

    Devin CLI draws an inline prompt box, spinner, and status bar on the
    primary screen. When a streaming block exceeds the pane height or redraws
    on commit, tmux pushes that live viewport (including ``[... N lines
    truncated (ctrl+o to expand) ...]`` and the boxed prompt/status footer)
    into scrollback right before Devin prints the full committed block.
    Real committed prompts (``❭ ...`` without surrounding full-width rules
    and a Devin status line) and ordinary horizontal rules are preserved.
    """
    total = len(scrollback)
    if total < 4:
        return tuple(scrollback)
    plain = [_devin_plain_row(row) for row in scrollback]
    drop: list[bool] = [False] * total
    scan_limit = max(height, 24)
    index = 0
    while index < total:
        if not _DEVIN_RULE_TOP_RE.match(plain[index]):
            index += 1
            continue
        is_btw_panel = bool(_DEVIN_BTW_HEADER_RE.match(plain[index]))
        if is_btw_panel:
            max_box_rows = max(height, 64)
            bottom = None
            for candidate in range(index + 2, min(total - 1, index + max_box_rows)):
                if (
                    _DEVIN_RULE_BOTTOM_RE.match(plain[candidate])
                    and _is_devin_btw_status_row(plain[candidate + 1])
                ):
                    bottom = candidate
                    break
            if bottom is None:
                index += 1
                continue
            status_idx = bottom + 1
            status_text = plain[status_idx]
        else:
            # Require a prompt line starting with ❭ inside the box and a full-width
            # bottom rule within a bounded prompt height.
            if index + 3 >= total or not plain[index + 1].startswith("❭"):
                index += 1
                continue
            bottom = None
            for candidate in range(index + 2, min(total - 1, index + 12)):
                if _DEVIN_RULE_BOTTOM_RE.match(plain[candidate]):
                    bottom = candidate
                    break
            if bottom is None:
                index += 1
                continue
            status_idx = bottom + 1
            status_text = plain[status_idx]
            if not _is_devin_status_row(status_text):
                index += 1
                continue

        block_start = index
        # Include the optional live spinner row directly above the top rule.
        probe = block_start - 1
        while probe >= 0 and not drop[probe] and not plain[probe].strip():
            probe -= 1
        if probe >= 0 and not drop[probe] and _is_devin_spinner_row(plain[probe]):
            block_start = probe

        # Case 1: Leaked truncated streaming preview right before a commit.
        # A mid-turn user guidance prompt can appear inside the leaked live
        # viewport before the whole turn commits; drop across it only when
        # the exact same prompt line reappears in the committed block below.
        trunc_start = max(0, block_start - scan_limit)
        trunc_idx = None
        prompts_in_preview: list[str] = []
        for back in range(block_start - 1, trunc_start - 1, -1):
            if drop[back]:
                break
            text = plain[back]
            if _DEVIN_TRUNCATED_RE.match(text.strip()):
                trunc_idx = back
                break
            if text.startswith("❭ "):
                prompts_in_preview.append(text)
        if trunc_idx is not None:
            if not prompts_in_preview:
                block_start = trunc_idx
            else:
                after_slice = plain[status_idx + 1 : min(total, status_idx + 1 + max(height * 4, 160))]
                if all(prompt in after_slice for prompt in prompts_in_preview):
                    block_start = trunc_idx
        elif "Starting session…" in status_text or "Starting session..." in status_text:
            # Case 2: Duplicate startup splash before the real splash commits.
            before_start = max(0, block_start - max(height, 20))
            after_end = min(total, status_idx + 12)
            has_banner_before = any(
                "Devin CLI" in plain[k] for k in range(before_start, block_start)
            )
            has_banner_after = any(
                "Devin CLI" in plain[k] for k in range(status_idx + 1, after_end)
            )
            if has_banner_before and has_banner_after:
                block_start = before_start

        for k in range(block_start, status_idx + 1):
            drop[k] = True
        index = status_idx + 1

    # Handle an orphaned trailing fragment of a /btw or prompt box whose top
    # rule was cut off above the start of a bounded capture window (e.g. -300).
    if not drop[0]:
        prefix_limit = min(total - 1, max(height, 64))
        for candidate in range(0, prefix_limit):
            if drop[candidate]:
                break
            if not _DEVIN_RULE_BOTTOM_RE.match(plain[candidate]):
                continue
            status_text = plain[candidate + 1]
            if _is_devin_btw_status_row(status_text) or (
                candidate < 12 and _is_devin_status_row(status_text)
            ):
                for k in range(0, candidate + 2):
                    drop[k] = True
                break

    if not any(drop):
        return tuple(scrollback)

    result: list[bytes] = []
    for k, row in enumerate(scrollback):
        if drop[k]:
            continue
        # Avoid leaving stacked blank rows where a leaked block was removed.
        if (
            not plain[k].strip()
            and result
            and not _devin_plain_row(result[-1]).strip()
            and k > 0
            and drop[k - 1]
        ):
            continue
        result.append(row)
    return tuple(result)


def _codex_main_columns(
    rows: Sequence[bytes], width: int,
) -> tuple[int, tuple[bytes, ...]] | None:
    """Crop a verified Codex split at its continuous vertical divider."""
    if not rows or width < 100:
        return None
    # The tab strip and footer anchor the split. tmux can shift body
    # rows one cell during incremental redraws involving wide characters.
    positions = [codex_dividers(row) for row in rows]
    candidates = [x for x in positions[0] if 63 <= x <= width - 37 and x in positions[-1]]
    if len(candidates) != 1:
        return None
    divider = candidates[0]
    header = _OVERLAP_STYLE_RE.sub(b"", rows[0]).decode("utf-8", errors="replace")
    if not header.rstrip().endswith("›"):
        return None
    cropped = []
    for row, line in zip(rows, positions):
        offset = codex_divider_offset(row, line, divider)
        if offset is None:
            return None
        end = offset - int(divider + 1 in line)
        cropped.append(row[:end] + _LINK_END + b"\033[0m")
    return divider, tuple(cropped)


def _codex_capture_source(marker: str, pid: int) -> str:
    """A resumed writer can rotate before it has a message for the index."""
    source = tmux_server.decode_transcript_source(marker)
    if source is None or source.provider != "codex":
        return marker
    path = tmux_ctl.codex_writer_segment(pid, source.path)
    if path is None or path == source.path or "_" not in path.stem:
        return marker
    candidate = tmux_server.encode_transcript_source("codex", source.session_id, path)
    if not candidate:
        return marker
    opened = tmux_server.open_transcript_source(candidate)
    if opened is None:
        return marker
    try:
        head = _codex_record_at(opened[1], 0)
        payload = head.get("payload")
        if (head.get("type") == "session_meta" and isinstance(payload, dict)
                and payload.get("id") == source.session_id):
            return candidate
    except OSError:
        pass
    finally:
        os.close(opened[1])
    return marker


def _capture_pane_history(
    pyte: object,
    pane: _PaneGeometry,
    request_id: int,
    max_lines: int,
    *,
    allow_stale_transcript: bool = False,
) -> HistorySnapshot | None:
    if pane.native_history:
        # Leave the live pane untouched and let tmux route its wheel as it
        # would on a direct attach, including when the app itself has no mouse.
        return HistorySnapshot(
            request_id, pane.pane_id, pane.x, pane.y, pane.width, pane.height,
            lines=(b"",) * pane.height, mouse_forwardable=True,
            generation=pane.history_generation,
            route_generation=pane.route_generation,
        )
    nonce = secrets.token_hex(8)
    timeline_marker = f"RAILMUX-HISTORY-{nonce}"
    timeline_format = (
        f"{timeline_marker} #{{history_size}} #{{pane_height}} #{{alternate_on}}"
    )
    if pane.cursor_pane or pane.transcript_provider == "codex":
        timeline_format += " #{pane_pid}"
    try:
        if pane.history_server is not None and pane.history_pane_id is not None:
            if not tmux_server.target_is_live(pane.history_server, timeout=0.25):
                return None
            argv = tmux_server.target_argv(
                pane.history_server,
                "capture-pane",
                "-p",
                "-e",
                "-N",
                "-t",
                pane.history_pane_id,
                "-S",
                f"-{max_lines}",
                ";",
                "display-message",
                "-p",
                "-t",
                pane.history_pane_id,
                timeline_format,
            )
        else:
            argv = tmux_server.tmux_argv(
                "capture-pane",
                "-p",
                "-e",
                "-N",
                "-t",
                pane.pane_id,
                "-S",
                f"-{max_lines}",
                ";",
                "display-message",
                "-p",
                "-t",
                pane.pane_id,
                timeline_format,
            )
        output = subprocess.check_output(
            argv,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    raw_lines = output.split(b"\n")
    if raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()
    captured_history_size = pane.history_size
    captured_height = pane.height
    alternate_on = pane.alternate_on
    captured_pid = None
    encoded_marker = timeline_marker.encode("ascii") + b" "
    if raw_lines and raw_lines[-1].startswith(encoded_marker):
        fields = raw_lines.pop().split(b" ")
        if len(fields) in (3, 4, 5):
            try:
                marker_history_size = int(fields[1])
                marker_height = int(fields[2])
            except ValueError:
                pass
            else:
                if marker_history_size >= 0 and marker_height > 0:
                    captured_history_size = marker_history_size
                    captured_height = marker_height
                    if len(fields) >= 4 and fields[3] in (b"0", b"1"):
                        alternate_on = fields[3] == b"1"
                    if len(fields) == 5 and fields[4].isdigit():
                        captured_pid = int(fields[4])
    # Retain the newest suffix when the styled representation reaches its byte
    # budget. Iterate backwards so an oversized response never sacrifices the
    # pane's current viewport merely to retain older scrollback.
    rendered_raw = _render_history_lines(pyte, raw_lines, pane.width)
    current_raw = rendered_raw[-pane.height :]
    transcript_entry = None
    # ``None`` is retained only for old/test geometry that predates the
    # provider field; every validated live marker carries an explicit value.
    transcript_provider = pane.transcript_provider or "claude"
    # Command Center can select another thread while the pane still
    # advertises its original transcript. Delegate all columns to Codex.
    codex_screen = (pane.codex_pane or transcript_provider == "codex") and alternate_on
    # tmux may expose a blank alternate screen between zoom and repaint.
    # The new pane width alone does not establish a full-width conversation.
    native_layout = codex_screen and (
        codex_command_center_visible(current_raw)
        or not any(_OVERLAP_STYLE_RE.sub(b"", row).strip() for row in current_raw)
    )
    side_chat = (
        codex_screen and not native_layout and captured_history_size == 0
        and codex_side_chat_visible(current_raw, pane.width)
    )
    split = None
    if (side_chat and pane.codex_history_policy == "local"
            and transcript_provider == "codex" and len(current_raw) == pane.height):
        split = _codex_main_columns(current_raw, pane.width)
    cursor_transcript = False
    if (pane.cursor_pane and transcript_provider == "cursor"
            and pane.transcript_source and alternate_on and captured_history_size == 0):
        cursor_transcript = True
        if captured_pid:
            writer_ids = cursor_index.open_chat_ids(
                (captured_pid, *tmux_ctl.descendant_pids(captured_pid)), cursor_index.home())
            if writer_ids:
                source = tmux_server.decode_transcript_source(pane.transcript_source)
                cursor_transcript = source is not None and writer_ids == {source.session_id}
    if (
        pane.transcript_backed
        and not native_layout
        and (not side_chat or split is not None)
        and pane.transcript_source
        and (
            (
                transcript_provider == "codex"
                and (
                    pane.canonical_history
                    or (
                        # Opt-in: the user chose Railmux-managed Codex
                        # history; only Codex's own alternate-screen view
                        # (no tmux scrollback) is replaced.
                        pane.codex_history_policy == "local"
                        and alternate_on
                        and captured_history_size == 0
                    )
                )
            )
            or (
                transcript_provider == "claude"
                and pane.claude_history_policy == "local"
                and alternate_on
                and captured_history_size == 0
            )
            or cursor_transcript
        )
    ):
        marker = pane.transcript_source
        if transcript_provider == "codex" and captured_pid:
            marker = _codex_capture_source(marker, captured_pid)
        transcript_entry = _transcript_rows(
            pyte,
            marker,
            split[0] if split else pane.width,
            allow_stale=allow_stale_transcript,
        )
    source_lines: Sequence[bytes]
    transcript_used = transcript_entry is not None and bool(transcript_entry.rows)
    native_right_width = 0
    if transcript_used:
        assert transcript_entry is not None
        if split is not None:
            main_width, current_raw = split
            native_right_width = pane.width - main_width
            pane = replace(pane, width=main_width)
        codex_alternate = transcript_provider == "codex" and alternate_on and captured_history_size == 0
        codex_wrapping = (
            codex_alternate and pane.codex_history_policy == "local" and not pane.canonical_history
        )
        seam = _transcript_screen_seam(transcript_entry.rows, current_raw, codex_wrapping=codex_wrapping)
        if codex_alternate and seam.screen_rows == 0:
            # A collapsed Codex panel leaves a right-aligned reopen button
            # above the pinned prompt. Only discard it with a verified pin.
            candidate = current_raw
            if codex_wrapping and current_raw:
                header = _OVERLAP_STYLE_RE.sub(b"", current_raw[0]).rstrip()
                if (
                    header.lstrip(b" ") == "‹".encode()
                    and pane.width - 3 <= header.count(b" ") < pane.width
                ):
                    candidate = current_raw[1:]
            body_seam = _codex_seam_without_pinned_prompt(
                transcript_entry.rows, candidate, seam.transcript_rows, pane.width,
                codex_wrapping=codex_wrapping,
            )
            if body_seam is not None:
                current_raw = candidate[1:]
                seam = body_seam
        current_raw = current_raw[seam.screen_rows:]
        trimmed = len(transcript_entry.rows) - seam.transcript_rows
        transcript_lines = transcript_entry.rows[:seam.transcript_rows]
        if seam.last_row_chars:
            transcript_lines = transcript_lines[:-1] + (
                _clip_overlap_row(transcript_lines[-1], seam.last_row_chars),
            )
        history_count = max(0, max_lines - len(current_raw))
        source_lines = (
            transcript_lines[-history_count:] if history_count else ()
        ) + current_raw
        timeline_end = max(
            pane.height,
            (transcript_entry.total_rows or len(transcript_entry.rows))
            - trimmed
            + len(current_raw),
        )
    else:
        devin_sanitized = False
        if native_layout:
            source_lines = current_raw
        elif (
            pane.devin_pane
            and not pane.native_history
            and len(rendered_raw) > pane.height
        ):
            scrollback = rendered_raw[:-pane.height]
            clean_scrollback = _sanitize_devin_scrollback(scrollback, pane.height)
            if len(clean_scrollback) != len(scrollback):
                source_lines = clean_scrollback + current_raw
                devin_sanitized = True
            else:
                source_lines = rendered_raw
        else:
            source_lines = rendered_raw
        timeline_end = max(
            pane.height,
            captured_history_size + captured_height,
        )
    newest_first: list[bytes] = []
    packed_size = 2  # history line-count prefix
    budget_truncated = False
    for rendered in reversed(source_lines[-max_lines:]):
        line_size = 4 + len(rendered)
        if packed_size + line_size > _HISTORY_SNAPSHOT_RAW_BUDGET:
            budget_truncated = True
            break
        newest_first.append(rendered)
        packed_size += line_size
    lines = tuple(reversed(newest_first))
    if len(lines) < pane.height:
        blank = _render_history_line(pyte, b"", pane.width)
        lines += (blank,) * (pane.height - len(lines))
    if (
        (
            transcript_used
            and transcript_entry is not None
            and not transcript_entry.timeline_stable
        )
        or (not transcript_used and devin_sanitized)
    ):
        timeline_start = timeline_end = 0
    else:
        timeline_end = max(timeline_end, len(lines))
        timeline_start = timeline_end - len(lines)
    prompt_context = None
    if (not native_layout and (not side_chat or native_right_width)
            and pane.codex_history_policy == "local"
            and (pane.codex_pane or transcript_provider == "codex")):
        history = transcript_lines if transcript_used else rendered_raw[:-pane.height]
        first = max(0, len(history) + len(current_raw) - len(lines))
        prompt_context = codex_prompt_before(history, first) if first else ""
    return HistorySnapshot(
        request_id=request_id,
        pane_id=pane.pane_id,
        x=pane.x,
        y=pane.y,
        width=pane.width,
        height=pane.height,
        lines=lines,
        mouse_forwardable=pane.mouse_forwardable,
        transcript_backed=transcript_used,
        transcript_available=pane.transcript_backed,
        history_choice_required=(
            pane.transcript_backed
            and transcript_provider == "claude"
            and pane.claude_history_policy == "ask"
        ),
        more_available=(
            budget_truncated
            or (
                transcript_entry.more_available
                or len(transcript_lines) + len(current_raw) > len(lines)
                if transcript_used and transcript_entry is not None
                else (
                    len(source_lines) > len(lines)
                    or captured_history_size + captured_height > len(rendered_raw)
                )
            )
        ),
        generation=pane.history_generation,
        route_generation=pane.route_generation,
        timeline_start=timeline_start,
        timeline_end=timeline_end,
        codex_prompt_context=prompt_context,
        native_right_width=native_right_width,
    )


def capture_history_snapshot(
    session_id: str,
    request_id: int,
    x: int,
    y: int,
    max_lines: int,
    pyte: object | None = None,
    *,
    claude_history_policy: str | None = None,
    use_topology_cache: bool = False,
) -> HistorySnapshot:
    """Capture bounded styled history without entering tmux copy-mode."""
    pointer_options: dict[str, object] = {}
    if claude_history_policy is not None:
        pointer_options["claude_history_policy"] = claude_history_policy
    if use_topology_cache:
        pointer_options["use_cache"] = True
    pane = _pane_at_pointer(session_id, x, y, **pointer_options)
    if pane is None:
        return HistorySnapshot(request_id, None)
    try:
        if pyte is None:
            import pyte as pyte_module

            pyte = pyte_module
        pyte = _extended_pyte(pyte)
        snapshot = _capture_pane_history(pyte, pane, request_id, max_lines)
    except (ImportError, ValueError, IndexError):
        return HistorySnapshot(request_id, None)
    return snapshot or HistorySnapshot(request_id, None)


def capture_history_batch(
    pyte: object,
    session_id: str,
    request_id: int,
    max_lines: int,
    *,
    claude_history_policy: str | None = None,
    use_topology_cache: bool = False,
) -> HistoryBatch:
    """Atomically describe and warm-cache every visible agent pane."""
    pyte = _extended_pyte(pyte)
    snapshots = tuple(
        snapshot
        for pane in _list_agent_panes(
            session_id,
            claude_history_policy=claude_history_policy,
            use_cache=use_topology_cache,
        )
        if (
            snapshot := _capture_pane_history(
                pyte,
                pane,
                request_id,
                max_lines,
                allow_stale_transcript=True,
            )
        )
        is not None
    )
    return HistoryBatch(request_id, snapshots)


def _acquire_display_lock(
    session_id: str,
    *,
    timeout: float = _ATTACH_LOCK_TIMEOUT,
) -> int:
    """Boundedly serialize the validation-and-attach boundary."""
    key = session_id[1:] if session_id.startswith("$") else "invalid"
    if not key.isdigit():
        raise DisplayServerError("invalid session identity for display lock")
    try:
        socket_path = _tmux_output(
            "display-message", "-p", "-t", session_id, "#{socket_path}"
        )
        if not socket_path.startswith("/"):
            raise OSError("invalid tmux socket path")
        socket_key = hashlib.sha256(socket_path.encode()).hexdigest()[:16]
        path = (
            restart_state.runtime_state_dir() / f"fast-display-{socket_key}-{key}.lock"
        )
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or not restart_state.private_mode_is_safe(info.st_mode)
        ):
            raise OSError("unsafe display lock")
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    except BlockingIOError as exc:
        try:
            os.close(fd)
        except (NameError, OSError):
            pass
        raise DisplayServerBusy(
            "another full-window client is already starting or attached"
        ) from exc
    except OSError as exc:
        try:
            os.close(fd)
        except (NameError, OSError):
            pass
        raise DisplayServerError("could not create a safe display lock") from exc
    return fd


def _release_display_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _set_winsize(fd: int, width: int, height: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))


def _resize_tmux_client(
    pid: int,
    master_fd: int,
    width: int,
    height: int,
) -> None:
    """Resize the private PTY and notify its tmux client process group.

    ``TIOCSWINSZ`` on a PTY master updates the slave geometry but, unlike an
    ioctl on the slave, does not reliably signal the foreground process group.
    Without SIGWINCH tmux keeps its old client dimensions while the headless
    screen uses the new size, so bottom-row mouse clicks are misclassified as
    pane clicks.
    """
    _set_winsize(master_fd, width, height)
    try:
        os.killpg(pid, signal.SIGWINCH)
    except ProcessLookupError:
        # The serve loop will observe the exited attach client immediately.
        pass


def _is_compact_geometry(width: int, height: int) -> bool:
    return width < COMPACT_ENTER_WIDTH or height < COMPACT_ENTER_HEIGHT


def _compact_tmux_output(*args: str) -> str | None:
    """Run one handshake-only tmux read under the sub-frame deadline."""
    try:
        return subprocess.check_output(
            tmux_server.tmux_argv(*args),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=_COMPACT_TMUX_TIMEOUT,
        ).strip()
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ):
        return None


def _set_compact_resize_option(
    session_id: str,
    value: str | None,
) -> bool:
    args = [
        "set-window-option",
        "-t",
        session_id,
    ]
    if value is None:
        args.extend(["-u", COMPACT_RESIZE_OPTION])
    else:
        args.extend([COMPACT_RESIZE_OPTION, value])
    try:
        return (
            subprocess.run(
                tmux_server.tmux_argv(*args),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_COMPACT_TMUX_TIMEOUT,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def _clear_compact_resize_option_if(
    session_id: str,
    expected: str,
) -> None:
    current = _compact_tmux_output(
        "show-window-options",
        "-v",
        "-t",
        session_id,
        COMPACT_RESIZE_OPTION,
    )
    if current == expected:
        _set_compact_resize_option(session_id, None)


def _request_compact_resize_preparation(
    session_id: str,
    width: int,
    height: int,
    *,
    timeout: float = _COMPACT_PREPARE_TIMEOUT,
    progress: Callable[[], None] | None = None,
) -> str | None:
    """Give Railmux a bounded chance to park hidden agents before shrinking.

    tmux resizes hidden panes even while another pane is zoomed.  The private
    F20 target asks the controller to move swap-owned hidden agents back to
    their detached home windows before ``TIOCSWINSZ`` can narrow their PTYs.
    Older/busy controllers simply time out and retain the established resize
    behavior; the helper never mutates provider panes itself.
    """
    if not _is_compact_geometry(width, height):
        return None
    try:
        raw = _compact_tmux_output(
            "display-message",
            "-p",
            "-t",
            session_id,
            "#{window_width} #{window_height} #{window_panes}"
            " #{@railmux_controller_pane}",
        )
        current_width, current_height, pane_count, controller = raw.split(" ", 3)
        current = int(current_width), int(current_height)
        panes = int(pane_count)
    except (AttributeError, TypeError, ValueError):
        return None
    if (
        _is_compact_geometry(*current)
        or panes <= 1
        or re.fullmatch(r"%[0-9]+", controller) is None
    ):
        return None

    token = secrets.token_hex(8)
    request = f"request:{token}:{width}:{height}"
    ready = f"ready:{token}:{width}:{height}"
    failed = f"failed:{token}:{width}:{height}"
    if not _set_compact_resize_option(session_id, request):
        return None
    try:
        sent = subprocess.run(
            tmux_server.tmux_argv(
                "send-keys",
                "-l",
                "-t",
                controller,
                COMPACT_RESIZE_SEQUENCE,
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_COMPACT_TMUX_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        sent = None
    if sent is None or sent.returncode != 0:
        _clear_compact_resize_option_if(session_id, request)
        return None

    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if progress is not None:
            progress()
        current_value = _compact_tmux_output(
            "show-window-options",
            "-v",
            "-t",
            session_id,
            COMPACT_RESIZE_OPTION,
        )
        if current_value is None:
            break
        if current_value == ready:
            return ready
        if current_value == failed or current_value != request:
            break
        time.sleep(0.02)
    _clear_compact_resize_option_if(session_id, request)
    return None


@lru_cache(maxsize=1)
def _tmux_client_feature_args() -> tuple[str, ...]:
    """Request per-client RGB output when the installed tmux supports it."""
    try:
        version_text = subprocess.check_output(
            tmux_server.tmux_argv("-V"),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return ()
    match = re.search(r"(\d+)\.(\d+)", version_text)
    if match is None:
        return ()
    version = int(match.group(1)), int(match.group(2))
    # tmux 3.2 introduced both terminal-features and the client-scoped -T
    # override. Older supported releases retain their existing 256-colour
    # behavior rather than receiving an option they cannot parse.
    return ("-T", "RGB") if version >= (3, 2) else ()


def _spawn_tmux_client(session_id: str, width: int, height: int) -> tuple[int, int]:
    """Start an exact tmux attach client and return ``(pid, master_fd)``."""
    master_fd, slave_fd = os.openpty()
    _set_winsize(slave_fd, width, height)
    feature_args = _tmux_client_feature_args()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - exercised only by a real PTY smoke test
        try:
            os.close(master_fd)
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
            for target_fd in (0, 1, 2):
                os.dup2(slave_fd, target_fd)
            if slave_fd > 2:
                os.close(slave_fd)
            env = os.environ.copy()
            env["TERM"] = "xterm-256color"
            env.setdefault("COLORTERM", "truecolor")
            argv = tmux_server.tmux_argv(
                *feature_args, "attach-session", "-t", session_id, env=env
            )
            os.execvpe("tmux", argv, env)
        except BaseException:
            os._exit(127)
    os.close(slave_fd)
    os.set_blocking(master_fd, False)
    return pid, master_fd


def _wait_until_attached(session_id: str, pid: int, timeout: float = 2.0) -> str | None:
    """Return the private client's option name (possibly empty), or None on failure."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _child_exited(pid):
            return None
        clients = ssh_connections.client_options(session_id)
        if pid in clients:
            return clients[pid]
        time.sleep(0.01)
    return None


def _detach_session_clients(session_id: str) -> None:
    """Detach only clients re-enumerated on one immutable managed session."""
    try:
        rows = subprocess.check_output(
            tmux_server.tmux_argv("list-clients", "-F", "#{session_id} #{client_name}"),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        ).splitlines()
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise DisplayServerError(
            "could not enumerate existing Railmux clients"
        ) from exc
    names: list[str] = []
    for row in rows:
        fields = row.split(" ", 1)
        if len(fields) != 2 or fields[0] != session_id:
            continue
        name = fields[1]
        if not name or len(name) > 512 or "\n" in name or "\0" in name:
            raise DisplayServerError("tmux returned an invalid client identity")
        names.append(name)
    for name in names:
        try:
            subprocess.run(
                tmux_server.tmux_argv("detach-client", "-t", name),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=True,
            )
        except (
            OSError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
        ) as exc:
            raise DisplayServerError(
                "could not detach an existing Railmux client"
            ) from exc


def _use_smallest_window_size(session_id: str) -> None:
    """Give every shared-window client a viewport it can display completely."""
    last_error: BaseException | None = None
    for attempt in range(_WINDOW_SIZE_ATTEMPTS):
        try:
            result = subprocess.run(
                tmux_server.tmux_argv(
                    "set-window-option",
                    "-t",
                    session_id,
                    "window-size",
                    "smallest",
                ),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = exc
        else:
            if result.returncode == 0:
                return
        if attempt + 1 < _WINDOW_SIZE_ATTEMPTS:
            time.sleep(0.05)
    # tmux < 2.9 has no window-size option and already uses the smallest
    # attached client. Only modern tmux failures mean the safety policy could
    # not be established.
    try:
        version_text = subprocess.check_output(
            tmux_server.tmux_argv("-V"),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        match = re.search(r"(\d+)\.(\d+)", version_text)
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise DisplayServerError(
            "could not establish safe multi-terminal window sizing"
        ) from (last_error or exc)
    if match is None or (int(match.group(1)), int(match.group(2))) >= (2, 9):
        raise DisplayServerError(
            "could not establish safe multi-terminal window sizing"
        )


def _child_exited(pid: int) -> bool:
    try:
        found, _status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return True
    return found == pid


def _stop_client(pid: int, master_fd: int) -> None:
    """Stop only the private attach client; never address the tmux session."""
    try:
        os.close(master_fd)
    except OSError:
        pass
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if _child_exited(pid):
            return
        time.sleep(0.02)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if _child_exited(pid):
            return
        time.sleep(0.02)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


def _remote_watchdog_tripped(
    watchdog: tmux_health.FailureWatchdog,
    session_id: str,
    expected_server_pid: int,
    now: float,
) -> bool:
    """Run one due low-frequency probe and persist only a terminal failure."""
    if not watchdog.due(now):
        return False
    try:
        raw_identity = _tmux_output(
            "display-message",
            "-p",
            "-t",
            session_id,
            "#{pid} #{session_id}",
        )
    except DisplayServerError:
        raw_identity = ""
    healthy = raw_identity == f"{expected_server_pid} {session_id}"
    if not watchdog.observe(healthy, now):
        return False
    tmux_health.record_incident(
        component="remote-display",
        reason="remote-display-watchdog-timeout",
        consecutive_failures=watchdog.consecutive_failures,
    )
    return True


def _emit_attach_status(status: bytes) -> None:
    sys.stdout.buffer.write(status)
    sys.stdout.buffer.flush()


def serve(
    session: str,
    width: int,
    height: int,
    fps: float,
    *,
    client_version: str = "unknown",
    replace_existing_client: bool = False,
    existing_session_only: bool = False,
) -> int:
    try:
        import pyte
        from pyte import modes
    except ImportError as exc:
        raise DisplayServerError(
            "pyte is required remotely; install railmux[ssh]"
        ) from exc
    pyte = _extended_pyte(pyte)

    # Only an ordinary default launch may recover an endpoint. Keep preflight,
    # reconnect and replacement requests free of startup cleanup.
    if session == "railmux" and not (replace_existing_client or existing_session_only):
        windows_tmux_lifecycle.recover_abandoned_socket()
    try:
        existing_target = tmux_server.discover_target()
    except tmux_server.TmuxServerUnresponsive as exc:
        raise DisplayServerError(
            "the Railmux tmux server is not responding. Run 'railmux doctor' "
            "on the remote host"
        ) from exc
    except tmux_server.TmuxServerError as exc:
        raise DisplayServerError(
            "the selected tmux cannot inspect the existing Railmux server; "
            "run 'railmux config' on the remote host"
        ) from exc
    if existing_target is not None and not tmux_server.sync_server_environment(
        existing_target
    ):
        raise DisplayServerError(
            "could not apply the configured environment to the existing "
            "Railmux tmux server; run 'railmux config' on the remote host"
        )

    if replace_existing_client or existing_session_only:
        initial_session_id = _validate_railmux(session)
        if replace_existing_client:
            _detach_session_clients(initial_session_id)
            lock_timeout = _REPLACE_LOCK_TIMEOUT
        else:
            lock_timeout = _ATTACH_LOCK_TIMEOUT
    else:
        initial_session_id = _ensure_railmux_session(session)
        lock_timeout = _ATTACH_LOCK_TIMEOUT
    lock_fd = _acquire_display_lock(initial_session_id, timeout=lock_timeout)
    pid: int | None = None
    master_fd: int | None = None
    try:
        session_id = _validate_railmux(session)
        if session_id != initial_session_id:
            raise DisplayServerError("Railmux session changed while attaching")
        if replace_existing_client:
            # Close the race between the first detach and lock acquisition:
            # no newer helper can cross this boundary until this attach ends.
            _detach_session_clients(session_id)
        _use_smallest_window_size(session_id)
        compact_ready = _request_compact_resize_preparation(session_id, width, height)
        pid, master_fd = _spawn_tmux_client(session_id, width, height)
        option = _wait_until_attached(session_id, pid)
        if option is None:
            _stop_client(pid, master_fd)
            pid = None
            master_fd = None
            raise DisplayServerError("the private tmux client failed to attach")
        if compact_ready is not None:
            _clear_compact_resize_option_if(session_id, compact_ready)
        _emit_attach_status(REMOTE_ATTACH_ACCEPTED)
    except BaseException:
        if pid is not None and master_fd is not None:
            _stop_client(pid, master_fd)
        raise
    finally:
        _release_display_lock(lock_fd)
    assert pid is not None and master_fd is not None
    with ssh_connections.advertised(session_id, option, client_version):
        return _serve_attached(pyte, modes, session_id, width, height, fps, pid, master_fd)


def _serve_attached(
    pyte: object,
    modes: object,
    session_id: str,
    width: int,
    height: int,
    fps: float,
    pid: int,
    master_fd: int,
) -> int:
    screen = pyte.DiffScreen(width, height)
    stream = HyperlinkTrackingStream(screen, pyte.ByteStream(screen))
    input_decoder = InputFrameDecoder()
    stdin_fd = sys.stdin.buffer.fileno()
    stdout_fd = sys.stdout.buffer.fileno()
    os.set_blocking(stdin_fd, False)
    os.set_blocking(stdout_fd, False)
    interval = 1.0 / fps
    next_frame = time.monotonic()
    screen_changed = True
    force_keyframe = True
    pty_open = True
    sync_since: float | None = None
    sync_bypassed = False
    sync_max_hold = 0.05

    def synchronized_update_blocked(now: float) -> bool:
        nonlocal sync_since, sync_bypassed
        if (2026 << 5) not in screen.mode:
            sync_since = None
            sync_bypassed = False
            return False
        if sync_bypassed:
            return False
        if sync_since is None:
            sync_since = now
        if now - sync_since >= sync_max_hold:
            sync_bypassed = True
            return False
        return True
    delivered: _ScreenState | None = None
    pending_packet: bytes | None = None
    pending_offset = 0
    pending_state: _ScreenState | None = None
    control_packets: deque[bytes] = deque()
    history_ready: deque[bytes] = deque()
    clipboard_decoder = _Osc52ClipboardDecoder()
    color_query_responder = _OscColorQueryResponder(
        fg_rgb=os.environ.get("RAILMUX_OSC10_RGB"),
        bg_rgb=os.environ.get("RAILMUX_OSC11_RGB"),
    )

    def reply_color_queries(data: bytes) -> None:
        for reply in color_query_responder.feed(data):
            try:
                os.write(master_fd, reply)
            except OSError:
                break
    claude_history_override: str | None = None
    claude_history_persisted_at_override: str | None = None
    image_uploads = _ImageUploadController()
    input_closed = False
    last_input = time.monotonic()
    watchdog = tmux_health.FailureWatchdog.starting(
        time.monotonic(),
        interval=_WATCHDOG_INTERVAL,
        failure_limit=_WATCHDOG_FAILURES,
    )
    try:
        target = tmux_server.discover_target(timeout=2.0)
    except tmux_server.TmuxServerError as exc:
        _stop_client(pid, master_fd)
        raise DisplayServerError(
            "dedicated tmux server stopped responding after attach"
        ) from exc
    if target is None:
        _stop_client(pid, master_fd)
        raise DisplayServerError("dedicated tmux server disappeared after attach")
    history_worker = HistoryCaptureWorker(
        pyte,
        capture_snapshot=capture_history_snapshot,
        capture_batch=capture_history_batch,
    )
    path_worker: PathActionWorker | None = None
    history_settings = Settings()
    persisted_history_policy = history_settings.claude_history_policy

    def settings_signature() -> tuple[int, int, int, int] | None:
        try:
            info = history_settings._path.stat()
        except OSError:
            return None
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)

    persisted_history_signature = settings_signature()

    def current_history_policy() -> str:
        nonlocal history_settings, persisted_history_policy
        nonlocal persisted_history_signature
        signature = settings_signature()
        if signature != persisted_history_signature:
            history_settings = Settings()
            persisted_history_policy = history_settings.claude_history_policy
            persisted_history_signature = settings_signature()
        return persisted_history_policy

    def discard_unsent_update() -> None:
        nonlocal pending_packet, pending_offset, pending_state
        if (
            pending_packet is not None
            and pending_state is not None
            and pending_offset == 0
        ):
            pending_packet = None
            pending_state = None

    def drain_pty_during_resize_prepare() -> None:
        """Keep provider output flowing during the bounded UI handshake."""
        nonlocal pty_open, screen_changed
        while pty_open:
            try:
                data = os.read(master_fd, 65536)
            except BlockingIOError:
                return
            except OSError:
                pty_open = False
                return
            if not data:
                pty_open = False
                return
            reply_color_queries(data)
            stream.feed(data)
            screen_changed = True

    def queue_control_packet(packet: bytes, *, priority: bool = False) -> None:
        if len(control_packets) >= 4:
            if not priority:
                return
            control_packets.pop()
        discard_unsent_update()
        if priority:
            control_packets.appendleft(packet)
        else:
            control_packets.append(packet)

    def activate_control_packet() -> None:
        nonlocal pending_packet, pending_offset, pending_state
        if pending_packet is None and control_packets:
            pending_packet = control_packets.popleft()
            pending_offset = 0
            pending_state = None

    def apply_resize(new_width: int, new_height: int) -> None:
        nonlocal width, height, force_keyframe, screen_changed
        if not 40 <= new_width <= 1000 or not 12 <= new_height <= 500:
            return
        if (new_width, new_height) == (width, height):
            return
        discard_unsent_update()
        compact_ready = _request_compact_resize_preparation(
            session_id,
            new_width,
            new_height,
            progress=drain_pty_during_resize_prepare,
        )
        _resize_tmux_client(pid, master_fd, new_width, new_height)
        if compact_ready is not None:
            _clear_compact_resize_option_if(session_id, compact_ready)
        screen.resize(lines=new_height, columns=new_width)
        width, height = new_width, new_height
        force_keyframe = True
        screen_changed = True

    def schedule_latest_update(now: float) -> None:
        nonlocal pending_packet, pending_state, screen_changed
        nonlocal force_keyframe, next_frame
        if pending_packet is not None or not (screen_changed or force_keyframe):
            return
        update, state = build_screen_update(
            screen,
            modes,
            width=width,
            height=height,
            delivered=delivered,
            force_keyframe=force_keyframe,
        )
        if update is None:
            screen_changed = False
            force_keyframe = False
            next_frame = now + interval
            return
        pending_packet = encode_update(update)
        assert state is not None
        pending_state = state
        screen_changed = False
        force_keyframe = False
        next_frame = now + interval

    try:
        while pty_open and not _child_exited(pid):
            history_ready.extend(
                encode_history_snapshot(result)
                if isinstance(result, HistorySnapshot)
                else encode_history_batch(result)
                for result in history_worker.drain()
            )
            while history_ready and len(control_packets) < 4:
                queue_control_packet(history_ready.popleft())
            if path_worker is not None:
                for result in path_worker.drain():
                    packet = (
                        encode_path_open_result(result)
                        if isinstance(result, PathOpenResult)
                        else encode_path_result(result)
                    )
                    queue_control_packet(packet, priority=True)
            activate_control_packet()
            now = time.monotonic()
            timeout = (
                0.25
                if pending_packet is not None
                else max(0.0, min(0.25, next_frame - now))
            )
            timeout = min(
                timeout,
                max(0.0, last_input + _CLIENT_LEASE_TIMEOUT - now),
            )
            writable_fds = [stdout_fd] if pending_packet is not None else []
            readable, writable, _ = select.select(
                [master_fd, stdin_fd, history_worker.read_fd],
                writable_fds,
                [],
                timeout,
            )
            if history_worker.read_fd in readable:
                history_ready.extend(
                    encode_history_snapshot(result)
                    if isinstance(result, HistorySnapshot)
                    else encode_history_batch(result)
                    for result in history_worker.drain()
                )
                while history_ready and len(control_packets) < 4:
                    queue_control_packet(history_ready.popleft())
            if stdin_fd in readable:
                try:
                    packet = os.read(stdin_fd, 65536)
                except BlockingIOError:
                    packet = None
                if packet == b"":
                    input_closed = True
                    break
                for message in input_decoder.feed(packet or b""):
                    last_input = time.monotonic()
                    if message.kind is InputKind.HEARTBEAT:
                        continue
                    if message.kind is InputKind.RESIZE:
                        apply_resize(*struct.unpack(">HH", message.data))
                        continue
                    if message.kind is InputKind.REQUEST_KEYFRAME:
                        discard_unsent_update()
                        force_keyframe = True
                        screen_changed = True
                        continue
                    if message.kind is InputKind.REQUEST_HISTORY:
                        if len(control_packets) + len(history_ready) < 4:
                            if claude_history_override is not None:
                                (
                                    claude_history_override,
                                    claude_history_persisted_at_override,
                                ) = refresh_claude_history_override(
                                    claude_history_override,
                                    claude_history_persisted_at_override,
                                    current_history_policy(),
                                )
                            try:
                                request = decode_history_request(message.data)
                            except ValueError:
                                continue
                            submitted = history_worker.submit(
                                HistoryCaptureJob(
                                    "snapshot",
                                    session_id,
                                    request,
                                    claude_history_override,
                                )
                            )
                            if not submitted:
                                queue_control_packet(
                                    encode_history_snapshot(
                                        HistorySnapshot(request[0], None)
                                    )
                                )
                        continue
                    if message.kind is InputKind.PREFETCH_HISTORY:
                        if len(control_packets) + len(history_ready) < 4:
                            if claude_history_override is not None:
                                (
                                    claude_history_override,
                                    claude_history_persisted_at_override,
                                ) = refresh_claude_history_override(
                                    claude_history_override,
                                    claude_history_persisted_at_override,
                                    current_history_policy(),
                                )
                            try:
                                request_id, max_lines = decode_history_prefetch(
                                    message.data
                                )
                            except ValueError:
                                continue
                            submitted = history_worker.submit(
                                HistoryCaptureJob(
                                    "batch",
                                    session_id,
                                    (request_id, max_lines),
                                    claude_history_override,
                                )
                            )
                            if not submitted:
                                queue_control_packet(
                                    encode_history_batch(HistoryBatch(request_id, ()))
                                )
                        continue
                    if message.kind is InputKind.SET_CLAUDE_HISTORY:
                        try:
                            policy, persistent = decode_claude_history_choice(
                                message.data
                            )
                        except ValueError:
                            continue
                        applied, claude_history_override = apply_claude_history_choice(
                            policy,
                            persistent=persistent,
                            current_override=claude_history_override,
                            settings=history_settings,
                        )
                        if applied and persistent:
                            persisted_history_policy = policy
                            persisted_history_signature = settings_signature()
                        claude_history_persisted_at_override = (
                            current_history_policy()
                            if applied and not persistent
                            else None
                        )
                        queue_control_packet(
                            encode_claude_history_policy_result(
                                policy,
                                persistent=persistent,
                                applied=applied,
                            ),
                            priority=True,
                        )
                        continue
                    if message.kind is InputKind.RESOLVE_PATH:
                        try:
                            request = decode_path_request(message.data)
                        except ValueError:
                            continue
                        if path_worker is None:
                            path_worker = PathActionWorker()
                        if not path_worker.submit_resolve(
                            session_id, *request
                        ):
                            queue_control_packet(
                                encode_path_result(
                                    PathResult(request[0], PathKind.UNAVAILABLE)
                                ),
                                priority=True,
                            )
                        continue
                    if message.kind is InputKind.OPEN_PATH:
                        try:
                            request = decode_path_open_request(message.data)
                        except ValueError:
                            continue
                        if path_worker is None:
                            path_worker = PathActionWorker()
                        if not path_worker.submit(session_id, *request):
                            queue_control_packet(
                                encode_path_open_result(
                                    PathOpenResult(
                                        request[0],
                                        False,
                                        "warning",
                                        "Another path open is still completing",
                                    )
                                ),
                                priority=True,
                            )
                        continue
                    if message.kind is InputKind.IMAGE_BEGIN:
                        try:
                            result = image_uploads.begin(session_id, message.data)
                        except ValueError:
                            continue
                        if result is not None:
                            queue_control_packet(
                                encode_image_paste_result(result),
                                priority=True,
                            )
                        continue
                    if message.kind is InputKind.IMAGE_CHUNK:
                        try:
                            result = image_uploads.chunk(message.data)
                        except ValueError:
                            continue
                        if result is not None:
                            queue_control_packet(
                                encode_image_paste_result(result),
                                priority=True,
                            )
                        continue
                    if message.kind is InputKind.IMAGE_CANCEL:
                        try:
                            image_uploads.cancel(message.data)
                        except ValueError:
                            continue
                        continue
                    if message.kind is InputKind.IMAGE_COMMIT:
                        try:
                            result = image_uploads.commit(session_id, message.data)
                        except ValueError:
                            continue
                        queue_control_packet(
                            encode_image_paste_result(result),
                            priority=True,
                        )
                        continue
                    if message.kind is not InputKind.BYTES:
                        continue
                    view = memoryview(message.data)
                    while view:
                        try:
                            written = os.write(master_fd, view)
                        except BlockingIOError:
                            select.select([], [master_fd], [], 0.05)
                            continue
                        except OSError as exc:
                            if exc.errno == errno.EIO:
                                pty_open = False
                                break
                            raise
                        view = view[written:]
            if master_fd in readable:
                try:
                    output = os.read(master_fd, 65536)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        pty_open = False
                        output = b""
                    else:
                        raise
                if not output:
                    pty_open = False
                else:
                    reply_color_queries(output)
                    for clipboard_data in clipboard_decoder.feed(output):
                        queue_control_packet(
                            encode_clipboard_copy(clipboard_data),
                            priority=True,
                        )
                    stream.feed(output)
                    if screen.consume_bell():
                        queue_control_packet(encode_bell(), priority=True)
                    screen_changed = True

            if stdout_fd in writable and pending_packet is not None:
                try:
                    written = os.write(stdout_fd, pending_packet[pending_offset:])
                except BlockingIOError:
                    written = 0
                except BrokenPipeError:
                    return 0
                pending_offset += written
                if pending_offset == len(pending_packet):
                    if pending_state is not None:
                        # This is the only place the diff base advances.
                        # Replacing a wholly unsent display packet therefore
                        # recomputes against the last successfully sent state.
                        delivered = pending_state
                    pending_packet = None
                    pending_offset = 0
                    pending_state = None

            now = time.monotonic()
            if now - last_input >= _CLIENT_LEASE_TIMEOUT:
                return 0
            if _remote_watchdog_tripped(watchdog, session_id, target.server_pid, now):
                raise DisplayServerError(
                    "dedicated tmux server stopped responding; run "
                    "'railmux doctor' for diagnostics"
                )
            if (
                pending_packet is not None
                and pending_state is not None
                and pending_offset == 0
                and screen_changed
                and now >= next_frame
                and not synchronized_update_blocked(now)
            ):
                pending_packet = None
                pending_state = None
                schedule_latest_update(now)
            elif (
                pending_packet is None
                and not control_packets
                and now >= next_frame
                and not synchronized_update_blocked(now)
            ):
                schedule_latest_update(now)
        if input_closed:
            return 0
        return int(_classify_observed_exit(session_id, target))
    finally:
        if path_worker is not None:
            path_worker.close()
        history_worker.close()
        _stop_client(pid, master_fd)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="railmux remote-server",
        description="Internal coalesced full-window Railmux display server",
    )
    parser.add_argument(
        "--protocol",
        type=int,
        required=True,
        help="private display protocol version expected by the local client",
    )
    parser.add_argument(
        "--session",
        default="railmux",
        help="managed remote tmux session name (default: railmux)",
    )
    parser.add_argument(
        "--width",
        type=int,
        required=True,
        help="local terminal width in columns (40-1000)",
    )
    parser.add_argument(
        "--height",
        type=int,
        required=True,
        help="local terminal height in rows (12-500)",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=20.0,
        help="maximum coalesced display update rate, 1-60 (default: 20)",
    )
    parser.add_argument(
        "--replace-existing-client",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--existing-session-only",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    if not 40 <= args.width <= 1000:
        parser.error("--width must be between 40 and 1000")
    if not 12 <= args.height <= 500:
        parser.error("--height must be between 12 and 500")
    if not 1.0 <= args.fps <= 60.0:
        parser.error("--fps must be between 1 and 60")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if any(value in {"-h", "--help"} for value in effective_argv):
        # Help is ordinary CLI output, not a transport handshake. In
        # particular, do not print REMOTE_HELLO_PREFIX before argparse.
        parse_args(effective_argv)
        return 0
    config: Config | None = None
    config_error: ConfigError | None = None
    try:
        config = load_config()
    except ConfigError as exc:
        config_error = exc
    tmux_available: bool | None = None
    if config is not None:
        locale_valid, _locale_detail = check_utf8_locale(config.locale)
        if not locale_valid:
            config_error = ConfigError("configured locale is unavailable or not UTF-8")
            config = None
    if config is not None:
        if config.tmux_binary != "tmux":
            tmux_available = check_executable("tmux", config.tmux_binary).valid
        if tmux_available is not False:
            activate_runtime_environment(config)
        if tmux_available is None:
            tmux_available = shutil.which("tmux") is not None
    ready = _fast_dependency_ready()
    tmux_configured = bool(config is not None and config.tmux_binary != "tmux")
    if config_error is None and not tmux_configured:
        _emit_remote_hello(ready)
    else:
        _emit_remote_hello(
            ready,
            config_status="invalid" if config_error is not None else "valid",
            tmux_configured=tmux_configured,
            tmux_available=tmux_available,
        )
    args = parse_args(argv)
    # Compatibility probes intentionally stop after the hello. Do not emit
    # remote argparse/dependency diagnostics while the local client is asking
    # whether to upgrade; the local side owns that user-facing decision.
    client_version = _await_client_start()
    if not client_version:
        return 2
    if args.protocol != PROTOCOL_VERSION:
        print(
            "fast display server: incompatible client protocol",
            file=sys.stderr,
        )
        return 2
    if config_error is not None:
        print(
            "remote display: Railmux configuration is invalid; run "
            "'railmux config' on the remote host to repair or reset it",
            file=sys.stderr,
        )
        return 2
    if tmux_available is False:
        print(
            "remote display: the configured tmux executable is unavailable; "
            "run 'railmux config' on the remote host to correct or reset it",
            file=sys.stderr,
        )
        return 2
    if not ready:
        print(
            "remote display: pyte is unavailable; install 'railmux[ssh]'",
            file=sys.stderr,
        )
        return 2
    try:
        tmux_server.socket_label()
        return serve(
            args.session,
            args.width,
            args.height,
            args.fps,
            client_version=client_version,
            replace_existing_client=args.replace_existing_client,
            existing_session_only=args.existing_session_only,
        )
    except DisplayServerBusy as exc:
        _emit_attach_status(REMOTE_ATTACH_BUSY)
        print(f"fast display server: {exc}", file=sys.stderr)
        return 2
    except (DisplayServerError, tmux_server.TmuxServerError) as exc:
        print(f"fast display server: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
