"""Write success responses must not escape before their DB transactions commit."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Run in a separate interpreter so importing server cannot touch a user's data.
CHECK = r'''
import io
import json
import sqlite3
from contextlib import contextmanager
from unittest.mock import patch
import server

server.ensure_db()
original_connect = server.connect
pending_transaction = False

@contextmanager
def tracked_connect():
    global pending_transaction
    with original_connect() as conn:
        pending_transaction = True
        try:
            yield conn
        finally:
            pending_transaction = False

def upload():
    boundary = "commit-test-boundary"
    content = "# 手册\n\nAthena 支持每晚 600 元的住宿报销。".encode()
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            'filename="手册.md"\r\nContent-Type: text/markdown\r\n\r\n').encode()
    body += content + f'\r\n--{boundary}--\r\n'.encode()
    handler = server.Handler.__new__(server.Handler)
    handler.headers = {"content-type": f"multipart/form-data; boundary={boundary}",
                       "content-length": str(len(body))}
    handler.rfile = io.BytesIO(body)
    responses = []
    def capture(handler, payload, *args):
        assert not pending_transaction, "response sent while transaction is still open"
        with sqlite3.connect(server.DB_PATH) as reader:
            source_id = payload["source"]["id"]
            assert reader.execute("SELECT COUNT(*) FROM sources WHERE id=?", (source_id,)).fetchone()[0] == 1
            assert reader.execute("SELECT COUNT(*) FROM chunks WHERE source_id=?", (source_id,)).fetchone()[0] > 0
            assert reader.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] > 0
        responses.append(payload)
    with patch.object(server, "connect", tracked_connect), patch.object(server, "json_response", capture):
        handler.upload_source()
    return responses[0]

first = upload()
second = upload()
assert first["duplicate"] is False
assert second["duplicate"] is True
assert first["source"]["id"] == second["source"]["id"]
'''

FAILURE_CHECK = r'''
import io
from unittest.mock import patch
import server

server.ensure_db()
handler = server.Handler.__new__(server.Handler)
handler.headers = {"content-type": "multipart/form-data; boundary=probe"}
body = (b'--probe\r\nContent-Disposition: form-data; name="file"; filename="keep.md"'
        b'\r\nContent-Type: text/markdown\r\n\r\n# Keep this file\r\n--probe--\r\n')
handler.headers["content-length"] = str(len(body))
handler.rfile = io.BytesIO(body)

with patch.object(server, "json_response", side_effect=BrokenPipeError):
    try:
        handler.upload_source()
    except BrokenPipeError:
        pass

with server.connect() as conn:
    source = conn.execute("SELECT id, file_path FROM sources").fetchone()
    assert source is not None
    server.link_project_item(conn, "inbox", "source", source["id"])
path = server.Path(source["file_path"])
assert path.read_bytes() == b"# Keep this file"

with patch.object(server, "add_event", side_effect=RuntimeError("database failure")):
    try:
        handler.delete_source(source["id"])
    except RuntimeError:
        pass

with server.connect() as conn:
    assert conn.execute("SELECT id FROM sources").fetchone()["id"] == source["id"]
assert path.is_file(), "a failed deletion removed the original file"

with patch.object(server, "json_response"):
    handler.delete_source(source["id"])
assert not path.exists()
with server.connect() as conn:
    assert conn.execute("SELECT 1 FROM collection_items WHERE item_type='source'").fetchone() is None
'''

CHAT_CHECK = r'''
import sqlite3
from unittest.mock import patch
import server

server.ensure_db()
handler = server.Handler.__new__(server.Handler)
contexts = [{"source_id": "source", "chunk_id": 1, "title": "Evidence", "snippet": "text"}]

def slow_model(*args):
    # Simulate a concurrent writer before the model returns.
    with sqlite3.connect(server.DB_PATH, timeout=0.05) as writer:
        writer.execute("INSERT INTO settings(key, value) VALUES ('concurrent-write', 'ok')")
    return "Answer"

with (
    patch.object(server, "search_chunks", return_value=contexts),
    patch.object(server.retrieval, "confidence", return_value=("confident", "exact")),
    patch.object(server, "get_secret_settings", return_value={"api_key": "test-key"}),
    patch.object(server, "call_llm", side_effect=slow_model),
    patch.object(server, "json_response") as response,
):
    handler.chat({"conversation_id": "new", "question": "Question?"})
    assert response.call_args.args[1]["answer"] == "Answer"

with server.connect() as conn:
    assert conn.execute("SELECT count(*) FROM messages WHERE conversation_id='new'").fetchone()[0] == 2
    assert conn.execute("SELECT value FROM settings WHERE key='concurrent-write'").fetchone()[0] == "ok"
'''


# Exercise the same response/commit boundary for the other CI failures.
CHECK += r'''
responses = []
def capture_write(handler, payload, *args):
    assert not pending_transaction, "write response sent while transaction is still open"
    responses.append(payload)
handler = server.Handler.__new__(server.Handler)
with patch.object(server, "connect", tracked_connect), patch.object(server, "json_response", capture_write):
    handler.create_project({"name": "提交顺序验收"})
    project = responses[-1]
    handler.create_note({"project_id": project["id"], "body": "TODO: 验证持久化"})
    note = responses[-1]["note"]
    with sqlite3.connect(server.DB_PATH) as reader:
        assert reader.execute("SELECT COUNT(*) FROM notes WHERE id=?", (note["id"],)).fetchone()[0] == 1
        assert reader.execute("SELECT COUNT(*) FROM tasks WHERE source_id=?", (note["id"],)).fetchone()[0] == 1
    handler.delete_source(first["source"]["id"])
    with sqlite3.connect(server.DB_PATH) as reader:
        assert reader.execute("SELECT COUNT(*) FROM chunks_bigram").fetchone()[0] == 0
        assert reader.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0
'''


class UploadCommitTests(unittest.TestCase):
    def run_isolated_check(self, script):
        with tempfile.TemporaryDirectory() as data_dir:
            result = subprocess.run(
                [sys.executable, "-c", script], cwd=ROOT,
                env={**os.environ, "PERSONAL_AI_OS_DATA_DIR": data_dir},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_upload_note_and_delete_respond_only_after_commit(self):
        self.run_isolated_check(CHECK)

    def test_upload_and_delete_preserve_files_across_failures(self):
        self.run_isolated_check(FAILURE_CHECK)

    def test_model_call_does_not_block_concurrent_writes(self):
        self.run_isolated_check(CHAT_CHECK)
