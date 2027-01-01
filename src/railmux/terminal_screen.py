"""Shared VT screen model and latest-state row differ.

Both the SSH display helper and the managed-Windows local PTY consume tmux's
terminal byte stream into this model.  Keeping the producer independent from
either transport is important: transport code owns lifecycle and input, while
this module owns only the final visible terminal state.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from functools import lru_cache
from types import SimpleNamespace
from typing import NamedTuple
from urllib.parse import urlsplit

from railmux.fast_display_protocol import (
    MAX_CLIPBOARD_BYTES,
    ScreenUpdate,
    TerminalMode,
    UpdateKind,
)


_ANSI_FG = {
    "default": 39,
    "black": 30,
    "red": 31,
    "green": 32,
    "brown": 33,
    "blue": 34,
    "magenta": 35,
    "cyan": 36,
    "white": 37,
    "brightblack": 90,
    "brightred": 91,
    "brightgreen": 92,
    "brightbrown": 93,
    "brightblue": 94,
    "brightmagenta": 95,
    "bfightmagenta": 95,  # pyte 0.8.2 compatibility typo
    "brightcyan": 96,
    "brightwhite": 97,
}
_ANSI_BG = {
    "default": 49,
    "black": 40,
    "red": 41,
    "green": 42,
    "brown": 43,
    "blue": 44,
    "magenta": 45,
    "cyan": 46,
    "white": 47,
    "brightblack": 100,
    "brightred": 101,
    "brightgreen": 102,
    "brightbrown": 103,
    "brightblue": 104,
    "brightmagenta": 105,
    "bfightmagenta": 105,
    "brightcyan": 106,
    "brightwhite": 107,
}
_OSC52_PREFIX = b"\033]52;"
_OSC52_MAX_ENCODED = ((MAX_CLIPBOARD_BYTES + 2) // 3) * 4
_OSC_COLOR_QUERY_RE = re.compile(rb"\x1b\](10|11);\?(?:\x07|\x1b\\)")
_OSC_RGB_RE = re.compile(r"^[0-9a-fA-F]{4}/[0-9a-fA-F]{4}/[0-9a-fA-F]{4}$")
DEFAULT_OSC10_RGB = "cdcd/d6d6/f4f4"
DEFAULT_OSC11_RGB = "1e1e/1e1e/2e2e"
_OSC8_PREFIX = b"\033]8;"
_OSC8_MAX_BYTES = 16 * 1024
_MAX_SCREEN_HYPERLINKS = 256


class _HyperlinkChar(NamedTuple):
    """A pyte-compatible cell with one bounded OSC 8 target."""

    data: str
    fg: str = "default"
    bg: str = "default"
    bold: bool = False
    italics: bool = False
    underscore: bool = False
    strikethrough: bool = False
    reverse: bool = False
    blink: bool = False
    hyperlink: str | None = None
    dim: bool = False


def _hyperlink_char(char: object, hyperlink: str | None) -> _HyperlinkChar:
    return _HyperlinkChar(
        data=char.data,
        fg=char.fg,
        bg=char.bg,
        bold=char.bold,
        italics=char.italics,
        underscore=char.underscore,
        strikethrough=char.strikethrough,
        reverse=char.reverse,
        blink=char.blink,
        hyperlink=hyperlink,
        dim=getattr(char, "dim", False),
    )


def _safe_hyperlink(value: bytes) -> str | None:
    if not value or len(value) > 8192:
        return None
    try:
        decoded = value.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(character) < 0x20 or character == "\x7f" for character in decoded):
        return None
    try:
        parsed = urlsplit(decoded)
        hostname = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or hostname is None:
        return None
    return decoded


class HyperlinkTrackingStream:
    """Preserve bounded HTTP(S) OSC 8 targets in pyte screen cells.

    pyte intentionally ignores OSC 8.  Railmux needs the target independently
    from its often-wrapped display label, so this wrapper consumes only OSC 8,
    updates the extended screen's cell attribute, and passes every other byte
    through unchanged.  The parser is incremental and bounded because PTY
    reads may split either terminator.
    """

    def __init__(self, screen: object, stream: object) -> None:
        self.screen = screen
        self.stream = stream
        self._buffer = bytearray()

    def _feed_visible(self, data: bytes) -> None:
        if data:
            self.stream.feed(data)

    def feed(self, data: bytes) -> None:
        if not data:
            return
        self._buffer.extend(data)
        while self._buffer:
            start = self._buffer.find(_OSC8_PREFIX)
            if start < 0:
                keep = 0
                maximum = min(len(self._buffer), len(_OSC8_PREFIX) - 1)
                for length in range(maximum, 0, -1):
                    if _OSC8_PREFIX.startswith(self._buffer[-length:]):
                        keep = length
                        break
                visible_end = len(self._buffer) - keep
                self._feed_visible(bytes(self._buffer[:visible_end]))
                del self._buffer[:visible_end]
                return
            if start:
                self._feed_visible(bytes(self._buffer[:start]))
                del self._buffer[:start]
            bel = self._buffer.find(b"\007", len(_OSC8_PREFIX))
            st = self._buffer.find(b"\033\\", len(_OSC8_PREFIX))
            endings = tuple(
                (position, length)
                for position, length in ((bel, 1), (st, 2))
                if position >= 0
            )
            if not endings:
                if len(self._buffer) <= _OSC8_MAX_BYTES:
                    return
                # An unterminated lookalike is ordinary terminal output. Feed
                # one byte and resume scanning without retaining an unbounded
                # attacker-controlled prefix.
                self._feed_visible(bytes(self._buffer[:1]))
                del self._buffer[:1]
                continue
            end, terminator_length = min(endings)
            body = bytes(self._buffer[len(_OSC8_PREFIX) : end])
            del self._buffer[: end + terminator_length]
            _params, separator, target = body.partition(b";")
            hyperlink = _safe_hyperlink(target) if separator else None
            self.screen.set_hyperlink(hyperlink)


class Osc52ClipboardDecoder:
    """Extract bounded clipboard payloads across arbitrary PTY chunks."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, data: bytes) -> tuple[bytes, ...]:
        self._buffer.extend(data)
        decoded: list[bytes] = []
        while True:
            start = self._buffer.find(_OSC52_PREFIX)
            if start < 0:
                keep = min(len(self._buffer), len(_OSC52_PREFIX) - 1)
                if len(self._buffer) > keep:
                    del self._buffer[:-keep]
                break
            if start:
                del self._buffer[:start]
            selection_end = self._buffer.find(b";", len(_OSC52_PREFIX))
            if selection_end < 0:
                if len(self._buffer) > len(_OSC52_PREFIX) + 16:
                    del self._buffer[0]
                    continue
                break
            bel = self._buffer.find(b"\007", selection_end + 1)
            st = self._buffer.find(b"\033\\", selection_end + 1)
            endings = [
                (position, length)
                for position, length in ((bel, 1), (st, 2))
                if position >= 0
            ]
            if not endings:
                if len(self._buffer) - selection_end - 1 > _OSC52_MAX_ENCODED:
                    del self._buffer[0]
                    continue
                break
            end, terminator_length = min(endings)
            payload = bytes(self._buffer[selection_end + 1 : end])
            del self._buffer[: end + terminator_length]
            if not payload or len(payload) > _OSC52_MAX_ENCODED:
                continue
            try:
                value = base64.b64decode(payload, validate=True)
            except (binascii.Error, ValueError):
                continue
            if 0 < len(value) <= MAX_CLIPBOARD_BYTES:
                decoded.append(value)
        return tuple(decoded)


def _validated_osc_rgb(value: str | None, default: str) -> str:
    if value is not None:
        cleaned = value.strip()
        if _OSC_RGB_RE.fullmatch(cleaned):
            return cleaned.lower()
    return default


class OscColorQueryResponder:
    """Answer tmux OSC 10/11 foreground/background RGB queries across chunks."""

    _MAX_QUERY_LEN = 9  # ESC ] 1 1 ; ? ESC \

    def __init__(
        self,
        *,
        fg_rgb: str | None = None,
        bg_rgb: str | None = None,
    ) -> None:
        self._fg_rgb = _validated_osc_rgb(fg_rgb, DEFAULT_OSC10_RGB)
        self._bg_rgb = _validated_osc_rgb(bg_rgb, DEFAULT_OSC11_RGB)
        self._tail = b""

    def feed(self, data: bytes) -> tuple[bytes, ...]:
        if not data:
            return ()
        chunk = self._tail + data
        replies: list[bytes] = []
        last_end = 0
        for match in _OSC_COLOR_QUERY_RE.finditer(chunk):
            code = match.group(1)
            rgb = self._fg_rgb if code == b"10" else self._bg_rgb
            replies.append(f"\033]{code.decode('ascii')};rgb:{rgb}\033\\".encode("ascii"))
            last_end = match.end()
        remaining = chunk[last_end:]
        self._tail = remaining[-(self._MAX_QUERY_LEN - 1) :] if remaining else b""
        return tuple(replies)


class _ExtendedScreenMixin:
    """Fill the row-mutating xterm gaps in pyte 0.8.2."""

    _last_graphic_character = ""
    _character_width = staticmethod(lambda _character: 1)

    @property
    def default_char(self) -> _HyperlinkChar:
        return _hyperlink_char(super().default_char, None)

    def reset(self) -> None:
        self._last_graphic_character = ""
        self._active_hyperlink: str | None = None
        self._known_hyperlinks: dict[str, str] = {}
        self._bell_pending = False
        super().reset()
        self.cursor.attrs = _hyperlink_char(self.cursor.attrs, None)

    def bell(self, *_args: object) -> None:
        self._bell_pending = True

    def consume_bell(self) -> bool:
        pending = bool(getattr(self, "_bell_pending", False))
        self._bell_pending = False
        return pending

    def set_hyperlink(self, hyperlink: str | None) -> None:
        if hyperlink is not None:
            known = self._known_hyperlinks.get(hyperlink)
            if known is None:
                if len(self._known_hyperlinks) >= _MAX_SCREEN_HYPERLINKS:
                    hyperlink = None
                else:
                    self._known_hyperlinks[hyperlink] = hyperlink
            else:
                hyperlink = known
        self._active_hyperlink = hyperlink
        self.cursor.attrs = _hyperlink_char(self.cursor.attrs, hyperlink)

    def draw(self, data: str) -> None:
        # pyte stops processing the entire draw run on a non-combining
        # zero-width format character. tmux already supplies cell padding.
        if not data.isascii():
            data = re.sub(r"[\u200b-\u200f\u2060\ufe00-\ufe0f\ufeff]", "", data)
        super().draw(data)
        for character in reversed(data):
            if self._character_width(character) > 0:
                self._last_graphic_character = character
                break

    def scroll_up(self, count: int | None = None) -> None:
        top = 0 if self.margins is None else self.margins.top
        bottom = self.lines - 1 if self.margins is None else self.margins.bottom
        amount = min(max(1, count or 1), bottom - top + 1)
        for row in range(top, bottom - amount + 1):
            source = row + amount
            if source in self.buffer:
                self.buffer[row] = self.buffer[source]
            else:
                self.buffer.pop(row, None)
        for row in range(bottom - amount + 1, bottom + 1):
            self.buffer.pop(row, None)
        self.dirty.update(range(top, bottom + 1))

    def scroll_down(self, count: int | None = None) -> None:
        top = 0 if self.margins is None else self.margins.top
        bottom = self.lines - 1 if self.margins is None else self.margins.bottom
        amount = min(max(1, count or 1), bottom - top + 1)
        for row in range(bottom, top + amount - 1, -1):
            source = row - amount
            if source in self.buffer:
                self.buffer[row] = self.buffer[source]
            else:
                self.buffer.pop(row, None)
        for row in range(top, top + amount):
            self.buffer.pop(row, None)
        self.dirty.update(range(top, bottom + 1))

    def repeat_character(self, count: int | None = None) -> None:
        if self._last_graphic_character:
            self.draw(self._last_graphic_character * max(1, count or 1))

    def report_device_status(self, mode: int, **kwargs: bool) -> None:
        if kwargs.get("private"):
            return
        super().report_device_status(mode)

    def select_graphic_rendition(self, *attrs: int) -> None:
        """Retain faint intensity and palette indices omitted by stock pyte."""
        dim = getattr(self.cursor.attrs, "dim", False) if attrs else False
        super().select_graphic_rendition(*attrs)
        self.cursor.attrs = _hyperlink_char(
            self.cursor.attrs,
            self._active_hyperlink,
        )
        values = list(attrs)
        indexed: dict[str, int] = {}
        index = 0
        while index < len(values):
            attr = values[index]
            index += 1
            if attr == 0:
                indexed.clear()
                dim = False
                continue
            elif attr == 2:
                dim = True
                continue
            elif attr == 22:
                dim = False
                continue
            if 30 <= attr <= 37 or attr == 39 or 90 <= attr <= 97:
                indexed.pop("fg", None)
                continue
            if 40 <= attr <= 47 or attr == 49 or 100 <= attr <= 107:
                indexed.pop("bg", None)
                continue
            if attr not in (38, 48):
                continue
            key = "fg" if attr == 38 else "bg"
            indexed.pop(key, None)
            if index >= len(values):
                continue
            mode = values[index]
            index += 1
            if mode == 5 and index < len(values):
                colour = values[index]
                index += 1
                if 0 <= colour <= 255:
                    indexed[key] = colour
            elif mode == 2:
                index = min(len(values), index + 3)
        if indexed:
            self.cursor.attrs = self.cursor.attrs._replace(
                **{key: f"ansi256:{colour}" for key, colour in indexed.items()}
            )
        self.cursor.attrs = self.cursor.attrs._replace(dim=dim)

    def restore_cursor(self) -> None:
        super().restore_cursor()
        # OSC 8 state is not part of DECSC/DECRC cursor attributes.
        self.cursor.attrs = _hyperlink_char(
            self.cursor.attrs,
            self._active_hyperlink,
        )


@lru_cache(maxsize=4)
def _build_extended_pyte(pyte: object) -> object:
    class ExtendedScreen(_ExtendedScreenMixin, pyte.Screen):
        _character_width = staticmethod(pyte.screens.wcwidth)

    class ExtendedDiffScreen(_ExtendedScreenMixin, pyte.DiffScreen):
        _character_width = staticmethod(pyte.screens.wcwidth)

        def reset(self) -> None:
            super().reset()
            self._rendered_rows: dict[int, tuple[object, dict, bytes]] = {}
            self._rendered_size = (self.columns, self.lines)

    class ExtendedByteStream(pyte.ByteStream):
        csi = dict(pyte.ByteStream.csi)
        csi.update({"S": "scroll_up", "T": "scroll_down", "b": "repeat_character"})
        events = frozenset(
            set(pyte.ByteStream.events)
            | {"scroll_up", "scroll_down", "repeat_character"}
        )

    return SimpleNamespace(
        Screen=ExtendedScreen,
        DiffScreen=ExtendedDiffScreen,
        ByteStream=ExtendedByteStream,
        screens=pyte.screens,
        modes=pyte.modes,
        _railmux_extended=True,
    )


def extended_pyte(pyte: object) -> object:
    """Idempotently adapt one imported pyte module for tmux's VT stream."""
    if getattr(pyte, "_railmux_extended", False):
        return pyte
    return _build_extended_pyte(pyte)


def _colour_codes(value: str, *, foreground: bool) -> list[str]:
    named = _ANSI_FG if foreground else _ANSI_BG
    if value in named:
        return [str(named[value])]
    indexed = re.fullmatch(r"ansi256:([0-9]{1,3})", value)
    if indexed is not None and int(indexed.group(1)) <= 255:
        return ["38" if foreground else "48", "5", indexed.group(1)]
    if len(value) == 6:
        try:
            red, green, blue = (
                int(value[0:2], 16),
                int(value[2:4], 16),
                int(value[4:6], 16),
            )
        except ValueError:
            pass
        else:
            return ["38" if foreground else "48", "2", str(red), str(green), str(blue)]
    return ["39" if foreground else "49"]


def _style(char: object) -> bytes:
    codes: list[str] = ["0"]
    for enabled, code in (
        (char.bold, "1"),
        (getattr(char, "dim", False), "2"),
        (char.italics, "3"),
        (char.underscore, "4"),
        (char.blink, "5"),
        (char.reverse, "7"),
        (char.strikethrough, "9"),
    ):
        if enabled:
            codes.append(code)
    codes.extend(_colour_codes(char.fg, foreground=True))
    codes.extend(_colour_codes(char.bg, foreground=False))
    return f"\033[{';'.join(codes)}m".encode()


def _style_key(char: object) -> tuple[object, ...]:
    return (
        char.fg,
        char.bg,
        char.bold,
        char.italics,
        char.underscore,
        char.strikethrough,
        char.reverse,
        char.blink,
        getattr(char, "dim", False),
    )


_DEFAULT_STYLE_KEY = (
    "default",
    "default",
    False,
    False,
    False,
    False,
    False,
    False,
    False,
)


def _last_rendered_column(row: object, columns: int) -> int:
    """Return the exclusive end of content that survives an EL 2 repaint.

    TerminalSurface clears a changed physical row before writing this
    serialization.  Default trailing blanks are therefore redundant, and on
    a large Windows Terminal viewport they can dominate every local semantic
    frame.  Styled blanks remain significant because their background or
    decoration is visible.
    """
    for column in range(columns - 1, -1, -1):
        char = row[column]
        if char.data not in {"", " "} or _style_key(char) != _DEFAULT_STYLE_KEY:
            return column + 1
    return 0


def render_rows(screen: object) -> tuple[bytes, ...]:
    """Render allowlisted rows for consumers that clear the full row first.

    Default trailing blanks are intentionally omitted. Every shared consumer
    must erase the row or overlay width before writing one of these byte rows.
    """
    rendered_rows: list[bytes] = []
    character_width = getattr(screen, "_character_width", lambda _value: 1)
    # Keep one sample per live row. pyte cells are immutable, but the sparse
    # row and its default can change independently. Comparing both also catches
    # cross-line combining marks that pyte does not mark dirty on the prior row.
    cache = getattr(screen, "_rendered_rows", None)
    if cache is not None and screen._rendered_size != (screen.columns, screen.lines):
        cache.clear()
        screen._rendered_size = (screen.columns, screen.lines)
    for row_index in range(screen.lines):
        row = screen.buffer[row_index]
        if cache is not None:
            prior = cache.get(row_index)
            if prior is not None and prior[0] == row.default and prior[1] == row:
                rendered_rows.append(prior[2])
                continue
        rendered = [b"\033[0m"]
        previous_style: tuple[object, ...] | None = None
        previous_hyperlink: str | None = None
        rendered_columns = _last_rendered_column(row, screen.columns)
        continuation_cells = 0
        continuation_data = ""
        for column in range(rendered_columns):
            if continuation_cells:
                continuation_cells -= 1
                continuation = row[column]
                if not continuation.data or continuation.data == continuation_data:
                    continue
                continuation_cells = 0
                continuation_data = ""
            char = row[column]
            # A partial overwrite in pyte can leave either half of a wide
            # glyph behind. Keep the new cell and the original column grid.
            if not char.data:
                rendered.append(b" ")
                continue
            hyperlink = getattr(char, "hyperlink", None)
            if hyperlink != previous_hyperlink:
                if previous_hyperlink is not None:
                    rendered.append(b"\033]8;;\033\\")
                if hyperlink is not None:
                    rendered.append(
                        b"\033]8;;"
                        + hyperlink.encode("utf-8", errors="strict")
                        + b"\033\\"
                    )
                previous_hyperlink = hyperlink
            style = _style_key(char)
            if style != previous_style:
                rendered.append(_style(char))
                previous_style = style
            if len(char.data) == 1 and " " <= char.data < "\x7f":
                rendered.append(char.data.encode("ascii"))
                continue
            safe_data = "".join(
                value
                if value >= " "
                and value != "\x7f"
                and not "\x80" <= value <= "\x9f"
                else "�"
                for value in char.data
            )
            cell_width = max(
                (character_width(value) for value in char.data),
                default=1,
            )
            if (cell_width == 2 and isinstance(screen, _ExtendedScreenMixin)
                    and (column + 1 >= screen.columns or row[column + 1].data)):
                rendered.append(b" ")
                continue
            rendered.append(safe_data.encode("utf-8", errors="replace"))
            continuation_cells = max(0, cell_width - 1)
            continuation_data = char.data
        if previous_hyperlink is not None:
            rendered.append(b"\033]8;;\033\\")
        rendered.append(b"\033[0m")
        serialized = b"".join(rendered)
        if cache is not None:
            cache[row_index] = (row.default, row.copy(), serialized)
        rendered_rows.append(serialized)
    return tuple(rendered_rows)


def terminal_modes_for_screen(screen: object) -> TerminalMode:
    terminal_modes = TerminalMode.NONE
    if 2004 << 5 in screen.mode:
        terminal_modes |= TerminalMode.BRACKETED_PASTE
    if 1004 << 5 in screen.mode:
        terminal_modes |= TerminalMode.FOCUS_EVENTS
    return terminal_modes


@dataclass(frozen=True)
class ScreenState:
    sequence: int
    width: int
    height: int
    cursor_x: int
    cursor_y: int
    cursor_visible: bool
    terminal_modes: TerminalMode
    rows: tuple[bytes, ...]


def build_screen_update(
    screen: object,
    modes: object,
    *,
    width: int,
    height: int,
    delivered: ScreenState | None,
    force_keyframe: bool = False,
) -> tuple[ScreenUpdate | None, ScreenState | None]:
    """Build one latest-state update without advancing the caller's base."""
    rows = render_rows(screen)
    cursor_x = min(screen.cursor.x, width - 1)
    cursor_y = min(screen.cursor.y, height - 1)
    cursor_visible = modes.DECTCEM in screen.mode
    terminal_modes = terminal_modes_for_screen(screen)
    keyframe = (
        force_keyframe
        or delivered is None
        or delivered.width != width
        or delivered.height != height
    )
    if keyframe:
        changed_rows = tuple(enumerate(rows))
        kind = UpdateKind.KEYFRAME
    else:
        changed_rows = tuple(
            (index, row)
            for index, row in enumerate(rows)
            if row != delivered.rows[index]
        )
        kind = UpdateKind.PATCH
        if not changed_rows and (
            cursor_x == delivered.cursor_x
            and cursor_y == delivered.cursor_y
            and cursor_visible == delivered.cursor_visible
            and terminal_modes == delivered.terminal_modes
        ):
            return None, None
    sequence = 1 if delivered is None else (delivered.sequence + 1) & 0xFFFFFFFF
    update = ScreenUpdate(
        kind=kind,
        sequence=sequence,
        width=width,
        height=height,
        cursor_x=cursor_x,
        cursor_y=cursor_y,
        cursor_visible=cursor_visible,
        rows=changed_rows,
        terminal_modes=terminal_modes,
    )
    return update, ScreenState(
        sequence=sequence,
        width=width,
        height=height,
        cursor_x=cursor_x,
        cursor_y=cursor_y,
        cursor_visible=cursor_visible,
        terminal_modes=terminal_modes,
        rows=rows,
    )


class ScreenProducer:
    """In-process VT producer used by the managed-Windows local adapter."""

    def __init__(self, width: int, height: int) -> None:
        import pyte

        self.pyte = extended_pyte(pyte)
        self.modes = self.pyte.modes
        self.width = width
        self.height = height
        self.screen = self.pyte.DiffScreen(width, height)
        self.stream = HyperlinkTrackingStream(
            self.screen,
            self.pyte.ByteStream(self.screen),
        )
        self._clipboard = Osc52ClipboardDecoder()
        self._clipboard_ready: list[bytes] = []
        self.delivered: ScreenState | None = None
        self.received_output = False
        # Do not clear the physical terminal before the PTY has produced its
        # first byte. The first real sample is still a mandatory keyframe.
        self.dirty = False
        self.force_keyframe = True

    def feed(self, data: bytes) -> None:
        if data:
            self.received_output = True
            self._clipboard_ready.extend(self._clipboard.feed(data))
            self.stream.feed(data)
            self.dirty = True

    def drain_clipboard(self) -> tuple[bytes, ...]:
        ready = tuple(self._clipboard_ready)
        self._clipboard_ready.clear()
        return ready

    def resize(self, width: int, height: int) -> None:
        if (width, height) == (self.width, self.height):
            return
        self.screen.resize(lines=height, columns=width)
        self.width = width
        self.height = height
        self.force_keyframe = True
        self.dirty = True

    @property
    def synchronized_update_active(self) -> bool:
        return bool(2026 << 5 in self.screen.mode)

    def take_update(self) -> ScreenUpdate | None:
        if not (self.dirty or self.force_keyframe):
            return None
        update, state = build_screen_update(
            self.screen,
            self.modes,
            width=self.width,
            height=self.height,
            delivered=self.delivered,
            force_keyframe=self.force_keyframe,
        )
        self.dirty = False
        self.force_keyframe = False
        if update is not None:
            assert state is not None
            self.delivered = state
        return update
