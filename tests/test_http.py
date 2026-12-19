import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOKEN = "test-token_0123456789"


def _start(folder, token, port=0, **extra):
    # Backups stay in the test folder, not the real user folder; no language servers.
    config = {"workspace_root": str(folder), "spill_dir": str(folder / "spill"), "checkpoint_dir": str(folder / "ck"),
              "lsp": False, **extra}
    if token is not None:
        config["http_token"] = token
    (folder / "lf.json").write_text(json.dumps(config))
    err = open(folder / "server.err", "wb")
    try:
        return subprocess.Popen([sys.executable, "-m", "agent_runtime.server", "--http", str(port)],
                                cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                env={**os.environ, "LOCALFORGE_CONFIG": str(folder / "lf.json")})
    finally:
        err.close()


def _stderr(folder):
    return (folder / "server.err").read_bytes().decode("utf-8", "replace")


def _port(proc, folder):
    # Started on port 0, the server prints the port it got once it listens.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = re.search(r"http://127\.0\.0\.1:(\d+)/", _stderr(folder))
        if found:
            return int(found.group(1))
        assert proc.poll() is None, f"server exited; stderr: {_stderr(folder)}"
        time.sleep(0.2)
    raise AssertionError(f"server not listening in 30 s; stderr: {_stderr(folder)}")


def _request(port, path, message=None, method="POST", body=None, length=None):
    if body is None:
        body = b"" if message is None else json.dumps(message).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.putrequest(method, path)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Accept", "application/json, text/event-stream")
        conn.putheader("Content-Length", str(len(body)) if length is None else length)
        conn.endheaders(body)
        reply = conn.getresponse()
        data = reply.read()
        return reply.status, json.loads(data) if data else None
    finally:
        conn.close()


def test_http_serves_mcp_only_at_the_token_path(tmp_path):
    proc = _start(tmp_path, TOKEN)
    try:
        port = _port(proc, tmp_path)
        path = "/mcp/" + TOKEN
        status, reply = _request(port, path, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
        assert status == 200 and reply["result"]["protocolVersion"] == "2025-06-18", reply
        assert _request(port, path, {"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)
        status, reply = _request(port, path, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "execute", "arguments": {"command": [sys.executable, "-c", "print(6 * 7)"], "cwd": str(tmp_path)}}})
        assert status == 200 and reply["id"] == 2, reply
        assert json.loads(reply["result"]["content"][0]["text"])["stdout"].strip() == "42", reply
        ping = {"jsonrpc": "2.0", "id": 3, "method": "ping"}
        assert _request(port, "/mcp/wrong-token_0123456789", ping) == (404, None)
        assert _request(port, "/mcp", ping) == (404, None)
        assert _request(port, path, method="GET") == (405, None)
        assert _request(port, path, length="abc") == (400, None)
        assert _request(port, path, length="-1") == (400, None)
        status, reply = _request(port, path, body=b"\xff")
        assert status == 200 and reply["error"]["code"] == -32700, reply
        assert TOKEN not in _stderr(tmp_path)
    finally:
        proc.kill()
        proc.wait(timeout=30)


def test_http_runs_calls_side_by_side_and_cancels_them(tmp_path):
    proc = _start(tmp_path, TOKEN)
    try:
        port = _port(proc, tmp_path)
        path = "/mcp/" + TOKEN
        slow = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "execute", "arguments": {
            "command": [sys.executable, "-c", "import time; open('started', 'w').close(); time.sleep(60)"],
            "cwd": str(tmp_path)}}}
        replies = []
        call = threading.Thread(target=lambda: replies.append(_request(port, path, slow)), daemon=True)
        call.start()
        deadline = time.monotonic() + 30
        while not (tmp_path / "started").exists():
            assert time.monotonic() < deadline, "the slow call never started"
            time.sleep(0.1)
        # Answered while the slow call runs: calls don't queue behind it.
        assert _request(port, path, {"jsonrpc": "2.0", "id": 8, "method": "ping"}) == (
            200, {"jsonrpc": "2.0", "id": 8, "result": {}})
        cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}}
        assert _request(port, path, cancel) == (202, None)
        call.join(timeout=30)
        assert replies == [(202, None)]  # a cancelled request gets no reply
    finally:
        proc.kill()
        proc.wait(timeout=30)


def test_http_sends_no_progress(tmp_path):
    proc = _start(tmp_path, TOKEN, progress_interval_seconds=0.3)
    try:
        port = _port(proc, tmp_path)
        call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "execute", "_meta": {"progressToken": "h"},
            "arguments": {"command": [sys.executable, "-c", "import time; time.sleep(1.5)"], "cwd": str(tmp_path)}}}
        status, reply = _request(port, "/mcp/" + TOKEN, call)
        # One plain JSON reply to the call, no notification before it.
        assert status == 200 and reply["id"] == 5 and "result" in reply and "method" not in reply, reply
    finally:
        proc.kill()
        proc.wait(timeout=30)


def test_http_port_is_not_shared(tmp_path):
    first = _start(tmp_path, TOKEN)
    try:
        port = _port(first, tmp_path)
        (tmp_path / "second").mkdir()
        second = _start(tmp_path / "second", TOKEN, port)
        try:
            # Sharing would let an old server keep answering after a token change.
            assert second.wait(timeout=60) == 2
        finally:
            second.kill()
        assert "cannot listen" in _stderr(tmp_path / "second")
    finally:
        first.kill()
        first.wait(timeout=30)


def test_http_needs_a_long_token(tmp_path):
    for token in (None, "short"):
        proc = _start(tmp_path, token)
        try:
            assert proc.wait(timeout=60) == 2
        finally:
            proc.kill()
        assert "http_token" in _stderr(tmp_path)
