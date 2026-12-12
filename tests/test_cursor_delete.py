"""Linux Cursor stores on a redirected home with restricted process visibility."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from railmux import cursor_delete, cursor_index, session_lease


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Cursor CLI store")
def test_redirected_home_and_external_sqlite_writer(tmp_path, monkeypatch):
    root = tmp_path / ".cursor"
    data = tmp_path / "data"
    data.mkdir()
    root.symlink_to(data, target_is_directory=True)
    chat_id = "b8ace2f2-e20b-4591-bdea-e40b6ddf5d66"
    key = hashlib.md5(str(tmp_path).encode(), usedforsecurity=False).hexdigest()
    db = root / "chats" / key / chat_id / "store.db"
    db.parent.mkdir(parents=True)
    db.with_name("meta.json").write_text('{"hasConversation":true}')
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE blobs(data BLOB)")
        conn.execute("INSERT INTO blobs VALUES (?)", (json.dumps({
            "role": "user", "content": f"<user_info>\nWorkspace Path: {tmp_path}\n</user_info>",
        }).encode(),))

    with subprocess.Popen(
        [sys.executable, "-c", """
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('BEGIN IMMEDIATE')
print('ready', flush=True)
sys.stdin.readline()
connection.close()
print('closed', flush=True)
sys.stdin.readline()
""", str(db)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as writer:
        assert writer.stdout.readline().strip() == "ready"
        # Some Linux hosts restrict /proc/<other pid>/fd even for the same UID.
        readlink = os.readlink

        def restricted(path, *args, **kwargs):
            if str(path).startswith(f"/proc/{writer.pid}/fd/"):
                raise PermissionError
            return readlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "readlink", restricted)
        row = cursor_index.CursorIndex(root).scan()[chat_id]
        with closing(session_lease.acquire(root, "cursor", [chat_id])):
            with pytest.raises(ValueError, match="lock"):
                cursor_delete.delete_local_chat(root, row)
        assert db.is_file()
        writer.stdin.write("close\n")
        writer.stdin.flush()
        assert writer.stdout.readline().strip() == "closed"
        row = cursor_index.CursorIndex(root).scan()[chat_id]
        with closing(session_lease.acquire(root, "cursor", [chat_id])):
            cursor_delete.delete_local_chat(root, row)

    assert writer.returncode == 0
    assert not db.parent.exists()
    assert root.is_symlink()
