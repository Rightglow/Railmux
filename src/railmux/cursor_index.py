"""Read-only inventory for Cursor Agent CLI chats and saved transcripts."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import sqlite3
import subprocess
from threading import Lock, Thread
import time

from railmux.models import Project, SessionMeta

_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_WORKSPACE_KEY = re.compile(r"[0-9a-f]{32}")
_WORKSPACE_LINE = re.compile(r"^Workspace Path: (.+)$", re.MULTILINE)
_USER_QUERY = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL)
_WORKING_ROW = re.compile(r" [\u2800-\u28ff]{2} Working(?:\s+[\d.,]+[kKmM]? tokens?)?")
_MAX_ROW = 1024 * 1024
_TRANSCRIPT_TAIL = 256 * 1024
_SCAN_INTERVAL = 5


def home() -> Path:
    return Path.home() / ".cursor"


def resolve_command(binary: str) -> str:
    """Prefer the Cursor-specific executable when the default name is used."""
    if binary != "agent":
        return binary
    specific = shutil.which("cursor-agent")
    if specific is not None:
        return specific
    generic = shutil.which(binary)
    if generic is not None:
        try:
            if Path(generic).resolve().name == "cursor-agent":
                return generic
        except (OSError, RuntimeError):
            pass
    return ""


def valid_chat_id(session_id: str) -> bool:
    return _ID.fullmatch(session_id) is not None


def live_pane_status(lines: list[str] | None) -> str | None:
    """Recognize Cursor's activity row only beside its live prompt and footer."""
    rows = [line.rstrip() for line in lines or () if line.strip()][-16:]
    if not rows or not rows[-1].startswith("  /"):
        return None
    for index in range(len(rows) - 2, -1, -1):
        if not rows[index].startswith("  → "):
            continue
        if any(_WORKING_ROW.fullmatch(line) for line in rows[max(0, index - 2):index]):
            return "busy"
        if rows[index] in ("  → Add a follow-up", "  → Plan, search, build anything"):
            return "idle"
        break
    return None


def create_chat(binary: str, cwd: Path) -> str:
    """Read Cursor's allocated ID, even if its CLI lingers after printing it."""
    output = bytearray()
    deadline = time.monotonic() + 3.0
    try:
        with subprocess.Popen(
            [binary, "create-chat"], cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                assert process.stdout is not None
                while len(output) < 128 and b"\n" not in output:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                        break
                    chunk = os.read(process.stdout.fileno(), 128 - len(output))
                    if not chunk:
                        break
                    output.extend(chunk)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        process.kill()
    except OSError as exc:
        raise ValueError("Could not start Cursor Agent to allocate a chat.") from exc
    session_id = output.decode("ascii", errors="replace").strip()
    if not valid_chat_id(session_id):
        raise ValueError("Cursor Agent did not return a valid new chat ID.")
    return session_id


_PLACEHOLDER_PREFIX = "__new__-cursor-"


def placeholder_key(session_id: str) -> str:
    return _PLACEHOLDER_PREFIX + session_id


def placeholder_chat_id(key: str) -> str | None:
    session_id = key.removeprefix(_PLACEHOLDER_PREFIX)
    return session_id if key.startswith(_PLACEHOLDER_PREFIX) and valid_chat_id(session_id) else None


def command(binary: str, session_id: str | None = None) -> list[str]:
    if session_id is None:
        return [binary]
    if not valid_chat_id(session_id):
        raise ValueError("Invalid Cursor Agent chat ID.")
    return [binary, "--resume", session_id]


def project_for(cwd: Path, count: int = 0, activity: float = 0) -> Project:
    key = hashlib.sha256(str(cwd).encode()).hexdigest()[:24]
    return Project(cwd, f"-cu-{key}", Path(), count, activity)


def message_text(row: object) -> tuple[str, str] | None:
    if not isinstance(row, dict):
        return None
    role = row.get("role")
    if role not in ("user", "assistant"):
        return None
    message = row.get("message")
    parts = message.get("content") if isinstance(message, dict) else None
    if not isinstance(parts, list):
        return None
    body = "\n".join(part["text"] for part in parts
                     if isinstance(part, dict) and part.get("type") == "text"
                     and isinstance(part.get("text"), str)).strip()
    if role == "user":
        match = _USER_QUERY.search(body)
        if match is not None:
            body = match.group(1).strip()
        elif body.startswith(("<user_info>", "<system_reminder>", "<user_query>",
                              "<timestamp>", "<system_notification>")):
            return None
    return (role, body) if body else None


def workspace_for_database(database: Path) -> Path | None:
    workspace_key = database.parent.parent.name
    deadline = time.monotonic() + 0.2
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True,
                                     timeout=0.05)) as connection:
            connection.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
            records = connection.execute(
                "SELECT data FROM blobs WHERE length(data) <= ? "
                "AND instr(data, ?) > 0 LIMIT 32",
                (_MAX_ROW, b"Workspace Path: "),
            )
            for raw, in records:
                try:
                    record = json.loads(raw)
                except (ValueError, TypeError, RecursionError):
                    continue
                content = record.get("content") if isinstance(record, dict) else None
                if (not isinstance(content, str) or record.get("role") != "user"
                        or not content.startswith("<user_info>\n")):
                    continue
                block, sep, _rest = content.partition("</user_info>")
                match = _WORKSPACE_LINE.search(block) if sep else None
                if match is None:
                    continue
                value = match.group(1)
                if (not value.startswith("/") or len(value) > 4096
                        or any(ord(char) < 32 for char in value)):
                    continue
                # Cursor uses MD5 as a workspace directory key. Reproducing
                # that identifier does not use it as a security primitive.
                if hashlib.md5(value.encode(), usedforsecurity=False).hexdigest() == workspace_key:
                    return Path(value)
    except (sqlite3.Error, ValueError):
        return None
    return None


def _json_metadata(path: Path) -> dict:
    try:
        with path.open("rb") as handle:
            value = json.loads(handle.read(64 * 1024))
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _conversation(path: Path) -> tuple[int, str | None, str | None, str | None]:
    try:
        with path.open("rb") as handle:
            first = handle.readline(_MAX_ROW)
            end = handle.seek(0, 2)
            handle.seek(max(0, end - _TRANSCRIPT_TAIL))
            if end > _TRANSCRIPT_TAIL:
                handle.readline(_TRANSCRIPT_TAIL)
            lines = handle.read(_TRANSCRIPT_TAIL).splitlines()
    except OSError:
        return 0, None, None, None

    def parse(line: bytes) -> tuple[str, str] | None:
        try:
            return message_text(json.loads(line))
        except (ValueError, RecursionError):
            return None

    first_turn = parse(first)
    last_user = None
    last_role = None
    count = 0
    for line in lines:
        turn = parse(line)
        if turn is not None:
            count += 1
            last_role = turn[0]
            if last_role == "user":
                last_user = turn[1][:240]
    title = first_turn[1].splitlines()[0][:120] if first_turn and first_turn[0] == "user" else None
    return count, title, last_user, last_role


def chat_id_for_database(path: Path, root: Path) -> str | None:
    """Match the exact Cursor chat database shape under its CLI store."""
    try:
        workspace, chat_id, file = path.relative_to(root / "chats").parts
    except ValueError:
        return None
    # SQLite can open the shared-memory sidecar read/write even on a read-only
    # connection. Only the main database identifies a possible CLI writer.
    if (file != "store.db"
            or _ID.fullmatch(chat_id) is None or _WORKSPACE_KEY.fullmatch(workspace) is None):
        return None
    return chat_id


def open_chat_ids(pids: tuple[int, ...], root: Path) -> set[str]:
    """Read writable main-database descriptors for the supplied provider PIDs."""
    root = root.resolve()
    result = set()
    for pid in pids:
        process = Path("/proc") / str(pid)
        try:
            descriptors = list((process / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                target = descriptor.readlink()
            except OSError:
                continue
            chat_id = chat_id_for_database(target, root)
            if chat_id is None:
                continue
            try:
                info = (process / "fdinfo" / descriptor.name).read_text()
                flags = next(int(line.split()[1], 8) for line in info.splitlines()
                             if line.startswith("flags:"))
                if flags & os.O_ACCMODE != os.O_RDONLY and descriptor.readlink() == target:
                    result.add(chat_id)
            except (OSError, StopIteration, ValueError):
                continue
    return result


def transcript_path_matches(path: Path, chat_id: str, root: Path) -> bool:
    if not valid_chat_id(chat_id):
        return False
    try:
        _, kind, directory, name = path.resolve().relative_to(root.resolve() / "projects").parts
    except (OSError, RuntimeError, ValueError):
        return False
    return kind == "agent-transcripts" and directory == chat_id and name == f"{chat_id}.jsonl"


FileSignature = tuple[int, int, int, int]


@dataclass(frozen=True)
class CursorSession(SessionMeta):
    """Bind a displayed chat to the CLI store observed by this scan, not its JSONL."""

    store_signature: tuple[FileSignature | None, ...] = ()
    transcript_signature: FileSignature | None = None


STORE_FILES = ("store.db", "meta.json", "store.db-wal", "store.db-shm", "prompt_history.json")


def file_signature(path: Path) -> FileSignature | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class CursorIndex:
    """Publish complete Cursor chat snapshots without doing SQLite I/O in UI callbacks."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.snapshot: dict[str, SessionMeta] | None = None
        self.failed = False
        self._worker: Thread | None = None
        self._requested = float("-inf")
        self._lock = Lock()
        self._generation = 0
        self._records: dict[Path, tuple[tuple, SessionMeta]] = {}

    @property
    def is_pending(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def refresh(self) -> None:
        now = time.monotonic()
        if self.is_pending or now - self._requested < _SCAN_INTERVAL:
            return
        self._requested = now
        self._worker = Thread(target=self._refresh, daemon=True, name="railmux-cursor-index")
        self._worker.start()

    def _refresh(self) -> None:
        with self._lock:
            generation = self._generation
        try:
            snapshot = self.scan()
        except OSError:
            self.failed = True
        else:
            with self._lock:
                if generation == self._generation:
                    self.snapshot = snapshot
                    self.failed = False

    def invalidate(self, deleted_id: str) -> None:
        """An older in-flight inventory must not resurrect a deleted chat."""
        with self._lock:
            self._generation += 1
            self._requested = float("-inf")
            if self.snapshot is not None:
                self.snapshot = {k: v for k, v in self.snapshot.items() if k != deleted_id}

    def scan(self) -> dict[str, SessionMeta]:
        """Inventory CLI databases only. IDE and subagent transcripts alone cannot resume."""
        transcripts: dict[str, list[Path]] = {}
        for path in (self.root / "projects").glob("*/agent-transcripts/*/*.jsonl"):
            if transcript_path_matches(path, path.stem, self.root):
                transcripts.setdefault(path.stem, []).append(path)

        databases = list((self.root / "chats").glob("*/*/store.db"))
        chat_ids = {path: chat_id_for_database(path, self.root) for path in databases}
        counts = Counter(chat_ids.values())
        rows = {}
        caches = {}
        for database, chat_id in chat_ids.items():
            if chat_id is None or counts[chat_id] != 1:
                continue
            metadata_path = database.with_name("meta.json")
            paths = transcripts.get(chat_id, [])
            transcript = paths[0] if len(paths) == 1 else None
            store = tuple(file_signature(database.parent / name) for name in STORE_FILES)
            transcript_sig = file_signature(transcript) if transcript is not None else None
            signature = store, transcript, transcript_sig
            if store[0] is None:
                continue
            cached = self._records.get(database)
            if cached is not None and cached[0] == signature:
                row = cached[1]
                if row.status == "busy" and time.time() - row.last_mtime >= 120:
                    row = replace(row, status="idle")
            else:
                # Trust the previous workspace only while the same SQLite
                # database and WAL remain in place. A path can be reused.
                prior = cached[1] if cached else None
                if (isinstance(prior, CursorSession)
                        and prior.store_signature[0] == store[0]
                        and prior.store_signature[2] == store[2]):
                    cwd = prior.project.real_path
                else:
                    cwd = workspace_for_database(database)
                    # SQLite may create empty WAL and SHM sidecars even on
                    # a read-only open. Capture those files for later deletion.
                    after = tuple(file_signature(database.parent / name) for name in STORE_FILES)
                    if cwd is None or after[0] != store[0]:
                        continue
                    if after[2] != store[2] and not (
                        store[2] is None and after[2] is not None and after[2][2] == 0
                    ):
                        continue
                    store = after
                    signature = store, transcript, transcript_sig
                metadata = _json_metadata(metadata_path)
                count, first_user, last_user, role = (
                    _conversation(transcript) if transcript_sig is not None
                    else (0, None, None, None)
                )
                if not count and metadata.get("hasConversation") is not True:
                    continue
                title = metadata.get("title")
                activity = max(sig[3] / 1_000_000_000
                               for sig in (*store[:2], transcript_sig) if sig is not None)
                row = CursorSession(
                    project_for(cwd), chat_id, transcript if transcript_sig else Path(),
                    title.strip()[:120] if isinstance(title, str) and title.strip() else first_user,
                    count, 0, activity,
                    size_bytes=transcript_sig[2] if transcript_sig else 0,
                    last_user_message=last_user, session_type="cursor", store_signature=store,
                    transcript_signature=transcript_sig,
                    status="busy" if role == "user" and time.time() - activity < 120 else "idle",
                )
            rows[chat_id] = row
            caches[database] = signature, row
        self._records = caches
        return rows

    def sessions(self, cwd: Path | None = None) -> list[SessionMeta]:
        rows = (self.snapshot or {}).values()
        return sorted((row for row in rows if cwd is None or row.project.real_path == cwd),
                      key=lambda row: (-row.last_mtime, row.session_id))

    def projects(self) -> list[Project]:
        counts: Counter[Path] = Counter()
        latest: dict[Path, float] = {}
        for row in self.sessions():
            cwd = row.project.real_path
            counts[cwd] += 1
            latest.setdefault(cwd, row.last_mtime)
        return [project_for(cwd, counts[cwd], activity) for cwd, activity in latest.items()]
