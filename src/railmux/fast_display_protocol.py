"""Private framing for the coalesced full-window SSH display."""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum, IntFlag


DISPLAY_MAGIC = b"RMUXD17\x00"
INPUT_MAGIC = b"RMUXK17\x00"
PROTOCOL_VERSION = 20
REMOTE_CONFIG_PROTOCOL = 1
LENGTH_BYTES = 4
REMOTE_HELLO_PREFIX = b"RAILMUX-REMOTE/1 "
REMOTE_START = b"RAILMUX-START/1\n"
VERSIONED_START = b"RAILMUX-START/2 "
VERSION_LABEL = re.compile(r"[0-9][a-zA-Z0-9.+_-]{0,63}")
REMOTE_ATTACH_ACCEPTED = b"RAILMUX-ATTACH/1 ACCEPTED\n"
REMOTE_ATTACH_BUSY = b"RAILMUX-ATTACH/1 BUSY\n"
MAX_WIRE_BYTES = 16 * 1024 * 1024
MAX_SCREEN_BYTES = 32 * 1024 * 1024
MAX_INPUT_BYTES = 64 * 1024
MAX_WIDTH = 1000
MAX_HEIGHT = 500
MAX_HISTORY_LINES = 20000
MAX_HISTORY_PROMPT_BYTES = 2048
MAX_PREFETCH_HISTORY_LINES = 300
MAX_HISTORY_PANES = 8
MAX_CLIPBOARD_BYTES = 64 * 1024
MAX_PATH_BYTES = 4096
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_CHUNK_BYTES = 48 * 1024
MAX_IMAGE_RESULT_BYTES = 1024
_UPDATE_METADATA = struct.Struct(">BIHHHHBHI")
_HISTORY_METADATA = struct.Struct(">IIHHHHBHQQQQI")
_HISTORY_REQUEST = struct.Struct(">IHHH")
_HISTORY_BATCH_METADATA = struct.Struct(">II")
_HISTORY_PANE_METADATA = struct.Struct(">IHHHHBHQQQQ")
_PREFETCH_HISTORY_REQUEST = struct.Struct(">IH")
_PATH_REQUEST = struct.Struct(">IIH")
_PATH_RESULT = struct.Struct(">IBBH")
_PATH_OPEN_REQUEST = struct.Struct(">IIBBIIH")
_PATH_OPEN_RESULT = struct.Struct(">IBBH")
_IMAGE_BEGIN = struct.Struct(">IIQI32s")
_IMAGE_CHUNK = struct.Struct(">II")
_IMAGE_COMMIT = struct.Struct(">I")
_IMAGE_RESULT = struct.Struct(">IBBH")
_HISTORY_MOUSE_FORWARDABLE = 1 << 0
_HISTORY_TRANSCRIPT_BACKED = 1 << 1
_HISTORY_MORE_AVAILABLE = 1 << 2
_HISTORY_TRANSCRIPT_AVAILABLE = 1 << 3
_HISTORY_CHOICE_REQUIRED = 1 << 4
_HISTORY_CODEX_PROMPT = 1 << 5
_KNOWN_HISTORY_CAPABILITIES = (
    _HISTORY_MOUSE_FORWARDABLE
    | _HISTORY_TRANSCRIPT_BACKED
    | _HISTORY_MORE_AVAILABLE
    | _HISTORY_TRANSCRIPT_AVAILABLE
    | _HISTORY_CHOICE_REQUIRED
    | _HISTORY_CODEX_PROMPT
)


class UpdateKind(IntEnum):
    KEYFRAME = 1
    PATCH = 2


class OutputKind(IntEnum):
    SCREEN = 1
    HISTORY = 2
    HISTORY_BATCH = 3
    CLAUDE_HISTORY_POLICY = 4
    CLIPBOARD = 5
    PATH_RESULT = 6
    PATH_OPEN_RESULT = 7
    IMAGE_PASTE_RESULT = 8
    BELL = 9


class InputKind(IntEnum):
    BYTES = 1
    RESIZE = 2
    REQUEST_KEYFRAME = 3
    REQUEST_HISTORY = 4
    PREFETCH_HISTORY = 5
    HEARTBEAT = 6
    SET_CLAUDE_HISTORY = 7
    RESOLVE_PATH = 8
    OPEN_PATH = 9
    IMAGE_BEGIN = 10
    IMAGE_CHUNK = 11
    IMAGE_COMMIT = 12
    IMAGE_CANCEL = 13


class PathKind(IntEnum):
    """Bounded remote filesystem classification for an explicit click."""

    UNAVAILABLE = 0
    FILE = 1
    DIRECTORY = 2
    OTHER = 3


class PathOpenPolicy(IntEnum):
    ASK = 0
    INTERNAL = 1
    EXTERNAL = 2


class TerminalMode(IntFlag):
    """Allowlisted modes the outer terminal must mirror for correct input."""

    NONE = 0
    BRACKETED_PASTE = 1 << 0
    FOCUS_EVENTS = 1 << 1


KNOWN_TERMINAL_MODES = TerminalMode.BRACKETED_PASTE | TerminalMode.FOCUS_EVENTS


class RemoteExit(IntEnum):
    """Stable process exit codes understood by the matching local client."""

    DETACHED = 10
    SOFT_QUIT = 11
    HARD_QUIT = 12


@dataclass(frozen=True)
class ScreenUpdate:
    """One keyframe or row patch in a monotonically sequenced screen stream."""

    kind: UpdateKind
    sequence: int
    width: int
    height: int
    cursor_x: int
    cursor_y: int
    cursor_visible: bool
    rows: tuple[tuple[int, bytes], ...]
    terminal_modes: TerminalMode = TerminalMode.NONE


@dataclass(frozen=True)
class HistorySnapshot:
    """A bounded, read-only pane history response for a local viewport."""

    request_id: int
    pane_id: str | None
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    lines: tuple[bytes, ...] = ()
    mouse_forwardable: bool = False
    transcript_backed: bool = False
    more_available: bool = False
    transcript_available: bool = False
    history_choice_required: bool = False
    generation: int = 0
    # Absolute half-open row coordinates in the server-owned pane timeline.
    # A zero/zero span is retained only for local synthetic callers; v17
    # servers populate it for every accepted response.
    timeline_start: int = 0
    timeline_end: int = 0
    route_generation: int = 0
    # An empty string enables Codex context when no earlier prompt was retained.
    codex_prompt_context: str | None = None
    # width covers the history overlay. Additional cells to its right
    # (including the divider) still belong to this physical tmux pane.
    native_right_width: int = 0

    def native_panel(self) -> HistorySnapshot | None:
        """Live selection bounds excluding the divider, with the same input target."""
        if not self.native_right_width:
            return None
        return HistorySnapshot(
            self.request_id, self.pane_id, self.x + self.width + 1, self.y,
            self.native_right_width - 1, self.height, mouse_forwardable=self.mouse_forwardable,
            generation=self.generation, route_generation=self.route_generation,
        )


@dataclass(frozen=True)
class HistoryBatch:
    """An atomic hot-cache refresh for every visible non-controller pane."""

    request_id: int
    snapshots: tuple[HistorySnapshot, ...] = ()


@dataclass(frozen=True)
class ClaudeHistoryPolicyResult:
    """Confirmation that the remote helper applied a history preference."""

    policy: str
    persistent: bool
    applied: bool


@dataclass(frozen=True)
class ClipboardCopy:
    """One bounded clipboard payload requested by the remote tmux client."""

    data: bytes


@dataclass(frozen=True)
class BellNotification:
    """One explicit terminal bell forwarded from the remote tmux client."""


@dataclass(frozen=True)
class PathResult:
    """One server-validated absolute remote path or an empty rejection."""

    request_id: int
    kind: PathKind
    path: str = ""
    policy: str = "ask"


@dataclass(frozen=True)
class PathOpenResult:
    """Outcome of a revalidated internal/external path-open choice."""

    request_id: int
    applied: bool
    level: str
    message: str


@dataclass(frozen=True)
class ImagePasteResult:
    """Outcome of one bounded clipboard-image transfer and pane paste."""

    request_id: int
    applied: bool
    level: str
    message: str


@dataclass(frozen=True)
class InputMessage:
    kind: InputKind
    data: bytes = b""


def _pack_rows(update: ScreenUpdate) -> bytes:
    if update.kind is UpdateKind.KEYFRAME:
        if len(update.rows) != update.height:
            raise ValueError("a keyframe must contain every row")
        expected = tuple(range(update.height))
        if tuple(index for index, _row in update.rows) != expected:
            raise ValueError("keyframe rows must be complete and ordered")
    elif len(update.rows) > update.height:
        raise ValueError("a patch contains too many rows")

    body = [struct.pack(">H", len(update.rows))]
    seen: set[int] = set()
    total = 2
    for index, row in update.rows:
        if index in seen or not 0 <= index < update.height:
            raise ValueError("invalid or duplicate screen row")
        seen.add(index)
        total += 6 + len(row)
        if total > MAX_SCREEN_BYTES:
            raise ValueError("screen update is too large")
        body.extend((struct.pack(">HI", index, len(row)), row))
    return b"".join(body)


def encode_update(update: ScreenUpdate) -> bytes:
    if not 1 <= update.width <= MAX_WIDTH or not 1 <= update.height <= MAX_HEIGHT:
        raise ValueError("invalid screen geometry")
    if not 0 <= update.sequence <= 0xFFFFFFFF:
        raise ValueError("invalid screen sequence")
    if int(update.terminal_modes) & ~int(KNOWN_TERMINAL_MODES):
        raise ValueError("unknown terminal mode")
    raw_rows = _pack_rows(update)
    compressed = zlib.compress(raw_rows, level=3)
    metadata = _UPDATE_METADATA.pack(
        int(update.kind),
        update.sequence,
        update.width,
        update.height,
        min(update.cursor_x, update.width - 1),
        min(update.cursor_y, update.height - 1),
        int(update.cursor_visible),
        int(update.terminal_modes),
        len(raw_rows),
    )
    payload = bytes((int(OutputKind.SCREEN),)) + metadata + compressed
    if len(payload) > MAX_WIRE_BYTES:
        raise ValueError("compressed screen update is too large")
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def _pack_history_lines(lines: tuple[bytes, ...]) -> bytes:
    if len(lines) > MAX_HISTORY_LINES:
        raise ValueError("too many history lines")
    body = [struct.pack(">H", len(lines))]
    total = 2
    for line in lines:
        total += 4 + len(line)
        if total > MAX_SCREEN_BYTES:
            raise ValueError("history snapshot is too large")
        body.extend((struct.pack(">I", len(line)), line))
    return b"".join(body)


def _pack_history_content(snapshot: HistorySnapshot) -> bytes:
    lines = _pack_history_lines(snapshot.lines)
    if snapshot.codex_prompt_context is None:
        return lines
    label = snapshot.codex_prompt_context.encode("utf-8")
    if len(label) > MAX_HISTORY_PROMPT_BYTES or not all(
        char.isprintable() for char in snapshot.codex_prompt_context
    ):
        raise ValueError("invalid Codex history prompt")
    return lines + struct.pack(">H", len(label)) + label


def _history_capabilities(snapshot: HistorySnapshot) -> int:
    capabilities = (
        (_HISTORY_MOUSE_FORWARDABLE if snapshot.mouse_forwardable else 0)
        | (_HISTORY_TRANSCRIPT_BACKED if snapshot.transcript_backed else 0)
        | (_HISTORY_MORE_AVAILABLE if snapshot.more_available else 0)
        | (_HISTORY_TRANSCRIPT_AVAILABLE if snapshot.transcript_available else 0)
        | (_HISTORY_CHOICE_REQUIRED if snapshot.history_choice_required else 0)
        | (_HISTORY_CODEX_PROMPT if snapshot.codex_prompt_context is not None else 0)
    )
    _validate_history_capabilities(capabilities)
    return capabilities


def _validate_history_capabilities(capabilities: int) -> None:
    transcript_available = bool(capabilities & _HISTORY_TRANSCRIPT_AVAILABLE)
    transcript_backed = bool(capabilities & _HISTORY_TRANSCRIPT_BACKED)
    choice_required = bool(capabilities & _HISTORY_CHOICE_REQUIRED)
    if (
        capabilities & ~_KNOWN_HISTORY_CAPABILITIES
        or (transcript_backed or choice_required)
        and not transcript_available
        or (transcript_backed or capabilities & _HISTORY_CODEX_PROMPT)
        and choice_required
    ):
        raise ValueError("invalid history capabilities")


def _validate_history_timeline(snapshot: HistorySnapshot) -> None:
    if snapshot.native_right_width and not (
        snapshot.transcript_backed and snapshot.codex_prompt_context is not None
        and 2 <= snapshot.native_right_width <= MAX_WIDTH - snapshot.x - snapshot.width
    ):
        raise ValueError("invalid native sidebar width")
    if not (
        0 <= snapshot.timeline_start <= 0xFFFFFFFFFFFFFFFF
        and 0 <= snapshot.timeline_end <= 0xFFFFFFFFFFFFFFFF
    ):
        raise ValueError("invalid history timeline")
    if snapshot.timeline_start == snapshot.timeline_end == 0:
        return
    if (
        snapshot.timeline_end < snapshot.timeline_start
        or snapshot.timeline_end - snapshot.timeline_start != len(snapshot.lines)
    ):
        raise ValueError("history timeline does not match its rows")


def encode_history_snapshot(snapshot: HistorySnapshot) -> bytes:
    if not 0 <= snapshot.request_id <= 0xFFFFFFFF:
        raise ValueError("invalid history request identity")
    if snapshot.pane_id is None:
        if any(
            (
                snapshot.x,
                snapshot.y,
                snapshot.width,
                snapshot.height,
                snapshot.lines,
                snapshot.mouse_forwardable,
                snapshot.transcript_backed,
                snapshot.more_available,
                snapshot.transcript_available,
                snapshot.history_choice_required,
                snapshot.generation,
                snapshot.route_generation,
                snapshot.timeline_start,
                snapshot.timeline_end,
                snapshot.codex_prompt_context is not None,
                snapshot.native_right_width,
            )
        ):
            raise ValueError("a rejected history response must be empty")
        pane_number = 0
    else:
        if not snapshot.pane_id.startswith("%") or not snapshot.pane_id[1:].isdigit():
            raise ValueError("invalid history pane identity")
        pane_number = int(snapshot.pane_id[1:])
        if not 0 < pane_number <= 0xFFFFFFFF:
            raise ValueError("invalid history pane identity")
        if (
            not 1 <= snapshot.width <= MAX_WIDTH
            or not 1 <= snapshot.height <= MAX_HEIGHT
        ):
            raise ValueError("invalid history geometry")
        if not 0 <= snapshot.x < MAX_WIDTH or not 0 <= snapshot.y < MAX_HEIGHT:
            raise ValueError("invalid history position")
        if len(snapshot.lines) < snapshot.height:
            raise ValueError("history snapshot is shorter than its viewport")
        if not 0 <= snapshot.generation <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError("invalid history generation")
        if not 0 <= snapshot.route_generation <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError("invalid history route generation")
        _validate_history_timeline(snapshot)
    raw_lines = _pack_history_content(snapshot)
    compressed = zlib.compress(raw_lines, level=3)
    metadata = _HISTORY_METADATA.pack(
        snapshot.request_id,
        pane_number,
        snapshot.x,
        snapshot.y,
        snapshot.width,
        snapshot.height,
        _history_capabilities(snapshot),
        snapshot.native_right_width,
        snapshot.generation,
        snapshot.route_generation,
        snapshot.timeline_start,
        snapshot.timeline_end,
        len(raw_lines),
    )
    payload = bytes((int(OutputKind.HISTORY),)) + metadata + compressed
    if len(payload) > MAX_WIRE_BYTES:
        raise ValueError("compressed history snapshot is too large")
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_history_batch(batch: HistoryBatch) -> bytes:
    if not 0 <= batch.request_id <= 0xFFFFFFFF:
        raise ValueError("invalid history request identity")
    if len(batch.snapshots) > MAX_HISTORY_PANES:
        raise ValueError("too many history panes")
    raw_parts = [struct.pack(">H", len(batch.snapshots))]
    total = 2
    seen: set[str] = set()
    for snapshot in batch.snapshots:
        if snapshot.request_id != batch.request_id or snapshot.pane_id is None:
            raise ValueError("invalid batched history snapshot")
        if snapshot.pane_id in seen:
            raise ValueError("duplicate history pane")
        seen.add(snapshot.pane_id)
        if not snapshot.pane_id.startswith("%") or not snapshot.pane_id[1:].isdigit():
            raise ValueError("invalid history pane identity")
        pane_number = int(snapshot.pane_id[1:])
        if not 0 < pane_number <= 0xFFFFFFFF:
            raise ValueError("invalid history pane identity")
        if (
            not 1 <= snapshot.width <= MAX_WIDTH
            or not 1 <= snapshot.height <= MAX_HEIGHT
        ):
            raise ValueError("invalid history geometry")
        if not 0 <= snapshot.x < MAX_WIDTH or not 0 <= snapshot.y < MAX_HEIGHT:
            raise ValueError("invalid history position")
        if len(snapshot.lines) < snapshot.height:
            raise ValueError("history snapshot is shorter than its viewport")
        if not 0 <= snapshot.generation <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError("invalid history generation")
        if not 0 <= snapshot.route_generation <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError("invalid history route generation")
        _validate_history_timeline(snapshot)
        packed_lines = _pack_history_content(snapshot)
        pane_metadata = _HISTORY_PANE_METADATA.pack(
            pane_number,
            snapshot.x,
            snapshot.y,
            snapshot.width,
            snapshot.height,
            _history_capabilities(snapshot),
            snapshot.native_right_width,
            snapshot.generation,
            snapshot.route_generation,
            snapshot.timeline_start,
            snapshot.timeline_end,
        )
        total += len(pane_metadata) + len(packed_lines)
        if total > MAX_SCREEN_BYTES:
            raise ValueError("history batch is too large")
        raw_parts.extend((pane_metadata, packed_lines))
    raw = b"".join(raw_parts)
    compressed = zlib.compress(raw, level=3)
    metadata = _HISTORY_BATCH_METADATA.pack(batch.request_id, len(raw))
    payload = bytes((int(OutputKind.HISTORY_BATCH),)) + metadata + compressed
    if len(payload) > MAX_WIRE_BYTES:
        raise ValueError("compressed history batch is too large")
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_claude_history_policy_result(
    policy: str,
    *,
    persistent: bool,
    applied: bool,
) -> bytes:
    values = {"local": 1, "native": 2}
    if (
        policy not in values
        or not isinstance(persistent, bool)
        or not isinstance(applied, bool)
    ):
        raise ValueError("invalid Claude history policy")
    payload = bytes(
        (
            int(OutputKind.CLAUDE_HISTORY_POLICY),
            values[policy],
            int(persistent),
            int(applied),
        )
    )
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_clipboard_copy(data: bytes) -> bytes:
    if not isinstance(data, bytes) or not data or len(data) > MAX_CLIPBOARD_BYTES:
        raise ValueError("invalid clipboard payload")
    payload = bytes((int(OutputKind.CLIPBOARD),)) + data
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_bell() -> bytes:
    payload = bytes((int(OutputKind.BELL),))
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_path_result(result: PathResult) -> bytes:
    if not 0 <= result.request_id <= 0xFFFFFFFF:
        raise ValueError("invalid path request identity")
    encoded = result.path.encode("utf-8")
    if result.kind is PathKind.UNAVAILABLE:
        if encoded:
            raise ValueError("an unavailable path result must be empty")
    elif not encoded or len(encoded) > MAX_PATH_BYTES or b"\x00" in encoded:
        raise ValueError("invalid resolved path")
    payload = (
        bytes((int(OutputKind.PATH_RESULT),))
        + _PATH_RESULT.pack(
            result.request_id,
            int(result.kind),
            int(_path_open_policy(result.policy)),
            len(encoded),
        )
        + encoded
    )
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_path_open_result(result: PathOpenResult) -> bytes:
    levels = {"info": 0, "success": 1, "warning": 2, "error": 3}
    if (
        not 0 <= result.request_id <= 0xFFFFFFFF
        or result.level not in levels
        or not isinstance(result.applied, bool)
    ):
        raise ValueError("invalid path-open result")
    encoded = result.message.encode("utf-8")
    if not encoded or len(encoded) > 4096 or b"\x00" in encoded:
        raise ValueError("invalid path-open result message")
    payload = (
        bytes((int(OutputKind.PATH_OPEN_RESULT),))
        + _PATH_OPEN_RESULT.pack(
            result.request_id,
            int(result.applied),
            levels[result.level],
            len(encoded),
        )
        + encoded
    )
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_image_paste_result(result: ImagePasteResult) -> bytes:
    levels = {"info": 0, "success": 1, "warning": 2, "error": 3}
    if (
        not 0 <= result.request_id <= 0xFFFFFFFF
        or result.level not in levels
        or not isinstance(result.applied, bool)
    ):
        raise ValueError("invalid image-paste result")
    encoded = result.message.encode("utf-8")
    if (
        not encoded
        or len(encoded) > MAX_IMAGE_RESULT_BYTES
        or b"\x00" in encoded
    ):
        raise ValueError("invalid image-paste result message")
    payload = (
        bytes((int(OutputKind.IMAGE_PASTE_RESULT),))
        + _IMAGE_RESULT.pack(
            result.request_id,
            int(result.applied),
            levels[result.level],
            len(encoded),
        )
        + encoded
    )
    return DISPLAY_MAGIC + struct.pack(">I", len(payload)) + payload


def _path_open_policy(policy: str) -> PathOpenPolicy:
    values = {
        "ask": PathOpenPolicy.ASK,
        "internal": PathOpenPolicy.INTERNAL,
        "external": PathOpenPolicy.EXTERNAL,
    }
    try:
        return values[policy]
    except KeyError as exc:
        raise ValueError("invalid path-open policy") from exc


def _decode_path_open_policy(value: int, *, allow_ask: bool = True) -> str:
    values = {
        int(PathOpenPolicy.ASK): "ask",
        int(PathOpenPolicy.INTERNAL): "internal",
        int(PathOpenPolicy.EXTERNAL): "external",
    }
    if value not in values or (not allow_ask and value == int(PathOpenPolicy.ASK)):
        raise ValueError("invalid path-open policy")
    return values[value]


def _decompress_rows(data: bytes, expected_size: int) -> bytes:
    if not 0 <= expected_size <= MAX_SCREEN_BYTES:
        raise ValueError("invalid decompressed screen size")
    inflater = zlib.decompressobj()
    raw = inflater.decompress(data, expected_size + 1)
    if (
        len(raw) != expected_size
        or inflater.unconsumed_tail
        or not inflater.eof
        or inflater.unused_data
    ):
        raise ValueError("invalid compressed screen update")
    return raw


def _unpack_rows(raw: bytes, height: int) -> tuple[tuple[int, bytes], ...]:
    if len(raw) < 2:
        raise ValueError("truncated screen rows")
    count = struct.unpack(">H", raw[:2])[0]
    if count > height:
        raise ValueError("too many screen rows")
    offset = 2
    rows: list[tuple[int, bytes]] = []
    seen: set[int] = set()
    for _ in range(count):
        if len(raw) - offset < 6:
            raise ValueError("truncated screen row header")
        index, size = struct.unpack(">HI", raw[offset : offset + 6])
        offset += 6
        if index >= height or index in seen or size > len(raw) - offset:
            raise ValueError("invalid screen row")
        seen.add(index)
        rows.append((index, raw[offset : offset + size]))
        offset += size
    if offset != len(raw):
        raise ValueError("trailing screen row data")
    return tuple(rows)


def _unpack_history_content(
    raw: bytes, offset: int, capabilities: int,
) -> tuple[tuple[bytes, ...], str | None, int]:
    lines, offset = _unpack_history_lines_at(raw, offset)
    if not capabilities & _HISTORY_CODEX_PROMPT:
        return lines, None, offset
    if len(raw) - offset < 2:
        raise ValueError("truncated Codex history prompt")
    size, = struct.unpack_from(">H", raw, offset)
    offset += 2
    if size > MAX_HISTORY_PROMPT_BYTES or size > len(raw) - offset:
        raise ValueError("invalid Codex history prompt size")
    label = raw[offset:offset + size].decode("utf-8")
    if not all(char.isprintable() for char in label):
        raise ValueError("invalid Codex history prompt")
    return lines, label, offset + size


def _unpack_history_lines_at(
    raw: bytes,
    offset: int,
) -> tuple[tuple[bytes, ...], int]:
    if len(raw) - offset < 2:
        raise ValueError("truncated history lines")
    count = struct.unpack(">H", raw[offset : offset + 2])[0]
    if count > MAX_HISTORY_LINES:
        raise ValueError("too many history lines")
    offset += 2
    lines: list[bytes] = []
    for _ in range(count):
        if len(raw) - offset < 4:
            raise ValueError("truncated history line header")
        size = struct.unpack(">I", raw[offset : offset + 4])[0]
        offset += 4
        if size > len(raw) - offset:
            raise ValueError("invalid history line")
        lines.append(raw[offset : offset + size])
        offset += size
    return tuple(lines), offset


class ServerMessageDecoder:
    """Decode bounded screen/history messages while tolerating an SSH banner."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(
        self,
        data: bytes,
    ) -> list[
        ScreenUpdate
        | HistorySnapshot
        | HistoryBatch
        | ClaudeHistoryPolicyResult
        | ClipboardCopy
        | PathResult
        | PathOpenResult
        | ImagePasteResult
    ]:
        self._buffer.extend(data)
        messages: list[
            ScreenUpdate
            | HistorySnapshot
            | HistoryBatch
            | ClaudeHistoryPolicyResult
            | ClipboardCopy
            | PathResult
            | PathOpenResult
            | ImagePasteResult
        ] = []
        header_size = len(DISPLAY_MAGIC) + LENGTH_BYTES
        while True:
            marker = self._buffer.find(DISPLAY_MAGIC)
            if marker < 0:
                keep = min(len(self._buffer), len(DISPLAY_MAGIC) - 1)
                if len(self._buffer) > keep:
                    del self._buffer[:-keep]
                return messages
            if marker:
                del self._buffer[:marker]
            if len(self._buffer) < header_size:
                return messages
            payload_size = struct.unpack(
                ">I", self._buffer[len(DISPLAY_MAGIC) : header_size]
            )[0]
            if not 1 <= payload_size <= MAX_WIRE_BYTES:
                del self._buffer[0]
                continue
            packet_size = header_size + payload_size
            if len(self._buffer) < packet_size:
                return messages
            payload = bytes(self._buffer[header_size:packet_size])
            del self._buffer[:packet_size]
            try:
                output_kind = OutputKind(payload[0])
                body = payload[1:]
                if output_kind is OutputKind.HISTORY:
                    if len(body) < _HISTORY_METADATA.size:
                        raise ValueError("truncated history metadata")
                    (
                        request_id,
                        pane_number,
                        x,
                        y,
                        width,
                        height,
                        raw_capabilities,
                        native_right_width,
                        generation,
                        route_generation,
                        timeline_start,
                        timeline_end,
                        raw_size,
                    ) = _HISTORY_METADATA.unpack(body[: _HISTORY_METADATA.size])
                    _validate_history_capabilities(raw_capabilities)
                    raw_lines = _decompress_rows(
                        body[_HISTORY_METADATA.size :], raw_size
                    )
                    lines, prompt_context, end = _unpack_history_content(
                        raw_lines, 0, raw_capabilities)
                    if end != len(raw_lines):
                        raise ValueError("trailing history data")
                    if pane_number == 0:
                        if any(
                            (
                                x,
                                y,
                                width,
                                height,
                                lines,
                                raw_capabilities,
                                native_right_width,
                                generation,
                                route_generation,
                                timeline_start,
                                timeline_end,
                            )
                        ):
                            raise ValueError("invalid rejected history response")
                        pane_id = None
                    else:
                        if not 1 <= width <= MAX_WIDTH or not 1 <= height <= MAX_HEIGHT:
                            raise ValueError("invalid history geometry")
                        if not 0 <= x < MAX_WIDTH or not 0 <= y < MAX_HEIGHT:
                            raise ValueError("invalid history position")
                        if len(lines) < height:
                            raise ValueError("incomplete history viewport")
                        pane_id = f"%{pane_number}"
                    snapshot = HistorySnapshot(
                        request_id=request_id,
                        pane_id=pane_id,
                        x=x,
                        y=y,
                        width=width,
                        height=height,
                        lines=lines,
                        mouse_forwardable=bool(
                            raw_capabilities & _HISTORY_MOUSE_FORWARDABLE
                        ),
                        transcript_backed=bool(
                            raw_capabilities & _HISTORY_TRANSCRIPT_BACKED
                        ),
                        more_available=bool(raw_capabilities & _HISTORY_MORE_AVAILABLE),
                        transcript_available=bool(
                            raw_capabilities & _HISTORY_TRANSCRIPT_AVAILABLE
                        ),
                        history_choice_required=bool(
                            raw_capabilities & _HISTORY_CHOICE_REQUIRED
                        ),
                        generation=generation,
                        route_generation=route_generation,
                        timeline_start=timeline_start,
                        timeline_end=timeline_end,
                        codex_prompt_context=prompt_context,
                        native_right_width=native_right_width,
                    )
                    if pane_id is not None:
                        _validate_history_timeline(snapshot)
                    messages.append(snapshot)
                    continue
                if output_kind is OutputKind.HISTORY_BATCH:
                    if len(body) < _HISTORY_BATCH_METADATA.size:
                        raise ValueError("truncated history batch metadata")
                    request_id, raw_size = _HISTORY_BATCH_METADATA.unpack(
                        body[: _HISTORY_BATCH_METADATA.size]
                    )
                    raw = _decompress_rows(
                        body[_HISTORY_BATCH_METADATA.size :], raw_size
                    )
                    if len(raw) < 2:
                        raise ValueError("truncated history batch")
                    pane_count = struct.unpack(">H", raw[:2])[0]
                    if pane_count > MAX_HISTORY_PANES:
                        raise ValueError("too many history panes")
                    offset = 2
                    snapshots: list[HistorySnapshot] = []
                    seen: set[int] = set()
                    for _ in range(pane_count):
                        if len(raw) - offset < _HISTORY_PANE_METADATA.size:
                            raise ValueError("truncated history pane metadata")
                        (
                            pane_number,
                            x,
                            y,
                            width,
                            height,
                            raw_capabilities,
                            native_right_width,
                            generation,
                            route_generation,
                            timeline_start,
                            timeline_end,
                        ) = _HISTORY_PANE_METADATA.unpack(
                            raw[offset : offset + _HISTORY_PANE_METADATA.size]
                        )
                        offset += _HISTORY_PANE_METADATA.size
                        if pane_number == 0 or pane_number in seen:
                            raise ValueError("invalid history pane identity")
                        _validate_history_capabilities(raw_capabilities)
                        seen.add(pane_number)
                        if not 1 <= width <= MAX_WIDTH or not 1 <= height <= MAX_HEIGHT:
                            raise ValueError("invalid history geometry")
                        if not 0 <= x < MAX_WIDTH or not 0 <= y < MAX_HEIGHT:
                            raise ValueError("invalid history position")
                        lines, prompt_context, offset = _unpack_history_content(
                            raw, offset, raw_capabilities)
                        if len(lines) < height:
                            raise ValueError("incomplete history viewport")
                        snapshot = HistorySnapshot(
                            request_id=request_id,
                            pane_id=f"%{pane_number}",
                            x=x,
                            y=y,
                            width=width,
                            height=height,
                            lines=lines,
                            mouse_forwardable=bool(
                                raw_capabilities & _HISTORY_MOUSE_FORWARDABLE
                            ),
                            transcript_backed=bool(
                                raw_capabilities & _HISTORY_TRANSCRIPT_BACKED
                            ),
                            more_available=bool(
                                raw_capabilities & _HISTORY_MORE_AVAILABLE
                            ),
                            transcript_available=bool(
                                raw_capabilities & _HISTORY_TRANSCRIPT_AVAILABLE
                            ),
                            history_choice_required=bool(
                                raw_capabilities & _HISTORY_CHOICE_REQUIRED
                            ),
                            generation=generation,
                            route_generation=route_generation,
                            timeline_start=timeline_start,
                            timeline_end=timeline_end,
                            codex_prompt_context=prompt_context,
                            native_right_width=native_right_width,
                        )
                        _validate_history_timeline(snapshot)
                        snapshots.append(snapshot)
                    if offset != len(raw):
                        raise ValueError("trailing history batch data")
                    messages.append(HistoryBatch(request_id, tuple(snapshots)))
                    continue
                if output_kind is OutputKind.CLAUDE_HISTORY_POLICY:
                    if len(body) != 3 or body[1] not in (0, 1) or body[2] not in (0, 1):
                        raise ValueError("invalid Claude history result")
                    messages.append(
                        ClaudeHistoryPolicyResult(
                            policy=decode_claude_history_policy(body[:1]),
                            persistent=bool(body[1]),
                            applied=bool(body[2]),
                        )
                    )
                    continue
                if output_kind is OutputKind.CLIPBOARD:
                    if not 1 <= len(body) <= MAX_CLIPBOARD_BYTES:
                        raise ValueError("invalid clipboard payload")
                    messages.append(ClipboardCopy(body))
                    continue
                if output_kind is OutputKind.BELL:
                    if body:
                        raise ValueError("invalid bell payload")
                    messages.append(BellNotification())
                    continue
                if output_kind is OutputKind.PATH_RESULT:
                    if len(body) < _PATH_RESULT.size:
                        raise ValueError("truncated path result")
                    request_id, raw_kind, raw_policy, size = _PATH_RESULT.unpack(
                        body[: _PATH_RESULT.size]
                    )
                    kind = PathKind(raw_kind)
                    policy = _decode_path_open_policy(raw_policy)
                    encoded = body[_PATH_RESULT.size :]
                    if len(encoded) != size or size > MAX_PATH_BYTES:
                        raise ValueError("invalid path result size")
                    path = encoded.decode("utf-8")
                    if kind is PathKind.UNAVAILABLE:
                        if path:
                            raise ValueError("invalid unavailable path result")
                    elif not path or "\x00" in path:
                        raise ValueError("invalid resolved path")
                    messages.append(PathResult(request_id, kind, path, policy))
                    continue
                if output_kind is OutputKind.PATH_OPEN_RESULT:
                    if len(body) < _PATH_OPEN_RESULT.size:
                        raise ValueError("truncated path-open result")
                    request_id, applied, raw_level, size = _PATH_OPEN_RESULT.unpack(
                        body[: _PATH_OPEN_RESULT.size]
                    )
                    levels = {
                        0: "info",
                        1: "success",
                        2: "warning",
                        3: "error",
                    }
                    encoded = body[_PATH_OPEN_RESULT.size :]
                    if (
                        applied not in (0, 1)
                        or raw_level not in levels
                        or len(encoded) != size
                        or not 1 <= size <= 4096
                        or b"\x00" in encoded
                    ):
                        raise ValueError("invalid path-open result")
                    messages.append(
                        PathOpenResult(
                            request_id,
                            bool(applied),
                            levels[raw_level],
                            encoded.decode("utf-8"),
                        )
                    )
                    continue
                if output_kind is OutputKind.IMAGE_PASTE_RESULT:
                    if len(body) < _IMAGE_RESULT.size:
                        raise ValueError("truncated image-paste result")
                    request_id, applied, raw_level, size = _IMAGE_RESULT.unpack(
                        body[: _IMAGE_RESULT.size]
                    )
                    levels = {
                        0: "info",
                        1: "success",
                        2: "warning",
                        3: "error",
                    }
                    encoded = body[_IMAGE_RESULT.size :]
                    if (
                        applied not in (0, 1)
                        or raw_level not in levels
                        or len(encoded) != size
                        or not 1 <= size <= MAX_IMAGE_RESULT_BYTES
                        or b"\x00" in encoded
                    ):
                        raise ValueError("invalid image-paste result")
                    messages.append(
                        ImagePasteResult(
                            request_id,
                            bool(applied),
                            levels[raw_level],
                            encoded.decode("utf-8"),
                        )
                    )
                    continue
                if len(body) < _UPDATE_METADATA.size:
                    raise ValueError("truncated screen metadata")
                (
                    raw_kind,
                    sequence,
                    width,
                    height,
                    cursor_x,
                    cursor_y,
                    visible,
                    raw_modes,
                    raw_size,
                ) = _UPDATE_METADATA.unpack(body[: _UPDATE_METADATA.size])
                kind = UpdateKind(raw_kind)
                if not 1 <= width <= MAX_WIDTH or not 1 <= height <= MAX_HEIGHT:
                    raise ValueError("invalid screen geometry")
                if raw_modes & ~int(KNOWN_TERMINAL_MODES):
                    raise ValueError("unknown terminal mode")
                terminal_modes = TerminalMode(raw_modes)
                raw_rows = _decompress_rows(body[_UPDATE_METADATA.size :], raw_size)
                rows = _unpack_rows(raw_rows, height)
                if kind is UpdateKind.KEYFRAME and (
                    len(rows) != height
                    or tuple(index for index, _row in rows) != tuple(range(height))
                ):
                    raise ValueError("incomplete keyframe")
            except (ValueError, struct.error, zlib.error):
                # The packet is already length-delimited. Drop it rather than
                # exposing untrusted compressed or malformed row data.
                continue
            messages.append(
                ScreenUpdate(
                    kind=kind,
                    sequence=sequence,
                    width=width,
                    height=height,
                    cursor_x=min(cursor_x, width - 1),
                    cursor_y=min(cursor_y, height - 1),
                    cursor_visible=bool(visible),
                    rows=rows,
                    terminal_modes=terminal_modes,
                )
            )


class ScreenUpdateDecoder:
    """Compatibility view which ignores v17 control-response messages."""

    def __init__(self) -> None:
        self._decoder = ServerMessageDecoder()

    def feed(self, data: bytes) -> list[ScreenUpdate]:
        return [
            message
            for message in self._decoder.feed(data)
            if isinstance(message, ScreenUpdate)
        ]


def _encode_input_message(kind: InputKind, data: bytes) -> bytes:
    payload = bytes((int(kind),)) + data
    if len(payload) > MAX_INPUT_BYTES:
        raise ValueError("input message is too large")
    return INPUT_MAGIC + struct.pack(">I", len(payload)) + payload


def encode_input(data: bytes) -> bytes:
    if not data or len(data) >= MAX_INPUT_BYTES:
        raise ValueError("input frame must contain 1 to 65534 bytes")
    return _encode_input_message(InputKind.BYTES, data)


def encode_resize(width: int, height: int) -> bytes:
    if not 40 <= width <= MAX_WIDTH or not 12 <= height <= MAX_HEIGHT:
        raise ValueError("invalid terminal geometry")
    return _encode_input_message(InputKind.RESIZE, struct.pack(">HH", width, height))


def encode_keyframe_request() -> bytes:
    return _encode_input_message(InputKind.REQUEST_KEYFRAME, b"")


def encode_heartbeat() -> bytes:
    return _encode_input_message(InputKind.HEARTBEAT, b"")


def _image_pane_number(pane_id: str) -> int:
    if (
        not pane_id.startswith("%")
        or not pane_id[1:].isdigit()
        or not 0 < int(pane_id[1:]) <= 0xFFFFFFFF
    ):
        raise ValueError("invalid image pane identity")
    return int(pane_id[1:])


def encode_image_begin(
    request_id: int,
    pane_id: str,
    generation: int,
    total_bytes: int,
    digest: bytes,
) -> bytes:
    if (
        not 1 <= request_id <= 0xFFFFFFFF
        or not 0 <= generation <= 0xFFFFFFFFFFFFFFFF
        or not 33 <= total_bytes <= MAX_IMAGE_BYTES
        or not isinstance(digest, bytes)
        or len(digest) != 32
    ):
        raise ValueError("invalid image upload metadata")
    return _encode_input_message(
        InputKind.IMAGE_BEGIN,
        _IMAGE_BEGIN.pack(
            request_id,
            _image_pane_number(pane_id),
            generation,
            total_bytes,
            digest,
        ),
    )


def decode_image_begin(data: bytes) -> tuple[int, str, int, int, bytes]:
    if len(data) != _IMAGE_BEGIN.size:
        raise ValueError("invalid image upload metadata")
    request_id, pane_number, generation, total_bytes, digest = _IMAGE_BEGIN.unpack(data)
    if (
        request_id == 0
        or pane_number == 0
        or not 33 <= total_bytes <= MAX_IMAGE_BYTES
    ):
        raise ValueError("invalid image upload metadata")
    return request_id, f"%{pane_number}", generation, total_bytes, digest


def encode_image_chunk(request_id: int, offset: int, data: bytes) -> bytes:
    if (
        not 1 <= request_id <= 0xFFFFFFFF
        or not 0 <= offset <= MAX_IMAGE_BYTES
        or not isinstance(data, bytes)
        or not 1 <= len(data) <= MAX_IMAGE_CHUNK_BYTES
        or offset + len(data) > MAX_IMAGE_BYTES
    ):
        raise ValueError("invalid image upload chunk")
    return _encode_input_message(
        InputKind.IMAGE_CHUNK,
        _IMAGE_CHUNK.pack(request_id, offset) + data,
    )


def decode_image_chunk(data: bytes) -> tuple[int, int, bytes]:
    if len(data) <= _IMAGE_CHUNK.size:
        raise ValueError("invalid image upload chunk")
    request_id, offset = _IMAGE_CHUNK.unpack(data[: _IMAGE_CHUNK.size])
    chunk = data[_IMAGE_CHUNK.size :]
    if (
        request_id == 0
        or not 1 <= len(chunk) <= MAX_IMAGE_CHUNK_BYTES
        or offset + len(chunk) > MAX_IMAGE_BYTES
    ):
        raise ValueError("invalid image upload chunk")
    return request_id, offset, chunk


def encode_image_commit(request_id: int) -> bytes:
    if not 1 <= request_id <= 0xFFFFFFFF:
        raise ValueError("invalid image upload identity")
    return _encode_input_message(InputKind.IMAGE_COMMIT, _IMAGE_COMMIT.pack(request_id))


def encode_image_cancel(request_id: int) -> bytes:
    if not 1 <= request_id <= 0xFFFFFFFF:
        raise ValueError("invalid image upload identity")
    return _encode_input_message(InputKind.IMAGE_CANCEL, _IMAGE_COMMIT.pack(request_id))


def decode_image_identity(data: bytes) -> int:
    if len(data) != _IMAGE_COMMIT.size:
        raise ValueError("invalid image upload identity")
    request_id = _IMAGE_COMMIT.unpack(data)[0]
    if request_id == 0:
        raise ValueError("invalid image upload identity")
    return request_id


def encode_claude_history_policy(
    policy: str,
    *,
    persistent: bool = True,
) -> bytes:
    values = {
        ("local", True): 1,
        ("native", True): 2,
        ("local", False): 3,
        ("native", False): 4,
    }
    if (policy, persistent) not in values:
        raise ValueError("invalid Claude history policy")
    return _encode_input_message(
        InputKind.SET_CLAUDE_HISTORY, bytes((values[(policy, persistent)],))
    )


def encode_path_request(request_id: int, pane_id: str, path: str) -> bytes:
    if not 0 <= request_id <= 0xFFFFFFFF:
        raise ValueError("invalid path request identity")
    if (
        not pane_id.startswith("%")
        or not pane_id[1:].isdigit()
        or not 0 < int(pane_id[1:]) <= 0xFFFFFFFF
    ):
        raise ValueError("invalid path pane identity")
    encoded = path.encode("utf-8")
    if (
        not encoded
        or len(encoded) > MAX_PATH_BYTES
        or b"\x00" in encoded
        or b"\n" in encoded
        or b"\r" in encoded
    ):
        raise ValueError("invalid remote path")
    return _encode_input_message(
        InputKind.RESOLVE_PATH,
        _PATH_REQUEST.pack(
            request_id,
            int(pane_id[1:]),
            len(encoded),
        )
        + encoded,
    )


def encode_path_open_request(
    request_id: int,
    pane_id: str,
    path: str,
    *,
    policy: str,
    persistent: bool,
    line: int | None = None,
    column: int | None = None,
) -> bytes:
    if not isinstance(persistent, bool):
        raise ValueError("invalid path-open persistence")
    if policy not in {"internal", "external"}:
        raise ValueError("invalid path-open policy")
    if line is not None and (
        not isinstance(line, int)
        or isinstance(line, bool)
        or not 1 <= line <= 0xFFFFFFFF
    ):
        raise ValueError("invalid path-open line")
    if column is not None and (
        line is None
        or not isinstance(column, int)
        or isinstance(column, bool)
        or not 1 <= column <= 0xFFFFFFFF
    ):
        raise ValueError("invalid path-open column")
    # Reuse the path request's strict identity and text validation.
    encoded_request = encode_path_request(request_id, pane_id, path)
    header = len(INPUT_MAGIC) + LENGTH_BYTES + 1
    raw = encoded_request[header:]
    path_request_id, pane_number, size = _PATH_REQUEST.unpack(raw[: _PATH_REQUEST.size])
    encoded = raw[_PATH_REQUEST.size :]
    payload = (
        _PATH_OPEN_REQUEST.pack(
            path_request_id,
            pane_number,
            int(_path_open_policy(policy)),
            int(persistent),
            line or 0,
            column or 0,
            size,
        )
        + encoded
    )
    return _encode_input_message(InputKind.OPEN_PATH, payload)


def decode_path_request(data: bytes) -> tuple[int, str, str]:
    if len(data) < _PATH_REQUEST.size:
        raise ValueError("invalid path request")
    request_id, pane_number, size = _PATH_REQUEST.unpack(data[: _PATH_REQUEST.size])
    encoded = data[_PATH_REQUEST.size :]
    if (
        pane_number == 0
        or len(encoded) != size
        or not 1 <= size <= MAX_PATH_BYTES
        or b"\x00" in encoded
        or b"\n" in encoded
        or b"\r" in encoded
    ):
        raise ValueError("invalid path request")
    return request_id, f"%{pane_number}", encoded.decode("utf-8")


def decode_path_open_request(
    data: bytes,
) -> tuple[int, str, str, str, bool, int | None, int | None]:
    if len(data) < _PATH_OPEN_REQUEST.size:
        raise ValueError("invalid path-open request")
    request_id, pane_number, raw_policy, persistent, line, column, size = (
        _PATH_OPEN_REQUEST.unpack(data[: _PATH_OPEN_REQUEST.size])
    )
    encoded = data[_PATH_OPEN_REQUEST.size :]
    if (
        pane_number == 0
        or persistent not in (0, 1)
        or (line == 0 and column != 0)
        or len(encoded) != size
        or not 1 <= size <= MAX_PATH_BYTES
        or b"\x00" in encoded
        or b"\n" in encoded
        or b"\r" in encoded
    ):
        raise ValueError("invalid path-open request")
    return (
        request_id,
        f"%{pane_number}",
        encoded.decode("utf-8"),
        _decode_path_open_policy(raw_policy, allow_ask=False),
        bool(persistent),
        line or None,
        column or None,
    )


def decode_claude_history_policy(data: bytes) -> str:
    values = {1: "local", 2: "native"}
    if len(data) != 1 or data[0] not in values:
        raise ValueError("invalid Claude history policy")
    return values[data[0]]


def decode_claude_history_choice(data: bytes) -> tuple[str, bool]:
    values = {
        1: ("local", True),
        2: ("native", True),
        3: ("local", False),
        4: ("native", False),
    }
    if len(data) != 1 or data[0] not in values:
        raise ValueError("invalid Claude history choice")
    return values[data[0]]


def encode_history_request(
    request_id: int,
    x: int,
    y: int,
    max_lines: int = 2000,
) -> bytes:
    if not 0 <= request_id <= 0xFFFFFFFF:
        raise ValueError("invalid history request identity")
    if not 1 <= x <= MAX_WIDTH or not 1 <= y <= MAX_HEIGHT:
        raise ValueError("invalid history pointer position")
    if not 1 <= max_lines <= MAX_HISTORY_LINES:
        raise ValueError("invalid history line limit")
    return _encode_input_message(
        InputKind.REQUEST_HISTORY,
        _HISTORY_REQUEST.pack(request_id, x, y, max_lines),
    )


def encode_history_prefetch(request_id: int, max_lines: int = 300) -> bytes:
    if not 0 <= request_id <= 0xFFFFFFFF:
        raise ValueError("invalid history request identity")
    if not 1 <= max_lines <= MAX_PREFETCH_HISTORY_LINES:
        raise ValueError("invalid history line limit")
    return _encode_input_message(
        InputKind.PREFETCH_HISTORY,
        _PREFETCH_HISTORY_REQUEST.pack(request_id, max_lines),
    )


def decode_history_request(data: bytes) -> tuple[int, int, int, int]:
    if len(data) != _HISTORY_REQUEST.size:
        raise ValueError("invalid history request")
    request_id, x, y, max_lines = _HISTORY_REQUEST.unpack(data)
    if not 1 <= x <= MAX_WIDTH or not 1 <= y <= MAX_HEIGHT:
        raise ValueError("invalid history pointer position")
    if not 1 <= max_lines <= MAX_HISTORY_LINES:
        raise ValueError("invalid history line limit")
    return request_id, x, y, max_lines


def decode_history_prefetch(data: bytes) -> tuple[int, int]:
    if len(data) != _PREFETCH_HISTORY_REQUEST.size:
        raise ValueError("invalid history prefetch request")
    request_id, max_lines = _PREFETCH_HISTORY_REQUEST.unpack(data)
    if not 1 <= max_lines <= MAX_PREFETCH_HISTORY_LINES:
        raise ValueError("invalid history line limit")
    return request_id, max_lines


class InputFrameDecoder:
    """Decode bounded input messages from the SSH stream."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[InputMessage]:
        self._buffer.extend(data)
        messages: list[InputMessage] = []
        header_size = len(INPUT_MAGIC) + LENGTH_BYTES
        while True:
            marker = self._buffer.find(INPUT_MAGIC)
            if marker < 0:
                keep = min(len(self._buffer), len(INPUT_MAGIC) - 1)
                if len(self._buffer) > keep:
                    del self._buffer[:-keep]
                return messages
            if marker:
                del self._buffer[:marker]
            if len(self._buffer) < header_size:
                return messages
            payload_size = struct.unpack(
                ">I", self._buffer[len(INPUT_MAGIC) : header_size]
            )[0]
            if not 1 <= payload_size <= MAX_INPUT_BYTES:
                del self._buffer[0]
                continue
            packet_size = header_size + payload_size
            if len(self._buffer) < packet_size:
                return messages
            payload = bytes(self._buffer[header_size:packet_size])
            del self._buffer[:packet_size]
            try:
                kind = InputKind(payload[0])
            except ValueError:
                continue
            message_data = payload[1:]
            if (
                (kind is InputKind.BYTES and not message_data)
                or (kind is InputKind.RESIZE and len(message_data) != 4)
                or (kind is InputKind.REQUEST_KEYFRAME and message_data)
                or (kind is InputKind.HEARTBEAT and message_data)
                or (
                    kind is InputKind.SET_CLAUDE_HISTORY
                    and message_data not in (b"\x01", b"\x02", b"\x03", b"\x04")
                )
                or (
                    kind is InputKind.REQUEST_HISTORY
                    and len(message_data) != _HISTORY_REQUEST.size
                )
                or (
                    kind is InputKind.PREFETCH_HISTORY
                    and len(message_data) != _PREFETCH_HISTORY_REQUEST.size
                )
                or (
                    kind is InputKind.RESOLVE_PATH
                    and (
                        len(message_data) < _PATH_REQUEST.size
                        or len(message_data) > _PATH_REQUEST.size + MAX_PATH_BYTES
                    )
                )
                or (
                    kind is InputKind.OPEN_PATH
                    and (
                        len(message_data) < _PATH_OPEN_REQUEST.size
                        or len(message_data) > _PATH_OPEN_REQUEST.size + MAX_PATH_BYTES
                    )
                )
                or (
                    kind is InputKind.IMAGE_BEGIN
                    and len(message_data) != _IMAGE_BEGIN.size
                )
                or (
                    kind is InputKind.IMAGE_CHUNK
                    and not (
                        _IMAGE_CHUNK.size < len(message_data)
                        <= _IMAGE_CHUNK.size + MAX_IMAGE_CHUNK_BYTES
                    )
                )
                or (
                    kind in (InputKind.IMAGE_COMMIT, InputKind.IMAGE_CANCEL)
                    and len(message_data) != _IMAGE_COMMIT.size
                )
            ):
                continue
            messages.append(InputMessage(kind, message_data))
