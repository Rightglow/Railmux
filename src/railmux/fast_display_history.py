"""Local, pane-scoped history state for Railmux-managed displays.

The state machine is transport-agnostic: SSH supplies snapshots through its
wire protocol, while the native-Windows display proxy supplies the same
snapshots from a local asynchronous tmux capture worker. Neither path lets
history pacing flow-control the provider process.
"""

from __future__ import annotations

import os
import re
import threading
import time
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import cached_property

from railmux.setting_contracts import (
    HISTORY_DEFAULT_LINES,
    HISTORY_MAX_LINES,
    HISTORY_MIN_LINES,
)
from railmux.fast_display_input import (
    SgrMouseEvent,
    SelectionSource,
    _display_units,
    _display_width,
    _plain_display_row,
    _row_text,
    page_key_direction,
)
from railmux.fast_display_protocol import (
    HistoryBatch,
    HistorySnapshot,
    encode_history_prefetch,
    encode_history_request,
)

_SGR_STYLE_RE = re.compile(rb"\x1b\[[0-9;]*m")
_HISTORY_ROW_CONTROL_RE = re.compile(
    rb"\x1b\[[0-9;]*m|\x1b\]8;[^\x1b\x07]*(?:\x1b\\|\x07)"
)
_HISTORY_SCROLL_BASE_LINES = 1
_HISTORY_PREFETCH_LINES = 300
_HISTORY_INITIAL_LINES = 2000
_HISTORY_PAGE_LINES = 2000
_HISTORY_LOAD_AHEAD_LINES = 120
_HISTORY_PREFETCH_TIMEOUT = 6.0
_HISTORY_SWITCH_TIMEOUT = 0.4
_HISTORY_DEEP_TIMEOUT = 10.0
_HISTORY_CONTENT_PANES = 8
_TIMELINE_MIN_UNIQUE_VOTES = 3
_TIMELINE_MIN_CONTIGUOUS_ROWS = 4


@dataclass(frozen=True)
class HistoryCaptureJob:
    """One transport-neutral request for an authoritative history source."""

    kind: str
    session_id: str
    request: tuple[int, ...]
    claude_history_policy: str | None = None


class HistoryCaptureWorker:
    """Run bounded read-only capture away from an interactive display loop.

    The callbacks keep tmux/provider discovery out of this leaf module. SSH and
    native Windows use the same queue, coalescing, wakeup, and shutdown rules;
    only their result delivery adapter differs.
    """

    _CAPACITY = 4

    def __init__(
        self,
        pyte: object,
        *,
        capture_snapshot: Callable[..., HistorySnapshot],
        capture_batch: Callable[..., HistoryBatch],
    ) -> None:
        self._pyte = pyte
        self._capture_snapshot = capture_snapshot
        self._capture_batch = capture_batch
        self._condition = threading.Condition()
        self._jobs: deque[HistoryCaptureJob] = deque()
        self._results: deque[HistorySnapshot | HistoryBatch] = deque()
        self._in_flight = 0
        self._closed = False
        self.read_fd, self._write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        os.set_blocking(self._write_fd, False)
        self._thread = threading.Thread(
            target=self._run,
            name="railmux-history",
            daemon=True,
        )
        self._thread.start()

    def submit(self, job: HistoryCaptureJob) -> bool:
        if job.kind not in {"snapshot", "batch"}:
            raise ValueError("invalid history capture job")
        with self._condition:
            if self._closed:
                return False
            if job.kind == "batch":
                # Only the newest not-yet-started routing snapshot is useful.
                self._jobs = deque(item for item in self._jobs if item.kind != "batch")
            if len(self._jobs) + self._in_flight + len(self._results) >= self._CAPACITY:
                return False
            self._jobs.append(job)
            self._condition.notify()
            return True

    def drain(self) -> tuple[HistorySnapshot | HistoryBatch, ...]:
        while True:
            try:
                if not os.read(self.read_fd, 4096):
                    break
            except BlockingIOError:
                break
            except OSError:
                break
        with self._condition:
            results = tuple(self._results)
            self._results.clear()
        return results

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._jobs.clear()
            self._condition.notify()
        self._thread.join(timeout=2.0)
        for fd in (self.read_fd, self._write_fd):
            try:
                os.close(fd)
            except OSError:
                pass

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._jobs and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                job = self._jobs.popleft()
                self._in_flight += 1
            try:
                if job.kind == "snapshot":
                    result: HistorySnapshot | HistoryBatch = self._capture_snapshot(
                        job.session_id,
                        *job.request,
                        pyte=self._pyte,
                        claude_history_policy=job.claude_history_policy,
                        use_topology_cache=True,
                    )
                else:
                    request_id, max_lines = job.request
                    result = self._capture_batch(
                        self._pyte,
                        job.session_id,
                        request_id,
                        max_lines,
                        claude_history_policy=job.claude_history_policy,
                        # A routing batch can complete a session switch.
                        use_topology_cache=False,
                    )
            except Exception:
                if job.kind == "snapshot":
                    result = HistorySnapshot(job.request[0], None)
                else:
                    result = HistoryBatch(job.request[0], ())
            with self._condition:
                self._in_flight -= 1
                if self._closed:
                    return
                self._results.append(result)
            try:
                os.write(self._write_fd, b"\0")
            except (BlockingIOError, OSError):
                pass


@dataclass(frozen=True)
class HistoryAction:
    protocol_frame: bytes = b""
    forwarded_input: bytes = b""
    render_history: bool = False
    restore_live: bool = False
    refresh_routes: bool = False
    info_message: str | None = None
    claude_history_prompt: bytes = b""


@dataclass(frozen=True)
class HistoryMetrics:
    prefetch_requests: int = 0
    deep_requests: int = 0
    timeouts: int = 0
    anchor_rejects: int = 0


@dataclass
class PeriodicPrefetchGate:
    """Skip periodic captures until a newer screen update can stale the cache."""

    screen_generation: int = 0
    pending_request_id: int | None = None
    pending_generation: int | None = None
    accepted_generation: int | None = None

    def screen_updated(self) -> None:
        self.screen_generation += 1

    def should_request(self) -> bool:
        return self.accepted_generation != self.screen_generation

    def sent(self, request_id: int | None) -> None:
        if request_id is None:
            return
        self.pending_request_id = request_id
        self.pending_generation = self.screen_generation

    def accepted(self, request_id: int, expected_request_id: int | None) -> None:
        if request_id == expected_request_id and request_id == self.pending_request_id:
            self.accepted_generation = self.pending_generation
            self.pending_request_id = None
            self.pending_generation = None

    def reset(self) -> None:
        self.screen_generation = 0
        self.pending_request_id = None
        self.pending_generation = None
        self.accepted_generation = None


_CODEX_PROMPT_MARKER = "›".encode()
_CODEX_SIDE_CONTROLS = re.compile(r" × +\+ +›")


def _history_text(row: bytes) -> str:
    text = _HISTORY_ROW_CONTROL_RE.sub(b"", row).decode("utf-8", errors="replace")
    return "".join(char for char in text if char.isprintable())


_DIVIDER = "│".encode()
_DIVIDER_OR_CONTROL = re.compile(_HISTORY_ROW_CONTROL_RE.pattern + b"|" + _DIVIDER)


def codex_dividers(row: bytes) -> dict[int, int]:
    """Map displayed tmux divider columns to byte offsets outside OSC/SGR."""
    positions = {}
    column = start = 0
    for match in _DIVIDER_OR_CONTROL.finditer(row):
        chunk = row[start:match.start()]
        column += len(chunk) if chunk.isascii() else sum(
            map(_display_width, chunk.decode("utf-8", "replace"))
        )
        if match[0] == _DIVIDER:
            positions[column] = match.start()
            column += 1
        start = match.end()
    return positions


def codex_divider_offset(row: bytes, positions: dict[int, int], target: int) -> int | None:
    """Never trim actual content to accommodate a shifted divider."""
    matches = [(col, offset) for col, offset in positions.items() if abs(col - target) <= 1]
    if len(matches) != 1:
        return None
    col, offset = matches[0]
    if col > target and row[offset - 1:offset] != b" ":
        return None
    return offset


def _restore_erased_divider(row: bytes, target: int, width: int) -> bytes | None:
    """A main-column write can erase the divider displaced by a prior frame."""
    start = column = 0
    for control in _HISTORY_ROW_CONTROL_RE.finditer(row):
        for char in row[start:control.start()].decode("utf-8", "replace"):
            if column == target:
                if char == " ":
                    return row[:start] + _DIVIDER + row[start + 1:]
                # A side prompt starts immediately after the separator. If it
                # shifted with the old divider, preserve the prompt itself.
                if char == "›" and sum(map(_display_width, _history_text(row))) < width:
                    return row[:start] + _DIVIDER + row[start:]
                return None
            column += _display_width(char)
            if column > target:
                return None
            start += len(char.encode())
        start = control.end()
    # Serialized screen rows end in SGR reset and omit trailing blanks.
    if start == len(row) and column <= target:
        return row + b" " * (target - column) + _DIVIDER
    return None


def align_codex_dividers(
    rows: Sequence[bytes], routes: Sequence[HistorySnapshot], width: int,
) -> dict[int, bytes]:
    """Correct one-cell drift only at a verified, still-visible right panel."""
    aligned = {}
    for pane in routes:
        divider = pane.x + pane.width
        if (not pane.native_right_width or divider + pane.native_right_width != width
                or pane.y + pane.height > len(rows)):
            continue
        header = rows[pane.y]
        if (divider not in codex_dividers(header)
                or divider not in codex_dividers(rows[pane.y + pane.height - 1])
                or not _CODEX_SIDE_CONTROLS.search(_history_text(header).rstrip())):
            continue
        for index in range(pane.y + 1, pane.y + pane.height):
            row = rows[index]
            positions = codex_dividers(row)
            if divider in positions:
                continue
            if divider - 1 not in positions and divider + 1 not in positions:
                restored = _restore_erased_divider(row, divider, width)
                if restored is not None:
                    aligned[index] = restored
                continue
            offset = codex_divider_offset(row, positions, divider)
            if offset is not None:
                if divider - 1 in positions:
                    aligned[index] = row[:offset] + b" " + row[offset:]
                else:
                    aligned[index] = row[:offset - 1] + row[offset:]
    return aligned


_COMMAND_CENTER = re.compile(r"(?:Command Center  |Agent command center  Group:)")


def _codex_above_bottom(route: HistorySnapshot) -> bool:
    """Recognize native scrollback beneath a Local Codex viewport."""
    if route.codex_prompt_context is None:
        return False
    # The centered control sits directly above the full composer rule.
    # Ignore quoted text in history, including rows outside the live pane.
    live = route.lines[-route.height:]
    label = "↓ Back to bottom · esc"
    for index, raw in enumerate(live[:-1]):
        if b"Back to bottom" not in raw:
            continue
        row = _history_text(raw).rstrip()
        if (row.lstrip() == label
                and abs(2 * len(row) - len(label) - route.width) <= 2
                and _history_text(live[index + 1]).rstrip() == "─" * route.width):
            return True
    return False


def codex_command_center_visible(rows: Sequence[bytes], x: int = 0) -> bool:
    """Recognize docked and narrow Codex thread pickers at a pane origin."""
    if len(rows) < 3 or b"enter" not in rows[0]:
        return False
    header = _history_text(rows[0])
    if not any(
        sum(map(_display_width, header[:match.start()])) == x + 2
        and header[:match.start()].endswith("  ")
        for match in _COMMAND_CENTER.finditer(header)
    ):
        return False
    rule = _history_text(rows[2])
    if any(
        sum(map(_display_width, rule[:match.start()])) == x + 2
        for match in re.finditer("─{10,}", rule)
    ):
        return True
    dividers = codex_dividers(rows[0]).keys() & codex_dividers(rows[1]).keys()
    return any(x < col < x + 56 for col in dividers & codex_dividers(rows[2]).keys())


def codex_side_chat_visible(rows: Sequence[bytes], width: int) -> bool:
    """Recognize Codex's side-chat tab controls, independent of tab titles."""
    if not rows:
        return False
    # Closing a chat with a draft replaces the strip with a confirmation.
    # Its first row is empty on the side containing the dialog.
    if b"+" not in rows[0] or "×".encode() not in rows[0]:
        return (
            len(rows) >= 6
            and any(b"Cancel" in row and b"Close" in row for row in rows[2:-2])
            and not _history_text(rows[0]).rpartition("│")[2].strip()
            and any(
                b"confirm" in row and "←/→ choose" in _history_text(row)
                for row in rows[4:]
            )
        )
    header = _history_text(rows[0]).rstrip()
    if not any(match.end() == len(header) for match in _CODEX_SIDE_CONTROLS.finditer(header)):
        return False
    # Codex leaves two cells after the collapse button. Reject quoted examples
    # in the transcript that do not reach the right edge.
    if not width - 3 <= sum(map(_display_width, header)) <= width:
        return False
    if len(rows) > 1 and "│" in header:
        body = codex_dividers(rows[1])
        if any(x + delta in body for x in codex_dividers(rows[0]) for delta in (-1, 0, 1)):
            return True
    # A full-width file or diff has a reader footer instead of a composer.
    if not header.startswith((" ", "‹")):
        return False
    return any(
        _history_text(row).rstrip() == "─" * width for row in rows[1:]
    ) or any(
        _history_text(row).strip().startswith("esc close") for row in rows[-3:]
    )


def _codex_prompt(rows: Sequence[bytes], index: int) -> tuple[int, str] | None:
    if _CODEX_PROMPT_MARKER not in rows[index]:
        return None
    text = _history_text(rows[index])
    if not text.startswith("› ") or not text[2:].strip():
        return None
    label = " ".join(text[2:514].split())
    end = index + 1
    while end < len(rows):
        continuation = _history_text(rows[end])
        # The transcript indents even blank lines within a user message.
        # The unindented blank before the next block still ends the prompt.
        if not continuation.startswith("  "):
            break
        if len(label) < 512 and continuation.strip():
            label = f"{label} {' '.join(continuation[:512].split())}"[:512]
        end += 1
    return end, label


def codex_prompt_before(rows: Sequence[bytes], start: int, fallback: str = "") -> str:
    """Find turn context that fell outside a bounded capture."""
    for index in range(min(start, len(rows)) - 1, -1, -1):
        prompt = _codex_prompt(rows, index)
        if prompt is not None:
            end, label = prompt
            return label if end <= start else ""
    return fallback


def render_codex_prompt(label: str, width: int) -> bytes:
    text = "".join(char for char in label if char.isprintable())
    remaining = width - 3  # two cells for the marker and one for the right edge
    parts: list[str] = []
    for char in _display_units(text):
        cells = _display_width(char)
        if cells > remaining:
            while remaining < 1 and parts:
                remaining += _display_width(parts.pop())
            parts.append("…")
            remaining -= 1
            break
        parts.append(char)
        remaining -= cells
    pad = " " * max(0, remaining + 1)
    return (
        "\033[1;2;48;5;238m› \033[0;48;5;238m" + "".join(parts) + pad + "\033[0m"
    ).encode()


@dataclass
class _HistoryViewport:
    """One immutable pane snapshot plus its local offset from the bottom."""

    snapshot: HistorySnapshot
    offset: int
    loaded_limit: int
    exhausted: bool = False
    top_notified: bool = False

    @cached_property
    def prompts(self) -> tuple[list[int], list[tuple[int, str]]]:
        # The live viewport may contain the Codex composer or a native pinned
        # prompt. Only the scrolled transcript can supply a turn boundary.
        rows = self.snapshot.lines[:-self.snapshot.height]
        starts = []
        prompts = []
        for index in range(len(rows)):
            prompt = _codex_prompt(rows, index)
            if prompt is not None:
                starts.append(index)
                prompts.append(prompt)
        return starts, prompts

    def prompt_header(self, start: int) -> bytes:
        snapshot = self.snapshot
        if (snapshot.codex_prompt_context is None or snapshot.height < 4
                or snapshot.width < 16):
            return b""
        starts, prompts = self.prompts
        index = bisect_right(starts, start) - 1
        if index >= 0:
            end, label = prompts[index]
            if start < end:
                return b""
        else:
            label = snapshot.codex_prompt_context
        return render_codex_prompt(label, snapshot.width) if label else b""


@dataclass(frozen=True)
class _PendingHistory:
    epoch: int
    pane_id: str
    target_lines: int
    requested_at: float
    # A first wheel-up waits for one cumulative snapshot before freezing the
    # viewport. This avoids exposing a short hot suffix whose later deep page
    # may not share a stable anchor while the provider is actively repainting.
    initial_offset: int | None = None


class LocalHistoryView:
    """Keep bounded history content separate from visible pointer routes."""

    def __init__(
        self,
        history_limit: int = HISTORY_DEFAULT_LINES,
        *,
        wheel_lines: int = _HISTORY_SCROLL_BASE_LINES,
    ) -> None:
        if not HISTORY_MIN_LINES <= history_limit <= HISTORY_MAX_LINES:
            raise ValueError("invalid local history limit")
        if not 1 <= wheel_lines <= 100:
            raise ValueError("invalid local history wheel distance")
        self.history_limit = history_limit
        self.wheel_lines = wheel_lines
        self.viewports: dict[str, _HistoryViewport] = {}
        self._saved_viewports: dict[str, _HistoryViewport] = {}
        self._deep_pending: dict[int, _PendingHistory] = {}
        self.prefetch_pending_id: int | None = None
        self.prefetch_pending_epoch: int | None = None
        self.prefetch_started = 0.0
        self.visible_routes: tuple[HistorySnapshot, ...] = ()
        self._side_chat_headers: tuple[tuple[int, int], ...] = ()
        self._layout_pending: set[str] = set()
        self._sidebar_hidden: bool | None = None
        self._sidebar_changed = False
        self._routes_ready = False
        self.switch_deadline: float | None = None
        self._switch_origin: frozenset[tuple[str, int]] | None = frozenset()
        self._screen_rows: Sequence[bytes] = ()
        self._switch_screen_updated = False
        self.content_cache: dict[str, HistorySnapshot] = {}
        self._unverified_after_reconnect: set[str] = set()
        self.route_epoch = 1
        self._local_pointer_capture = False
        self._forwarded_pointer_capture = False
        self._suppress_forwarded_drag = False
        self._next_request_id = 1
        self._prefetch_requests = 0
        self._deep_requests = 0
        self._timeouts = 0
        self._anchor_rejects = 0

    @property
    def active(self) -> bool:
        return bool(self.viewports)

    @property
    def pending(self) -> bool:
        return bool(self._deep_pending)

    @property
    def metrics(self) -> HistoryMetrics:
        return HistoryMetrics(
            prefetch_requests=self._prefetch_requests,
            deep_requests=self._deep_requests,
            timeouts=self._timeouts,
            anchor_rejects=self._anchor_rejects,
        )

    def _allocate_request_id(self) -> int:
        request_id = self._next_request_id
        self._next_request_id = (request_id + 1) & 0xFFFFFFFF
        if self._next_request_id == 0:
            self._next_request_id = 1
        return request_id

    def reconcile_layout(self, rows: Sequence[bytes]) -> set[int]:
        """Retire a stale overlay before painting the first changed frame.

        The live screen can arrive before the independent history capture.
        Only a fresh routing batch may enable Local again.
        """
        # Keep only the current screen reference. Compare text on entry to
        # Local history, never on each streaming frame or while frozen.
        self._screen_rows = rows
        # F9 and the clickable status control both travel via the controller.
        # A prefetch issued at input time can still describe the old sidebar.
        for raw in rows[-1:] + rows[:1]:
            if b"\xc2\xab" not in raw and b"\xc2\xbb" not in raw:
                continue
            bar = _history_text(raw)
            if not bar.startswith((" « · ", " » · ")):
                continue
            hidden = bar[1] == "»"
            old, self._sidebar_hidden = self._sidebar_hidden, hidden
            if old is not None and hidden != old and self.switch_deadline is None:
                self._sidebar_changed = True
                return set(range(len(rows))) if self.invalidate_routes() else set()
            break
        repaint: set[int] = set()
        for route in self.visible_routes:
            pane_id = route.pane_id
            if (not pane_id or route.codex_prompt_context is None
                    or pane_id in self._layout_pending or route.y >= len(rows)):
                continue
            raw = rows[route.y]
            if (not route.native_right_width and b"Command Center" not in raw
                    and b"command center" not in raw and b"+" not in raw):
                continue
            header = _history_text(raw)
            end = route.x + route.width + route.native_right_width
            center = codex_command_center_visible(rows[route.y:route.y + 3], route.x)
            tabs = any(
                end - 3 <= sum(map(_display_width, header[:match.end()])) <= end
                for match in _CODEX_SIDE_CONTROLS.finditer(header)
            )
            if not center and tabs == bool(route.native_right_width) and (
                not tabs or route.x + route.width in codex_dividers(raw)
            ):
                continue
            self._layout_pending.add(pane_id)
            if self.cancel_pane(pane_id):
                repaint.update(range(route.y, min(len(rows), route.y + route.height)))
        return repaint

    def side_chat_layout_changed(self, rows: Sequence[bytes]) -> bool:
        """Expedite capture on tab-strip transitions, never on streamed text.

        Display rows can span several panes. This hint only schedules work.
        The helper validates the actual layout against an isolated pane.
        """
        if self._sidebar_changed:
            self._sidebar_changed = False
            return True
        if not self.visible_routes:
            return False
        positions = []
        for y in sorted({route.y for route in self.visible_routes}):
            if not 0 <= y < len(rows):
                continue
            if b"Command Center" in rows[y] or b"command center" in rows[y]:
                header = _history_text(rows[y])
                for match in _COMMAND_CENTER.finditer(header):
                    positions.append((y, -2 - sum(map(_display_width, header[:match.start()]))))
            if b"+" not in rows[y] or "×".encode() not in rows[y]:
                continue
            header = _history_text(rows[y])
            for match in _CODEX_SIDE_CONTROLS.finditer(header):
                divider = header.rfind("│", 0, match.start())
                positions.append((y, sum(map(_display_width, header[:divider])) if divider >= 0 else -1))
        headers = tuple(positions)
        changed = headers != self._side_chat_headers
        self._side_chat_headers = headers
        return changed

    def begin_prefetch(self, now: float, *, force: bool = False) -> bytes:
        if self.switch_deadline is not None and not self._switch_screen_updated:
            return b""
        if (
            not force
            and self.prefetch_pending_id is not None
            and now - self.prefetch_started < _HISTORY_PREFETCH_TIMEOUT
        ):
            return b""
        if (
            self.prefetch_pending_id is not None
            and now - self.prefetch_started >= _HISTORY_PREFETCH_TIMEOUT
        ):
            self._timeouts += 1
        request_id = self._allocate_request_id()
        self.prefetch_pending_id = request_id
        self.prefetch_pending_epoch = self.route_epoch
        self.prefetch_started = now
        self._switch_screen_updated = False
        self._prefetch_requests += 1
        return encode_history_prefetch(request_id, _HISTORY_PREFETCH_LINES)

    def accept_prefetch(self, batch: HistoryBatch) -> HistoryAction:
        if (
            batch.request_id != self.prefetch_pending_id
            or self.prefetch_pending_epoch != self.route_epoch
        ):
            return HistoryAction()
        self.prefetch_pending_id = None
        self.prefetch_pending_epoch = None
        self.prefetch_started = 0.0
        switching = self.switch_deadline is not None
        if switching:
            destinations = self._route_identities(batch.snapshots)
            # A status/sidebar redraw can precede the actual window switch.
            # A missing old route alone does not establish a destination.
            if self._switch_origin is not None and not destinations.difference(self._switch_origin):
                return HistoryAction()
            self._end_switch()
        # Replacement is atomic: hidden/removed panes immediately stop being
        # pointer targets, while their bounded text may remain reusable.
        self._layout_pending.clear()
        self.visible_routes = batch.snapshots
        self._routes_ready = True
        for snapshot in batch.snapshots:
            if snapshot.pane_id is not None:
                self._remember_content(snapshot)
        routes = {
            route.pane_id: route
            for route in self.visible_routes
            if route.pane_id is not None
        }
        restore_live = switching
        render_history = False
        for pane_id, viewport in tuple(self.viewports.items()):
            route = routes.get(pane_id)
            if route is None:
                self._stash_viewport(pane_id, viewport)
                self._drop_active_pane(pane_id)
                restore_live = True
            elif (
                not self._same_geometry(viewport.snapshot, route)
                or not self._history_source_matches(viewport.snapshot, route)
            ):
                self.cancel_pane(pane_id)
                restore_live = True
        for pane_id, route in routes.items():
            if pane_id in self.viewports or pane_id not in self._saved_viewports:
                continue
            saved = self._saved_viewports.pop(pane_id)
            restored = self._restore_saved_viewport(saved, route)
            if restored is not None:
                self.viewports[pane_id] = restored
                render_history = True
        return HistoryAction(
            render_history=render_history,
            restore_live=restore_live,
        )

    @staticmethod
    def _history_source_matches(
        left: HistorySnapshot,
        right: HistorySnapshot,
    ) -> bool:
        """Do not combine different providers or terminal generations."""
        return (
            left.transcript_backed == right.transcript_backed
            and left.history_choice_required == right.history_choice_required
            and left.generation == right.generation
            and (left.codex_prompt_context is None) == (right.codex_prompt_context is None)
        )

    @staticmethod
    def _timeline_delta(
        previous: tuple[bytes, ...],
        incoming: tuple[bytes, ...],
        *,
        live_height: int,
    ) -> int | None:
        """Locate incoming[0] in previous's coordinate space."""
        previous_positions: dict[bytes, list[int]] = {}
        incoming_positions: dict[bytes, list[int]] = {}
        for index, line in enumerate(previous):
            key = _SGR_STYLE_RE.sub(b"", line)
            if key.strip():
                previous_positions.setdefault(key, []).append(index)
        for index, line in enumerate(incoming):
            key = _SGR_STYLE_RE.sub(b"", line)
            if key in previous_positions:
                incoming_positions.setdefault(key, []).append(index)
        votes: dict[int, int] = {}
        for key, positions in incoming_positions.items():
            old_positions = previous_positions[key]
            if len(old_positions) == 1 and len(positions) == 1:
                old_index = old_positions[0]
                incoming_index = positions[0]
                if (
                    live_height > 0
                    and old_index >= len(previous) - live_height
                    and incoming_index >= len(incoming) - live_height
                ):
                    # Full-screen agents keep prompt/status rows fixed at the
                    # bottom, or move them within the live viewport as a long
                    # input expands and contracts, while arbitrarily much
                    # output enters scrollback. A row found inside both live
                    # viewports therefore does not prove timeline overlap.
                    # Voting with it could manufacture a seam between old and
                    # new content. A previous live row that later moved into
                    # incoming scrollback remains valid evidence.
                    continue
                delta = old_index - incoming_index
                votes[delta] = votes.get(delta, 0) + 1
        if not votes:
            return None
        best_votes = max(votes.values())
        best = [delta for delta, count in votes.items() if count == best_votes]
        if best_votes < _TIMELINE_MIN_UNIQUE_VOTES or len(best) != 1:
            return None
        delta = best[0]

        # Two unrelated captures can each contain a handful of individually
        # unique headings (especially after a long structured paste). Votes
        # alone then manufacture a plausible delta and permanently splice the
        # old prefix onto the new timeline. A real rolling capture retains a
        # contiguous run in scrollback; require that structural evidence too.
        # Live viewport rows are excluded because full-screen agents repaint
        # them in place and can repeat the same prompt/footer at unrelated
        # points in time.
        previous_history_end = max(0, len(previous) - live_height)
        incoming_history_end = max(0, len(incoming) - live_height)
        contiguous = 0
        longest = 0
        for incoming_index in range(len(incoming)):
            previous_index = incoming_index + delta
            if not 0 <= previous_index < len(previous):
                contiguous = 0
                continue
            if (
                previous_index >= previous_history_end
                and incoming_index >= incoming_history_end
            ):
                contiguous = 0
                continue
            previous_line = _SGR_STYLE_RE.sub(b"", previous[previous_index])
            incoming_line = _SGR_STYLE_RE.sub(b"", incoming[incoming_index])
            if previous_line == incoming_line:
                contiguous += 1
                longest = max(longest, contiguous)
            else:
                contiguous = 0
        if longest < _TIMELINE_MIN_CONTIGUOUS_ROWS:
            return None
        return delta

    @staticmethod
    def _line_is_blank(line: bytes) -> bool:
        return not _SGR_STYLE_RE.sub(b"", line).strip()

    @staticmethod
    def _has_timeline(snapshot: HistorySnapshot) -> bool:
        return (
            snapshot.timeline_end > snapshot.timeline_start
            and snapshot.timeline_end - snapshot.timeline_start == len(snapshot.lines)
        )

    @classmethod
    def _timeline_overlaps(
        cls,
        left: HistorySnapshot,
        right: HistorySnapshot,
    ) -> bool:
        return (
            cls._has_timeline(left)
            and cls._has_timeline(right)
            and right.timeline_end >= left.timeline_start
            and right.timeline_start <= left.timeline_end
        )

    def _merge_content(
        self,
        previous: HistorySnapshot,
        incoming: HistorySnapshot,
    ) -> HistorySnapshot:
        """Retain already-fetched history when a later hot capture shrinks."""
        if not self._same_geometry(
            previous, incoming
        ) or not self._history_source_matches(previous, incoming):
            return incoming
        coordinated = self._has_timeline(previous) and self._has_timeline(incoming)
        if coordinated:
            # A smaller end means the server timeline was rewound or replaced.
            # A gap means rows were omitted. Neither case is safe to splice.
            delta = (
                incoming.timeline_start - previous.timeline_start
                if (
                    incoming.timeline_end >= previous.timeline_end
                    and self._timeline_overlaps(previous, incoming)
                )
                else None
            )
        else:
            delta = self._timeline_delta(
                previous.lines,
                incoming.lines,
                live_height=incoming.height,
            )
        prompt_context = incoming.codex_prompt_context
        if delta is None:
            # Never splice two captures whose timelines cannot be aligned.
            # Retaining old history and replacing only the live viewport
            # looked conservative, but it silently omitted every row produced
            # between those two pieces. Keep the newest internally contiguous
            # capture instead. An already-frozen viewport owns its immutable
            # snapshot and therefore remains undisturbed by cache replacement.
            lines = incoming.lines
        else:
            start = min(0, delta)
            incoming_end = delta + len(incoming.lines)
            end = max(len(previous.lines), incoming_end)
            if not coordinated and 0 <= incoming_end < len(previous.lines):
                # Every server capture ends at the pane's current live bottom.
                # When an uncoordinated newer capture anchors earlier than the
                # previous tail (for example after a Devin /revert or closing a
                # temporary full-screen view), everything past incoming_end is
                # obsolete and must not be resurrected below the live viewport.
                end = incoming_end
            merged = [b""] * (end - start)
            old_start = -start
            old_count = min(len(previous.lines), end)
            merged[old_start : old_start + old_count] = previous.lines[:old_count]
            new_start = delta - start
            # Prefer the fresher capture for the overlapping live viewport.
            merged[new_start : new_start + len(incoming.lines)] = incoming.lines
            lines = tuple(merged)
            if delta > 0:
                prompt_context = previous.codex_prompt_context
        if len(lines) > self.history_limit:
            if prompt_context is not None:
                prompt_context = codex_prompt_before(
                    lines, len(lines) - self.history_limit, prompt_context)
            lines = lines[-self.history_limit :]
        if coordinated and delta is not None:
            timeline_end = max(previous.timeline_end, incoming.timeline_end)
            timeline_start = timeline_end - len(lines)
        else:
            timeline_start = incoming.timeline_start
            timeline_end = incoming.timeline_end
        return replace(
            incoming,
            lines=tuple(lines),
            timeline_start=timeline_start,
            timeline_end=timeline_end,
            codex_prompt_context=prompt_context,
        )

    def _remember_content(
        self,
        snapshot: HistorySnapshot,
    ) -> HistorySnapshot:
        assert snapshot.pane_id is not None
        previous = self.content_cache.get(snapshot.pane_id)
        if previous is None:
            stored = snapshot
        elif snapshot.pane_id in self._unverified_after_reconnect:
            # A reconnect can reach a restarted tmux server whose pane IDs
            # happen to match the old server. Retain cached history only when
            # the first fresh capture has a trustworthy timeline anchor.
            anchored = (
                self._same_geometry(previous, snapshot)
                and self._history_source_matches(previous, snapshot)
                and (
                    self._timeline_overlaps(previous, snapshot)
                    or (
                        not self._has_timeline(previous)
                        and not self._has_timeline(snapshot)
                        and self._timeline_delta(
                            previous.lines,
                            snapshot.lines,
                            live_height=snapshot.height,
                        )
                        is not None
                    )
                )
            )
            stored = self._merge_content(previous, snapshot) if anchored else snapshot
            self._unverified_after_reconnect.discard(snapshot.pane_id)
        else:
            stored = self._merge_content(previous, snapshot)
        # Reinsert an existing pane to keep insertion order as recency order.
        self.content_cache.pop(snapshot.pane_id, None)
        self.content_cache[snapshot.pane_id] = stored
        while len(self.content_cache) > _HISTORY_CONTENT_PANES:
            del self.content_cache[next(iter(self.content_cache))]
        return stored

    def _replace_content(self, snapshot: HistorySnapshot) -> HistorySnapshot:
        """Install one verified contiguous capture without timeline merging."""
        assert snapshot.pane_id is not None
        self.content_cache.pop(snapshot.pane_id, None)
        self.content_cache[snapshot.pane_id] = snapshot
        while len(self.content_cache) > _HISTORY_CONTENT_PANES:
            del self.content_cache[next(iter(self.content_cache))]
        return snapshot

    def _stash_viewport(self, pane_id: str, viewport: _HistoryViewport) -> None:
        if viewport.offset <= 0:
            self._saved_viewports.pop(pane_id, None)
            return
        self._saved_viewports.pop(pane_id, None)
        self._saved_viewports[pane_id] = viewport
        while len(self._saved_viewports) > _HISTORY_CONTENT_PANES:
            del self._saved_viewports[next(iter(self._saved_viewports))]

    def _restore_saved_viewport(
        self,
        saved: _HistoryViewport,
        route: HistorySnapshot,
    ) -> _HistoryViewport | None:
        assert route.pane_id is not None
        if (
            not self._same_geometry(saved.snapshot, route)
            or not self._history_source_matches(saved.snapshot, route)
        ):
            return None
        stored = self.content_cache.get(route.pane_id, route)
        if len(saved.snapshot.lines) > len(stored.lines):
            merged = self._merge_content(saved.snapshot, stored)
            if self._same_geometry(merged, route):
                stored = merged
                self.content_cache[route.pane_id] = stored
        max_offset = max(0, len(stored.lines) - stored.height)
        if max_offset <= 0:
            return None
        anchored = self._coordinate_aligned_offset(stored, saved)
        if anchored is not None:
            offset = anchored
        elif not self._has_timeline(saved.snapshot) or not self._has_timeline(stored):
            aligned = self._aligned_offset(stored, self._visible_lines(saved))
            if aligned is None:
                return None
            offset = aligned
        else:
            return None
        if offset <= 0:
            return None
        offset = min(offset, max_offset)
        return _HistoryViewport(
            snapshot=stored,
            offset=offset,
            loaded_limit=max(saved.loaded_limit, len(stored.lines)),
            exhausted=saved.exhausted and not stored.more_available,
        )

    def _drop_active_pane(self, pane_id: str) -> bool:
        was_active = self.viewports.pop(pane_id, None) is not None
        self._deep_pending = {
            request_id: pending
            for request_id, pending in self._deep_pending.items()
            if pending.pane_id != pane_id
        }
        return was_active

    def _clear_active_viewports(self) -> bool:
        was_active = self.active
        self.viewports.clear()
        self._deep_pending.clear()
        self._local_pointer_capture = False
        self._forwarded_pointer_capture = False
        self._suppress_forwarded_drag = False
        return was_active

    def invalidate_routes(self) -> bool:
        """Drop pointer authority while remembering per-pane scroll positions."""
        was_switching = self.switch_deadline is not None
        self._end_switch()
        for pane_id, viewport in self.viewports.items():
            self._stash_viewport(pane_id, viewport)
        was_active = self._clear_active_viewports()
        self.route_epoch = (self.route_epoch + 1) & 0xFFFFFFFF
        if self.route_epoch == 0:
            self.route_epoch = 1
        self.visible_routes = ()
        self._layout_pending.clear()
        self._routes_ready = False
        self.prefetch_pending_id = None
        self.prefetch_pending_epoch = None
        self.prefetch_started = 0.0
        return was_active or was_switching

    def _end_switch(self) -> None:
        self.switch_deadline = None
        self._switch_origin = frozenset()
        self._switch_screen_updated = False

    def switch_screen_updated(self) -> None:
        if self.switch_deadline is not None:
            self._switch_screen_updated = True

    @property
    def switch_needs_capture(self) -> bool:
        return self._switch_screen_updated and self.prefetch_pending_id is None

    def expire_switch(self, now: float) -> HistoryAction:
        if self.switch_deadline is None or now < self.switch_deadline:
            return HistoryAction()
        self._end_switch()
        return HistoryAction(restore_live=True, refresh_routes=True)

    @staticmethod
    def _route_identities(routes: tuple[HistorySnapshot, ...]) -> frozenset[tuple[str, int]]:
        return frozenset(
            (route.pane_id, route.route_generation)
            for route in routes if route.pane_id is not None
        )

    def invalidate_for_key(self) -> bool:
        """Revalidate sidebar input without flashing the underlying live pane."""
        deadline = self.switch_deadline
        hold = self.active or deadline is not None or (
            self._routes_ready and not self.visible_routes and bool(self._saved_viewports)
        )
        restore = self.invalidate_routes()
        if hold:
            # A key can leave the same agent visible or open an empty modal
            # route. Both are valid answers, unlike a pending pane switch.
            self._switch_origin = None
            self.switch_deadline = deadline or time.monotonic() + _HISTORY_SWITCH_TIMEOUT
            self._switch_screen_updated = True
        return restore

    def _invalidate_for_click(self, event: SgrMouseEvent, now: float | None) -> bool:
        deadline = self.switch_deadline
        routes_known = self._routes_ready or deadline is not None
        origin = (
            self._switch_origin
            if deadline is not None
            else self._route_identities(self.visible_routes)
        )
        restore = self.invalidate_routes()
        if event.button & 3 == 0 and routes_known and self._saved_viewports:
            self._switch_origin = origin
            if deadline is None:
                started = time.monotonic() if now is None else now
                deadline = started + _HISTORY_SWITCH_TIMEOUT
            self.switch_deadline = deadline
        return restore

    def mark_reconnected(self) -> bool:
        """Preserve bounded text but distrust it until fresh routes re-anchor."""
        was_active = self.invalidate_routes()
        self._screen_rows = ()
        self._saved_viewports.clear()
        self._unverified_after_reconnect = set(self.content_cache)
        return was_active

    def clear_cache(self) -> None:
        self.invalidate_routes()
        self._screen_rows = ()
        self._saved_viewports.clear()
        self.content_cache.clear()
        self._unverified_after_reconnect.clear()

    def route_at(self, event: SgrMouseEvent) -> HistorySnapshot | None:
        return self._route_at_position(event.x - 1, event.y - 1)

    def _route_at(self, event: SgrMouseEvent) -> HistorySnapshot | None:
        return self.route_at(event)

    @staticmethod
    def _contains_position(
        snapshot: HistorySnapshot,
        x: int,
        y: int,
    ) -> bool:
        return (
            snapshot.x <= x < snapshot.x + snapshot.width
            and snapshot.y <= y < snapshot.y + snapshot.height
        )

    def _route_at_position(self, x: int, y: int) -> HistorySnapshot | None:
        for route in self.visible_routes:
            if self._contains_position(route, x, y):
                return route
            if (route.native_right_width and route.y <= y < route.y + route.height
                    and route.x + route.width <= x < route.x + route.width + route.native_right_width):
                return route
        return None

    def _near_agent_route(self, event: SgrMouseEvent) -> bool:
        """Recognize the one-cell tmux border around known agent panes."""
        x, y = event.x - 1, event.y - 1
        return any(
            (
                snapshot.x - 1 <= x <= snapshot.x + snapshot.width + snapshot.native_right_width
                and snapshot.y - 1 <= y <= snapshot.y + snapshot.height
            )
            for snapshot in self.visible_routes
        )

    def pane_id_at_position(self, x: int, y: int) -> str | None:
        route = self._route_at_position(x, y)
        return None if route is None else route.pane_id

    def pane_is_frozen(self, pane_id: str | None) -> bool:
        """Whether one routed pane currently owns a local history viewport."""
        return pane_id is not None and pane_id in self.viewports

    def selection_source(
        self,
        event: SgrMouseEvent,
        live_rows: tuple[bytes, ...],
        *,
        focused_pane_id: str | None = None,
    ) -> SelectionSource | None:
        """Freeze the visible pane rows under one prospective local drag."""
        route = self._route_at(event)
        if route is None or route.pane_id is None:
            return None
        semantic_open = route.pane_id == focused_pane_id
        if event.x > route.x + route.width:
            # The native panel is live even when the conversation is frozen.
            # Give selection a separate clip rectangle, excluding the divider.
            native = route.native_panel()
            if native is None or event.x <= native.x:
                return None
            return SelectionSource(native, live_rows[route.y:route.y + route.height],
                                   native.x, semantic_open)
        viewport = self.viewports.get(route.pane_id)
        if viewport is not None:
            return SelectionSource(
                route,
                self._display_lines(viewport, for_selection=True),
                0,
                semantic_open,
            )
        start = route.y
        return SelectionSource(
            route,
            live_rows[start : start + route.height],
            route.x,
            semantic_open,
        )

    @staticmethod
    def _same_geometry(left: HistorySnapshot, right: HistorySnapshot) -> bool:
        return (
            left.pane_id == right.pane_id
            and left.x == right.x
            and left.y == right.y
            and left.width == right.width
            and left.native_right_width == right.native_right_width
            and left.height == right.height
        )

    def _codex_body_changed(self, snapshot: HistorySnapshot) -> bool:
        """A streaming reply can outrun the latest periodic capture."""
        if (not snapshot.transcript_backed or snapshot.codex_prompt_context is None
                or len(self._screen_rows) < snapshot.y + snapshot.height
                or len(snapshot.lines) < snapshot.height):
            return False
        # The capture ends at the live bottom even when a pinned header was
        # removed at the top. Compare only main-column output above the
        # composer, excluding the changing footer, draft and adjacent panes.
        end = snapshot.x + snapshot.width
        rule = "─" * snapshot.width
        rules = 0
        above_prompt = False
        for index in range(snapshot.height - 1, -1, -1):
            row = self._screen_rows[snapshot.y + index]
            cells, _ = _plain_display_row(row, end)
            text = _row_text(cells[snapshot.x:]).rstrip()
            if text == rule:
                rules += 1
                continue
            # Some Codex layouts use a background fill instead of rules.
            if not above_prompt and text.startswith("›"):
                above_prompt = True
                continue
            if not (above_prompt or rules >= 2) or not text.strip():
                continue
            if index < 2 and (text.startswith("› ") or text.strip() == "‹"):
                continue
            position = len(snapshot.lines) - snapshot.height + index
            body = "".join(text.split())
            if body == "".join(_history_text(snapshot.lines[position]).split()):
                continue
            # At the seam a wrapped link can span adjacent projected rows.
            if index < 4:
                nearby = snapshot.lines[max(0, position - 3):position + 3]
                if body in "".join("".join(map(_history_text, nearby)).split()):
                    continue
            return True
        return False

    def _start_history(
        self,
        route: HistorySnapshot,
        event: SgrMouseEvent,
        now: float | None,
        *,
        initial_offset: int = _HISTORY_SCROLL_BASE_LINES,
    ) -> HistoryAction:
        assert route.pane_id is not None
        cached = self.content_cache.get(route.pane_id, route)
        if not self._same_geometry(cached, route):
            cached = route
        loaded_limit = min(len(cached.lines), self.history_limit)
        target_lines = min(self.history_limit, _HISTORY_INITIAL_LINES)
        short = cached.more_available and loaded_limit < min(target_lines, _HISTORY_PREFETCH_LINES)
        if short or self._codex_body_changed(cached):
            self.cancel_pane(route.pane_id)
            request_id = self._allocate_request_id()
            self._deep_pending[request_id] = _PendingHistory(
                self.route_epoch,
                route.pane_id,
                target_lines,
                time.monotonic() if now is None else now,
                max(1, initial_offset),
            )
            self._deep_requests += 1
            # Keep the live pane intact until a single cumulative response
            # arrives. A short or stale suffix can hide newly streamed rows.
            return HistoryAction(
                protocol_frame=encode_history_request(
                    request_id, event.x, event.y, target_lines
                )
            )
        maximum = max(0, len(cached.lines) - cached.height)
        if maximum == 0:
            if cached.transcript_backed:
                # Claude may not have written its first transcript record yet.
                # This is a normal transient state, not a Railmux status event:
                # keep the live frame intact and swallow the wheel tick instead
                # of painting a local full-width pseudo status bar.
                return HistoryAction()
            return HistoryAction(
                forwarded_input=event.raw if cached.mouse_forwardable else b""
            )
        self.cancel_pane(route.pane_id)
        viewport = _HistoryViewport(
            cached,
            min(maximum, max(1, initial_offset)),
            loaded_limit,
            exhausted=(
                not cached.more_available and loaded_limit >= _HISTORY_INITIAL_LINES
            ),
        )
        self.viewports[route.pane_id] = viewport
        # A complete 300-row routing capture is already one coherent history
        # source. Paint it synchronously, then fetch a cumulative page only as
        # the viewport approaches its top. This removes an SSH round trip from
        # the first wheel tick without reintroducing a hot/deep splice.
        return HistoryAction(
            protocol_frame=self._extend_history(
                viewport,
                now=now,
                request_position=(event.x, event.y),
            ),
            render_history=True,
        )

    def _extend_history(
        self,
        viewport: _HistoryViewport,
        *,
        now: float | None = None,
        request_position: tuple[int, int] | None = None,
    ) -> bytes:
        """Request the next cumulative page when a viewport nears its top."""
        snapshot = viewport.snapshot
        assert snapshot.pane_id is not None
        requested_at = time.monotonic() if now is None else now
        expired = sum(
            pending.pane_id == snapshot.pane_id
            and requested_at - pending.requested_at >= _HISTORY_DEEP_TIMEOUT
            for pending in self._deep_pending.values()
        )
        self._timeouts += expired
        self._deep_pending = {
            request_id: pending
            for request_id, pending in self._deep_pending.items()
            if (
                pending.pane_id != snapshot.pane_id
                or requested_at - pending.requested_at < _HISTORY_DEEP_TIMEOUT
            )
        }
        if (
            viewport.exhausted
            or viewport.loaded_limit >= self.history_limit
            or any(
                pending.pane_id == snapshot.pane_id
                for pending in self._deep_pending.values()
            )
        ):
            return b""
        maximum = max(0, len(snapshot.lines) - snapshot.height)
        if maximum - viewport.offset > _HISTORY_LOAD_AHEAD_LINES:
            return b""
        target_lines = min(
            self.history_limit,
            _HISTORY_INITIAL_LINES
            if viewport.loaded_limit < _HISTORY_INITIAL_LINES
            else viewport.loaded_limit + _HISTORY_PAGE_LINES,
        )
        request_id = self._allocate_request_id()
        self._deep_pending[request_id] = _PendingHistory(
            self.route_epoch,
            snapshot.pane_id,
            target_lines,
            requested_at,
        )
        self._deep_requests += 1
        request_x, request_y = request_position or (
            snapshot.x + 1,
            snapshot.y + 1,
        )
        return encode_history_request(
            request_id,
            request_x,
            request_y,
            target_lines,
        )

    def _scroll_route(
        self,
        route: HistorySnapshot,
        event: SgrMouseEvent,
        direction: int,
        distance: int,
        *,
        now: float | None = None,
    ) -> HistoryAction:
        assert route.pane_id is not None
        if direction > 0 and route.history_choice_required:
            return HistoryAction(claude_history_prompt=event.raw)
        viewport = self.viewports.get(route.pane_id)
        initial_request = next(
            (
                (request_id, pending)
                for request_id, pending in self._deep_pending.items()
                if pending.pane_id == route.pane_id
                and pending.initial_offset is not None
            ),
            None,
        )
        if initial_request is not None:
            request_id, pending = initial_request
            requested_at = time.monotonic() if now is None else now
            if requested_at - pending.requested_at >= _HISTORY_DEEP_TIMEOUT:
                self._deep_pending.pop(request_id, None)
                self._timeouts += 1
                if direction < 0:
                    return HistoryAction()
                assert pending.initial_offset is not None
                distance = min(
                    self.history_limit,
                    pending.initial_offset + max(1, distance),
                )
                initial_request = None
        if viewport is None and initial_request is not None:
            if direction < 0:
                # The live pane never left the screen, so reversing direction
                # simply cancels the pending entry. A late response is ignored.
                self.cancel_pane(route.pane_id)
                return HistoryAction()
            request_id, pending = initial_request
            assert pending.initial_offset is not None
            self._deep_pending[request_id] = replace(
                pending,
                initial_offset=min(
                    self.history_limit,
                    pending.initial_offset + max(1, distance),
                ),
            )
            return HistoryAction()
        if viewport is not None:
            maximum = max(0, len(viewport.snapshot.lines) - viewport.snapshot.height)
            viewport.offset = max(
                0,
                min(
                    maximum,
                    viewport.offset + direction * max(1, distance),
                ),
            )
            if direction < 0:
                viewport.top_notified = False
            if viewport.offset == 0:
                self.cancel_pane(route.pane_id)
                return HistoryAction(restore_live=True)
            protocol_frame = (
                self._extend_history(viewport, now=now) if direction > 0 else b""
            )
            info_message = None
            at_loaded_top = viewport.offset == maximum
            cannot_extend = (
                viewport.exhausted or viewport.loaded_limit >= self.history_limit
            )
            if (
                direction > 0
                and at_loaded_top
                and cannot_extend
                and not viewport.top_notified
            ):
                viewport.top_notified = True
                info_message = (
                    f"History top · {self.history_limit:,}-line local limit"
                    if viewport.loaded_limit >= self.history_limit
                    else (
                        "History top · complete read-only session transcript loaded"
                        if viewport.snapshot.transcript_backed
                        else "History top · complete session history loaded"
                    )
                    if viewport.exhausted
                    else None
                )
            return HistoryAction(
                protocol_frame=protocol_frame,
                render_history=True,
                info_message=info_message,
            )
        # Once a pointer is known to be over an agent pane, the local history
        # layer owns vertical wheel input. The sole fallback is a pane that
        # explicitly enabled mouse reporting: if tmux has no local history,
        # a generic application (for example less) must receive the wheel.
        # A transcript-backed Claude pane remains locally owned even while its
        # first transcript snapshot is unavailable.
        # Non-mouse-aware panes stay isolated from tmux copy-mode.
        if direction < 0:
            if route.transcript_backed:
                # Local has already returned to the live screen. Codex can
                # itself be above the newest output after resume or resize.
                if ((route.mouse_forwardable or page_key_direction(event.raw) < 0)
                        and _codex_above_bottom(route)):
                    return HistoryAction(forwarded_input=event.raw)
                return HistoryAction()
            return HistoryAction(
                forwarded_input=event.raw if route.mouse_forwardable else b""
            )
        return self._start_history(
            route,
            event,
            now,
            initial_offset=distance,
        )

    def wheel(
        self,
        event: SgrMouseEvent,
        *,
        now: float | None = None,
    ) -> HistoryAction:
        direction = event.wheel_direction
        if direction == 0:
            return HistoryAction(forwarded_input=event.raw)
        route = self._route_at(event)
        if route is None:
            # Stock tmux WheelUpPane enters copy-mode. Until the current
            # prefetch establishes exact pane geometry, or on the one-cell
            # border around a known agent, dropping a wheel tick is safer than
            # leaking it to tmux and freezing both dual-agent panes through
            # selection isolation. A valid empty route set still forwards
            # modal/sidebar scrolling normally.
            if not self._routes_ready:
                return HistoryAction(refresh_routes=True)
            if self._near_agent_route(event):
                return HistoryAction()
            return HistoryAction(forwarded_input=event.raw)
        if route.pane_id in self._layout_pending:
            return HistoryAction(refresh_routes=True)
        if event.x > route.x + route.width:
            return HistoryAction(forwarded_input=event.raw if route.mouse_forwardable else b"")
        return self._scroll_route(
            route,
            event,
            direction,
            self.wheel_lines,
            now=now,
        )

    def page(
        self,
        data: bytes,
        x: int,
        y: int,
        *,
        now: float | None = None,
    ) -> HistoryAction:
        """Page locally when the keyboard cursor is inside a known agent pane."""
        direction = page_key_direction(data)
        route = self._route_at_position(x, y)
        if (direction == 0 or route is None or x >= route.x + route.width
                or route.pane_id in self._layout_pending):
            return HistoryAction(forwarded_input=data)
        # A terminal can disable mouse reporting without disabling Page keys.
        if (not route.mouse_forwardable and not route.transcript_backed
                and len(route.lines) == route.height
                and (codex_command_center_visible(route.lines)
                     or codex_side_chat_visible(route.lines, route.width))):
            return HistoryAction(forwarded_input=data)
        event = SgrMouseEvent(
            data,
            64 if direction > 0 else 65,
            x + 1,
            y + 1,
            True,
        )
        return self._scroll_route(
            route,
            event,
            direction,
            max(1, route.height - 1),
            now=now,
        )

    def pointer_event(
        self,
        event: SgrMouseEvent,
        focused_pane_id: str | None = None,
        status_row: int | None = None,
        now: float | None = None,
    ) -> HistoryAction:
        if status_row is not None and event.y == status_row:
            # The tmux status line is navigation chrome, never agent history.
            # Forward it even if a prior local selection capture missed its
            # release or a stale pane route briefly overlaps the bottom row.
            # A press can switch compact pages, so invalidate route geometry
            # immediately; the next prefetch repopulates the new visible pane.
            changes_page = (
                event.pressed and not event.button & 32 and not event.button & 64
            )
            restore_live = self._invalidate_for_click(event, now) if changes_page else False
            return HistoryAction(
                forwarded_input=event.raw,
                restore_live=restore_live,
                refresh_routes=changes_page,
            )
        if self._forwarded_pointer_capture:
            if not event.pressed:
                self._forwarded_pointer_capture = False
                self._suppress_forwarded_drag = False
            elif self._suppress_forwarded_drag and event.wheel_direction:
                # Keep agent wheel input local even while a click capture is
                # active. If the pointer has moved to the sidebar, wheel()
                # finds no agent route and preserves normal forwarding.
                return self.wheel(event, now=now)
            elif self._suppress_forwarded_drag and event.button & 32:
                # A press that began over an agent is forwarded so tmux can
                # focus that pane. Do not forward its motion reports: tmux's
                # stock MouseDrag1Pane binding would otherwise enter copy-mode
                # implicitly. Explicit Ctrl-B [ remains opaque keyboard input.
                return HistoryAction()
            return HistoryAction(forwarded_input=event.raw)
        if self._local_pointer_capture:
            if not event.pressed:
                self._local_pointer_capture = False
            return HistoryAction()
        if event.wheel_direction:
            return self.wheel(event, now=now)
        frozen = next(
            (
                viewport.snapshot
                for viewport in self.viewports.values()
                if self._contains_position(viewport.snapshot, event.x - 1, event.y - 1)
            ),
            None,
        )
        if frozen is not None:
            if event.pressed and not event.button & 32:
                if frozen.pane_id != focused_pane_id:
                    self._forwarded_pointer_capture = True
                    self._suppress_forwarded_drag = True
                    return HistoryAction(
                        forwarded_input=event.raw,
                        refresh_routes=True,
                    )
                self._local_pointer_capture = True
            return HistoryAction()
        if event.pressed and not event.button & 32:
            if self._route_at(event) is not None:
                self._forwarded_pointer_capture = True
                self._suppress_forwarded_drag = True
                return HistoryAction(
                    forwarded_input=event.raw,
                    refresh_routes=True,
                )
            restore_live = self._invalidate_for_click(event, now)
            self._forwarded_pointer_capture = True
            self._suppress_forwarded_drag = False
            return HistoryAction(
                forwarded_input=event.raw,
                restore_live=restore_live,
                refresh_routes=True,
            )
        return HistoryAction()

    def accept(self, snapshot: HistorySnapshot) -> HistoryAction:
        pending = self._deep_pending.pop(snapshot.request_id, None)
        if pending is None:
            return HistoryAction()
        if pending.epoch != self.route_epoch or snapshot.pane_id != pending.pane_id:
            return HistoryAction()
        route = next(
            (
                route
                for route in self.visible_routes
                if route.pane_id == snapshot.pane_id
            ),
            None,
        )
        if (
            route is None
            or not self._same_geometry(route, snapshot)
            or not self._history_source_matches(route, snapshot)
        ):
            return HistoryAction()
        viewport = self.viewports.get(pending.pane_id)
        if viewport is None:
            if pending.initial_offset is None:
                self._remember_content(snapshot)
                return HistoryAction()
            maximum = max(0, len(snapshot.lines) - snapshot.height)
            if maximum == 0:
                self._remember_content(snapshot)
                return HistoryAction()
            stored = self._replace_content(snapshot)
            maximum = max(0, len(stored.lines) - stored.height)
            viewport = _HistoryViewport(
                stored,
                min(maximum, pending.initial_offset),
                min(self.history_limit, max(pending.target_lines, len(stored.lines))),
                exhausted=not snapshot.more_available,
            )
            self.viewports[pending.pane_id] = viewport
            return HistoryAction(
                protocol_frame=self._extend_history(viewport),
                render_history=True,
            )
        maximum = max(0, len(snapshot.lines) - snapshot.height)
        if maximum == 0:
            self._remember_content(snapshot)
            self.cancel_pane(pending.pane_id)
            return HistoryAction(restore_live=True)
        anchor = self._visible_lines(viewport)
        aligned_offset = self._coordinate_aligned_offset(snapshot, viewport)
        if aligned_offset is None:
            aligned_offset = self._aligned_offset(snapshot, anchor)
        if aligned_offset is None:
            # The live pane moved while the deep capture was in flight and no
            # unique exact visible anchor survived. Keep the immutable hot
            # snapshot instead of jumping to newer or unrelated text.
            self._anchor_rejects += 1
            return HistoryAction()
        # The response is one cumulative capture and its exact visible anchor
        # was just proved above. Replace the cached timeline as a whole instead
        # of merging it with the older hot generation; this keeps every row's
        # text and background styling from one server render.
        stored = self._replace_content(snapshot)
        stored_offset = self._coordinate_aligned_offset(stored, viewport)
        if stored_offset is None:
            stored_offset = self._aligned_offset(stored, anchor)
        if stored_offset is None:
            # The raw response was valid, so this can only be an ambiguous
            # cache merge. Preserve the user's frozen viewport and retry later.
            self._anchor_rejects += 1
            return HistoryAction()
        viewport.snapshot = stored
        viewport.__dict__.pop("prompts", None)
        viewport.offset = stored_offset
        viewport.loaded_limit = min(
            self.history_limit,
            max(pending.target_lines, len(stored.lines)),
        )
        viewport.exhausted = not snapshot.more_available
        return HistoryAction(
            protocol_frame=self._extend_history(viewport),
            render_history=True,
        )

    @staticmethod
    def _visible_lines(viewport: _HistoryViewport) -> tuple[bytes, ...]:
        snapshot = viewport.snapshot
        end = len(snapshot.lines) - viewport.offset
        start = max(0, end - snapshot.height)
        lines = snapshot.lines[start:end]
        if len(lines) < snapshot.height:
            lines = (b"",) * (snapshot.height - len(lines)) + lines
        return lines

    @staticmethod
    def _aligned_offset(
        snapshot: HistorySnapshot,
        anchor: tuple[bytes, ...],
    ) -> int | None:
        if not anchor or len(anchor) > len(snapshot.lines):
            return None
        # Prefer an exact whole-viewport match. This is both cheapest and
        # preserves the strongest ambiguity check when the live pane did not
        # change while the deeper capture was in flight.
        # KMP keeps this compatibility path linear even for long repeated
        # captures. Protocol-v17 coordinates normally bypass it, but bounded
        # transcript tails and older peers still require exact content proof.
        prefix = [0] * len(anchor)
        matched = 0
        for index in range(1, len(anchor)):
            while matched and anchor[index] != anchor[matched]:
                matched = prefix[matched - 1]
            if anchor[index] == anchor[matched]:
                matched += 1
                prefix[index] = matched

        matched_start: int | None = None
        matched = 0
        for index, line in enumerate(snapshot.lines):
            while matched and line != anchor[matched]:
                matched = prefix[matched - 1]
            if line == anchor[matched]:
                matched += 1
            if matched == len(anchor):
                start = index + 1 - len(anchor)
                if matched_start is not None:
                    return None
                matched_start = start
                matched = prefix[matched - 1]
        if matched_start is not None:
            return len(snapshot.lines) - (matched_start + len(anchor))

        # Agent status rows (for example a Codex spinner) can change between
        # the hot snapshot and a deep response. Requiring the
        # entire visible viewport to remain byte-identical then strands the
        # user at the hot-cache boundary. Align on a majority of stable,
        # non-blank lines instead, but only when each evidence line occurs
        # exactly once on both sides and all winning lines agree on one
        # position. Repeated output and unrelated captures remain rejected.
        anchor_positions: dict[bytes, list[int]] = {}
        snapshot_positions: dict[bytes, list[int]] = {}
        for index, line in enumerate(anchor):
            if _SGR_STYLE_RE.sub(b"", line).strip():
                anchor_positions.setdefault(line, []).append(index)
        for index, line in enumerate(snapshot.lines):
            if line in anchor_positions:
                snapshot_positions.setdefault(line, []).append(index)

        unique_anchor_lines = {
            line: positions[0]
            for line, positions in anchor_positions.items()
            if len(positions) == 1
        }
        votes: dict[int, int] = {}
        latest_start = len(snapshot.lines) - len(anchor)
        for line, anchor_index in unique_anchor_lines.items():
            positions = snapshot_positions.get(line, ())
            if len(positions) != 1:
                continue
            start = positions[0] - anchor_index
            if 0 <= start <= latest_start:
                votes[start] = votes.get(start, 0) + 1

        if not votes:
            return None
        required_votes = max(2, (len(unique_anchor_lines) + 1) // 2)
        best_votes = max(votes.values())
        best_starts = [start for start, count in votes.items() if count == best_votes]
        if best_votes < required_votes or len(best_starts) != 1:
            return None
        start = best_starts[0]
        return len(snapshot.lines) - (start + len(anchor))

    @classmethod
    def _coordinate_aligned_offset(
        cls,
        incoming: HistorySnapshot,
        viewport: _HistoryViewport,
    ) -> int | None:
        """Map a frozen viewport through v17 absolute timeline coordinates."""
        previous = viewport.snapshot
        if not cls._has_timeline(previous) or not cls._has_timeline(incoming):
            return None
        anchor_end = previous.timeline_end - viewport.offset
        anchor_start = anchor_end - previous.height
        if anchor_start < incoming.timeline_start or anchor_end > incoming.timeline_end:
            return None
        return incoming.timeline_end - anchor_end

    def _display_lines(
        self, viewport: _HistoryViewport, *, for_selection: bool = False,
    ) -> tuple[bytes, ...]:
        lines = self._visible_lines(viewport)
        snapshot = viewport.snapshot
        start = max(0, len(snapshot.lines) - viewport.offset - snapshot.height)
        header = viewport.prompt_header(start)
        if not header:
            return lines
        # Reserve the first row without adding it to scroll/anchor coordinates.
        # Selection shares the paint geometry and skips the duplicate text.
        return (b"" if for_selection else header,) + lines[:-1]

    def overlays(
        self,
    ) -> tuple[tuple[HistorySnapshot, tuple[bytes, ...]], ...]:
        return tuple(
            (viewport.snapshot, self._display_lines(viewport))
            for viewport in self.viewports.values()
        )

    def cancel_pane(self, pane_id: str) -> bool:
        self._saved_viewports.pop(pane_id, None)
        return self._drop_active_pane(pane_id)

    def cancel_for_input(self, x: int, y: int) -> bool:
        """Restore only the input pane, or all panes if routing is unknown."""
        route = self._route_at_position(x, y)
        if route is None or route.pane_id is None:
            return self.cancel()
        return self.cancel_pane(route.pane_id)

    def cancel(self) -> bool:
        for pane_id in tuple(self.viewports):
            self._saved_viewports.pop(pane_id, None)
        return self._clear_active_viewports()


def claim_batched_forwarded_wheel(
    event: SgrMouseEvent,
    handled_directions: set[int],
) -> bool:
    """Admit at most one forwarded wheel tick per direction in one read.

    Remote sidebar/modal owners need one bounded event rather than a stale
    backlog. Locally owned agent history must not use this helper: it retains
    the complete reported distance and coalesces only its terminal paint.
    """
    direction = event.wheel_direction
    if direction == 0:
        return True
    if direction in handled_directions:
        return False
    handled_directions.add(direction)
    return True


def input_may_change_routes(
    data: bytes,
    *,
    routes_visible: bool,
    cursor_in_agent: bool = True,
) -> bool:
    """Recognize bounded Railmux layout/modal keys without taxing agent typing."""
    if data in (b"\x1b[I", b"\x1b[O"):
        return False
    if b"\x02" in data:
        return True
    if b"\x1b[19~" in data or b"\x1b[20~" in data or data == b"?":
        return True
    if routes_visible and not cursor_in_agent:
        return True
    return not routes_visible and data in (b"\x1b", b"\r", b"\n")
