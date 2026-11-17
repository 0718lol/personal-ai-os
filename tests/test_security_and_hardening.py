"""Security, data-integrity, wiki, retrieval scope, and memory injection regressions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent

HTTP_SECURITY_CHECK = r'''
import json
import threading
import urllib.error
import urllib.request
import server

server.MAX_JSON_BYTES = 1024
server.MAX_UPLOAD_BYTES = 2048
server.ensure_db()
server.Handler.log_message = lambda *a: None
httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
port = httpd.server_port
base = f"http://127.0.0.1:{port}"

def raw_req(path, method="GET", body=None, headers=None):
    req = urllib.request.Request(base + path, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())

try:
    # 1. Cross-site Origin / Sec-Fetch-Site / DNS rebinding Host must be 403
    status, _ = raw_req(
        "/api/settings",
        method="POST",
        body=json.dumps({"base_url": "http://evil.example/v1"}).encode(),
        headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
    )
    assert status == 403, f"expected 403 for cross-origin POST, got {status}"

    status, _ = raw_req(
        "/api/settings",
        method="POST",
        body=b"{}",
        headers={"Content-Type": "application/json", "Origin": "null"},
    )
    assert status == 403, f"expected 403 for Origin: null, got {status}"

    status, _ = raw_req(
        "/api/dashboard",
        method="GET",
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert status == 403, f"expected 403 for cross-site GET, got {status}"

    status, _ = raw_req(
        "/api/settings",
        method="POST",
        body=b"{}",
        headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:3000"},
    )
    assert status == 403, f"expected 403 for cross-port local Origin, got {status}"

    status, _ = raw_req(
        "/api/health",
        method="GET",
        headers={"Host": f"evil-rebind.example:{port}"},
    )
    assert status == 403, f"expected 403 for DNS rebinding Host, got {status}"

    # Legitimate same-origin browser request succeeds
    status, data = raw_req(
        "/api/projects",
        method="POST",
        body=json.dumps({"name": "同源项目"}).encode(),
        headers={"Content-Type": "application/json", "Origin": base, "Sec-Fetch-Site": "same-origin"},
    )
    assert status == 200 and data["name"] == "同源项目", (status, data)

    # 2. Malformed JSON -> 400; oversized JSON / upload -> 413; missing handoff project -> 404
    status, _ = raw_req("/api/projects", method="POST", body=b"{bad json", headers={"Content-Type": "application/json"})
    assert status == 400, status
    status, _ = raw_req("/api/projects", method="POST", body=b"[1, 2, 3]", headers={"Content-Type": "application/json"})
    assert status == 400, status
    status, _ = raw_req(
        "/api/projects",
        method="POST",
        body=json.dumps({"name": "x" * 2000}).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert status == 413, status

    big_mp = (
        b"--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"big.md\"\r\n"
        b"Content-Type: text/markdown\r\n\r\n" + (b"a" * 3000) + b"\r\n--b--\r\n"
    )
    status, _ = raw_req(
        "/api/sources/upload",
        method="POST",
        body=big_mp,
        headers={"Content-Type": "multipart/form-data; boundary=b"},
    )
    assert status == 413, status

    status, _ = raw_req("/api/projects/no-such-project/handoff", method="POST", body=b"{}", headers={"Content-Type": "application/json"})
    assert status == 404, status
finally:
    httpd.shutdown()
    httpd.server_close()
'''

DOMAIN_HARDENING_CHECK = r'''
import json
import threading
import urllib.request
from pathlib import Path
from unittest.mock import patch
import server
import wiki

server.ensure_db()
server.Handler.log_message = lambda *a: None
httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{httpd.server_port}"

def req(path, method="GET", payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())

def upload(filename, text, project_id=""):
    boundary = "hardening-boundary"
    parts = []
    if project_id:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="project_id"\r\n\r\n{project_id}\r\n')
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f'Content-Type: text/markdown\r\n\r\n{text}\r\n--{boundary}--\r\n'
    )
    r = urllib.request.Request(
        base + "/api/sources/upload",
        data="".join(parts).encode("utf-8"),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())

try:
    # 1. Punctuation title collision disambiguation ("A/B 方案" vs "A:B 方案") + idempotent rebuild
    with server.connect() as conn:
        for title, body in [("A/B 方案", "# A/B 方案\n\nAlpha 方案预算 300 万元。"), ("A:B 方案", "# A:B 方案\n\nBeta 方案预算 500 万元。")]:
            sid = title
            p = server.UPLOAD_DIR / f"{wiki.slugify(title)}.md"
            p.write_text(body, encoding="utf-8")
            conn.execute(
                "INSERT INTO sources(id,title,original_name,kind,mime_type,file_path,checksum,size_bytes,status,text_content,parser_engine,char_count,created_at,updated_at) "
                "VALUES (?,?,?,'text','text/markdown',?,?,?,'ready',?,'text-utf-8',?,?,?)",
                (sid, title, title + ".md", str(p), sid, len(body), body, len(body), server.now_iso(), server.now_iso()),
            )
            conn.execute(
                "INSERT INTO chunks(source_id,chunk_index,title,content,page_start,page_end,created_at) VALUES (?,0,?,?,0,0,?)",
                (sid, title, body, server.now_iso()),
            )
            server.retrieval.index_source(conn, sid)
            wiki.update_pages_for_source(conn, sid)
    pages = {p["title"]: p["slug"] for p in req("/api/wiki/pages") if p["kind"] == "topic"}
    assert "A/B 方案" in pages and "A:B 方案" in pages, pages
    assert pages["A/B 方案"] != pages["A:B 方案"], pages
    dry = req("/api/wiki/rebuild", method="POST", payload={"dry_run": True})["changes"]
    assert all(c["action"] == "none" for c in dry), dry

    # 2. Protected index.md + stale .md file cleanup after source deletion + rebuild
    op = req("/api/wiki/propose", method="POST", payload={"slug": "index", "title": "手工索引", "body": "# 手工索引\n\n不覆盖主索引。"})
    req(f"/api/wiki/ops/{op['op_id']}/apply", method="POST", payload={})
    wiki_dir = Path(server.DATA_DIR) / "wiki"
    assert "# 知识库索引" in (wiki_dir / "index.md").read_text(encoding="utf-8")
    assert (wiki_dir / "page-index.md").exists()

    temp_src = upload("临时资料.md", "# 临时资料\n\n临时测试内容 12345。")["source"]["id"]
    assert (wiki_dir / "临时资料.md.md").exists()
    req(f"/api/sources/{temp_src}", method="DELETE")
    req("/api/wiki/rebuild", method="POST", payload={"dry_run": False})
    assert not (wiki_dir / "临时资料.md.md").exists(), "stale wiki markdown file was not cleaned up"

    # 3. merge_pages SQL parameterization with single quote in page id
    with server.connect() as conn:
        now = server.now_iso()
        conn.execute(
            "INSERT INTO wiki_pages(id,slug,title,kind,body,origin,aliases,created_at,updated_at) VALUES (?,?,?,?,?,'manual','[]',?,?)",
            ("id'with'quote", "quoted-dst", "目标页", "entity", "# 目标页\n", now, now),
        )
        conn.execute(
            "INSERT INTO wiki_pages(id,slug,title,kind,body,origin,aliases,created_at,updated_at) VALUES (?,?,?,?,?,'manual','[]',?,?)",
            ("src-quote-test", "quoted-src", "来源页", "entity", "# 来源页\n", now, now),
        )
        merged = wiki.merge_pages(conn, "quoted-src", "quoted-dst")
        assert "来源页" in merged["aliases"]

    # 4. Scoped Latin DF + version head fallback on delete + approved memories injected into LLM system prompt
    proj_a = req("/api/projects", method="POST", payload={"name": "项目A"})["id"]
    proj_b = req("/api/projects", method="POST", payload={"name": "项目B"})["id"]
    v1 = upload("手册.md", "# 手册\n\n一线城市出差住宿报销标准为 600 元。", project_id=proj_a)["source"]["id"]
    v2 = upload("手册.md", "# 手册\n\n一线城市出差住宿报销标准调整为 750 元。", project_id=proj_a)["source"]["id"]
    upload("网关.md", "# Athena\n\nAthena 单节点吞吐 52000 QPS。", project_id=proj_b)

    # Asking about Athena inside proj_a must abstain even though "住宿报销标准" matches proj_a
    ans_leak = req("/api/chat", method="POST", payload={"project_id": proj_a, "question": "Athena 出差住宿报销标准是多少?"})
    assert ans_leak["confidence"] == "abstain" and ans_leak["gate_reason"] == "unknown_term", ans_leak

    # Deleting head v2 falls back to v1 in proj_a
    req(f"/api/sources/{v2}", method="DELETE")
    ans_fallback = req("/api/chat", method="POST", payload={"project_id": proj_a, "question": "一线城市出差住宿报销标准是多少?"})
    assert "600" in ans_fallback["answer"] and "750" not in ans_fallback["answer"], ans_fallback

    # Approved principle memory in proj_a is injected into system prompt even without lexical overlap
    req("/api/memories", method="POST", payload={"project_id": proj_a, "title": "输出规范", "body": "结尾必须附上【已核验】标记", "status": "approved", "memory_type": "principle"})
    req("/api/memories", method="POST", payload={"project_id": proj_a, "title": "未审记忆", "body": "未审暗号 flamingo", "status": "candidate"})
    req("/api/memories", method="POST", payload={"project_id": proj_b, "title": "B项目记忆", "body": "B项目专属暗号 narwhal", "status": "approved"})
    req("/api/settings", method="POST", payload={"base_url": "http://127.0.0.1:9/v1", "model": "mock-llm"})

    captured_payloads = []
    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self):
            return json.dumps({"choices": [{"message": {"content": "报销上限 600 元 [1] 【已核验】"}}]}).encode("utf-8")

    def fake_urlopen(request, timeout=45):
        if request.full_url.endswith("/chat/completions"):
            captured_payloads.append(json.loads(request.data.decode("utf-8")))
            return FakeResp()
        return orig_urlopen(request, timeout=timeout)

    orig_urlopen = urllib.request.urlopen
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        chat_res = req("/api/chat", method="POST", payload={"project_id": proj_a, "question": "一线城市出差住宿报销标准是多少?"})
    assert "【已核验】" in chat_res["answer"], chat_res
    assert captured_payloads, "call_llm did not invoke /chat/completions"
    sys_msg = captured_payloads[-1]["messages"][0]["content"]
    assert "结尾必须附上【已核验】标记" in sys_msg, sys_msg
    assert "flamingo" not in sys_msg and "narwhal" not in sys_msg, sys_msg
finally:
    httpd.shutdown()
    httpd.server_close()
'''


class SecurityAndHardeningTests(unittest.TestCase):
    def _run_isolated(self, script: str) -> None:
        with tempfile.TemporaryDirectory() as data_dir:
            res = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                env={**os.environ, "PERSONAL_AI_OS_DATA_DIR": data_dir},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_loopback_csrf_dns_rebinding_and_payload_limits(self) -> None:
        self._run_isolated(HTTP_SECURITY_CHECK)

    def test_wiki_slug_cleanup_scoped_df_head_fallback_and_memories(self) -> None:
        self._run_isolated(DOMAIN_HARDENING_CHECK)


if __name__ == "__main__":
    unittest.main()
