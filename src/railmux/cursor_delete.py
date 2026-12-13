"""Remove one verified Linux Cursor Agent CLI store after its writer exits."""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import hashlib
import os
from pathlib import Path
import stat

from railmux import cursor_index

_PROC = Path("/proc")


def _check_open_files(directory: Path, locked: set[int]) -> None:
    """An idle external Cursor can hold an open DB without a SQLite lock."""
    base = directory.resolve(strict=True)
    targets = {str(base / name) for name in cursor_index.STORE_FILES}
    checked_self = False
    try:
        for process in _PROC.iterdir():
            if not process.name.isdigit():
                continue
            own_process = process.name == str(os.getpid())
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                for fd in (process / "fd").iterdir():
                    if own_process and int(fd.name) in locked:
                        continue
                    try:
                        target = os.readlink(fd)
                    except FileNotFoundError:
                        continue  # Descriptor closed during enumeration.
                    if target in targets:
                        raise ValueError("Cursor chat is open. Close it before deleting.")
                if own_process:
                    checked_self = True
            except (FileNotFoundError, ProcessLookupError):
                continue  # Process exited.
            except PermissionError:
                # Linux can restrict other processes' descriptors even for the
                # same UID. The lease and exclusive SQLite locks remain required.
                if own_process:
                    raise
        if not checked_self:
            raise OSError("procfs unavailable")
    except OSError as exc:
        raise ValueError("Could not verify that the Cursor chat is closed.") from exc


def _manifest(session: cursor_index.CursorSession) -> dict[str, cursor_index.FileSignature]:
    return {name: sig for name, sig in zip(cursor_index.STORE_FILES, session.store_signature)
            if sig is not None}


def verify_store(root: Path, session: cursor_index.CursorSession, *, after_read: bool = False) -> Path:
    """Check the confirmed snapshot before stopping a pane and again under the delete lease."""
    chat_id = session.session_id
    cwd = session.project.real_path
    if (session.session_type != "cursor" or not cursor_index.valid_chat_id(chat_id)
            or not cwd.is_absolute()):
        raise ValueError("Cursor chat identity is uncertain.")
    key = hashlib.md5(str(cwd).encode(), usedforsecurity=False).hexdigest()
    # The whole Cursor home can live on a different volume. Pin its resolved
    # location, but reject any redirection within the CLI store itself.
    resolved_root = root.resolve(strict=True)
    chats = resolved_root / "chats"
    directory = chats / key / chat_id
    expected = _manifest(session)

    if any(path.is_symlink() for path in (chats, directory.parent, directory)):
        raise ValueError("Refusing to delete a linked Cursor store.")
    if "store.db" not in expected or set(os.listdir(directory)) != expected.keys():
        raise ValueError("Cursor store contents changed or are unrecognized.")
    for name, signature in expected.items():
        info = (directory / name).lstat()
        # SQLite may refresh the volatile WAL index on a mode=ro workspace query.
        actual = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        fields = 3 if after_read and name == "store.db-shm" else 4
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or actual[:fields] != signature[:fields]):
            raise ValueError("Cursor chat changed or has linked files.")
    if session.jsonl_path != Path() and (
            not cursor_index.transcript_path_matches(session.jsonl_path, chat_id, root)
            or cursor_index.file_signature(session.jsonl_path) != session.transcript_signature):
        raise ValueError("Cursor transcript changed. Refresh and confirm again.")
    # Glob suppresses scan errors. An unreadable workspace cannot establish
    # that the UUID is still unique across CLI stores.
    for workspace in chats.iterdir():
        if workspace.name == key:
            continue
        try:
            (workspace / chat_id).lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        raise ValueError("Cursor chat ID is ambiguous across workspaces.")
    return directory


def delete_local_chat(
    root: Path, session: cursor_index.CursorSession, *, stopped_by_us: bool = False,
) -> None:
    """Called under the shared session lease, after the writer has exited."""
    # A confirmed stop can interrupt a turn with the last user input still pending.
    if session.status != "idle" and not stopped_by_us:
        raise ValueError("Cursor chat is busy or its identity is uncertain.")
    directory = verify_store(root, session)
    if cursor_index.workspace_for_database(directory / "store.db") != session.project.real_path:
        raise ValueError("Could not verify the Cursor chat workspace.")

    expected = _manifest(session)
    with ExitStack() as stack:
        # Pin the directory; never recursively remove a tree supplied by Cursor.
        dir_fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, dir_fd)
        locked = set()
        for name, signature in expected.items():
            fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != signature[:2]:
                raise ValueError("Cursor store file changed.")
            try:
                # Covers SQLite's DB and shared-memory lock byte ranges.
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ValueError("Could not exclusively lock the Cursor chat.") from exc
            locked.add(fd)
        _check_open_files(directory, locked)
        if (verify_store(root, session, after_read=True) != directory
                or not os.path.samestat(os.fstat(dir_fd), directory.lstat())):
            raise ValueError("Cursor chat directory changed.")
        for name in expected:
            os.unlink(name, dir_fd=dir_fd)
    directory.rmdir()
