"""Terminal input decoding and pane-bounded local text selection.

This leaf module deliberately has no dependency on the SSH process lifecycle.
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from urllib.parse import urlsplit

from railmux.fast_display_protocol import (
    HistorySnapshot,
    MAX_CLIPBOARD_BYTES,
    TerminalMode,
)

_SGR_MOUSE_PREFIX = b"\x1b[<"
_SGR_STYLE_RE = re.compile(rb"\x1b\[[0-9;]*m")
_OSC8_LINK_RE = re.compile(
    rb"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)"
)
_PAGE_UP = b"\x1b[5~"
_PAGE_DOWN = b"\x1b[6~"
_BRACKETED_PASTE_BEGIN = b"\x1b[200~"
_BRACKETED_PASTE_END = b"\x1b[201~"
_CONTROL_PREFIX_GRACE = 0.25
_SLOW_CONTROL_PREFIXES = (_BRACKETED_PASTE_BEGIN,)


@dataclass(frozen=True)
class BracketedPasteInput:
    """One opaque fragment of a terminal-owned bracketed paste.

    Fragments retain their framing bytes.  The client may therefore forward a
    paste incrementally without interpreting an embedded mouse report, Page
    key, focus event, or Railmux emergency escape as local input.
    """

    raw: bytes


def bracketed_paste_for_pane(
    part: BracketedPasteInput,
    terminal_modes: TerminalMode | None,
) -> bytes:
    """Normalize one paste fragment for the authoritative remote pane mode.

    Railmux owns the outer terminal's bracketed-paste mode, so receiving the
    envelope does not imply that the active pane requested it. Modern tmux
    versions make that distinction themselves, but tmux 2.7 forwards marker
    keys even to an ordinary pane. Strip only the decoder-owned outer markers
    when the latest screen says bracketed paste is disabled. Unknown initial
    state fails open to tmux rather than risking loss of paste framing.
    """
    raw = part.raw
    if terminal_modes is None or terminal_modes & TerminalMode.BRACKETED_PASTE:
        return raw
    if raw.startswith(_BRACKETED_PASTE_BEGIN):
        raw = raw[len(_BRACKETED_PASTE_BEGIN) :]
    if raw.endswith(_BRACKETED_PASTE_END):
        raw = raw[: -len(_BRACKETED_PASTE_END)]
    return raw


@dataclass(frozen=True)
class SgrMouseEvent:
    raw: bytes
    button: int
    x: int
    y: int
    pressed: bool

    @property
    def wheel_direction(self) -> int:
        base_button = self.button & 3
        if not self.pressed or not self.button & 64 or base_button not in (0, 1):
            return 0
        return -1 if base_button == 1 else 1

    @property
    def is_hover_motion(self) -> bool:
        """Whether this is motion with no pressed mouse button."""
        return (
            self.pressed
            and bool(self.button & 32)
            and self.button & 3 == 3
            and not self.button & 64
        )

    def translated_y(self, offset: int) -> "SgrMouseEvent":
        """Translate a local projected row back into remote screen space."""
        if offset == 0:
            return self
        y = self.y + offset
        terminator = b"M" if self.pressed else b"m"
        raw = _SGR_MOUSE_PREFIX + f"{self.button};{self.x};{y}".encode() + terminator
        return replace(self, raw=raw, y=y)


def is_termux_environment(environ: Mapping[str, str] | None = None) -> bool:
    """Recognize an official Termux client without guessing from geometry."""
    values = os.environ if environ is None else environ
    if values.get("TERMUX_VERSION"):
        return True
    return values.get("PREFIX", "").rstrip("/") == "/data/data/com.termux/files/usr"


@dataclass(frozen=True)
class TouchKeyboardAction:
    """One local-only mouse-tracking transition for a Termux prompt tap."""

    handled: bool = False
    suspend_mouse: bool = False
    show_hint: bool = False


class TermuxTouchKeyboard:
    """Temporarily yield one focused agent prompt to Termux's soft keyboard."""

    def __init__(
        self,
        *,
        enabled: bool,
        timeout: float = 10.0,
        input_row_radius: int = 1,
        close_reassert_delay: float = 0.15,
    ) -> None:
        self.enabled = enabled
        self.timeout = timeout
        self.input_row_radius = input_row_radius
        self.close_reassert_delay = close_reassert_delay
        self._active = False
        self._keyboard_projected = False
        self._close_reassert_pending = False
        self._post_close_reassert_at: float | None = None
        self._deadline: float | None = None
        self._release_button: int | None = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def keyboard_projected(self) -> bool:
        """Whether Termux has reported the shortened keyboard viewport."""
        return self._keyboard_projected or self._close_reassert_pending

    @property
    def owns_local_focus(self) -> bool:
        """Whether a Termux keyboard handoff still owns the focus transition."""
        return self._active or self.keyboard_projected

    def consumes_focus_out(self, data: bytes) -> bool:
        """Keep Android's input-View handoff local to the Termux client."""
        return self.enabled and self.owns_local_focus and data == b"\033[O"

    @staticmethod
    def _is_plain_left_press(event: SgrMouseEvent) -> bool:
        return event.pressed and event.button == 0 and event.wheel_direction == 0

    def pointer_event(
        self,
        event: SgrMouseEvent,
        *,
        clicked_pane_id: str | None,
        cursor_pane_id: str | None,
        cursor_y: int,
        pane_frozen: bool,
        navigation_row: int | None = None,
        now: float | None = None,
    ) -> TouchKeyboardAction:
        """Consume a prompt tap and its paired release when assistance applies."""
        if self._release_button is not None:
            if not event.pressed and event.button & 3 == self._release_button:
                self._release_button = None
                return TouchKeyboardAction(handled=True)
            # Termux normally emits only the paired release after the press.
            # Leave unrelated queued reports on their ordinary routing path.
            return TouchKeyboardAction()
        if (
            not self.enabled
            or self._active
            or self._close_reassert_pending
            or pane_frozen
            or clicked_pane_id is None
            or clicked_pane_id != cursor_pane_id
            or (navigation_row is not None and event.y == navigation_row)
            or abs((event.y - 1) - cursor_y) > self.input_row_radius
            or not self._is_plain_left_press(event)
        ):
            return TouchKeyboardAction()
        # DEC cursor visibility is presentation state, not prompt authority.
        # Providers may hide the hardware cursor while retaining its exact
        # input coordinates. The verified live-agent route, matching cursor
        # route, unfrozen viewport, and bounded row distance remain the
        # fail-closed authority for yielding one Termux tap.
        requested_at = time.monotonic() if now is None else now
        # A rapid reopen supersedes the delayed ownership reassertion queued by
        # the previous close; Termux must receive this new native prompt tap.
        self._post_close_reassert_at = None
        self._active = True
        self._keyboard_projected = False
        self._deadline = requested_at + self.timeout
        self._release_button = event.button & 3
        return TouchKeyboardAction(
            handled=True,
            suspend_mouse=True,
            show_hint=True,
        )

    def observe_projection(
        self,
        projected: bool,
        *,
        now: float | None = None,
    ) -> bool:
        """Track keyboard geometry and request mouse restore once it opens."""
        if not projected and self._close_reassert_pending:
            observed_at = time.monotonic() if now is None else now
            restored = self.cancel()
            if restored:
                self._post_close_reassert_at = observed_at + self.close_reassert_delay
            return restored
        if not self._active:
            return False
        if projected:
            first_projection = not self._keyboard_projected
            self._keyboard_projected = True
            # Disabling mouse tracking after the initiating press can prevent
            # its release report from reaching us. The keyboard projection is
            # definitive evidence that gesture has ended; do not consume the
            # release of the user's first restored Railmux click instead.
            self._release_button = None
            observed_at = time.monotonic() if now is None else now
            # The keyboard is already visible, so Termux no longer needs to
            # own terminal pointer input. Restore Railmux mouse reporting now
            # instead of depending on a later, exact close-resize event.
            # Retain a bounded active state only to recognize that close.
            self._deadline = observed_at + self.timeout
            return first_projection
        if self._keyboard_projected:
            observed_at = time.monotonic() if now is None else now
            restored = self.cancel()
            if restored:
                self._post_close_reassert_at = observed_at + self.close_reassert_delay
            return restored
        return False

    def post_close_reassert_due(self, now: float | None = None) -> bool:
        """Request one delayed DEC-mode reassert after Termux finishes closing."""
        if self._post_close_reassert_at is None:
            return False
        checked_at = time.monotonic() if now is None else now
        if checked_at < self._post_close_reassert_at:
            return False
        self._post_close_reassert_at = None
        return True

    def keyboard_input(self) -> bool:
        """Restore tracking after input when no keyboard resize was observable."""
        if self._active and not self._keyboard_projected:
            return self.cancel()
        return False

    def expire(self, now: float | None = None) -> bool:
        """Clear touch assistance if open/close geometry stops reporting."""
        if not self._active or self._deadline is None:
            return False
        checked_at = time.monotonic() if now is None else now
        return (
            self.cancel(
                preserve_close_reassert=self._keyboard_projected,
            )
            if checked_at >= self._deadline
            else False
        )

    def cancel(self, *, preserve_close_reassert: bool = False) -> bool:
        """Clear local touch state and report whether tracking must resume."""
        was_active = self._active or self._close_reassert_pending
        keep_close_reassert = preserve_close_reassert and (
            self._keyboard_projected or self._close_reassert_pending
        )
        self._active = False
        self._keyboard_projected = False
        self._close_reassert_pending = keep_close_reassert
        self._post_close_reassert_at = None
        self._deadline = None
        self._release_button = None
        return was_active


class TerminalInputDecoder:
    """Split controls while keeping bracketed-paste payload completely opaque."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._pending_since: float | None = None
        self._in_bracketed_paste = False

    def _finish(
        self,
        parts: list[bytes | SgrMouseEvent | BracketedPasteInput],
    ) -> list[bytes | SgrMouseEvent | BracketedPasteInput]:
        if self._buffer:
            if self._pending_since is None:
                self._pending_since = time.monotonic()
        else:
            self._pending_since = None
        return parts

    @staticmethod
    def _append_bytes(
        parts: list[bytes | SgrMouseEvent | BracketedPasteInput], data: bytes
    ) -> None:
        if not data:
            return
        if parts and isinstance(parts[-1], bytes):
            parts[-1] += data
        else:
            parts.append(data)

    @staticmethod
    def _partial_suffix(data: bytearray, prefixes: tuple[bytes, ...]) -> int:
        keep = 0
        for prefix in prefixes:
            for size in range(1, min(len(data), len(prefix) - 1) + 1):
                if data[-size:] == prefix[:size]:
                    keep = max(keep, size)
        return keep

    def feed(self, data: bytes) -> list[bytes | SgrMouseEvent | BracketedPasteInput]:
        self._buffer.extend(data)
        parts: list[bytes | SgrMouseEvent | BracketedPasteInput] = []
        while self._buffer:
            if self._in_bracketed_paste:
                end = self._buffer.find(_BRACKETED_PASTE_END)
                if end >= 0:
                    end += len(_BRACKETED_PASTE_END)
                    parts.append(BracketedPasteInput(bytes(self._buffer[:end])))
                    del self._buffer[:end]
                    self._in_bracketed_paste = False
                    continue
                keep = self._partial_suffix(self._buffer, (_BRACKETED_PASTE_END,))
                emit = len(self._buffer) - keep
                if emit:
                    parts.append(BracketedPasteInput(bytes(self._buffer[:emit])))
                    del self._buffer[:emit]
                return self._finish(parts)

            paste_marker = self._buffer.find(_BRACKETED_PASTE_BEGIN)
            mouse_marker = self._buffer.find(_SGR_MOUSE_PREFIX)
            markers = tuple(
                marker for marker in (paste_marker, mouse_marker) if marker >= 0
            )
            if not markers:
                keep = self._partial_suffix(
                    self._buffer,
                    (
                        _SGR_MOUSE_PREFIX,
                        _PAGE_UP,
                        _PAGE_DOWN,
                        _BRACKETED_PASTE_BEGIN,
                    ),
                )
                emit = len(self._buffer) - keep
                self._append_bytes(parts, bytes(self._buffer[:emit]))
                del self._buffer[:emit]
                return self._finish(parts)

            marker = min(markers)
            if marker:
                self._append_bytes(parts, bytes(self._buffer[:marker]))
                del self._buffer[:marker]
                paste_marker -= marker
                mouse_marker -= marker
            if paste_marker == 0:
                self._in_bracketed_paste = True
                continue
            end = next(
                (
                    index
                    for index, value in enumerate(
                        self._buffer[len(_SGR_MOUSE_PREFIX) :], len(_SGR_MOUSE_PREFIX)
                    )
                    if value in (ord("M"), ord("m"))
                ),
                None,
            )
            if end is None:
                if len(self._buffer) <= 64:
                    return self._finish(parts)
                self._append_bytes(parts, bytes((self._buffer[0],)))
                del self._buffer[0]
                continue
            raw = bytes(self._buffer[: end + 1])
            del self._buffer[: end + 1]
            fields = raw[len(_SGR_MOUSE_PREFIX) : -1].split(b";")
            try:
                if len(fields) != 3:
                    raise ValueError
                button, x, y = (int(field) for field in fields)
                if not 0 <= button <= 255 or not 1 <= x <= 1000 or not 1 <= y <= 500:
                    raise ValueError
            except ValueError:
                self._append_bytes(parts, raw)
                continue
            parts.append(SgrMouseEvent(raw, button, x, y, raw[-1:] == b"M"))
        return self._finish(parts)

    def next_timeout(self, maximum: float = 0.1, delay: float = 0.02) -> float:
        if self._pending_since is None:
            return maximum
        pending = bytes(self._buffer)
        effective_delay = (
            max(delay, _CONTROL_PREFIX_GRACE)
            if len(pending) >= 4
            and any(prefix.startswith(pending) for prefix in _SLOW_CONTROL_PREFIXES)
            else delay
        )
        remaining = effective_delay - (time.monotonic() - self._pending_since)
        return max(0.0, min(maximum, remaining))

    def flush_pending(self, delay: float = 0.02) -> list[bytes | BracketedPasteInput]:
        # A terminal can split one CSI marker across reads and scheduling
        # delays. Flushing a still-valid bracketed-paste prefix as ordinary
        # input permanently loses paste ownership: embedded newlines then look
        # like separate Enter keys to the remote agent. Complete ordinary ESC
        # input still expires below; only exact prefixes of controls owned by
        # this decoder remain pending.
        pending = bytes(self._buffer)
        elapsed = (
            0.0
            if self._pending_since is None
            else time.monotonic() - self._pending_since
        )
        slow_control_prefix = len(pending) >= 4 and any(
            prefix.startswith(pending) for prefix in _SLOW_CONTROL_PREFIXES
        )
        if (
            not self._buffer
            or self._pending_since is None
            or elapsed < delay
            or self._in_bracketed_paste
            or (slow_control_prefix and elapsed < _CONTROL_PREFIX_GRACE)
        ):
            return []
        data = bytes(self._buffer)
        self._buffer.clear()
        self._pending_since = None
        return [data]


@dataclass(frozen=True)
class SelectionSource:
    """One immutable visible agent-pane surface eligible for local selection."""

    route: HistorySnapshot
    rows: tuple[bytes, ...]
    row_x_offset: int
    semantic_open: bool = True


SelectionSegment = tuple[int, int, bytes]


@dataclass(frozen=True)
class ClickTarget:
    """One explicit URL or remote-path click resolved from visible text."""

    kind: str
    value: str
    pane_id: str
    line: int | None = None
    column: int | None = None
    highlight_row: int | None = None
    highlight_column: int | None = None
    highlight_text: bytes = b""
    highlight_segments: tuple[SelectionSegment, ...] = ()


@dataclass(frozen=True)
class SelectionAction:
    """Pure routing result for one local text-selection pointer event."""

    handled: bool = False
    replay_events: tuple[SgrMouseEvent, ...] = ()
    repaint: bool = False
    copy_data: bytes | None = None
    open_target: ClickTarget | None = None


def _display_units(text: str) -> Sequence[str]:
    """Keep emoji presentation selectors with their base across wraps."""
    if "\ufe0f" not in text:
        return text
    return re.findall(r".\ufe0f|.", text, re.DOTALL)


@lru_cache(maxsize=4096)
def _display_width(character: str) -> int:
    """Return one terminal-cell width without adding a base dependency."""
    if len(character) > 1:
        try:
            from wcwidth import wcswidth
        except ImportError:
            return 2
        return max(0, wcswidth(character))
    try:
        import pyte
    except ImportError:
        if unicodedata.combining(character) or character == "\u200d":
            return 0
        return 2 if unicodedata.east_asian_width(character) in ("F", "W") else 1
    return max(0, pyte.screens.wcwidth(character))


def _validated_osc8_url(value: bytes) -> str | None:
    if not value or len(value) > 8192:
        return None
    try:
        decoded = value.decode("utf-8")
        parsed = urlsplit(decoded)
        hostname = parsed.hostname
    except (UnicodeDecodeError, ValueError):
        return None
    if (
        parsed.scheme.lower() not in ("http", "https")
        or hostname is None
        or any(ord(character) < 0x20 or character == "\x7f" for character in decoded)
    ):
        return None
    return decoded


def _plain_display_row(
    line: bytes,
    width: int,
) -> tuple[tuple[str | None, ...], tuple[str | None, ...]]:
    """Decode one rendered row and retain bounded OSC 8 targets per cell."""
    cells: list[str | None] = [" "] * width
    hyperlinks: list[str | None] = [None] * width
    column = 0
    active_hyperlink: str | None = None

    def append_visible(data: bytes) -> None:
        nonlocal column
        plain = _SGR_STYLE_RE.sub(b"", data).decode("utf-8", errors="replace")
        for character in _display_units(plain):
            cell_width = _display_width(character)
            if cell_width == 0:
                previous = column - 1
                while previous >= 0 and cells[previous] is None:
                    previous -= 1
                if previous >= 0:
                    cells[previous] = (cells[previous] or "") + character
                continue
            if column >= width or column + cell_width > width:
                return
            cells[column] = character
            hyperlinks[column] = active_hyperlink
            for continuation in range(1, cell_width):
                cells[column + continuation] = None
                hyperlinks[column + continuation] = active_hyperlink
            column += cell_width

    offset = 0
    for match in _OSC8_LINK_RE.finditer(line):
        append_visible(line[offset : match.start()])
        active_hyperlink = _validated_osc8_url(match.group(1))
        offset = match.end()
    append_visible(line[offset:])
    return tuple(cells), tuple(hyperlinks)


# CJK and full-width punctuation never belongs to a URL or path; agents put
# it directly after one in Chinese prose (``见 notes/a.html，然后``).
_PROSE_PUNCTUATION = (
    "\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65"
)
_TOKEN_CHARACTERS = f"""[^\\s<>"'`{_PROSE_PUNCTUATION}]"""
_CLICK_TOKEN_RE = re.compile(f"{_TOKEN_CHARACTERS}+")
_PATH_LINE_COLUMN_RE = re.compile(r"^(.*):([1-9][0-9]*):([1-9][0-9]*)$")
_PATH_LINE_RE = re.compile(r"^(.*):([1-9][0-9]*)$")
_BARE_PATH_RE = re.compile(r"^[A-Za-z0-9_.@+~-]+\.[A-Za-z][A-Za-z0-9]{0,11}$")
_HIDDEN_PATH_RE = re.compile(r"^\.[A-Za-z0-9][A-Za-z0-9_.@+~-]*$")
_PATH_NAMES = frozenset({"Dockerfile", "Makefile", "README", "LICENSE", "CHANGELOG"})
_TOKEN_LEADING = "([{"
_TOKEN_TRAILING = ".,;!?)]}"
_URL_ASCII_CHARACTERS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    "-._~:/?#[]@!$&()*+,;=%"
)
_EMBEDDED_ABSOLUTE_PATH_RE = re.compile(r"(?:^|(?<=[^A-Za-z0-9_.@+~/-]))/")
_WINDOWS_ABSOLUTE_PATH_RE = re.compile(
    r"^(?:[A-Za-z]:[\\/]|\\\\[^\\/\s]+[\\/][^\\/\s]+(?:[\\/]|$))"
)
_EMBEDDED_WINDOWS_PATH_RE = re.compile(
    r"(?:^|(?<=[^A-Za-z0-9_.@+~\\/-]))"
    r"(?:[A-Za-z]:[\\/]|\\\\[^\\/\s]+[\\/][^\\/\s]+(?:[\\/]|$))"
)
_TOOL_COMMAND_START_RE = re.compile(r"^\s*[•●]\s+Ran\s+")
_TOOL_COMMAND_CONTINUATION_RE = re.compile(r"^\s*│\s?")


def _clicked_character_index(
    cells: tuple[str | None, ...],
    column: int,
) -> tuple[str, int] | None:
    """Return display text plus the character index owning one terminal cell."""
    if not 0 <= column < len(cells):
        return None
    owner = column
    while owner > 0 and cells[owner] is None:
        owner -= 1
    if cells[owner] is None:
        return None
    parts: list[str] = []
    character_count = 0
    clicked_index: int | None = None
    for cell_column, value in enumerate(cells):
        if value is None:
            continue
        if cell_column == owner:
            clicked_index = character_count
        parts.append(value)
        character_count += len(value)
    if clicked_index is None:
        return None
    return "".join(parts), clicked_index


def _trim_click_token(
    token: str,
    start: int,
    end: int,
) -> tuple[str, int, int]:
    while token and token[0] in _TOKEN_LEADING:
        token = token[1:]
        start += 1
    while token and token[-1] in _TOKEN_TRAILING:
        token = token[:-1]
        end -= 1
    return token, start, end


def _bounded_url_token(token: str) -> str:
    """Stop a visible URL before adjacent Unicode prose and trim punctuation."""
    candidate = _url_prefix(token)
    while candidate and candidate[-1] in _TOKEN_TRAILING:
        candidate = candidate[:-1]
    return candidate


def _url_prefix(token: str) -> str:
    """Return a URL fragment up to the first character a URL cannot hold."""
    end = next(
        (
            index
            for index, character in enumerate(token)
            if character not in _URL_ASCII_CHARACTERS
        ),
        len(token),
    )
    return token[:end]


def _path_parts(token: str) -> tuple[str, int | None, int | None] | None:
    path = token
    line = None
    column = None
    location = _PATH_LINE_COLUMN_RE.fullmatch(path)
    if location is not None:
        path = location.group(1)
        line = min(int(location.group(2)), 2_147_483_647)
        column = min(int(location.group(3)), 2_147_483_647)
    else:
        location = _PATH_LINE_RE.fullmatch(path)
        if location is not None:
            path = location.group(1)
            line = min(int(location.group(2)), 2_147_483_647)
    if not path or len(path.encode("utf-8")) > 4096 or "\x00" in path or "://" in path:
        return None
    name = re.split(r"[\\/]", path)[-1]
    path_like = (
        path == "~"
        or path.startswith(("/", "./", "../", "~/"))
        or _WINDOWS_ABSOLUTE_PATH_RE.match(path) is not None
        or "/" in path
        or "\\" in path
        or name in _PATH_NAMES
        or any(name.startswith(f"{prefix}.") for prefix in _PATH_NAMES)
        or _BARE_PATH_RE.fullmatch(name) is not None
        or _HIDDEN_PATH_RE.fullmatch(name) is not None
    )
    return (path, line, column) if path_like else None


def click_target_at(
    cells: tuple[str | None, ...],
    column: int,
    *,
    pane_id: str,
) -> ClickTarget | None:
    """Recognize a bounded HTTP(S) URL or Unix path under one display cell."""
    clicked = _clicked_character_index(cells, column)
    if clicked is None:
        return None
    text, character_index = clicked
    for match in _CLICK_TOKEN_RE.finditer(text):
        token, start, end = _trim_click_token(
            match.group(0), match.start(), match.end()
        )
        if not start <= character_index < end:
            continue
        lower = token.lower()
        url_offsets = tuple(
            offset
            for prefix in ("http://", "https://")
            if (offset := lower.find(prefix)) >= 0
        )
        if url_offsets:
            offset = min(url_offsets)
            candidate = _bounded_url_token(token[offset:])
            candidate_start = start + offset
            candidate_end = candidate_start + len(candidate)
            if not candidate_start <= character_index < candidate_end:
                return None
            parsed = urlsplit(candidate)
            if (
                parsed.scheme.lower() in ("http", "https")
                and parsed.hostname is not None
                and len(candidate.encode("utf-8")) <= 8192
            ):
                start_cell = sum(
                    _display_width(character) for character in text[:candidate_start]
                )
                return ClickTarget(
                    "url",
                    candidate,
                    pane_id,
                    highlight_column=start_cell,
                    highlight_text=candidate.encode("utf-8"),
                )
            return None
        absolute = tuple(_EMBEDDED_ABSOLUTE_PATH_RE.finditer(token))
        windows_absolute = tuple(_EMBEDDED_WINDOWS_PATH_RE.finditer(token))
        if windows_absolute:
            offset = windows_absolute[-1].start()
            if start + offset <= character_index:
                token = token[offset:]
                start += offset
                absolute = ()
        if absolute:
            offset = absolute[-1].start()
            if start + offset <= character_index:
                token = token[offset:]
                start += offset
        path = _path_parts(token)
        if path is not None:
            value, line, target_column = path
            start_cell = sum(_display_width(character) for character in text[:start])
            return ClickTarget(
                "path",
                value,
                pane_id,
                line,
                target_column,
                highlight_column=start_cell,
                highlight_text=token.encode("utf-8"),
            )
        return None
    return None


def _pane_rows(
    source: SelectionSource,
    *,
    start: int = 0,
    end: int | None = None,
) -> tuple[
    tuple[tuple[str | None, ...], ...],
    tuple[tuple[str | None, ...], ...],
]:
    """Decode pane-local cells and OSC 8 targets in one bounded pass."""
    route = source.route
    if end is None:
        end = route.height
    decode_width = source.row_x_offset + route.width
    decoded_cells: list[tuple[str | None, ...]] = []
    decoded_hyperlinks: list[tuple[str | None, ...]] = []
    for index in range(start, min(end, route.height)):
        line = source.rows[index] if index < len(source.rows) else b""
        cells, hyperlinks = _plain_display_row(line, decode_width)
        span = slice(source.row_x_offset, source.row_x_offset + route.width)
        decoded_cells.append(cells[span])
        decoded_hyperlinks.append(hyperlinks[span])
    return tuple(decoded_cells), tuple(decoded_hyperlinks)


def _osc8_target(
    rows: tuple[tuple[str | None, ...], ...],
    hyperlinks: tuple[tuple[str | None, ...], ...],
    row: int,
    column: int,
    *,
    route: HistorySnapshot,
) -> ClickTarget | None:
    """Resolve one exact OSC 8 target without reconstructing its label."""
    if not (0 <= row < len(rows) and 0 <= row < len(hyperlinks)):
        return None
    if not 0 <= column < len(hyperlinks[row]):
        return None
    value = hyperlinks[row][column]
    if value is None:
        return None

    segments: list[SelectionSegment] = []
    first = row
    while first > 0 and value in hyperlinks[first - 1]:
        first -= 1
    last = row
    while last + 1 < len(hyperlinks) and value in hyperlinks[last + 1]:
        last += 1
    for row_index in range(first, last + 1):
        link_row = hyperlinks[row_index]
        cell_row = rows[row_index]
        run_start: int | None = None
        for cell_index in range(len(link_row) + 1):
            linked = cell_index < len(link_row) and link_row[cell_index] == value
            if linked and run_start is None:
                run_start = cell_index
            if not linked and run_start is not None:
                text = "".join(
                    cell or "" for cell in cell_row[run_start:cell_index]
                ).encode("utf-8")
                if text:
                    segments.append(
                        (
                            route.y + row_index,
                            route.x + run_start,
                            text,
                        )
                    )
                run_start = None
    if not segments:
        return None
    return ClickTarget(
        "url",
        value,
        route.pane_id or "",
        highlight_row=segments[0][0],
        highlight_column=segments[0][1],
        highlight_text=segments[0][2],
        highlight_segments=tuple(segments),
    )


def _rows_are_wrapped(
    rows: tuple[tuple[str | None, ...], ...],
    upper: int,
) -> bool:
    """Conservatively recognize a visual soft-wrap between adjacent rows."""
    if not 0 <= upper < len(rows) - 1 or not rows[upper]:
        return False
    return rows[upper][-1] != " " and rows[upper + 1][0] not in (" ", None)


def _row_text(cells: tuple[str | None, ...]) -> str:
    """Return plain row text while preserving ordinary cell spacing."""
    return "".join(cell or "" for cell in cells)


def _display_column(text: str, character_index: int) -> int:
    return sum(_display_width(character) for character in text[:character_index])


@dataclass(frozen=True)
class CursorPrompt:
    text: str
    position: int
    target: int


_CURSOR_MODEL_ROW_RE = re.compile(r"  \S.* \d+(?:\.\d+)?[KM](?: \S.*)?")


def cursor_prompt(source: SelectionSource, event: SgrMouseEvent) -> CursorPrompt | None:
    """Locate Cursor's software caret, not the hidden terminal output cursor."""
    route = source.route
    y = event.y - 1 - route.y
    x = event.x - 1 - route.x
    if not (0 <= y < len(source.rows) and 4 <= x < route.width - 1):
        return None
    raw = source.rows[y]
    # terminal_screen._style serializes attributes before colours. Match the
    # reverse *attribute*, never palette index 7. Reject a selection or chip.
    if b"\033]8;" in raw:
        # A sibling pane can have a hyperlink on the same physical row.
        # Never count its OSC payload as visible columns.
        if any(_pane_rows(source, start=y, end=y + 1)[1][0]):
            return None
        raw = _OSC8_LINK_RE.sub(b"", raw)
    carets = []
    for style in re.finditer(rb"\x1b\[0;(?:[1-5];)*7;(?:39|38;)[\d;]*m([^\x1b]*)", raw):
        before = _SGR_STYLE_RE.sub(b"", raw[:style.start()]).decode("utf-8", "replace")
        col = sum(_display_width(ch) for ch in before) - source.row_x_offset
        if 0 <= col < route.width:
            if len(style[1].decode("utf-8", "replace")) != 1:
                return None
            carets.append(col)
    if len(carets) != 1 or carets[0] < 4:
        return None

    # Cursor shows up to six input rows between blank padding, followed by
    # its mode, model, and working directory. Never match quoted output.
    start = max(y - 6, 0)
    cells, _ = _pane_rows(source, start=start, end=y + 10)
    lines = [_row_text(row).rstrip() for row in cells]
    local = y - start
    top = local
    while top > 0 and lines[top].startswith("    "):
        top -= 1
    if not top or lines[top - 1] or not lines[top].startswith("  → "):
        return None
    bottom = local
    while bottom + 1 < len(lines) and lines[bottom + 1].startswith("    "):
        bottom += 1
    if bottom + 4 >= len(lines) or any(lines[bottom + 1:bottom + 3]):
        return None
    footer = lines[bottom + 3]
    workdir_row = bottom + 4
    if footer in ("  Ask (shift+tab to cycle)", "  Plan (shift+tab to cycle)"):
        model = lines[workdir_row]
        if not model.startswith("  ") or model[2] in " /":
            return None
        workdir_row += 1
    elif not footer.startswith("  ") or not (
        " · " in footer or "  " in footer.strip() or _CURSOR_MODEL_ROW_RE.fullmatch(footer)
    ):
        return None
    if (workdir_row >= len(lines) or not lines[workdir_row].startswith("  /")
            or any(lines[workdir_row + 1:])):
        return None
    prompt = "\n".join(lines[top:bottom + 1])
    if any(token in prompt for token in (
        "Add a follow-up", "Plan, search, build anything", "[Image", "[Pasted", "[Attached",
    )):
        return None
    row = cells[local]
    # rstrip cannot distinguish a typed trailing space from editor padding.
    # The reverse cell proves the draft extends at least as far as the caret.
    end = max(carets[0], sum(_display_width(ch) for ch in lines[local]))
    if row[carets[0]] is None:
        return None
    # A CJK continuation cell is part of the same logical character.
    if row[x] is None:
        x -= 1
    return CursorPrompt(
        prompt,
        sum(cell is not None for cell in row[4:carets[0]]),
        sum(cell is not None for cell in row[4:min(x, end)]),
    )


_DEVIN_INPUT_TOP_RE = re.compile(r"^─{10,}(?: .+ ─+)?$")
_DEVIN_INPUT_BOTTOM_RE = re.compile(r"^─{10,}$")
_DEVIN_PLACEHOLDERS = (
    "Ask Devin anything",
    "Guide Devin while it works",
    "Ask a /btw",
)
_DEVIN_FOOTER_MARKERS = (
    "Context:",
    "Starting session",
    "ctrl+o details",
    "ctrl+o to expand",
    "alt+t thinking",
    "esc back to chat",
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


def devin_input_cursor_keys(
    pane_rows: tuple[tuple[str | None, ...], ...],
    cursor_row: int,
    cursor_col: int,
    click_row: int,
    click_col: int,
) -> bytes:
    """Compute conservative same-row arrow keys to move Devin's prompt cursor.

    Operates strictly inside a live Devin prompt box bounded by full-width
    horizontal rules (``────``) starting with ``❭`` and anchored by a Devin
    footer status row directly below the bottom rule. Returns ``b""`` for
    non-Devin panes, cross-row clicks, placeholders, or ``[Image #N]`` tokens.
    """
    total = len(pane_rows)
    if total < 4:
        return b""
    if not (0 <= cursor_row < total and 0 <= click_row < total):
        return b""
    if click_row != cursor_row:
        return b""
    plain = [_row_text(row).rstrip() for row in pane_rows]

    # Locate the bottom-most horizontal rule near the footer and verify a Devin
    # status line sits directly beneath it so non-Devin panes are never targeted.
    bottom_rule: int | None = None
    for idx in range(total - 2, max(-1, total - 10), -1):
        if _DEVIN_INPUT_BOTTOM_RE.match(plain[idx]):
            footer = plain[idx + 1]
            if any(marker in footer for marker in _DEVIN_FOOTER_MARKERS):
                bottom_rule = idx
                break
    if bottom_rule is None or bottom_rule < 2:
        return b""

    top_rule: int | None = None
    for idx in range(bottom_rule - 1, max(-1, bottom_rule - 12), -1):
        if _DEVIN_INPUT_TOP_RE.match(plain[idx]):
            top_rule = idx
            break
    if top_rule is None:
        return b""

    first_prompt = top_rule + 1
    last_prompt = bottom_rule - 1
    if not (first_prompt <= cursor_row <= last_prompt):
        return b""
    if not plain[first_prompt].startswith("❭"):
        return b""
    box_lines = plain[first_prompt : last_prompt + 1]
    if any(
        any(ph in ln for ph in _DEVIN_PLACEHOLDERS) or "[Image #" in ln
        for ln in box_lines
    ):
        return b""

    def _char_index_at(row_idx: int, col: int) -> int:
        row_cells = pane_rows[row_idx]
        text_start = 2
        line_text = plain[row_idx]
        max_col = sum(_display_width(ch) for ch in line_text)
        clamped_col = max(text_start, min(col, max_col))
        return sum(
            1
            for col_idx in range(text_start, min(clamped_col, len(row_cells)))
            if row_cells[col_idx] is not None
        )

    cur_chars = _char_index_at(cursor_row, cursor_col)
    dst_chars = _char_index_at(click_row, click_col)
    delta = dst_chars - cur_chars
    if delta > 0:
        return b"\x1b[C" * delta
    if delta < 0:
        return b"\x1b[D" * (-delta)
    return b""


def _hard_wrapped_target(
    rows: tuple[tuple[str | None, ...], ...],
    row: int,
    column: int,
    *,
    route: HistorySnapshot,
) -> ClickTarget | None:
    """Join an indented path that an agent UI rendered across hard newlines.

    Codex and Claude sometimes wrap a long path as two real terminal rows,
    indenting the continuation. The first row can itself be an existing
    directory, so accepting it early opens the wrong target. Only join a
    bounded sequence when the first target is the final token on its row and
    every continuation is the sole indented token on the next row.
    """
    if not 0 <= row < len(rows) or route.width <= 0:
        return None
    best: ClickTarget | None = None
    first_candidate = max(0, row - 7)
    for first in range(first_candidate, row + 1):
        first_text = _row_text(rows[first])
        tail = re.search(f"{_TOKEN_CHARACTERS}+\\s*$", first_text)
        if tail is None:
            continue
        tail_text = tail.group(0).rstrip()
        if not tail_text:
            continue
        tail_end = tail.start() + len(tail_text)
        tail_column = _display_column(first_text, tail_end - 1)
        target = click_target_at(
            rows[first],
            tail_column,
            pane_id=route.pane_id or "",
        )
        if (
            target is None
            or target.highlight_column is None
            or not target.highlight_text
        ):
            continue
        first_fragment = target.highlight_text.decode("utf-8", errors="replace")
        # Join untrimmed fragments: ``image.`` + ``py)`` must keep its dot.
        # Trailing punctuation is removed once, from the joined whole.
        raw_start = tail_text.find(first_fragment)
        if raw_start >= 0:
            first_fragment = tail_text[raw_start:]
            if target.kind == "url":
                first_fragment = _url_prefix(first_fragment)
        fragments: list[tuple[int, int, str]] = [
            (first, target.highlight_column, first_fragment)
        ]
        joined = first_fragment
        previous_end = target.highlight_column + sum(
            _display_width(character) for character in first_fragment
        )
        ended = False
        for following in range(first + 1, min(len(rows), first + 8)):
            if ended:
                break
            following_text = _row_text(rows[following])
            continuation = re.match(
                f"(\\s{{0,8}})({_TOKEN_CHARACTERS}+)",
                following_text,
            )
            if continuation is None:
                break
            indent, fragment = continuation.groups()
            # Prose may follow the target on its last row, as in
            # ``index.html) · 本地文件``; the target then ends on that row.
            ended = bool(following_text[continuation.end() :].strip())
            if target.kind == "url":
                fragment = _url_prefix(fragment)
                ended = ended or len(fragment) < len(continuation.group(2))
                # Any URL character may continue a URL split mid-token,
                # such as ``#discussion_r1`` or ``?focusedCommentId=2``.
                if not _bounded_url_token(fragment):
                    break
            else:
                trimmed = _trim_click_token(fragment, 0, len(fragment))[0]
                if (
                    not trimmed
                    or fragment[0] in _TOKEN_LEADING
                    or (trimmed[0] not in "._~" and not trimmed[0].isalnum())
                    or ("/" not in trimmed and _path_parts(trimmed) is None)
                ):
                    break
            # A trailing slash explicitly promises a continuation. Otherwise
            # require the prior fragment to end close to the pane edge, which
            # distinguishes visual wrapping from unrelated adjacent lines.
            explicit_continuation = joined.endswith(("/", "-"))
            if not explicit_continuation and route.width - previous_end > 8:
                break
            fragment_column = _display_column(following_text, len(indent))
            fragments.append((following, fragment_column, fragment))
            joined += fragment
            previous_end = fragment_column + sum(
                _display_width(character) for character in fragment
            )
            if not first <= row <= following:
                continue
            if target.kind == "url":
                value = _bounded_url_token(joined)
                parsed = urlsplit(value)
                if (
                    parsed.scheme.lower() not in ("http", "https")
                    or parsed.hostname is None
                    or len(value.encode("utf-8")) > 8192
                ):
                    continue
                shown = value
                line = None
                target_column = None
            else:
                shown = _trim_click_token(joined, 0, len(joined))[0]
                path = _path_parts(shown)
                if path is None:
                    continue
                value, line, target_column = path
            # Highlight only the target: drop what trimming removed from
            # the end, which may empty the last fragment.
            excess = len(joined) - len(shown)
            visible: list[tuple[int, int, str]] = []
            for fragment_row, fragment_start, fragment_text in reversed(fragments):
                cut = min(excess, len(fragment_text))
                excess -= cut
                kept = fragment_text[: len(fragment_text) - cut]
                if kept:
                    visible.append((fragment_row, fragment_start, kept))
            visible.reverse()
            clicked = any(
                fragment_row == row
                and fragment_start
                <= column
                < fragment_start
                + sum(_display_width(character) for character in fragment_text)
                for fragment_row, fragment_start, fragment_text in visible
            )
            if not clicked:
                continue
            segments = tuple(
                (
                    route.y + fragment_row,
                    route.x + fragment_start,
                    fragment_text.encode("utf-8"),
                )
                for fragment_row, fragment_start, fragment_text in visible
            )
            candidate = ClickTarget(
                target.kind,
                value,
                route.pane_id or "",
                line,
                target_column,
                highlight_row=segments[0][0],
                highlight_column=segments[0][1],
                highlight_text=segments[0][2],
                highlight_segments=segments,
            )
            if best is None or len(candidate.value) > len(best.value):
                best = candidate
    return best


def _decorated_tool_target(
    rows: tuple[tuple[str | None, ...], ...],
    row: int,
    column: int,
    *,
    route: HistorySnapshot,
) -> ClickTarget | None:
    """Join a token split across Codex's decorated ``Ran`` command rows."""
    if not 0 <= row < len(rows) or route.width <= 0:
        return None

    # A continuation glyph alone is not authority: it can occur in ordinary
    # program output. Walk back through one bounded chain and require Codex's
    # explicit ``Ran`` header before interpreting the prefixes as decoration.
    block_first = row
    while (
        block_first > 0
        and row - block_first < 7
        and _TOOL_COMMAND_CONTINUATION_RE.match(_row_text(rows[block_first]))
    ):
        block_first -= 1
    if _TOOL_COMMAND_START_RE.match(_row_text(rows[block_first])) is None:
        return None

    block_last = block_first
    while (
        block_last + 1 < len(rows)
        and block_last - block_first < 7
        and _TOOL_COMMAND_CONTINUATION_RE.match(_row_text(rows[block_last + 1]))
    ):
        block_last += 1
    if not block_first <= row <= block_last:
        return None

    best: ClickTarget | None = None
    for first in range(block_first, row + 1):
        first_text = _row_text(rows[first])
        prefix = (
            _TOOL_COMMAND_START_RE.match(first_text)
            if first == block_first
            else _TOOL_COMMAND_CONTINUATION_RE.match(first_text)
        )
        if prefix is None:
            continue
        tail = re.search(r"""[^\s<>"'`]+\s*$""", first_text[prefix.end() :])
        if tail is None:
            continue
        fragment = tail.group(0).rstrip()
        fragment_index = prefix.end() + tail.start()
        fragment, fragment_index, _fragment_end = _trim_click_token(
            fragment,
            fragment_index,
            fragment_index + len(fragment),
        )
        lower = fragment.lower()
        is_url = lower.startswith(("http://", "https://"))
        is_path = (
            _path_parts(fragment) is not None
            or fragment.startswith(("/", "./", "../", "~/"))
            or _WINDOWS_ABSOLUTE_PATH_RE.match(fragment) is not None
        )
        if not (is_url or is_path):
            continue
        fragment_column = _display_column(first_text, fragment_index)
        fragments: list[tuple[int, int, str]] = [(first, fragment_column, fragment)]
        joined = fragment
        previous_end = fragment_column + sum(
            _display_width(character) for character in fragment
        )

        for following in range(first + 1, block_last + 1):
            # The formatter may place a new shell token on the following
            # decorated row. Only a fragment ending near the physical edge is
            # proof that the token itself, rather than the command, wrapped.
            if route.width - previous_end > 8:
                break
            following_text = _row_text(rows[following])
            following_prefix = _TOOL_COMMAND_CONTINUATION_RE.match(following_text)
            if following_prefix is None:
                break
            continuation = re.match(
                r"""([^\s<>"'`]+)""",
                following_text[following_prefix.end() :],
            )
            if continuation is None:
                break
            next_fragment = continuation.group(1)
            next_index = following_prefix.end() + continuation.start()
            next_fragment, next_index, _next_end = _trim_click_token(
                next_fragment,
                next_index,
                next_index + len(next_fragment),
            )
            if not next_fragment:
                break
            if is_path and (
                next_fragment[0] not in "._~" and not next_fragment[0].isalnum()
            ):
                break
            if is_url and (
                next_fragment[0] not in "._~/%?&#"
                and not next_fragment[0].isalnum()
            ):
                break
            next_column = _display_column(following_text, next_index)
            fragments.append((following, next_column, next_fragment))
            joined += next_fragment
            previous_end = next_column + sum(
                _display_width(character) for character in next_fragment
            )

            clicked = any(
                fragment_row == row
                and start_column
                <= column
                < start_column
                + sum(_display_width(character) for character in fragment_text)
                for fragment_row, start_column, fragment_text in fragments
            )
            if not clicked:
                continue
            if is_url:
                value = _bounded_url_token(joined)
                parsed = urlsplit(value)
                if (
                    parsed.scheme.lower() not in ("http", "https")
                    or parsed.hostname is None
                    or len(value.encode("utf-8")) > 8192
                ):
                    continue
                kind = "url"
                line = None
                target_column = None
            else:
                path = _path_parts(joined)
                if path is None:
                    continue
                value, line, target_column = path
                kind = "path"
            segments = tuple(
                (
                    route.y + fragment_row,
                    route.x + start_column,
                    fragment_text.encode("utf-8"),
                )
                for fragment_row, start_column, fragment_text in fragments
            )
            candidate = ClickTarget(
                kind,
                value,
                route.pane_id or "",
                line,
                target_column,
                highlight_row=segments[0][0],
                highlight_column=segments[0][1],
                highlight_text=segments[0][2],
                highlight_segments=segments,
            )
            if best is None or len(candidate.value) > len(best.value):
                best = candidate
    return best


def _highlight_runs(
    target: ClickTarget,
    *,
    width: int,
    first_row: int,
    route_x: int,
    route_y: int,
) -> tuple[SelectionSegment, ...]:
    """Split one logical wrapped highlight back into physical pane rows."""
    if target.highlight_column is None or not target.highlight_text or width <= 0:
        return ()
    text = target.highlight_text.decode("utf-8", errors="replace")
    row = first_row + target.highlight_column // width
    column = target.highlight_column % width
    chunks: list[SelectionSegment] = []
    chunk_row = row
    chunk_column = column
    chunk: list[str] = []
    for character in text:
        cell_width = _display_width(character)
        if cell_width > 0 and column + cell_width > width:
            if chunk:
                chunks.append(
                    (
                        route_y + chunk_row,
                        route_x + chunk_column,
                        "".join(chunk).encode("utf-8"),
                    )
                )
            row += 1
            column = 0
            chunk_row = row
            chunk_column = 0
            chunk = []
        chunk.append(character)
        column += cell_width
        if column == width:
            chunks.append(
                (
                    route_y + chunk_row,
                    route_x + chunk_column,
                    "".join(chunk).encode("utf-8"),
                )
            )
            row += 1
            column = 0
            chunk_row = row
            chunk_column = 0
            chunk = []
    if chunk:
        chunks.append(
            (
                route_y + chunk_row,
                route_x + chunk_column,
                "".join(chunk).encode("utf-8"),
            )
        )
    return tuple(chunks)


def _target_in_rows(
    rows: tuple[tuple[str | None, ...], ...],
    row: int,
    column: int,
    *,
    route: HistorySnapshot,
    hyperlinks: tuple[tuple[str | None, ...], ...] = (),
) -> ClickTarget | None:
    """Resolve a semantic target across one bounded visual-wrap chain."""
    if not 0 <= row < len(rows) or route.width <= 0:
        return None
    exact = _osc8_target(rows, hyperlinks, row, column, route=route)
    if exact is not None:
        return exact
    decorated = _decorated_tool_target(
        rows,
        row,
        column,
        route=route,
    )
    if decorated is not None:
        return decorated
    # A full terminal row followed by a non-indented row is an authoritative
    # visual soft-wrap chain.  Do not let the more permissive agent hard-wrap
    # heuristic accept a shorter prefix first: on a three-row URL that made
    # rows one and two resolve only the first two fragments, while hovering
    # the final row happened to resolve the complete URL.
    soft_wrapped = (row > 0 and _rows_are_wrapped(rows, row - 1)) or (
        row + 1 < len(rows) and _rows_are_wrapped(rows, row)
    )
    if not soft_wrapped:
        hard_wrapped = _hard_wrapped_target(
            rows,
            row,
            column,
            route=route,
        )
        if hard_wrapped is not None:
            return hard_wrapped
    first = row
    while first > 0 and row - first < 7 and _rows_are_wrapped(rows, first - 1):
        first -= 1
    last = row
    while last + 1 < len(rows) and last - first < 7 and _rows_are_wrapped(rows, last):
        last += 1
    cells = tuple(cell for pane_row in rows[first : last + 1] for cell in pane_row)
    target = click_target_at(
        cells,
        (row - first) * route.width + column,
        pane_id=route.pane_id or "",
    )
    if target is None and (first != row or last != row):
        first = row
        target = click_target_at(
            rows[row],
            column,
            pane_id=route.pane_id or "",
        )
    if target is None:
        return None
    segments = _highlight_runs(
        target,
        width=route.width,
        first_row=first,
        route_x=route.x,
        route_y=route.y,
    )
    if not segments:
        return None
    first_segment = segments[0]
    return replace(
        target,
        highlight_row=first_segment[0],
        highlight_column=first_segment[1],
        highlight_text=first_segment[2],
        highlight_segments=segments,
    )


class LocalTextSelection:
    """Own one pane-bounded selection for a semantic Railmux display client."""

    def __init__(self) -> None:
        self._press: SgrMouseEvent | None = None
        self._route: HistorySnapshot | None = None
        self._rows: tuple[tuple[str | None, ...], ...] = ()
        self._hyperlinks: tuple[tuple[str | None, ...], ...] = ()
        self._anchor: tuple[int, int] | None = None
        self._head: tuple[int, int] | None = None
        self._active = False
        self._semantic_open = False
        self._flash: tuple[SelectionSegment, ...] = ()
        self._flash_until: float | None = None
        self._hover: tuple[SelectionSegment, ...] = ()

    @property
    def active(self) -> bool:
        return self._active

    @property
    def capturing(self) -> bool:
        return self._press is not None

    def cancel(self) -> bool:
        was_active = self._active
        self._press = None
        self._route = None
        self._rows = ()
        self._hyperlinks = ()
        self._anchor = None
        self._head = None
        self._active = False
        self._semantic_open = False
        return was_active

    @staticmethod
    def _target_at(
        event: SgrMouseEvent,
        source: SelectionSource | None,
    ) -> ClickTarget | None:
        if source is None or source.route.pane_id is None:
            return None
        row = event.y - 1 - source.route.y
        column = event.x - 1 - source.route.x
        if not 0 <= row < len(source.rows):
            return None
        start = max(0, row - 7)
        end = min(source.route.height, row + 8)
        rows, hyperlinks = _pane_rows(source, start=start, end=end)
        return _target_in_rows(
            rows,
            row - start,
            column,
            route=replace(
                source.route,
                y=source.route.y + start,
                height=end - start,
            ),
            hyperlinks=hyperlinks,
        )

    def hover(
        self,
        event: SgrMouseEvent,
        source: SelectionSource | None,
    ) -> bool:
        """Update a local-only semantic hover without forwarding motion."""
        if not event.is_hover_motion or self.capturing or self.active:
            changed = bool(self._hover)
            self._hover = ()
            return changed
        target = self._target_at(event, source)
        hover = () if target is None else target.highlight_segments
        changed = hover != self._hover
        self._hover = hover
        return changed

    def flash(self, target: ClickTarget, *, now: float, duration: float) -> bool:
        if (
            target.highlight_row is None
            or target.highlight_column is None
            or not target.highlight_text
            or duration <= 0
        ):
            return False
        self._flash = target.highlight_segments or (
            (
                target.highlight_row,
                target.highlight_column,
                target.highlight_text,
            ),
        )
        if any(
            row is None or column is None or not text
            for row, column, text in self._flash
        ):
            self._flash = ()
            return False
        self._flash = tuple(
            (int(row), int(column), text) for row, column, text in self._flash
        )
        self._flash_until = now + duration
        return True

    def clear_expired_flash(self, now: float) -> bool:
        if not self._flash or self._flash_until is None or now < self._flash_until:
            return False
        self._flash = ()
        self._flash_until = None
        return True

    def validate_routes(
        self,
        routes: tuple[HistorySnapshot, ...],
    ) -> bool:
        """Cancel when a refreshed route set no longer matches the capture."""
        if self._route is None:
            return False
        route = self._route
        if any(
            candidate.pane_id == route.pane_id
            and candidate.x == route.x
            and candidate.y == route.y
            and candidate.width == route.width
            and candidate.height == route.height
            for pane in routes
            for candidate in (pane, pane.native_panel())
            if candidate is not None
        ):
            return False
        return self.cancel()

    @staticmethod
    def _is_plain_left_press(event: SgrMouseEvent) -> bool:
        return (
            event.pressed
            and event.wheel_direction == 0
            and not event.button & 32
            and event.button & 3 == 0
        )

    @staticmethod
    def _point(
        event: SgrMouseEvent,
        route: HistorySnapshot,
    ) -> tuple[int, int]:
        x = min(
            route.width - 1,
            max(0, event.x - 1 - route.x),
        )
        y = min(
            route.height - 1,
            max(0, event.y - 1 - route.y),
        )
        return x, y

    def _begin(
        self,
        event: SgrMouseEvent,
        source: SelectionSource,
    ) -> None:
        route = source.route
        self._press = event
        self._route = route
        self._rows, self._hyperlinks = _pane_rows(source)
        self._anchor = self._point(event, route)
        self._head = self._anchor
        self._active = False
        self._semantic_open = source.semantic_open

    def pointer_event(
        self,
        event: SgrMouseEvent,
        source: SelectionSource | None,
    ) -> SelectionAction:
        """Capture a drag, or replay an unchanged click through normal routing."""
        if self._press is not None:
            assert self._route is not None
            if event.pressed and event.button & 32:
                head = self._point(event, self._route)
                changed = head != self._head
                self._head = head
                if head != self._anchor:
                    self._active = True
                return SelectionAction(
                    handled=True,
                    repaint=changed and self._active,
                )
            if not event.pressed:
                press = self._press
                if not self._active:
                    target = (
                        _target_in_rows(
                            self._rows,
                            self._anchor[1],
                            self._anchor[0],
                            route=self._route,
                            hyperlinks=self._hyperlinks,
                        )
                        if (
                            self._semantic_open
                            and self._anchor is not None
                            and self._route.pane_id is not None
                        )
                        else None
                    )
                    self.cancel()
                    return SelectionAction(
                        handled=True,
                        replay_events=() if target is not None else (press, event),
                        open_target=target,
                    )
                head = self._point(event, self._route)
                changed = head != self._head
                self._head = head
                self._press = None
                return SelectionAction(
                    handled=True,
                    repaint=changed,
                    copy_data=self.selected_text(),
                )
            press = self._press
            repaint = self.cancel()
            return SelectionAction(
                replay_events=(press,),
                repaint=repaint,
            )

        if self._is_plain_left_press(event) and source is not None:
            repaint = self.cancel() or bool(self._hover)
            self._hover = ()
            self._begin(event, source)
            return SelectionAction(handled=True, repaint=repaint)

        return SelectionAction(repaint=self.cancel())

    def _ordered_points(self) -> tuple[tuple[int, int], tuple[int, int]]:
        assert self._anchor is not None and self._head is not None
        if (self._anchor[1], self._anchor[0]) <= (self._head[1], self._head[0]):
            return self._anchor, self._head
        return self._head, self._anchor

    @staticmethod
    def _row_span(
        row: int,
        start: tuple[int, int],
        end: tuple[int, int],
        width: int,
    ) -> tuple[int, int]:
        start_x = start[0] if row == start[1] else 0
        end_x = end[0] if row == end[1] else width - 1
        return start_x, end_x

    @staticmethod
    def _adjust_wide_start(
        cells: tuple[str | None, ...],
        start: int,
    ) -> int:
        while start > 0 and cells[start] is None:
            start -= 1
        return start

    def selected_text(self) -> bytes | None:
        if not self._active or self._route is None:
            return None
        start, end = self._ordered_points()
        lines: list[str] = []
        for row in range(start[1], end[1] + 1):
            cells = self._rows[row]
            start_x, end_x = self._row_span(row, start, end, self._route.width)
            start_x = self._adjust_wide_start(cells, start_x)
            text = "".join(cell or "" for cell in cells[start_x : end_x + 1]).rstrip(
                " "
            )
            lines.append(text)
        data = "\n".join(lines).encode("utf-8")
        if not data:
            return None
        if len(data) > MAX_CLIPBOARD_BYTES:
            data = (
                data[:MAX_CLIPBOARD_BYTES]
                .decode("utf-8", errors="ignore")
                .encode("utf-8")
            )
        return data or None

    def segments(self) -> tuple[SelectionSegment, ...]:
        """Return reverse-video text runs in logical screen coordinates."""
        flash = self._flash
        hover = self._hover
        if not self._active or self._route is None:
            return (*hover, *flash)
        start, end = self._ordered_points()
        segments: list[SelectionSegment] = []
        for row in range(start[1], end[1] + 1):
            cells = self._rows[row]
            start_x, end_x = self._row_span(row, start, end, self._route.width)
            start_x = self._adjust_wide_start(cells, start_x)
            text = "".join(cell or "" for cell in cells[start_x : end_x + 1])
            segments.append(
                (
                    self._route.y + row,
                    self._route.x + start_x,
                    text.encode("utf-8"),
                )
            )
        return (*segments, *hover, *flash)


def page_key_direction(data: bytes) -> int:
    """Return local-history direction for an unmodified terminal page key."""
    if data == _PAGE_UP:
        return 1
    if data == _PAGE_DOWN:
        return -1
    return 0


def split_page_key_input(data: bytes) -> tuple[bytes, ...]:
    """Split complete page keys from adjacent opaque terminal input."""
    parts: list[bytes] = []
    start = 0
    while start < len(data):
        matches: list[tuple[int, bytes]] = []
        for key in (_PAGE_UP, _PAGE_DOWN):
            position = data.find(key, start)
            while position > 0 and data[position - 1] == 0x1B:
                position = data.find(key, position + len(key))
            if position >= 0:
                matches.append((position, key))
        if not matches:
            parts.append(data[start:])
            break
        position, key = min(matches, key=lambda item: item[0])
        if position > start:
            parts.append(data[start:position])
        parts.append(key)
        start = position + len(key)
    return tuple(part for part in parts if part)
