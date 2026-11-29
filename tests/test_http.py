import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOKEN = "test-token_0123456789"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(tmp_path, token):
    config = {"workspace_root": str(tmp_path), "spill_dir": str(tmp_path / "spill")}
    if token is not None:
        config["http_token"] = token
    (tmp_path / "lf.json").write_text(json.dumps(config))
    port = _free_port()
    err = open(tmp_path / "server.err", "wb")
    try:
        proc = subprocess.Popen([sys.executable, "-m", "agent_runtime.server", "--http", str(port)],
                                cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                env={**os.environ, "LOCALFORGE_CONFIG": str(tmp_path / "lf.json")})
    finally:
        err.close()
    return proc, port


def _stderr(tmp_path):
    return (tmp_path / "server.err").read_bytes().decode("utf-8", "replace")


def _request(port, path, message=None, method="POST"):
    data = None if message is None else json.dumps(message).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(request, timeout=60) as reply:
            body = reply.read()
            return reply.status, json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        return e.code, None


def _wait_listening(proc, port, tmp_path):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        assert proc.poll() is None, f"server exited; stderr: {_stderr(tmp_path)}"
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.2)
    raise AssertionError(f"server not listening in 30 s; stderr: {_stderr(tmp_path)}")


def test_http_serves_mcp_only_at_the_token_path(tmp_path):
    proc, port = _start(tmp_path, TOKEN)
    try:
        _wait_listening(proc, port, tmp_path)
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
    finally:
        proc.kill()
        proc.wait(timeout=30)


def test_http_needs_a_long_token(tmp_path):
    for token in (None, "short"):
        proc, _ = _start(tmp_path, token)
        assert proc.wait(timeout=60) == 2
        assert "http_token" in _stderr(tmp_path)
