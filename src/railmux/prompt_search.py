"""Bounded, read-only user input projections for the global session picker."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
from queue import Full, Queue
import sqlite3
import stat
from threading import Event, Thread
import time
from typing import Iterable, Iterator

from railmux import cursor_index, devin_index
from railmux.codex_transcript import _PROMPT_REQUEST_BEGIN
from railmux.models import SessionMeta
from railmux.transcript import (
    _claude_current_branch, _is_codex_preview_noise, _is_devin_system_blob, _is_real_user,
)


HOT_SOURCES = 512
_MAX_FILE = 8 * 1024 * 1024
_MAX_RECORD = 1024 * 1024
_MAX_PROMPT = 4096
_MAX_TEXT = 16384


@dataclass(frozen=True)
class PromptSource:
    provider: str
    session_id: str
    path: Path

    @classmethod
    def for_session(cls, meta: SessionMeta) -> PromptSource | None:
        # Devin resolves a JSON or SQLite source by ID in the worker.
        if meta.session_type != "devin" and meta.jsonl_path == Path():
            return None
        return cls(meta.session_type, meta.session_id, meta.jsonl_path)


@dataclass(frozen=True)
class Prompts:
    # Each line is one turn. Keep a folded copy for fast negative searches
    # without repeatedly normalizing every message on the UI thread.
    lines: tuple[str, ...]
    lower: str

    def _turn(self, terms: tuple[str, ...]) -> tuple[int, int] | None:
        if not self.lines or not terms or not all(term in self.lower for term in terms):
            return None
        for i in (0, *range(len(self.lines) - 1, 0, -1)):
            line = self.lines[i]
            folded = line.lower()
            if all(term in folded for term in terms):
                return i, min(folded.index(t) for t in terms)
        return None

    def match(self, terms: tuple[str, ...]) -> tuple[int, str] | None:
        hit = self._turn(terms)
        if hit is None:
            return None
        i, offset = hit
        rank = 0 if i == 0 else 1 if i == len(self.lines) - 1 else 2
        start = max(0, offset - 3)
        end = start + 120
        line = self.lines[i]
        return rank, ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")

    def preview(self, terms: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
        """Put the matching input first, or start with the newest saved input."""
        hit = self._turn(terms)
        if hit is None:
            return tuple(("Latest" if not n else "Earlier", line[:300])
                         for n, line in enumerate(reversed(self.lines[-3:])))
        index, offset = hit
        start = max(0, offset - 12)
        rows = [("Match", ("…" if start else "") + self.lines[index][start:start + 300])]
        if index:
            rows.append(("Before", self.lines[index - 1][:300]))
        if index + 1 < len(self.lines):
            rows.append(("After", self.lines[index + 1][:300]))
        return tuple(rows)


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return " ".join(
        part["text"] for part in content if isinstance(part, dict)
        and part.get("type") in ("text", "input_text") and isinstance(part.get("text"), str)
    )


def _clean(text: str) -> str:
    # Never render terminal controls, bidi overrides or raw newlines from logs.
    return " ".join("".join(c if c.isprintable() else " " for c in text[:_MAX_PROMPT]).split())


def _jsonl(path: Path, *, branch_links: bool = False) -> Iterator[dict]:
    with path.open("rb") as stream:
        # Keep the first turn and recent history even for very large tool logs.
        size = stream.seek(0, 2)
        stream.seek(0)
        if size > _MAX_FILE:
            head = stream.read(_MAX_FILE // 4).rpartition(b"\n")[0]
            stream.seek(size - 3 * _MAX_FILE // 4)
            data = head + b"\n" + stream.read(3 * _MAX_FILE // 4).partition(b"\n")[2]
        else:
            data = stream.read(size)
    markers = (b'"user"', b'"UserMessage"', b'"user_message"', b'"thread_rolled_back"')
    if branch_links:
        markers += (b'"uuid"',)
    for line in data.splitlines():
        if len(line) > _MAX_RECORD or not any(marker in line for marker in markers):
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        if branch_links and not _is_real_user(row):
            # Claude's branch walk needs assistant/tool parents, not their bodies.
            row.pop("message", None)
        yield row


def _codex(rows: Iterable[dict]) -> list[str]:
    # Different generations can mirror the same turn in several streams.
    # Apply rewinds separately, then use a single authoritative stream.
    items: list[str] = []
    messages: list[str] = []
    legacy: list[str] = []
    for row in rows:
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if row.get("type") == "event_msg":
            if kind == "thread_rolled_back":
                count = payload.get("num_turns")
                if type(count) is int and count > 0:
                    for turns in (items, messages, legacy):
                        del turns[-count:]
                continue
            if kind == "item_completed":
                item = payload.get("item")
                if not isinstance(item, dict) or item.get("type") != "UserMessage":
                    continue
                target, text = items, _text(item.get("content"))
            elif kind == "user_message":
                target, text = messages, _text(payload.get("message"))
            else:
                continue
        elif row.get("type") == "response_item" and kind == "message" and payload.get("role") == "user":
            target, text = legacy, _text(payload.get("content"))
        else:
            continue
        text = text.rsplit(_PROMPT_REQUEST_BEGIN, 1)[-1].strip()
        if text and not _is_codex_preview_noise(text) and not text.startswith("<"):
            target.append(text)
    return items or messages or legacy


def _devin(path: Path, session_id: str) -> Iterator[str]:
    if path.suffix == ".db":
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            rows = db.execute(
                "SELECT chat_message FROM message_nodes WHERE session_id = ? "
                "AND length(chat_message) <= ? ORDER BY row_id DESC LIMIT 400", (session_id, _MAX_RECORD),
            )
            inputs = []
            for (raw,) in rows:
                if not isinstance(raw, (bytes, str)):
                    continue
                try:
                    msg = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(msg, dict) and msg.get("role") == "user":
                    inputs.append(_text(msg.get("content"))[:_MAX_PROMPT])
            yield from reversed(inputs)
    else:
        with path.open("rb") as stream:
            data = json.loads(stream.read(_MAX_FILE))
        steps = data.get("steps") if isinstance(data, dict) else None
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict) and step.get("source") == "user":
                    yield _text(step.get("message"))


def _inputs(source: PromptSource, path: Path) -> Iterator[str]:
    if source.provider == "devin":
        for text in _devin(path, source.session_id):
            if not _is_devin_system_blob(text):
                yield text
    elif source.provider == "codex":
        yield from _codex(_jsonl(path))
    elif source.provider == "cursor":
        for row in _jsonl(path):
            if row.get("role") == "user":
                turn = cursor_index.message_text(row)
                if turn and not turn[1].startswith(("<timestamp>", "<system_notification>")):
                    yield turn[1]
    elif source.provider == "claude":
        for row in _claude_current_branch(list(_jsonl(path, branch_links=True))):
            if not _is_real_user(row) or row.get("isMeta") or row.get("isCompactSummary") or row.get("isSidechain"):
                continue
            text = _text(row["message"]["content"]).strip()
            if not text.startswith(("<system-reminder", "<command-", "<local-command")):
                yield text


def _signature(path: Path) -> tuple:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ValueError("Not a regular transcript")
    wal = cursor_index.file_signature(path.with_suffix(".db-wal")) if path.suffix == ".db" else None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, wal


def _read(source: PromptSource, path: Path, signature: tuple) -> Prompts:
    lines: list[str] = []
    length = 0
    for text in _inputs(source, path):
        line = _clean(text)
        if not line:
            continue
        lines.append(line)
        length += len(line)
        while length > _MAX_TEXT or len(lines) > 128:
            length -= len(lines.pop(1))  # retain the opening prompt
    if signature != _signature(path):
        raise ValueError("Transcript changed during search")
    return Prompts(tuple(lines), "\n".join(lines).lower())


_cached_read = lru_cache(maxsize=HOT_SOURCES)(_read)


def load_prompts(source: PromptSource, *, cache: bool = True) -> Prompts | None:
    try:
        path = devin_index.preview_source(source.session_id) if source.provider == "devin" else source.path
        if path is not None and path != Path():
            return (_cached_read if cache else _read)(source, path, _signature(path))
    except (OSError, ValueError, RecursionError, sqlite3.Error):
        pass  # History is optional; leave the metadata result usable.
    return None


@dataclass(frozen=True)
class PromptBatch:
    scanned: int
    warm: tuple[tuple[PromptSource, Prompts | None], ...]
    hits: tuple[tuple[int, int, str], ...]


class PromptScan:
    """Stream matches, retaining projections only for the hot part of the picker."""

    def __init__(self, requests: list[tuple[int, PromptSource, tuple[str, ...], bool]]) -> None:
        self.cancelled = Event()
        self.results: Queue[PromptBatch | None] = Queue(maxsize=8)
        self.total = len(requests)
        Thread(target=self._run, args=(requests,), name="railmux-prompts", daemon=True).start()

    def _publish(self, batch: PromptBatch | None) -> None:
        while not self.cancelled.is_set():
            try:
                self.results.put(batch, timeout=0.1)
                return
            except Full:
                continue

    def _run(self, requests: list[tuple[int, PromptSource, tuple[str, ...], bool]]) -> None:
        if self.cancelled.wait(0.12):  # coalesce typing before touching disk
            return
        warm = []
        hits = []
        deadline = time.monotonic() + 0.08
        try:
            for n, (index, source, terms, hot) in enumerate(requests, 1):
                if self.cancelled.is_set():
                    break
                prompts = load_prompts(source, cache=hot)
                if hot:
                    warm.append((source, prompts))
                hit = prompts.match(terms) if prompts else None
                if hit:
                    hits.append((index, *hit))
                if n % 64 == 0 or n == self.total or time.monotonic() >= deadline:
                    self._publish(PromptBatch(n, tuple(warm), tuple(hits)))
                    warm.clear()
                    hits.clear()
                    deadline = time.monotonic() + 0.08
        finally:
            self._publish(None)
