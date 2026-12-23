import base64
import codecs
import errno
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
import pytest
from agent_runtime.config import Config
from agent_runtime.server import Server
from agent_runtime.errors import RuntimeFault
from agent_runtime.security import find_pwsh, find_rg

def make(tmp, mode="DEVELOPMENT", network="unrestricted", **kwargs):
    # Keep saved output out of the real %TEMP% folder and out of tmp.
    kwargs.setdefault("spill_dir", str(Path(tmp).parent / (Path(tmp).name + "-spill")))
    # And backups out of the real user folder and out of tmp.
    kwargs.setdefault("checkpoint_dir", str(Path(tmp).parent / (Path(tmp).name + "-ck")))
    kwargs.setdefault("advanced_features", True)
    # No language servers unless a test asks (and carries the lsp mark, see conftest).
    kwargs.setdefault("lsp", False)
    # Most tests call with paths relative to tmp; the shared-cwd guard has its own tests.
    kwargs.setdefault("require_absolute_paths", False)
    cfg = Config(str(tmp), mode=mode, allowed_read_roots=[str(tmp)], allowed_write_roots=[str(tmp)],
                 network=network, inherit_environment=["PATH"], default_shell="cmd" if os.name == "nt" else "sh", **kwargs)
    return Server(cfg)

@pytest.fixture
def no_rg(monkeypatch):
    # find_rg finds nothing, so search takes its Python fallback.
    monkeypatch.setattr("agent_runtime.capabilities.find_rg", lambda: None)

def test_mcp_protocol(tmp_path):
    server = make(tmp_path)
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["serverInfo"]["name"] == "localforge-mcp"
    assert "logging" in init["result"]["capabilities"]
    assert init["result"]["instructions"].startswith("LocalForge rules:")
    tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    assert {item["name"] for item in tools} == {"workspace", "filesystem", "search", "multi_search", "batch", "git", "execute", "process", "todo", "program", "mcp"}
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "method": "unknown-notification"}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 3, "method": "bogus"})["error"]["code"] == -32601
    with pytest.raises(ValueError): server.handle([])
    with pytest.raises(RuntimeFault): server.call("missing", {})
    with pytest.raises(RuntimeFault): server.call("workspace", {})

def test_filesystem_and_modes(tmp_path):
    server = make(tmp_path, max_file_read_bytes=5)
    server.cap.filesystem("write", "a.txt", "hello world")
    result = server.cap.filesystem("read", "a.txt")
    assert result["content"] == "hello" and result["truncated"]
    # replace_text reads the whole file, so it follows the
    # same cap; edit via a server with the default limit.
    full = make(tmp_path)
    full.cap.filesystem("replace_text", "a.txt", old_text="world", new_text="agent")
    assert (tmp_path / "a.txt").read_text() == "hello agent"
    with pytest.raises(RuntimeFault):
        full.cap.filesystem("replace_text", "a.txt", old_text="missing", new_text="x")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("read", "../escape")
    readonly = make(tmp_path, "READ_ONLY")
    assert readonly.cap.filesystem("list", ".")["entries"]
    with pytest.raises(RuntimeFault): readonly.cap.filesystem("write", "b.txt", "x")

def test_symlink_escape_when_supported(tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    server = make(tmp_path)
    with pytest.raises(RuntimeFault): server.cap.filesystem("list", "link")

def test_execute_results_shell_timeout_large_env_and_network(tmp_path):
    server = make(tmp_path)
    ok = server.cap.execute([sys.executable, "-c", "print('ok')"])
    assert ok["success"] and "ok" in ok["stdout"]
    shell = server.cap.execute("echo shell-ok", shell=True)
    assert shell["success"] and "shell-ok" in shell["stdout"]
    auto = server.cap.execute("echo invalid")
    assert auto["success"] and "invalid" in auto["stdout"]
    bad = server.cap.execute([sys.executable, "-c", "raise SystemExit(7)"])
    assert bad["exit_code"] == 7 and bad["error_type"] == "process_exit"
    timeout = server.cap.execute([sys.executable, "-c", "import time;time.sleep(2)"], timeout=.05, kill_on_timeout=True)
    assert timeout["error_type"] == "timeout"
    capped = make(tmp_path, max_capture_bytes=1000)
    big = capped.cap.execute([sys.executable, "-c", "print('x'*5000)"])
    assert big["stdout_truncated"] and len(big["stdout"]) <= 1000
    with pytest.raises(RuntimeFault): server.cap.execute([sys.executable, "-c", "pass"], env={"API_KEY": "bad"})
    offline = make(tmp_path, network="disabled")
    with pytest.raises(RuntimeFault): offline.cap.execute(["git", "clone", "https://example.test/x"])

def test_process_lifecycle_restart_duplicate_and_concurrency(tmp_path):
    server = make(tmp_path)
    command = ["cmd.exe", "/c", "echo ready & ping -n 2 127.0.0.1 >nul"] if os.name == "nt" else ["/bin/sh", "-c", "echo ready; sleep .3"]
    ids = [server.processes.start(command, process_id=f"worker-{n}")["process_id"] for n in range(2)]
    with pytest.raises(RuntimeFault): server.processes.start(command, process_id="worker-0")
    for process_id in ids:
        output = server.processes.read(process_id, wait_ms=1000)
        assert "ready" in output["stdout"] and "chunks" not in output
    chunked = server.call("process", {"action": "read", "process_id": ids[0], "format": "chunks"})
    assert "ready" in "".join(c["text"] for c in chunked["chunks"]) and "stdout" not in chunked
    with pytest.raises(RuntimeFault):
        server.call("process", {"action": "read", "process_id": ids[0], "format": "bogus"})
    restarted = server.processes.restart("worker-0")
    assert restarted["process_id"] == "worker-0"
    for process_id in ids: server.processes.stop(process_id, True)

def test_process_wait_for_exit_pattern_or_timeout(tmp_path):
    server = make(tmp_path)
    lines = server.call("process", {"action": "start", "command": [
        sys.executable, "-c", "for n in range(100): print('row', n)"]})["process_id"]
    done = server.call("process", {"action": "wait", "process_id": lines, "wait_ms": 20000, "tail_lines": 5})
    assert done["state"] == "exited" and done["exit_code"] == 0 and done["reason"] == "exited"
    assert done["tail"].splitlines() == [f"row {n}" for n in range(95, 100)]
    assert done["next_after"] >= 1 and done["matched"] is None
    serve = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import time; print('starting', flush=True); time.sleep(0.3); "
        "print('READY on 8080', flush=True); time.sleep(30)")]})["process_id"]
    started = time.monotonic()
    ready = server.call("process", {"action": "wait", "process_id": serve, "pattern": r"READY on \d+", "wait_ms": 20000})
    assert ready["reason"] == "matched" and ready["matched"] == "READY on 8080" and ready["state"] == "running"
    assert time.monotonic() - started < 15
    started = time.monotonic()
    idle = server.call("process", {"action": "wait", "process_id": serve, "pattern": "never",
                                   "after": ready["next_after"], "wait_ms": 500})
    assert idle["reason"] == "timeout" and idle["state"] == "running" and time.monotonic() - started < 10
    with pytest.raises(RuntimeFault) as exc:
        server.call("process", {"action": "wait", "process_id": serve, "pattern": "(unclosed"})
    assert exc.value.code == "invalid_arguments"
    server.processes.stop(serve, True)

def test_process_wait_resumes_after_the_matched_line(tmp_path):
    server = make(tmp_path)
    # Both lines in one write, so most likely in one chunk.
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys, time; sys.stdout.write('Compiled\\nTests passed\\n'); sys.stdout.flush(); time.sleep(30)")]})["process_id"]
    try:
        first = server.call("process", {"action": "wait", "process_id": pid, "pattern": "Compiled", "wait_ms": 20000})
        assert first["reason"] == "matched" and first["matched"] == "Compiled", first
        second = server.call("process", {"action": "wait", "process_id": pid, "pattern": "Tests passed",
                                         "after": first["next_after"], "wait_ms": 3000})
        assert second["reason"] == "matched" and second["matched"] == "Tests passed", second
        # A matched line is not matched again from its cursor.
        again = server.call("process", {"action": "wait", "process_id": pid, "pattern": "Compiled|Tests",
                                        "after": second["next_after"], "wait_ms": 500})
        assert again["reason"] == "timeout", again
    finally:
        server.processes.stop(pid, True)

def test_process_wait_matches_a_line_the_cursor_cuts_as_a_whole(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys, time; sys.stdout.write('abc'); sys.stdout.flush(); time.sleep(1); "
        "sys.stdout.write('ERROR-def\\n'); sys.stdout.flush(); time.sleep(30)")]})["process_id"]
    try:
        read = server.processes.read(pid, wait_ms=10000)
        assert read["stdout"] == "abc", read
        # The cursor sits inside the line "abcERROR-def": it is matched
        # whole, so the fragment after the cursor is not a line start.
        cut = server.call("process", {"action": "wait", "process_id": pid, "pattern": "^ERROR",
                                      "after": read["next_after"], "wait_ms": 3000})
        assert cut["reason"] == "timeout", cut
        whole = server.call("process", {"action": "wait", "process_id": pid, "pattern": "^abcERROR-def$",
                                        "after": read["next_after"], "wait_ms": 3000})
        assert whole["reason"] == "matched" and whole["matched"] == "abcERROR-def", whole
    finally:
        server.processes.stop(pid, True)

def _waits(server, pid, pattern, rounds=4, after=0):
    # Waits from each next_after until one does not match.
    seen = []
    for _ in range(rounds):
        out = server.call("process", {"action": "wait", "process_id": pid, "pattern": pattern,
                                      "after": after, "wait_ms": 20000})
        # The cursor never moves back.
        assert out["next_after"] >= after, (out, after)
        if out["reason"] != "matched":
            break
        seen.append(out["matched"])
        after = out["next_after"]
    return seen, out

def test_process_wait_at_exit_matches_each_unfinished_last_line_once(tmp_path):
    server = make(tmp_path)
    # Both streams end without a newline, then the process exits.
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys, time; sys.stdout.write('AAA match'); sys.stdout.flush(); time.sleep(0.3); "
        "sys.stderr.write('BBB match'); sys.stderr.flush()")]})["process_id"]
    try:
        seen, out = _waits(server, pid, "match")
        assert seen == ["AAA match", "BBB match"] and out["reason"] == "exited", (seen, out)
    finally:
        server.processes.stop(pid, True)
    # An unfinished last line after a match in the same chunk is still new.
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys; sys.stdout.write('x match\\ny match'); sys.stdout.flush()")]})["process_id"]
    try:
        seen, out = _waits(server, pid, "match")
        assert seen == ["x match", "y match"] and out["reason"] == "exited", (seen, out)
    finally:
        server.processes.stop(pid, True)

@pytest.mark.parametrize("script, expected", [
    # A finished line in the other stream matches after the unfinished one.
    ("sys.stderr.write('warn match'); sys.stderr.flush(); time.sleep(1); "
     "sys.stdout.write('ok match\\n'); sys.stdout.flush()", ["ok match", "warn match"]),
    # The other stream finishes its line after the unfinished one.
    ("sys.stdout.write('a match'); sys.stdout.flush(); time.sleep(1); "
     "sys.stderr.write('b match'); sys.stderr.flush(); time.sleep(1); "
     "sys.stdout.write('\\n'); sys.stdout.flush()", ["a match", "b match"]),
], ids=["other-stream-match", "other-stream-newline"])
def test_process_wait_at_exit_matches_an_unfinished_line_before_the_cursor(tmp_path, script, expected):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [
        sys.executable, "-c", "import sys, time; " + script]})["process_id"]
    try:
        seen, out = _waits(server, pid, "match")
        assert seen == expected and out["reason"] == "exited", (seen, out)
    finally:
        server.processes.stop(pid, True)

@pytest.mark.parametrize("first", ["timeout", "exited"])
def test_process_wait_from_a_timeout_or_exit_cursor_keeps_the_unfinished_line(tmp_path, first):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys, time; sys.stdout.write('late match'); sys.stdout.flush(); time.sleep(1)")]})["process_id"]
    try:
        assert server.processes.read(pid, wait_ms=10000)["stdout"] == "late match"
        if first == "timeout":
            # A pattern wait times out while the last line is still unfinished.
            early = server.call("process", {"action": "wait", "process_id": pid, "pattern": "match", "wait_ms": 300})
        else:
            # A wait without a pattern looks at no line.
            early = server.call("process", {"action": "wait", "process_id": pid, "wait_ms": 20000})
        assert early["reason"] == first and early["next_after"] > 0, early
        seen, out = _waits(server, pid, "match", after=early["next_after"])
        assert seen == ["late match"] and out["reason"] == "exited", (seen, out)
    finally:
        server.processes.stop(pid, True)

def test_process_wait_from_a_read_cursor_skips_the_chunk_read_returned(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys, time; sys.stdout.write('err one\\nerr two\\n'); sys.stdout.flush(); time.sleep(30)")]})["process_id"]
    try:
        first = server.call("process", {"action": "wait", "process_id": pid, "pattern": "err", "wait_ms": 20000})
        assert first["matched"] == "err one", first
        read = server.processes.read(pid)
        assert "err two" in read["stdout"], read
        # read showed the whole chunk, so its cursor does not resume inside it.
        again = server.call("process", {"action": "wait", "process_id": pid, "pattern": "err",
                                        "after": read["next_after"], "wait_ms": 500})
        assert again["reason"] == "timeout", again
    finally:
        server.processes.stop(pid, True)

def test_process_wait_from_a_read_cursor_keeps_read_lines_done_under_an_older_mark(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys, time; sys.stdout.write('a\\n'); sys.stdout.flush(); time.sleep(1); "
        "sys.stderr.write('ERR half done'); sys.stderr.flush(); time.sleep(1); "
        "sys.stdout.write('Compiled\\n'); sys.stdout.flush(); time.sleep(2)")]})["process_id"]
    try:
        # A match marks the newest chunk (3).
        first = server.call("process", {"action": "wait", "process_id": pid, "pattern": "Compiled", "wait_ms": 20000})
        assert first["matched"] == "Compiled" and first["next_after"] == 3, first
        # read stops at chunk 2, so the mark at 3 stays; it showed "ERR half done".
        # 20 bytes: "a\n" (3 with Windows' CRLF) + 13, not "Compiled" too.
        read = server.processes.read(pid, limit_bytes=20)
        assert read["next_after"] == 2 and read["stderr"] == "ERR half done", read
        early = server.call("process", {"action": "wait", "process_id": pid, "pattern": "done",
                                        "after": 2, "wait_ms": 20000})
        assert early["reason"] == "exited", early
        seen, last = _waits(server, pid, "done", after=early["next_after"])
        assert seen == [] and last["reason"] == "exited", (seen, last)
    finally:
        server.processes.stop(pid, True)

@pytest.mark.parametrize("first", ["timeout", "exited", "no-pattern"])
def test_process_wait_from_a_read_cursor_never_repeats_what_read_showed(tmp_path, first):
    server = make(tmp_path)
    # Both streams end with an unfinished line, then the process sleeps and exits.
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", (
        "import sys, time; sys.stdout.write('ok\\nout done'); sys.stdout.flush(); "
        "sys.stderr.write('ERR half done'); sys.stderr.flush(); time.sleep(2)")]})["process_id"]
    try:
        out = err = ""
        after, deadline = 0, time.monotonic() + 20
        while not ("out done" in out and "ERR half done" in err) and time.monotonic() < deadline:
            got = server.processes.read(pid, after=after, wait_ms=5000)
            out, err, after = out + got["stdout"], err + got["stderr"], got["next_after"]
        assert "out done" in out and "ERR half done" in err, (out, err)
        # A wait from the read cursor that matches nothing, then waits from its cursor.
        if first == "timeout":
            early = server.call("process", {"action": "wait", "process_id": pid, "pattern": "done",
                                            "after": after, "wait_ms": 300})
        elif first == "exited":
            early = server.call("process", {"action": "wait", "process_id": pid, "pattern": "done",
                                            "after": after, "wait_ms": 20000})
        else:
            early = server.call("process", {"action": "wait", "process_id": pid, "after": after, "wait_ms": 20000})
        assert early["reason"] == ("timeout" if first == "timeout" else "exited"), early
        # read already showed both unfinished lines, so they never come back.
        seen, last = _waits(server, pid, "done", after=early["next_after"])
        assert seen == [] and last["reason"] == "exited", (seen, last)
    finally:
        server.processes.stop(pid, True)

@pytest.mark.parametrize("engine", ["ripgrep", "python"])
def test_long_lines_are_cut_in_reads_and_search(tmp_path, request, engine):
    if engine == "python":
        request.getfixturevalue("no_rg")
    elif shutil.which("rg") is None:
        pytest.skip("rg unavailable")
    server = make(tmp_path)
    cut = "x" * 2000 + "...[line cut: 10006 chars]"
    (tmp_path / "min.js").write_text("short needle\n" + "x" * 5000 + "needle" + "y" * 5000 + "\nend\n")
    lines = server.cap.filesystem("read", "min.js", line_start=1)["content"].split("\n")
    assert lines == ["1\tshort needle", "2\t" + cut, "3\tend"]
    for path in ("min.js", "."):
        matches = server.cap.search("needle", path=path, context_lines=1)["results"][0]["matches"]
        assert matches[1]["text"] == cut and matches[0]["after"] == ["2\t" + cut]
    # A tail read keeps only the cut head of each long line.
    assert server.cap.filesystem("read", "min.js", line_start=-2)["content"].split("\n") == ["2\t" + cut, "3\tend"]

def test_search_timeout_says_what_to_do(tmp_path, monkeypatch):
    if shutil.which("rg") is None:
        pytest.skip("rg unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("x\n")

    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

    monkeypatch.setattr(subprocess, "run", slow)
    for kwargs in ({"query": "x"}, {"files_only": True}, {"query": "x", "path": "a.txt"}):
        with pytest.raises(RuntimeFault) as exc:
            server.cap.search(**kwargs)
        assert exc.value.code == "timeout" and "timed out" in exc.value.message and "glob" in exc.value.message

def test_python_search_timeout_says_what_to_do(tmp_path, monkeypatch, no_rg):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("x\n")
    # A deadline already past: the walk stops at the first file.
    monkeypatch.setattr("agent_runtime.capabilities.RG_TIMEOUT_SECONDS", -1)
    for kwargs in ({"query": "x"}, {"files_only": True}, {"query": "x", "path": "a.txt"}):
        with pytest.raises(RuntimeFault) as exc:
            server.cap.search(**kwargs)
        assert exc.value.code == "timeout" and "timed out" in exc.value.message and "glob" in exc.value.message

def test_read_lines_negative_start_reads_from_the_end(tmp_path):
    server = make(tmp_path)
    (tmp_path / "f.txt").write_text("".join(f"row {n}\n" for n in range(1, 201)))
    out = server.cap.filesystem("read", "f.txt", line_start=-50)
    lines = out["content"].split("\n")
    assert len(lines) == 50 and lines[0] == "151\trow 151" and lines[-1] == "200\trow 200"
    assert out["line_start"] == 151 and out["line_end"] == 200 and out["total_lines"] == 200 and not out["truncated"]
    (tmp_path / "s.txt").write_text("a\nb\n")
    short = server.cap.filesystem("read", "s.txt", line_start=-10)
    assert short["content"] == "1\ta\n2\tb" and short["line_start"] == 1 and short["total_lines"] == 2
    assert server.call("filesystem", {"action": "read", "path": "s.txt", "line_start": "-1"})["content"] == "2\tb"
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("read", "f.txt", line_start=-5, line_end=10)
    assert exc.value.code == "invalid_arguments"
    small = make(tmp_path, max_read_chars=64).cap.filesystem("read", "f.txt", line_start=-50)
    assert small["truncated"] and small["content"].endswith("200\trow 200") and len(small["content"]) <= 64
    assert small["line_start"] > 151 and "note" in small
    # An empty file has no lines to number, and a file that is only a BOM is empty.
    (tmp_path / "empty.txt").write_bytes(b"")
    (tmp_path / "bom.txt").write_bytes(b"\xef\xbb\xbf")
    for name in ("empty.txt", "bom.txt"):
        tail = server.cap.filesystem("read", name, line_start=-5)
        assert (tail["content"], tail["line_start"], tail["line_end"], tail["total_lines"]) == ("", 0, 0, 0), tail
        head = server.cap.filesystem("read", name, line_start=1)
        assert head["content"] == "" and head["total_lines"] == 0, head

def test_utf8_bom_is_hidden_and_kept(tmp_path):
    server = make(tmp_path)
    bom = b"\xef\xbb\xbf"
    path = tmp_path / "b.txt"
    path.write_bytes(bom + b"first\nsecond\n")
    assert server.cap.filesystem("read", "b.txt")["content"] == "first\nsecond\n"
    assert server.cap.filesystem("read", "b.txt", line_start=1)["content"] == "1\tfirst\n2\tsecond"
    server.cap.filesystem("apply_patch", ".", patch="--- a/b.txt\n+++ b/b.txt\n@@ -1,2 +1,2 @@\n-first\n+FIRST\n second\n")
    assert path.read_bytes() == bom + b"FIRST\nsecond\n"
    replaced = server.cap.filesystem("replace_text", "b.txt", old_text="FIRST", new_text="one")
    assert "\ufeff" not in replaced["diff"] and path.read_bytes() == bom + b"one\nsecond\n"
    edited = server.cap.filesystem("multi_edit", "b.txt", edits=[{"old_text": "one", "new_text": "uno"}])
    assert "\ufeff" not in edited["diff"] and path.read_bytes() == bom + b"uno\nsecond\n"
    written = server.cap.filesystem("write", "b.txt", "new\n")
    assert path.read_bytes() == bom + b"new\n" and "\ufeff" not in written["diff"]
    server.cap.filesystem("write", "b.txt", "\ufeffown\n")
    assert path.read_bytes() == bom + b"own\n"
    # A file without one never gets one.
    (tmp_path / "plain.txt").write_bytes(b"x\n")
    server.cap.filesystem("write", "plain.txt", "y\n")
    assert (tmp_path / "plain.txt").read_bytes() == b"y\n"

def test_patch_from_git_diff_of_a_bom_file_applies(tmp_path):
    server = make(tmp_path)
    bom = b"\xef\xbb\xbf"
    path = tmp_path / "c.txt"
    path.write_bytes(bom + b"first\nsecond\n")
    # git diff shows the BOM as "\ufeff" on line 1, old and new.
    server.cap.filesystem("apply_patch", ".", patch="--- a/c.txt\n+++ b/c.txt\n@@ -1,2 +1,2 @@\n-\ufefffirst\n+\ufeffFIRST\n second\n")
    assert path.read_bytes() == bom + b"FIRST\nsecond\n"
    server.cap.filesystem("apply_patch", ".", patch="--- a/c.txt\n+++ b/c.txt\n@@ -1,2 +1,2 @@\n \ufeffFIRST\n-second\n+SECOND\n")
    assert path.read_bytes() == bom + b"FIRST\nSECOND\n"

def test_replace_all_replaces_every_exact_match(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "r.txt"
    path.write_text("a = old\nb = old\nc = old()\n")
    out = server.call("filesystem", {"action": "replace_text", "path": "r.txt", "old_text": "old", "new_text": "new",
                                     "replace_all": "true"})
    assert out["replacements"] == 3 and path.read_text() == "a = new\nb = new\nc = new()\n"
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "r.txt", old_text="missing", new_text="x", replace_all=True)
    assert exc.value.code == "content_mismatch" and "replace_all" in exc.value.message
    # Both together: every exact match, and there must be exactly that many.
    out = server.cap.filesystem("replace_text", "r.txt", old_text="new", new_text="neu", replace_all=True, expected_occurrences=3)
    assert out["replacements"] == 3 and path.read_text() == "a = neu\nb = neu\nc = neu()\n"
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "r.txt", old_text="neu", new_text="x", replace_all=True, expected_occurrences=2)
    assert exc.value.code == "content_mismatch" and path.read_text() == "a = neu\nb = neu\nc = neu()\n"
    # Exact matches only: no typography fallback, which every match would repeat.
    path.write_text("say \u201chi\u201d\nsay \u201chi\u201d\n", encoding="utf-8")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("replace_text", "r.txt", old_text='"hi"', new_text="'hi'", replace_all=True)
    # With a count too it stays exact-only: replace_all is what was asked for.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "r.txt", old_text='"hi"', new_text="'hi'", replace_all=True,
                              expected_occurrences=2)
    assert exc.value.code == "content_mismatch"
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "r.txt", edits=[
            {"old_text": '"hi"', "new_text": "'hi'", "replace_all": True, "expected_occurrences": 2}])
    assert exc.value.code == "content_mismatch"
    assert path.read_text(encoding="utf-8") == "say \u201chi\u201d\nsay \u201chi\u201d\n"
    out = server.cap.filesystem("multi_edit", "r.txt", edits=[
        {"old_text": "say", "new_text": "said", "replace_all": True},
        {"old_text": "said", "new_text": "told", "expected_occurrences": 2}])
    assert [entry["replacements"] for entry in out["edits"]] == [2, 2]
    assert path.read_text(encoding="utf-8") == "told \u201chi\u201d\ntold \u201chi\u201d\n"
    out = server.cap.filesystem("multi_edit", "r.txt", edits=[
        {"old_text": "told", "new_text": "x", "replace_all": True, "expected_occurrences": 2}])
    assert out["edits"][0]["replacements"] == 2
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "r.txt", edits=[
            {"old_text": "x", "new_text": "y", "replace_all": True, "expected_occurrences": 3}])
    assert exc.value.code == "content_mismatch"
    assert path.read_text(encoding="utf-8") == "x \u201chi\u201d\nx \u201chi\u201d\n"

def test_missing_relative_path_is_retried_from_the_git_root(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    assert server.cap.execute(["git", "init", "-q"])["success"]
    (tmp_path / "src").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "src" / "app.py").write_text("needle\n")
    server.cap.workspace("set_cwd", "docs")
    # A path copied from git status, after set_cwd into a subfolder.
    read = server.cap.filesystem("read", "src/app.py", line_start=1)
    assert read["content"] == "1\tneedle" and "Git root" in read["note"]
    assert "Git root" in server.cap.filesystem("stat", "src/app.py")["note"]
    listed = server.cap.filesystem("list", "src")
    assert [entry["name"] for entry in listed["entries"]] == ["app.py"] and "Git root" in listed["note"]
    found = server.cap.search("needle", path="src")
    assert found["match_count"] == 1 and "Git root" in found["note"]
    # Writes are not retried there; the error names the Git-root path instead.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "src/app.py", old_text="needle", new_text="pin")
    assert exc.value.code == "path_not_found" and "Git root" in exc.value.message and "app.py" in exc.value.message
    assert "writes, deletes and moves are not retried" in exc.value.message
    assert (tmp_path / "src" / "app.py").read_text() == "needle\n"
    # A write there would make a second file instead of changing the one read.
    (tmp_path / "README.md").write_text("root\n")
    assert "Git root" in server.cap.filesystem("read", "README.md")["note"]
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("write", "README.md", content="new\n")
    assert exc.value.code == "invalid_arguments" and "Git root" in exc.value.message, exc.value.message
    assert "./README.md" in exc.value.message
    assert not (tmp_path / "docs" / "README.md").exists() and (tmp_path / "README.md").read_text() == "root\n"
    # ./ (or an absolute path) means create it in the cwd.
    server.cap.filesystem("write", "./README.md", content="here\n")
    assert (tmp_path / "docs" / "README.md").read_text() == "here\n"
    # A path that exists nowhere is created in the cwd as before.
    server.cap.filesystem("write", "fresh.md", content="x\n")
    assert (tmp_path / "docs" / "fresh.md").read_text() == "x\n"
    # The same path policy applies from the Git root.
    denied = make(tmp_path, denied_paths=[str(tmp_path / "src")])
    denied.cap.workspace("set_cwd", "docs")
    with pytest.raises(RuntimeFault) as exc:
        denied.cap.filesystem("read", "src/app.py")
    assert exc.value.code == "path_not_found" and "Git root" not in exc.value.message

def test_git_log_default_count_gives_way(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    for argv in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"], ["commit", "-q", "--allow-empty", "-m", "base"]):
        assert server.cap.git("run", argv)["success"]
    ran, real = [], server.cap.execute

    def spy(command, **kwargs):
        ran.append(command)
        return real(command, **kwargs)
    monkeypatch.setattr(server.cap, "execute", spy)
    for args in ([], ["--grep", "-n"], ["--author", "-5"], ["-S", "-1"], ["--", "-5"]):
        out = server.call("git", {"action": "log", "args": args})
        assert out["success"] and ran.pop().count("20") == 1, (args, out)
    for args in (["-1"], ["-n", "1"], ["-n1"], ["--max-count=1"], ["--max-count", "1"], ["--grep", "x", "-1"]):
        out = server.call("git", {"action": "log", "args": args})
        assert out["success"] and "20" not in ran.pop(), (args, out)


def test_execute_and_git_echo_the_command_only_on_failure(tmp_path):
    server = make(tmp_path)
    ok = server.call("execute", {"command": [sys.executable, "-c", "print('hi')"]})
    assert ok["success"] is True and "command" not in ok and ok["stdout"].strip() == "hi"
    bad = server.call("execute", {"command": [sys.executable, "-c", "import sys; sys.exit(3)"]})
    assert bad["success"] is False and bad["command"][-1] == "import sys; sys.exit(3)"
    slow = server.cap.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5, kill_on_timeout=True)
    assert slow["success"] is False and slow["error_type"] and "command" in slow
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    assert server.call("git", {"action": "run", "args": ["init", "-q"]})["success"]
    (tmp_path / "new.txt").write_text("x\n")
    for call in ({"action": "status"}, {"action": "diff", "include_untracked": True}):
        out = server.call("git", call)
        assert out["success"] is True and "command" not in out, (call, out)
    broken = server.call("git", {"action": "run", "args": ["no-such-subcommand"]})
    assert broken["success"] is False and "no-such-subcommand" in broken["command"]


def test_search_reports_applied_excludes_only_when_asked_or_empty(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hello UserService\n")
    found = server.cap.search("UserService")
    assert found["results"] and "applied_excludes" not in found
    extra = server.cap.search("UserService", exclude=["skip/"])
    assert extra["results"] and "skip/" in extra["applied_excludes"]
    assert "**/.git/" in server.cap.search("no-such-text")["applied_excludes"]
    assert "**/.git/" in server.cap.search(files_only=True, glob=["*.nope"])["applied_excludes"]
    counted = server.cap.search("UserService", count=True)
    assert counted["counts"] and "applied_excludes" not in counted
    assert "applied_excludes" in server.cap.search("no-such-text", count=True)
    single = server.cap.search("UserService", path="a.txt")
    assert single["results"] and "applied_excludes" not in single
    out = server.call("multi_search", {"searches": [
        {"query": "UserService", "label": "hit"}, {"query": "no-such-text", "label": "miss"},
        {"query": "UserService", "exclude": ["skip/"], "label": "excluded"}]})
    hit, miss, excluded = out["results"]
    assert "applied_excludes" not in hit and "applied_excludes" in miss and "skip/" in excluded["applied_excludes"]

def test_git_diff_can_include_untracked_files(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    for argv in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        assert server.cap.git("run", argv)["success"]
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "tracked.txt").write_text("one\n")
    assert server.cap.git("run", ["add", "--", ".gitignore", "tracked.txt"])["success"]
    assert server.cap.git("run", ["commit", "-q", "-m", "base"])["success"]
    (tmp_path / "tracked.txt").write_text("two\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "new.txt").write_text("fresh\n")
    (tmp_path / "ignored.txt").write_text("hidden\n")
    (tmp_path / "big.txt").write_text("".join(f"line {n}\n" for n in range(5000)))
    plain = server.cap.git("diff")
    assert "+two" in plain["stdout"] and "new.txt" not in plain["stdout"]
    server.cap.workspace("set_cwd", "sub")
    out = server.call("git", {"action": "diff", "include_untracked": True})
    text = out["stdout"]
    assert out["success"] and "+two" in text and "+fresh" in text and "ignored.txt" not in text
    assert "[new file cut:" in text and "+line 4999" not in text and len(text) < 20000
    # The real index is untouched: the new files are still untracked.
    status = server.cap.git("run", ["status", "--porcelain", "--untracked-files=all"])["stdout"]
    assert "?? sub/new.txt" in status and "?? big.txt" in status
    # The new files are diffed against the working tree only: a staged
    # view or a revision would show every tracked file as deleted.
    for extra in (["--cached"], ["--staged"], ["HEAD"], ["--stat", "HEAD~0..HEAD"], ["-O", "-S", "HEAD"]):
        with pytest.raises(RuntimeFault) as exc:
            server.call("git", {"action": "diff", "include_untracked": True, "args": extra})
        assert exc.value.code == "invalid_arguments" and "include_untracked" in exc.value.message, extra
    # Options and pathspecs still work.
    only = server.call("git", {"action": "diff", "include_untracked": True, "args": ["-U1", "--", "new.txt"]})
    assert "+fresh" in only["stdout"] and "+two" not in only["stdout"] and "deleted" not in only["stdout"]
    # An option's value given as its own argument is not taken for a revision.
    pick = server.call("git", {"action": "diff", "include_untracked": True, "args": ["-S", "HEAD", "--", "new.txt"]})
    assert pick["success"] and "deleted" not in pick["stdout"], pick
    # Other actions ignore it, with a note.
    logged = server.call("git", {"action": "log", "include_untracked": True})
    assert logged["success"] and "include_untracked" in logged["note"], logged
    # status with it lists every untracked file, even where the repo config hides them.
    server.cap.git("run", ["config", "status.showUntrackedFiles", "no"])
    assert "\n? " not in server.call("git", {"action": "status"})["stdout"]
    status = server.call("git", {"action": "status", "include_untracked": True})
    assert status["success"] and "? new.txt" in status["stdout"] and "note" not in status, status
    # A new repository has no index file yet.
    other = tmp_path.parent / (tmp_path.name + "-fresh")
    other.mkdir()
    fresh = make(other)
    assert fresh.cap.git("run", ["init", "-q"])["success"]
    (other / "only.txt").write_text("first\n")
    assert "+first" in fresh.call("git", {"action": "diff", "include_untracked": True})["stdout"]

def test_git_diff_untracked_with_exit_code(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    for argv in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        assert server.cap.git("run", argv)["success"]
    (tmp_path / "t.txt").write_text("one\n")
    assert server.cap.git("run", ["add", "--", "t.txt"])["success"]
    assert server.cap.git("run", ["commit", "-q", "-m", "base"])["success"]
    (tmp_path / "t.txt").write_text("two\n")
    (tmp_path / "new.txt").write_text("fresh\n")
    # With tracked changes, --exit-code makes the plain diff exit 1; the new files are still added.
    coded = server.call("git", {"action": "diff", "include_untracked": True, "args": ["--exit-code"]})
    assert coded["untracked_files"] == 1 and "+fresh" in coded["stdout"] and "+two" in coded["stdout"], coded
    assert coded["exit_code"] == 1 and "note" not in coded, coded
    # Only the new file differs: still exit 1.
    assert server.cap.git("run", ["commit", "-q", "-am", "two"])["success"]
    alone = server.call("git", {"action": "diff", "include_untracked": True, "args": ["--quiet"]})
    assert alone["exit_code"] == 1 and alone["stdout"] == "", alone

def test_git_diff_untracked_skips_what_it_cannot_add(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path, max_file_read_bytes=1000)
    for argv in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        assert server.cap.git("run", argv)["success"]
    (tmp_path / "tracked.txt").write_text("one\n")
    assert server.cap.git("run", ["add", "--", "tracked.txt"])["success"]
    assert server.cap.git("run", ["commit", "-q", "-m", "base"])["success"]
    (tmp_path / "tracked.txt").write_text("two\n")
    (tmp_path / "small.txt").write_text("fresh\n")
    (tmp_path / "huge.txt").write_bytes(b"x" * 1000 + b"\n")
    # An untracked nested repository with no commit: git cannot add it.
    (tmp_path / "nested").mkdir()
    assert server.cap.execute(["git", "init", "-q"], cwd=str(tmp_path / "nested"))["success"]
    (tmp_path / "nested" / "inner.txt").write_text("inner\n")
    out = server.call("git", {"action": "diff", "include_untracked": True})
    text = out["stdout"]
    assert out["success"] and "+two" in text and "+fresh" in text and "huge.txt" not in text, out
    assert out["untracked_files"] == 1
    assert {"path": "huge.txt", "reason": "too_large", "bytes": 1001} in out["untracked_skipped"]
    assert {"path": "nested/", "reason": "nested_repository"} in out["untracked_skipped"]
    # Only the pathspec's files are counted.
    only = server.call("git", {"action": "diff", "include_untracked": True, "args": ["--", "tracked.txt"]})
    assert only["untracked_files"] == 0 and "untracked_skipped" not in only and "+two" in only["stdout"]
    # Counted from the diff itself: a pathspec without "--", or a filter.
    for extra in (["tracked.txt"], ["--diff-filter=M"]):
        bare = server.call("git", {"action": "diff", "include_untracked": True, "args": extra})
        assert bare["untracked_files"] == 0 and "+two" in bare["stdout"] and "+fresh" not in bare["stdout"], (extra, bare)
    # Colour codes would hide the headers new files are counted and cut at.
    for extra in (["--color"], ["--color=always"], ["--color-words"], ["--word-diff=color"],
                  ["--no-color", "--color"], ["--color-words", "--no-color"]):
        with pytest.raises(RuntimeFault) as exc:
            server.call("git", {"action": "diff", "include_untracked": True, "args": extra})
        named = [a for a in extra if a != "--no-color"][-1]
        assert exc.value.code == "invalid_arguments" and named in exc.value.message, extra
    # Option values and pathspecs are not colour flags: -S's value, or a path after --.
    for extra in (["--color", "-S", "--no-color"], ["--color", "-G", "--no-color"], ["--color", "--", "--no-color"]):
        with pytest.raises(RuntimeFault) as exc:
            server.call("git", {"action": "diff", "include_untracked": True, "args": extra})
        assert exc.value.code == "invalid_arguments" and "--color" in exc.value.message, extra
    searched = server.call("git", {"action": "diff", "include_untracked": True, "args": ["-S", "--color"]})
    assert "\x1b[" not in searched["stdout"], searched
    # Same for the staged check: -S's value or a pathspec named --cached is not --cached.
    for extra in (["-S", "--cached"], ["--", "--cached"]):
        assert "untracked_files" in server.call("git", {"action": "diff", "include_untracked": True, "args": extra}), extra
    # The last --color/--no-color wins, and auto never colours a pipe.
    for extra in (["--color=never"], ["--no-color"], ["--color=auto"], ["--color", "--no-color"]):
        assert server.call("git", {"action": "diff", "include_untracked": True, "args": extra})["untracked_files"] == 1, extra
    # A failed add keeps the plain diff and says why.
    import agent_runtime.capabilities as caps
    real = caps.subprocess.run

    def failing(argv, **kwargs):
        if "--intent-to-add" in argv:
            return subprocess.CompletedProcess(argv, 128, b"", b"fatal: boom\n")
        return real(argv, **kwargs)

    monkeypatch.setattr(caps.subprocess, "run", failing)
    failed = server.call("git", {"action": "diff", "include_untracked": True})
    assert failed["success"] and "+two" in failed["stdout"] and "+fresh" not in failed["stdout"], failed
    assert failed["untracked_files"] == 0 and "boom" in failed["note"]

def test_git_diff_untracked_ignores_colour_config(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    for argv in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        assert server.cap.git("run", argv)["success"]
    (tmp_path / "tracked.txt").write_text("one\n")
    assert server.cap.git("run", ["add", "--", "tracked.txt"])["success"]
    assert server.cap.git("run", ["commit", "-q", "-m", "base"])["success"]
    (tmp_path / "tracked.txt").write_text("two\n")
    (tmp_path / "big.txt").write_text("".join(f"line {n}\n" for n in range(5000)))
    # Colour from config would hide the headers new files are counted and cut at.
    for key in ("color.ui", "color.diff"):
        assert server.cap.git("run", ["config", key, "always"])["success"]
        out = server.call("git", {"action": "diff", "include_untracked": True})
        text = out["stdout"]
        assert out["success"] and out["untracked_files"] == 1 and "\x1b[" not in text, (key, out)
        assert "+two" in text and "[new file cut:" in text and "+line 4999" not in text, key

def test_search_retries_lookaround_with_pcre2(tmp_path):
    rg = shutil.which("rg")
    if rg is None or subprocess.run([rg, "--pcre2-version"], capture_output=True).returncode != 0:
        pytest.skip("rg with PCRE2 unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("foobar\nfoobaz\n")
    for path in (".", "a.txt"):
        out = server.cap.search("foo(?=bar)", path=path, fixed_string=False)
        assert out["match_count"] == 1 and "--pcre2" in out["note"] and "error" not in out
    # A regex that is wrong either way is refused, like the Python engine does; in multi_search only that entry fails.
    with pytest.raises(RuntimeFault) as bad:
        server.cap.search("foo(", fixed_string=False)
    assert bad.value.code == "invalid_arguments" and "Invalid regex" in bad.value.message
    multi = server.call("multi_search", {"searches": [{"query": "foo(", "fixed_string": False}, {"query": "foobar"}]})
    broken, fine = multi["results"]
    assert broken["error"]["code"] == "invalid_arguments" and fine["match_count"] == 1

def test_pcre2_retry_is_kept_despite_per_file_errors(tmp_path, monkeypatch):
    server = make(tmp_path)
    first = subprocess.CompletedProcess([], 2, "", "regex parse error:\n    foo(?=bar)\nerror: look-around, including look-ahead and look-behind, is not supported\n\nConsider enabling PCRE2 with the --pcre2 flag, which can handle backreferences\nand look-around.\n")
    replies = {}
    monkeypatch.setattr(server.cap, "_run_rg", lambda command, cwd=None: replies["pcre2"] if "--pcre2" in command else first)
    # Exit 2 for a locked file, but the regex ran: keep the retry.
    replies["pcre2"] = subprocess.CompletedProcess([], 2, "{}\n", "rg: ./locked.txt: Access is denied. (os error 5)\n")
    notes = []
    assert server.cap._run_rg_regex(["rg", "-e", "foo(?=bar)", "."], notes) is replies["pcre2"] and "--pcre2" in notes[0]
    # A PCRE2 match error in one file: the regex compiled, keep the retry.
    replies["pcre2"] = subprocess.CompletedProcess([], 2, "{}\n", "rg: ./big.txt: PCRE2: error matching: match limit exceeded\n")
    notes = []
    assert server.cap._run_rg_regex(["rg", "-e", "foo(?=bar)", "."], notes) is replies["pcre2"] and "--pcre2" in notes[0]
    # A pattern PCRE2 cannot compile either: refused with PCRE2's own error, which names the real cause.
    replies["pcre2"] = subprocess.CompletedProcess([], 2, "", "rg: PCRE2: error compiling pattern at offset 9: missing closing parenthesis\n")
    with pytest.raises(RuntimeFault) as bad:
        server.cap._run_rg_regex(["rg", "-e", "foo(?=bar)", "."], [])
    assert bad.value.code == "invalid_arguments" and "missing closing parenthesis" in bad.value.message
    assert "tried --pcre2" in bad.value.message and "look-around" not in bad.value.message
    # A ripgrep built without PCRE2: refused, and the message keeps the note.
    replies["pcre2"] = subprocess.CompletedProcess([], 2, "", "PCRE2 is not available in this build of ripgrep.\n")
    with pytest.raises(RuntimeFault) as bad:
        server.cap._run_rg_regex(["rg", "-e", "foo(?=bar)", "."], [])
    assert bad.value.code == "invalid_arguments" and "PCRE2 unavailable" in bad.value.message

def test_regex_too_big_is_refused_and_output_means_it_ran(tmp_path, monkeypatch):
    server = make(tmp_path)
    run = {}
    monkeypatch.setattr(server.cap, "_run_rg", lambda command, cwd=None: run["result"])
    # ripgrep's own text for a pattern over its size limit: nothing ran, so refuse.
    run["result"] = subprocess.CompletedProcess([], 2, "", "rg: compiled regex exceeds size limit of 104857600\n")
    with pytest.raises(RuntimeFault) as bad:
        server.cap._run_rg_regex(["rg", "-e", "(?:\\w{100}){1000}", "."], [])
    assert bad.value.code == "invalid_arguments" and "size limit" in bad.value.message
    # Output means the search ran (a file's contents can hold the same words): keep the result.
    run["result"] = subprocess.CompletedProcess([], 2, '{"type":"summary"}\n', "rg: ./x.txt: regex parse error in a file name\n")
    assert server.cap._run_rg_regex(["rg", "-e", "x", "."], []) is run["result"]


def test_max_results_over_the_cap_says_what_was_kept(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.log").write_text("".join(f"10:{n:04d} ok\n" for n in range(5100)))
    out = server.call("search", {"query": "ok", "path": "a.log", "max_results": 20000})
    assert len(out["results"][0]["matches"]) == 5000 and out["truncated"], out["truncated"]
    # The note names the cap, that the first matches in file order were kept, and how to get the rest.
    assert "5000" in out["note"] and "20000" in out["note"] and "file order" in out["note"], out["note"]
    # Under the cap, or over it with nothing cut: no note.
    assert "note" not in server.call("search", {"query": "ok", "path": "a.log", "max_results": 100})
    (tmp_path / "b.log").write_text("ok\n")
    assert "note" not in server.call("search", {"query": "ok", "path": "b.log", "max_results": 20000})

def test_search_python_fallback(tmp_path, no_rg):
    server = make(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("# TODO UserService\n")
    result = server.cap.search("UserService", glob=["*.py"])
    assert result["results"][0]["matches"][0]["line"] == 1
    files = server.cap.search(path=".", glob=["*.py"], files_only=True)
    assert files["results"]

def test_git_when_available(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    assert server.cap.execute(["git", "init"])["success"]
    status = server.cap.git("status")
    assert status["success"] and "branch" in status["stdout"].lower()

def test_shell_string_auto_enables_shell(tmp_path):
    server = make(tmp_path)
    ok = server.cap.execute("echo invalid")
    assert ok["success"] and "invalid" in ok["stdout"]

def test_filesystem_errors_are_structured(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as missing:
        server.cap.filesystem("stat", "no-such-file.txt")
    assert missing.value.code == "path_not_found"
    server.cap.filesystem("write", "ok.txt", "x")
    server.cap.filesystem("move", "ok.txt", destination="new-dir/moved.txt")
    assert (tmp_path / "new-dir" / "moved.txt").read_text() == "x"

def test_call_logs_to_stderr_only(tmp_path, capsys):
    import os
    server = make(tmp_path)
    os.environ["LOCALFORGE_LOG"] = "1"
    try:
        server.call("workspace", {"action": "get"})
    finally:
        del os.environ["LOCALFORGE_LOG"]
    captured = capsys.readouterr()
    assert "tool=workspace" in captured.err and "ok" in captured.err
    assert captured.out == ""

def test_search_defaults_and_guards(tmp_path, no_rg):
    server = make(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "hit.py").write_text("line one\nUserService here\nline three\nline four\n")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "skip.py").write_text("UserService vendored\n")
    (tmp_path / "big.py").write_bytes(b"x" * (1_000_000 + 10) + b"UserService\n")
    content = server.cap.search("UserService")
    paths = [r["path"] for r in content["results"]]
    assert os.path.join("src", "hit.py") in paths
    assert not any(".venv" in p for p in paths)
    assert not any("big.py" in p for p in paths)
    assert "applied_excludes" not in content  # found something and no exclude was passed
    ctx = server.cap.search("UserService", path="src/hit.py", context_lines=1)
    [hit] = ctx["results"][0]["matches"]
    assert hit["line"] == 2
    assert hit["before"] == ["1\tline one"]
    assert hit["after"] == ["3\tline three"]
    # files_only with a query lists the files whose content matches (the Python engine here).
    listed = server.cap.search("UserService", files_only=True)
    assert [r["path"] for r in listed["results"]] == [os.path.join("src", "hit.py")] and "note" in listed


def test_list_pagination_and_read_lines(tmp_path):
    server = make(tmp_path)
    for name in ["b.txt", "a.txt", ".hidden", "c.py"]:
        (tmp_path / name).write_text(f"contents of {name}\nsecond line\nthird line\n")
    page = server.cap.filesystem("list", ".", limit=2)
    assert page["total"] == 3 and len(page["entries"]) == 2 and page["offset"] == 0
    assert all(e["name"] != ".hidden" for e in page["entries"])
    shown = server.cap.filesystem("list", ".", include_hidden=True)
    assert shown["total"] == 4
    only_py = server.cap.filesystem("list", ".", glob=["*.py"])
    assert only_py["total"] == 1 and only_py["entries"][0]["name"] == "c.py"
    lines = server.cap.filesystem("read", "a.txt", line_start=2, line_end=3)
    assert lines["content"] == "2\tsecond line\n3\tthird line"
    assert lines["total_lines"] == 3 and lines["truncated"] is False
    assert "next_line" not in lines
    tail = server.cap.filesystem("read", "a.txt", line_start=3)
    assert tail["line_end"] == 3 and tail["truncated"] is False
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("read", "a.txt", line_start=3, line_end=2)
    # Past the end: a note and the last lines instead of an error.
    past = server.cap.filesystem("read", "a.txt", line_start=9)
    assert past["content"].endswith("3\tthird line") and "past the end" in past["note"]


def test_read_on_a_directory_lists_it(tmp_path):
    server = make(tmp_path)
    (tmp_path / "sub").mkdir()
    for name in ("b.txt", "a.py", ".hidden"):
        (tmp_path / "sub" / name).write_text("x")
    # The same entries and paging as list, plus a note.
    out = server.cap.filesystem("read", "sub", limit=1, offset=1)
    listed = server.cap.filesystem("list", "sub", limit=1, offset=1)
    assert "directory" in out.pop("note") and out == listed
    assert server.cap.filesystem("read", "sub", glob=["*.py"], include_hidden=True)["total"] == 1
    # Same policy as list: a denied folder stays denied.
    denied = make(tmp_path, denied_paths=[str(tmp_path / "sub")])
    with pytest.raises(RuntimeFault):
        denied.cap.filesystem("read", "sub")


def test_read_lines_caps_output_and_streams(tmp_path):
    server = make(tmp_path, max_read_chars=200, max_file_read_bytes=10)
    (tmp_path / "long.txt").write_text("".join(f"row {n}\n" for n in range(1, 101)))
    # Line mode streams, so max_file_read_bytes does not apply.
    first = server.cap.filesystem("read", "long.txt", line_start=1)
    assert first["truncated"] is True and len(first["content"]) <= 200
    assert first["content"].startswith("1\trow 1\n2\trow 2")
    assert "total_lines" not in first
    nxt = server.cap.filesystem("read", "long.txt", line_start=first["next_line"])
    assert nxt["content"].startswith(f"{first['next_line']}\trow {first['next_line']}")
    page = nxt
    for _ in range(100):
        if "next_line" not in page:
            break
        page = server.cap.filesystem("read", "long.txt", line_start=page["next_line"])
    assert "next_line" not in page
    assert page["total_lines"] == 100 and page["content"].endswith("100\trow 100")
    (tmp_path / "wide.txt").write_text("x" * 1000 + "\nshort\n")
    wide = server.cap.filesystem("read", "wide.txt", line_start=1)
    assert wide["content"].endswith("...[line cut]") and wide["next_line"] == 2
    (tmp_path / "empty.txt").write_text("")
    empty = server.cap.filesystem("read", "empty.txt", line_start=1)
    assert empty["content"] == "" and empty["total_lines"] == 0


def test_execute_truncation_bytes_and_input(tmp_path):
    server = make(tmp_path, max_capture_bytes=10)
    big = server.cap.execute([sys.executable, "-c", "print('é' * 20)"])
    assert big["stdout_truncated"] is True
    assert len(big["stdout"].encode("utf-8")) <= 10
    big["stdout"].encode("utf-8").decode("utf-8")
    echo = make(tmp_path).cap.execute(
        [sys.executable, "-c", "import sys; print(sys.stdin.read())"], input="hello-stdin")
    assert echo["success"] and "hello-stdin" in echo["stdout"]
    with pytest.raises(RuntimeFault):
        server.cap.execute([sys.executable, "-c", "pass"], input="x" * 65537)


def _wait_exit(server, pid, timeout=15):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if server.processes.status(pid)["exit_code"] is not None:
            return
        time.sleep(0.05)
    raise AssertionError(f"{pid} did not exit in time")

def test_process_gate_limit(tmp_path):
    server = make(tmp_path, process_ttl_seconds=1000, max_processes=1)
    sleeper = server.processes.start(
        [sys.executable, "-c", "import time; time.sleep(30)"], process_id="lim-1")["process_id"]
    try:
        with pytest.raises(RuntimeFault) as limited:
            server.processes.start([sys.executable, "-c", "print('x')"], process_id="lim-2")
        assert limited.value.code == "process_limit"
    finally:
        server.processes.stop(sleeper, True)

def test_process_gc_ttl_prune(tmp_path):
    import time
    server = make(tmp_path, process_ttl_seconds=1, max_processes=10)
    old = server.processes.start([sys.executable, "-c", "print('done')"], process_id="prune-old")["process_id"]
    _wait_exit(server, old)
    time.sleep(1.2)
    ids = [p["process_id"] for p in server.processes.list()]
    assert "prune-old" not in ids

def test_process_gc_cap_evicts_oldest_exited(tmp_path):
    server = make(tmp_path, process_ttl_seconds=1000, max_processes=2)
    quick = [sys.executable, "-c", "print('done')"]
    for pid in ("ev-1", "ev-2"):
        server.processes.start(quick, process_id=pid)
        _wait_exit(server, pid)
    server.processes.start(quick, process_id="ev-3")
    ids = [p["process_id"] for p in server.processes.list()]
    assert "ev-1" not in ids and "ev-2" in ids and "ev-3" in ids
    for pid in ("ev-2", "ev-3"):
        server.processes.stop(pid, True)

def test_an_exited_process_is_kept_process_ttl_seconds_after_it_ends(tmp_path):
    # Counted from its start, a job that ran longer than process_ttl_seconds lost its output and exit code at the
    # first execute, process start or process list after it ended.
    server = make(tmp_path, process_ttl_seconds=1, max_processes=10)
    server.processes.start([sys.executable, "-c", "import time; time.sleep(1.5); print('done')"], process_id="long-1")
    assert server.processes.wait("long-1", wait_ms=20000)["reason"] == "exited"
    assert "long-1" in [p["process_id"] for p in server.processes.list()]
    assert "done" in server.processes.read("long-1")["stdout"]
    time.sleep(1.2)
    assert "long-1" not in [p["process_id"] for p in server.processes.list()]

def test_at_max_processes_the_entry_that_ended_longest_ago_goes_first(tmp_path):
    server = make(tmp_path, process_ttl_seconds=1000, max_processes=2)
    server.processes.start([sys.executable, "-c", "import time; time.sleep(3)"], process_id="ev-long")
    server.processes.start([sys.executable, "-c", "pass"], process_id="ev-short")
    for pid in ("ev-short", "ev-long"):
        assert server.processes.wait(pid, wait_ms=20000)["reason"] == "exited"
    server.processes.start([sys.executable, "-c", "pass"], process_id="ev-new")
    server.processes.wait("ev-new", wait_ms=20000)
    # ev-long started first but ended last, so ev-short goes.
    assert {p["process_id"] for p in server.processes.list()} == {"ev-long", "ev-new"}

# The command exits at once; what it starts holds its output pipes for about 2 s more.
_SHORT_HOLD = ("ping -n 2 127.0.0.1 >nul & echo parent & start /b ping -n 3 127.0.0.1" if os.name == "nt"
               else "echo parent; (sleep 2) &")

def test_an_entry_whose_output_was_held_is_kept_process_ttl_seconds_after_the_output_ends(tmp_path):
    server = make(tmp_path, process_ttl_seconds=1, max_processes=10)
    server.processes.start(_SHORT_HOLD, process_id="held-1")
    assert _pipes_close(server.processes._get("held-1"), 20)
    assert "held-1" in [p["process_id"] for p in server.processes.list()]
    time.sleep(1.2)
    assert "held-1" not in [p["process_id"] for p in server.processes.list()]

def test_process_not_found_names_known_ids(tmp_path):
    server = make(tmp_path)
    server.processes.start([sys.executable, "-c", "print('done')"], process_id="known-1")
    try:
        with pytest.raises(RuntimeFault) as missing:
            server.processes.read("nope")
        assert missing.value.code == "process_not_found"
        assert "known-1" in missing.value.message and "own processes" in missing.value.message
        assert "codemode" not in missing.value.message
    finally:
        server.processes.stop("known-1", True)

def test_process_not_found_says_whether_it_was_dropped(tmp_path):
    server = make(tmp_path, process_ttl_seconds=1, max_processes=10)
    server.processes.start([sys.executable, "-c", "print('done')"], process_id="old-1")
    _wait_exit(server, "old-1")
    time.sleep(1.2)
    server.processes.list()
    with pytest.raises(RuntimeFault) as dropped:
        server.processes.read("old-1")
    assert "old-1 exited and was dropped" in dropped.value.message and "process_ttl_seconds" in dropped.value.message
    with pytest.raises(RuntimeFault) as unknown:
        server.processes.read("never-1")
    assert "never-1" in unknown.value.message and "dropped" not in unknown.value.message
    assert "This server has run for" in unknown.value.message

def test_process_not_found_names_a_max_processes_eviction(tmp_path):
    server = make(tmp_path, process_ttl_seconds=1000, max_processes=1)
    for pid in ("ev-a", "ev-b"):
        server.processes.start([sys.executable, "-c", "print('done')"], process_id=pid)
        _wait_exit(server, pid)
    server.processes.list()
    with pytest.raises(RuntimeFault, match="ev-a exited and was dropped .*max_processes"):
        server.processes.read("ev-a")

def test_process_not_found_forgets_the_oldest_drops(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.processes.GONE_KEEP", 1)
    server = make(tmp_path, process_ttl_seconds=1, max_processes=10)
    for pid in ("g-1", "g-2"):
        server.processes.start([sys.executable, "-c", "print('done')"], process_id=pid)
        _wait_exit(server, pid)
        time.sleep(1.2)
        server.processes.list()
    with pytest.raises(RuntimeFault, match="Unknown process: g-1"):
        server.processes.read("g-1")
    with pytest.raises(RuntimeFault, match="g-2 exited and was dropped"):
        server.processes.read("g-2")

def test_process_not_found_keeps_a_restarted_id_as_the_newest_drop(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.processes.GONE_KEEP", 2)
    server = make(tmp_path, process_ttl_seconds=1, max_processes=10)

    def drop(*ids):
        for pid in ids:
            server.processes.start([sys.executable, "-c", "print('done')"], process_id=pid)
        for pid in ids:
            _wait_exit(server, pid)
        time.sleep(1.2)
        server.processes.list()
    drop("x", "y")
    # x runs again, so dropping it now makes it the newest drop, not the oldest.
    drop("x")
    drop("z")
    with pytest.raises(RuntimeFault, match="Process x exited and was dropped"):
        server.processes.read("x")
    with pytest.raises(RuntimeFault, match="Unknown process: y"):
        server.processes.read("y")

def test_process_ages_never_go_negative():
    from agent_runtime.processes import _ago
    # A clock set back makes now earlier than the time recorded.
    assert _ago(-5) == "0 s"

def test_process_wait_takes_timeout_as_seconds(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", "import time; time.sleep(30)"]})["process_id"]
    try:
        began = time.monotonic()
        out = server.call("process", {"action": "wait", "process_id": pid, "timeout": 1})
        assert out["reason"] == "timeout" and 0.8 <= time.monotonic() - began < 10
        # wait_ms is the real argument and wins when both are given.
        began = time.monotonic()
        server.call("process", {"action": "wait", "process_id": pid, "timeout": 30, "wait_ms": 200})
        assert time.monotonic() - began < 5
        # Quick sends an argument the schema doesn't name as text.
        began = time.monotonic()
        out = server.call("process", {"action": "wait", "process_id": pid, "timeout": "1"})
        assert out["reason"] == "timeout" and 0.8 <= time.monotonic() - began < 10
        with pytest.raises(RuntimeFault, match="Unknown argument 'timeout'"):
            server.call("process", {"action": "wait", "process_id": pid, "timeout": "soon"})
        # read takes it too: it waits that long for new output.
        began = time.monotonic()
        out = server.call("process", {"action": "read", "process_id": pid, "timeout": "0.5"})
        assert out["stdout"] == "" and 0.3 <= time.monotonic() - began < 5
    finally:
        server.processes.stop(pid, True)

def _other_drive(self, target):
    # What Path.replace raises between drives on Windows (WinError 17).
    raise OSError(errno.EXDEV, "cross-device link")

def test_move_across_drives_copies_then_deletes(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one")
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "b.txt").write_text("two")
    # Read-only, like Git's object files: Windows won't delete those until the flag is cleared.
    os.chmod(tmp_path / "a.txt", 0o444)
    os.chmod(tmp_path / "dir" / "b.txt", 0o444)

    monkeypatch.setattr(Path, "replace", _other_drive)
    server.cap.filesystem("move", "a.txt", destination="out/a.txt")
    server.cap.filesystem("move", "dir", destination="out/dir")
    assert (tmp_path / "out" / "a.txt").read_text() == "one" and not (tmp_path / "a.txt").exists()
    assert (tmp_path / "out" / "dir" / "b.txt").read_text() == "two" and not (tmp_path / "dir").exists()
    # Any other failure still reports as before.
    (tmp_path / "c.txt").write_text("three")

    def denied(self, target):
        raise PermissionError(errno.EACCES, "denied")
    monkeypatch.setattr(Path, "replace", denied)
    with pytest.raises(RuntimeFault) as fault:
        server.cap.filesystem("move", "c.txt", destination="out/c.txt")
    assert fault.value.code == "permission_denied" and (tmp_path / "c.txt").exists()

def test_move_across_drives_refuses_a_folder_holding_a_link(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "big.bin").write_text("not part of proj")
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "keep.txt").write_text("mine")
    link = tmp_path / "proj" / "link"
    if os.name == "nt":
        import _winapi
        # A junction, as npm and pnpm make in node_modules; unlike a symlink it needs no privilege.
        _winapi.CreateJunction(str(tmp_path / "elsewhere"), str(link))
    else:
        link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    monkeypatch.setattr(Path, "replace", _other_drive)
    with pytest.raises(RuntimeFault, match="holds a link") as fault:
        server.cap.filesystem("move", "proj", destination="out/proj")
    assert fault.value.code == "invalid_arguments" and str(link) in fault.value.message
    assert (tmp_path / "proj" / "keep.txt").exists() and not (tmp_path / "out" / "proj").exists()

@pytest.mark.skipif(os.name != "nt", reason="a file opened without sharing blocks its copy only on Windows")
def test_move_across_drives_leaves_nothing_behind_when_the_copy_fails(tmp_path, monkeypatch):
    import _winapi
    server = make(tmp_path)
    (tmp_path / "proj").mkdir()
    for name in ("a.txt", "b.txt"):
        (tmp_path / "proj" / name).write_text(name)
    (tmp_path / "solo.txt").write_text("solo")
    monkeypatch.setattr(Path, "replace", _other_drive)
    # Opened with no sharing, as some programs hold their files: the copy fails partway.
    locks = [_winapi.CreateFile(str(p), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
             for p in (tmp_path / "proj" / "b.txt", tmp_path / "solo.txt")]
    try:
        for name in ("proj", "solo.txt"):
            with pytest.raises(RuntimeFault) as fault:
                server.cap.filesystem("move", name, destination=f"out/{name}")
            assert fault.value.code in ("io_error", "permission_denied") and (tmp_path / name).exists()
    finally:
        for handle in locks:
            _winapi.CloseHandle(handle)
    # Nothing is left at the destination, so a retry goes through.
    assert os.listdir(tmp_path / "out") == []
    server.cap.filesystem("move", "proj", destination="out/proj")
    assert (tmp_path / "out" / "proj" / "b.txt").read_text() == "b.txt" and not (tmp_path / "proj").exists()

@pytest.mark.skipif(os.name != "nt", reason="an open file blocks its delete only on Windows")
def test_move_across_drives_reports_a_source_it_could_not_delete(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "a.txt").write_text("one")
    (tmp_path / "proj" / "busy.log").write_text("two")
    (tmp_path / "solo.log").write_text("three")
    monkeypatch.setattr(Path, "replace", _other_drive)
    # Open, as a running server's log is: the copy works, the delete doesn't.
    with open(tmp_path / "proj" / "busy.log", "rb"), open(tmp_path / "solo.log", "rb"):
        folder = server.cap.filesystem("move", "proj", destination="out/proj")
        solo = server.cap.filesystem("move", "solo.log", destination="out/solo.log")
    assert folder["source_left"] is True and "busy.log" in folder["note"] and "part of it" in folder["note"]
    assert sorted(os.listdir(tmp_path / "out" / "proj")) == ["a.txt", "busy.log"]
    assert (tmp_path / "proj" / "busy.log").exists()
    assert solo["source_left"] is True and (tmp_path / "out" / "solo.log").read_text() == "three"
    # A file is still there whole; it's in use, so it can go once nothing uses it.
    assert "could not be deleted" in solo["note"] and "part of" not in solo["note"]
    assert solo["note"].endswith("delete it once nothing uses it.")

@pytest.mark.skipif(os.name != "nt", reason="a read-only file blocks its delete only on Windows")
def test_move_across_drives_says_when_to_delete_the_source_by_hand(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one")
    # Read-only with a second hard link, like a git clone --local object: delete refuses it too.
    os.link(tmp_path / "a.txt", tmp_path / "b.txt")
    os.chmod(tmp_path / "a.txt", 0o444)
    monkeypatch.setattr(Path, "replace", _other_drive)
    out = server.cap.filesystem("move", "a.txt", destination="out/a.txt")
    assert out["source_left"] is True and out["note"].endswith("delete it by hand.")
    assert (tmp_path / "out" / "a.txt").read_text() == "one"

def test_move_across_drives_retries_putting_a_file_in_place(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one")
    real, calls, moved = os.replace, [], (tmp_path / "out" / "a.txt").resolve()

    def held_twice(src, dst):
        # Antivirus or the search indexer holding the new copy for a moment.
        if Path(dst).resolve() != moved:
            return real(src, dst)  # the checkpoint store's own replaces
        calls.append(src)
        if len(calls) <= 2:
            raise PermissionError(errno.EACCES, "Access is denied", str(src))
        return real(src, dst)
    monkeypatch.setattr(Path, "replace", _other_drive)
    monkeypatch.setattr(os, "replace", held_twice)
    server.cap.filesystem("move", "a.txt", destination="out/a.txt")
    assert len(calls) == 3 and os.listdir(tmp_path / "out") == ["a.txt"]
    assert (tmp_path / "out" / "a.txt").read_text() == "one" and not (tmp_path / "a.txt").exists()

def test_move_across_drives_names_a_copy_it_could_not_put_in_place(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one")

    def held(src, dst):
        raise PermissionError(errno.EACCES, "Access is denied", str(src))
    monkeypatch.setattr(Path, "replace", _other_drive)
    monkeypatch.setattr(os, "replace", held)
    monkeypatch.setattr("agent_runtime.capabilities.REPLACE_RETRY_SECONDS", 0)
    with pytest.raises(RuntimeFault, match="could not be put in place") as fault:
        server.cap.filesystem("move", "a.txt", destination="out/a.txt")
    assert fault.value.code == "permission_denied" and str(tmp_path / "out" / "a.txt") in fault.value.message
    assert os.listdir(tmp_path / "out") == [] and (tmp_path / "a.txt").read_text() == "one"
    # The temporary copy can't be removed either: the error says where it is.
    real_unlink = os.unlink

    def stuck(path, *args, **kwargs):
        if os.path.basename(path).startswith(".lf-"):
            raise PermissionError(errno.EACCES, "Access is denied", str(path))
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(os, "unlink", stuck)
    with pytest.raises(RuntimeFault, match="delete it by hand") as fault:
        server.cap.filesystem("move", "a.txt", destination="out/a.txt")
    [left] = os.listdir(tmp_path / "out")
    assert left.startswith(".lf-") and left in fault.value.message

def test_writes_retry_a_file_another_program_holds_for_a_moment(tmp_path, monkeypatch):
    server = make(tmp_path)
    target, real, calls = (tmp_path / "a.txt").resolve(), os.replace, []

    def held_twice(src, dst):
        if Path(dst).resolve() != target:
            return real(src, dst)  # the checkpoint store's own replaces
        calls.append(src)
        if len(calls) <= 2:
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        return real(src, dst)
    monkeypatch.setattr(os, "replace", held_twice)
    server.cap.filesystem("write", "a.txt", "one")
    assert len(calls) == 3 and target.read_text() == "one"

def test_writes_retry_a_lock_violation_too(tmp_path, monkeypatch):
    # WinError 33 (lock violation) is as passing as a sharing violation: antivirus scanners cause both.
    server = make(tmp_path)
    target, real, calls = (tmp_path / "a.txt").resolve(), os.replace, []

    def locked_once(src, dst):
        if Path(dst).resolve() != target:
            return real(src, dst)
        calls.append(src)
        if len(calls) == 1:
            raise PermissionError(errno.EACCES, "Lock violation", None, 33)
        return real(src, dst)
    monkeypatch.setattr(os, "replace", locked_once)
    server.cap.filesystem("write", "a.txt", "one")
    assert len(calls) == 2 and target.read_text() == "one"

def test_writes_onto_a_file_locked_for_good_fail_fast(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("old")
    target, real, calls = (tmp_path / "a.txt").resolve(), os.replace, []

    def held(src, dst):
        if Path(dst).resolve() != target:
            return real(src, dst)
        calls.append(src)
        raise PermissionError(errno.EACCES, "Access is denied", str(dst))
    monkeypatch.setattr(os, "replace", held)
    started = time.monotonic()
    with pytest.raises(RuntimeFault) as fault:
        server.cap.filesystem("write", "a.txt", "new")
    assert fault.value.code == "permission_denied" and time.monotonic() - started < 3
    assert len(calls) > 1 and (tmp_path / "a.txt").read_text() == "old"
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".localforge-")]

@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_delete_and_move_refuse_a_junction_and_leave_its_folder_alone(tmp_path):
    import _winapi
    server = make(tmp_path)
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "keep.txt").write_text("mine")
    try:
        _winapi.CreateJunction(str(tmp_path / "real"), str(tmp_path / "j"))
    except OSError:
        pytest.skip("junction creation unavailable")
    for action, extra in (("delete", {"recursive": True}), ("delete", {}), ("move", {"destination": "k"})):
        with pytest.raises(RuntimeFault, match="is a link") as fault:
            server.cap.filesystem(action, "j", **extra)
        assert fault.value.code == "invalid_arguments"
        assert (tmp_path / "real" / "keep.txt").read_text() == "mine" and (tmp_path / "j" / "keep.txt").exists()
        assert not (tmp_path / "k").exists()
    # A plain folder still goes.
    server.cap.filesystem("delete", "real", recursive=True)
    assert not (tmp_path / "real").exists()

def test_a_folder_lstat_cannot_read_is_not_taken_for_a_link(tmp_path, monkeypatch):
    from agent_runtime.capabilities import _refuse_link
    (tmp_path / "plain").mkdir()
    links = []
    if os.name == "nt":
        import _winapi
        try:
            _winapi.CreateJunction(str(tmp_path / "plain"), str(tmp_path / "j"))
            links.append("j")
        except OSError:
            pass
    try:
        os.symlink(tmp_path / "plain", tmp_path / "s", target_is_directory=True)
        links.append("s")
    except (OSError, NotImplementedError):
        pass  # no right to make symlinks (Windows without developer mode)
    if not links:
        pytest.skip("no junction or symlink could be made here")
    real = os.lstat

    def denied(path, *args, **kwargs):
        if os.path.basename(path) == "plain":
            raise PermissionError(errno.EACCES, "Access is denied", str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "lstat", denied)
    assert _refuse_link("plain", str(tmp_path)) is None
    # A link it can read is still refused, so the None above comes from the denied lstat alone.
    for name in links:
        with pytest.raises(RuntimeFault, match=r"is a link \(symlink or junction\)"):
            _refuse_link(name, str(tmp_path))

def test_a_failed_patch_write_still_tells_the_servers_about_the_files_written(tmp_path, monkeypatch):
    server = make(tmp_path)
    for name in "abc":
        (tmp_path / f"{name}.txt").write_text("old\n")
    patch = "".join(f"--- a/{n}.txt\n+++ b/{n}.txt\n@@ -1 +1 @@\n-old\n+new\n" for n in "abc")
    told, writes, real = [], [], server.cap._atomic_write

    def third_fails(target, *args, **kwargs):
        writes.append(target)
        if len(writes) == 3:
            raise OSError(errno.EIO, "disk gone", str(target))
        return real(target, *args, **kwargs)
    monkeypatch.setattr(server.cap, "_atomic_write", third_fails)
    monkeypatch.setattr(server.cap.lsp, "before", lambda path: "before")
    monkeypatch.setattr(server.cap.lsp, "after_edit",
                        lambda path, before, check=True: told.append((Path(path).name, before, check)))
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("apply_patch", ".", patch=patch)
    assert told == [("a.txt", "before", False), ("b.txt", "before", False)]

def test_a_patch_write_failing_with_any_error_still_tells_the_servers(tmp_path, monkeypatch):
    server = make(tmp_path)
    for name in "abc":
        (tmp_path / f"{name}.txt").write_text("old\n")
    # c's new line can't be encoded in latin-1, so its write raises after a and b are on disk.
    patch = "".join(f"--- a/{n}.txt\n+++ b/{n}.txt\n@@ -1 +1 @@\n-old\n+{new}\n"
                    for n, new in (("a", "new"), ("b", "new"), ("c", "\u20ac")))
    told = []
    monkeypatch.setattr(server.cap.lsp, "before", lambda path: "before")
    monkeypatch.setattr(server.cap.lsp, "after_edit",
                        lambda path, before, check=True: told.append((Path(path).name, before, check)))
    with pytest.raises(UnicodeEncodeError):
        server.cap.filesystem("apply_patch", ".", patch=patch, encoding="latin-1")
    assert (tmp_path / "b.txt").read_text() == "new\n"
    assert told == [("a.txt", "before", False), ("b.txt", "before", False)]


def test_a_patch_stopped_right_after_a_write_still_tells_the_servers(tmp_path, monkeypatch):
    server = make(tmp_path)
    for name in "ab":
        (tmp_path / f"{name}.txt").write_text("old\n")
    patch = "".join(f"--- a/{n}.txt\n+++ b/{n}.txt\n@@ -1 +1 @@\n-old\n+new\n" for n in "ab")
    told = []

    def stopped(target):
        raise KeyboardInterrupt  # a Ctrl+C between a's write and the bookkeeping after it
    monkeypatch.setattr(server.cap, "_remember", stopped)
    monkeypatch.setattr(server.cap.lsp, "before", lambda path: "before")
    monkeypatch.setattr(server.cap.lsp, "after_edit",
                        lambda path, before, check=True: told.append((Path(path).name, before, check)))
    with pytest.raises(KeyboardInterrupt):
        server.cap.filesystem("apply_patch", ".", patch=patch)
    assert (tmp_path / "a.txt").read_text() == "new\n" and told == [("a.txt", "before", False)]

def test_range_text_keeps_memory_bounded_on_a_huge_range(tmp_path, monkeypatch):
    import tracemalloc
    server = make(tmp_path)
    steps, real = [], type(server.cap)._ranges

    def measured(self, *args, **kwargs):
        # Only the range-text step counts: without ripgrep the Python engine reads the whole file in this process.
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        try:
            return real(self, *args, **kwargs)
        finally:
            steps.append(tracemalloc.get_traced_memory()[1] - before)
    monkeypatch.setattr(type(server.cap), "_ranges", measured)
    (tmp_path / "big.txt").write_text("hit\n" + "".join(f"line {n:07d} {'x' * 40}\n" for n in range(100_000)) + "hit\n")
    with pytest.raises(RuntimeFault, match="range_pad") as fault:
        server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_pad": 1_000_000})
    assert fault.value.code == "invalid_arguments"
    tracemalloc.start()
    try:
        # One range over the whole file: far over the text budget, so it comes back bare.
        out = server.call("multi_search", {"searches": [{"query": "hit", "max_file_size_bytes": 10_000_000}],
                                           "ranges": True, "range_text": True, "range_pad": 200, "range_gap": 10**9})
    finally:
        tracemalloc.stop()
    [r] = out["ranges"]
    assert "text" not in r and "1 of the ranges came back without text" in out["note"]
    assert len(steps) == 1, steps
    [peak] = steps
    assert peak < 2_000_000, peak

def test_range_text_skips_a_range_over_its_budget_and_reads_on(tmp_path):
    server = make(tmp_path)
    # About 100 characters a line: 240-460 is over the text budget, 1440-1560 fits.
    (tmp_path / "a.txt").write_text("".join(("hit " if n in (300, 400, 1500) else "row ") + f"{n:05d} {'x' * 90}\n"
                                            for n in range(1, 2001)))
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True,
                                       "range_pad": 60, "range_gap": 0})
    by_start = {r["start"]: r for r in out["ranges"]}
    assert sorted((r["start"], r["end"]) for r in out["ranges"]) == [(240, 460), (1440, 1560)]
    assert "text" not in by_start[240]
    assert by_start[1440]["text"].startswith("1440\trow 01440 ") and "1500\thit 01500 " in by_start[1440]["text"]
    assert "1 of the ranges came back without text" in out["note"]

def test_a_file_named_like_a_glob_error_is_no_invalid_glob(tmp_path, monkeypatch):
    if not find_rg():
        pytest.skip("ripgrep unavailable: this fakes ripgrep's own error output")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\n")
    real = subprocess.run

    def unreadable(command, *args, **kwargs):
        if "--json" not in command:
            return real(command, *args, **kwargs)
        # ripgrep could not read one file, whose name happens to hold the phrase.
        return subprocess.CompletedProcess(command, 2, "", f"rg: {tmp_path / 'error parsing glob.txt'}: Access is denied. (os error 5)\n")
    monkeypatch.setattr(subprocess, "run", unreadable)
    try:
        out = server.cap.search("hit", ".")
    except RuntimeFault as e:
        assert "Invalid glob" not in e.message
    else:
        assert out["incomplete"] is True and "Access is denied" in out["error"], out


def test_a_bad_glob_is_an_invalid_glob_error(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\n")
    with pytest.raises(RuntimeFault, match="Invalid glob") as fault:
        server.cap.search("hit", ".", glob=["["])
    assert fault.value.code == "invalid_arguments"

def test_move_across_drives_skips_a_file_deleted_while_checking_for_links(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "a.txt").write_text("one")
    (tmp_path / "proj" / "build.tmp").write_text("temp")
    real = os.lstat

    def gone(path, *args, **kwargs):
        # A build deletes its temp file between the listing and this check.
        if os.path.basename(path) == "build.tmp":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(Path, "replace", _other_drive)
    monkeypatch.setattr(os, "lstat", gone)
    server.cap.filesystem("move", "proj", destination="out/proj")
    assert (tmp_path / "out" / "proj" / "a.txt").read_text() == "one"

def test_process_string_auto_enables_shell(tmp_path): server = make(tmp_path); p = server.processes.start("echo proc-shell-ok")["process_id"]; out = server.processes.read(p, wait_ms=5000); assert "proc-shell-ok" in out["stdout"]; server.processes.stop(p, True)
def test_cwd_persists_across_restart(tmp_path):
    from agent_runtime.server import Server
    from agent_runtime.config import Config
    import json
    (tmp_path / "sub").mkdir()
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"workspace_root": str(tmp_path),
        "allowed_read_roots": [str(tmp_path)], "allowed_write_roots": [str(tmp_path)]}))
    first = Server(Config.load(str(cfg_file)))
    first.cap.workspace("set_cwd", "sub")
    second = Server(Config.load(str(cfg_file)))
    assert second.cap.cwd == first.cap.cwd
    (tmp_path / ".localforge-state.json").write_text("{corrupt")
    third = Server(Config.load(str(cfg_file)))
    assert str(third.cap.cwd) == str(tmp_path)

def test_stringified_array_coerced(tmp_path):
    import json
    server = make(tmp_path)
    payload = json.dumps([sys.executable, "-c", "print(1)"])
    ok = server.policy.authorize_command(payload, str(tmp_path), True)
    assert ok["shell"] is True
    run = server.cap.execute(payload)
    assert run["success"] and "1" in run["stdout"]
    proc = server.processes.start(payload)
    assert proc["process_id"]
    server.processes.stop(proc["process_id"], True)
    plain = server.policy.authorize_command("[System.Console]::Beep()", str(tmp_path), True)
    assert plain["shell"] is True

def test_unknown_argument_suggests(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as exc:
        server.call("filesystem", {"action": "read", "path": "x", "bogus": "y"})
    assert exc.value.code == "invalid_arguments" and "Valid arguments" in exc.value.message
    assert "old_text" in exc.value.message
    with pytest.raises(RuntimeFault) as exc2:
        server.call("execute", {"command": ["x"], "bogus": 1})
    assert "Valid arguments" in exc2.value.message and "command" in exc2.value.message

def test_argument_types_follow_the_schema(tmp_path):
    server = make(tmp_path)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "keep.txt").write_text("x")
    # "false" is a non-empty string, so it used to be truthy and ran rmtree.
    with pytest.raises(RuntimeFault):
        server.call("filesystem", {"action": "delete", "path": "d", "recursive": "false"})
    assert (tmp_path / "d" / "keep.txt").exists()
    (tmp_path / "a.py").write_text("needle\n")
    (tmp_path / "b.md").write_text("needle\n")
    # A bare glob string used to become one glob per character ("*" matched everything).
    found = server.call("search", {"query": "needle", "glob": "*.py"})
    assert [entry["path"] for entry in found["results"]] == ["a.py"]
    listed = server.call("filesystem", {"action": "list", "path": ".", "glob": "*.py"})
    assert [entry["name"] for entry in listed["entries"]] == ["a.py"]
    # fixed_string "false" means a regex.
    assert server.call("search", {"query": "ne+dle", "fixed_string": "FALSE", "glob": "*.py"})["match_count"] == 1
    assert server.call("search", {"query": "needle", "max_results": "1", "glob": '["*.py"]'})["match_count"] == 1
    multi = server.call("multi_search", {"searches": json.dumps([{"query": "needle", "glob": "*.md", "case_sensitive": "true"}])})
    assert [entry["path"] for entry in multi["results"][0]["results"]] == ["b.md"]
    # "[1]" is valid JSON, but not a list of strings: a character-class glob.
    (tmp_path / "1").write_text("needle\n")
    assert [entry["path"] for entry in server.call("search", {"query": "needle", "glob": "[1]"})["results"]] == ["1"]
    assert [e["name"] for e in server.call("filesystem", {"action": "list", "path": ".", "glob": "[1]"})["entries"]] == ["1"]
    (tmp_path / "1").unlink()
    # Stringified arrays and objects.
    edited = server.call("filesystem", {"action": "multi_edit", "path": "a.py", "edits": json.dumps(
        [{"old_text": "needle", "new_text": "pin", "expected_occurrences": "1"}])})
    assert edited["edits"][0]["replacements"] == 1 and (tmp_path / "a.py").read_text() == "pin\n"
    batch = server.call("batch", {"calls": json.dumps(
        [{"tool": "filesystem", "arguments": json.dumps({"action": "stat", "path": "b.md"})}])})
    assert batch["results"][0]["result"]["type"] == "file"
    ran = server.call("execute", {"command": [sys.executable, "-c", "import os; print(os.environ['LF_X'])"],
                                  "env": json.dumps({"LF_X": "hi"})})
    assert ran["success"] and "hi" in ran["stdout"]
    # Calls inside a batch are fixed the same way.
    inner = server.call("batch", {"calls": [{"tool": "filesystem", "arguments": {
        "action": "delete", "path": "d", "recursive": "false"}}]})
    assert "error" in inner["results"][0] and (tmp_path / "d" / "keep.txt").exists()

def test_delete_removes_read_only_files(tmp_path):
    import stat
    server = make(tmp_path)
    (tmp_path / "d" / "sub").mkdir(parents=True)
    for p in (tmp_path / "d" / "ro.txt", tmp_path / "d" / "sub" / "ro.txt", tmp_path / "one.txt"):
        p.write_text("x")
        os.chmod(p, stat.S_IREAD)
    assert server.call("filesystem", {"action": "delete", "path": "one.txt"})["deleted_items"] == 1
    assert server.call("filesystem", {"action": "delete", "path": "d", "recursive": True})["deleted_items"] == 4
    assert not (tmp_path / "one.txt").exists() and not (tmp_path / "d").exists()
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    # Git object files are read-only on Windows.
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "a.txt").write_text("a\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    assert server.cap.execute(git + ["init", "-q"], cwd="repo")["success"]
    assert server.cap.execute(git + ["add", "a.txt"], cwd="repo")["success"]
    assert server.cap.execute(git + ["commit", "-q", "-m", "x"], cwd="repo")["success"]
    server.call("filesystem", {"action": "delete", "path": "repo", "recursive": True})
    assert not (tmp_path / "repo").exists()

@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute")
def test_delete_leaves_a_hard_linked_read_only_file_alone(tmp_path):
    import stat
    server = make(tmp_path)
    (tmp_path / "d").mkdir()
    inner, outside = tmp_path / "d" / "ro.txt", tmp_path / "outside.txt"
    inner.write_text("x")
    # Hard links share the attribute (git clone --local links .git/objects):
    # clearing it would make the file outside the tree writable too.
    os.link(inner, outside)
    os.chmod(inner, stat.S_IREAD)
    try:
        for args in (("d/ro.txt",), ("d",)):
            with pytest.raises(RuntimeFault) as exc:
                server.cap.filesystem("delete", *args, recursive=args == ("d",))
            assert exc.value.code == "permission_denied", args
        assert inner.exists() and not os.stat(outside).st_mode & stat.S_IWRITE
    finally:
        os.chmod(outside, stat.S_IWRITE)

@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute and sharing")
def test_delete_restores_read_only_when_the_retry_fails(tmp_path):
    import stat
    server = make(tmp_path)
    path = tmp_path / "ro.txt"
    path.write_text("x")
    os.chmod(path, stat.S_IREAD)
    try:
        # Held open without delete sharing, so the retry fails too.
        with open(path):
            with pytest.raises(RuntimeFault) as exc:
                server.cap.filesystem("delete", "ro.txt")
            assert exc.value.code == "permission_denied"
        assert path.exists() and not os.stat(path).st_mode & stat.S_IWRITE
    finally:
        os.chmod(path, stat.S_IWRITE)

def test_bad_argument_types_are_reported_together(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as exc:
        server.call("filesystem", {"action": "delete", "path": "x", "recursive": "maybe", "limit": "lots",
                                   "edits": "not json"})
    message = exc.value.message
    assert exc.value.code == "invalid_arguments"
    assert "recursive: expected true or false, got 'maybe'" in message
    assert "limit: expected an integer, got 'lots'" in message and "edits: expected an array" in message
    # One bad multi_search entry fails only itself (this used to fail the whole call).
    (tmp_path / "x.txt").write_text("x\n")
    multi = server.call("multi_search", {"searches": [{"query": "x", "max_results": "lots", "label": "bad"},
                                                      {"query": "x", "max_results": "5"}]})
    bad, good = multi["results"]
    assert bad["label"] == "bad" and bad["error"]["code"] == "invalid_arguments"
    assert "searches[0].max_results: expected an integer" in bad["error"]["message"]
    assert "error" not in good and good["match_count"] == 1
    # A non-boolean for a boolean is refused too: recursive 1 used to run rmtree.
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "keep.txt").write_text("x")
    with pytest.raises(RuntimeFault) as exc:
        server.call("filesystem", {"action": "delete", "path": "d", "recursive": 1, "limit": "9" * 5000})
    assert "recursive: expected true or false, got 1" in exc.value.message
    # Past Python's 4300-digit int limit: an argument error, not internal_error.
    assert exc.value.code == "invalid_arguments" and "limit: expected an integer" in exc.value.message
    assert (tmp_path / "d" / "keep.txt").exists()

def test_patch_placement_stays_fast_on_repetitive_files(tmp_path):
    server = make(tmp_path)
    (tmp_path / "r.txt").write_text("x\n" * 200_000)
    # 299 lines that match everywhere, then one that matches nowhere.
    hunk = " x\n" * 299 + "-z\n+y\n"
    started = time.monotonic()
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("apply_patch", ".", patch="--- a/r.txt\n+++ b/r.txt\n@@ -1,300 +1,300 @@\n" + hunk)
    assert exc.value.code == "content_mismatch" and time.monotonic() - started < 3

def test_apply_patch_modify_and_create(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n")
    diff = ("--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@ header\n one\n-two\n+TWO\n three\n"
            "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+hello\n+world\n")
    out = server.cap.filesystem("apply_patch", ".", patch=diff)
    assert len(out["files"]) == 2
    assert (tmp_path / "a.txt").read_text().splitlines() == ["one", "TWO", "three"]
    assert (tmp_path / "new.txt").read_text().splitlines() == ["hello", "world"]

def test_apply_patch_atomic_on_mismatch(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one\ntwo\n")
    (tmp_path / "b.txt").write_text("other\n")
    diff = ("--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
            "--- a/b.txt\n+++ b/b.txt\n@@ -1 +1 @@\n-missing\n+hit\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("apply_patch", ".", patch=diff)
    assert exc.value.code == "content_mismatch" and "b.txt" in exc.value.message
    assert (tmp_path / "a.txt").read_text().splitlines() == ["one", "two"]

def test_apply_patch_rejects_escape_delete_and_garbage(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("apply_patch", ".", patch="--- a/../x\n+++ b/../x\n@@ -0,0 +1 @@\n+q\n")
    (tmp_path / "gone.txt").write_text("x\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("apply_patch", ".", patch="--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n")
    assert exc.value.code == "invalid_arguments"
    assert (tmp_path / "gone.txt").exists()
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("apply_patch", ".", patch="garbage")

def test_apply_patch_no_trailing_newline(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"one\ntwo")
    diff = "--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n\\ No newline at end of file\n"
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert (tmp_path / "a.txt").read_text() == "one\nTWO"


def test_filesystem_copy_file_and_bracket_name(tmp_path):
    server = make(tmp_path)
    (tmp_path / "[KBMISC001] - note.pdf").write_bytes(b"%PDF-1.6 fake")
    out = server.cap.filesystem("copy", "[KBMISC001] - note.pdf", destination="staged/copy.pdf")
    assert (tmp_path / "staged" / "copy.pdf").read_bytes() == b"%PDF-1.6 fake"
    assert out["bytes"] == len(b"%PDF-1.6 fake")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("copy", "[KBMISC001] - note.pdf")
    readonly = make(tmp_path, "READ_ONLY")
    with pytest.raises(RuntimeFault):
        readonly.cap.filesystem("copy", "staged/copy.pdf", destination="elsewhere.pdf")


def test_filesystem_copy_dir_needs_recursive(tmp_path):
    server = make(tmp_path)
    (tmp_path / "srcdir").mkdir()
    (tmp_path / "srcdir" / "f.txt").write_text("data")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("copy", "srcdir", destination="destdir")
    out = server.cap.filesystem("copy", "srcdir", destination="destdir", recursive=True)
    assert (tmp_path / "destdir" / "f.txt").read_text() == "data"
    assert out["copied_items"] >= 2


def test_move_and_copy_refuse_to_overwrite(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    for action in ("move", "copy"):
        with pytest.raises(RuntimeFault) as exc:
            server.call("filesystem", {"action": action, "path": "a.txt", "destination": "b.txt"})
        assert exc.value.code == "invalid_arguments" and "overwrite" in exc.value.message
    assert (tmp_path / "b.txt").read_text() == "b" and (tmp_path / "a.txt").exists()
    server.call("filesystem", {"action": "copy", "path": "a.txt", "destination": "b.txt", "overwrite": True})
    assert (tmp_path / "b.txt").read_text() == "a"
    (tmp_path / "b.txt").write_text("b")
    server.call("filesystem", {"action": "move", "path": "a.txt", "destination": "b.txt", "overwrite": True})
    assert (tmp_path / "b.txt").read_text() == "a" and not (tmp_path / "a.txt").exists()
    # An existing directory is never replaced or merged, even with overwrite.
    (tmp_path / "d1").mkdir()
    (tmp_path / "d2").mkdir()
    (tmp_path / "d2" / "keep").write_text("k")
    for action in ("move", "copy"):
        for source in ("d1", "b.txt"):
            with pytest.raises(RuntimeFault) as exc:
                server.call("filesystem", {"action": action, "path": source, "destination": "d2",
                                           "recursive": True, "overwrite": True})
            assert "directory" in exc.value.message
    assert (tmp_path / "d2" / "keep").exists() and (tmp_path / "d1").is_dir() and (tmp_path / "b.txt").exists()
    # The source itself under another spelling is not an overwrite.
    server.call("filesystem", {"action": "move", "path": "b.txt", "destination": "./b.txt"})
    assert (tmp_path / "b.txt").read_text() == "a"

def test_move_and_copy_refuse_a_folder_into_itself(tmp_path):
    server = make(tmp_path)
    (tmp_path / "dd" / "sub").mkdir(parents=True)
    (tmp_path / "dd" / "f.txt").write_text("x")
    cases = [("move", "dd/sub/moved"), ("copy", "dd/sub/copy"), ("copy", "dd/sub")]
    if os.name == "nt":
        cases.append(("copy", "DD/sub/upper"))
    for action, dest in cases:
        with pytest.raises(RuntimeFault) as exc:
            server.call("filesystem", {"action": action, "path": "dd", "destination": dest, "recursive": True})
        assert exc.value.code == "invalid_arguments" and "inside the source folder" in exc.value.message, (action, exc.value)
    # Nothing was created.
    assert sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "dd").rglob("*")) == ["dd/f.txt", "dd/sub"]
    # A file copied onto itself, under any spelling, is refused clearly.
    for dest, overwrite in (("dd/f.txt", False), ("./dd/f.txt", True)) + ((("DD/F.TXT", True),) if os.name == "nt" else ()):
        with pytest.raises(RuntimeFault) as exc:
            server.call("filesystem", {"action": "copy", "path": "dd/f.txt", "destination": dest, "overwrite": overwrite})
        assert exc.value.code == "invalid_arguments" and "source itself" in exc.value.message, (dest, exc.value)
    assert (tmp_path / "dd" / "f.txt").read_text() == "x"

def test_move_renames_a_file_whose_name_changes_only_in_case(tmp_path):
    (tmp_path / "Case.txt").write_text("x")
    if not (tmp_path / "case.txt").exists():
        pytest.skip("case-sensitive file system")
    server = make(tmp_path)
    out = server.call("filesystem", {"action": "move", "path": "Case.txt", "destination": "case.txt"})
    assert [p.name for p in tmp_path.iterdir()] == ["case.txt"] and (tmp_path / "case.txt").read_text() == "x", out

def test_move_onto_a_hard_link_whose_name_differs_only_in_case(tmp_path, monkeypatch):
    if os.name == "nt":
        # Two names differing only in case need a case-sensitive folder.
        subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", str(tmp_path), "enable"], capture_output=True)
    (tmp_path / "Case.txt").write_text("x")
    if (tmp_path / "case.txt").exists():
        pytest.skip("case-insensitive file system")
    try:
        os.link(tmp_path / "Case.txt", tmp_path / "case.txt")
    except OSError:
        pytest.skip("no hard links")
    if os.name == "nt":
        # Windows replaces one link with the other; POSIX rename does nothing.
        real = Path.replace

        def posix(self, other):
            if os.path.exists(other) and os.path.samefile(self, other):
                return Path(other)
            return real(self, other)

        monkeypatch.setattr(Path, "replace", posix)
    server = make(tmp_path)
    out = server.call("filesystem", {"action": "move", "path": "Case.txt", "destination": "case.txt"})
    assert [p.name for p in tmp_path.iterdir()] == ["case.txt"] and (tmp_path / "case.txt").read_text() == "x", out


def test_redact_keeps_code_redacts_secrets():
    from agent_runtime.security import redact
    code = "SharepointCertificatePassword = OverrideSecret(\n    body, \"sharepoint_certificate_password\", current.SharepointCertificatePassword),"
    assert redact(code) == code
    dotted = "secret = cfg.Secret"
    assert redact(dotted) == dotted
    assert redact("Secret=hunter2-secret-value") == "Secret=[REDACTED]"
    assert redact("password = null") == "password = null"


def test_git_guards_broad_add_and_secrets(tmp_path):
    server = make(tmp_path)
    for spec in (["add", "-A"], ["add", "--all"], ["add", "."]):
        with pytest.raises(RuntimeFault) as exc:
            server.cap.git("run", args=spec)
        assert exc.value.code == "invalid_arguments" and "explicit" in exc.value.message
    with pytest.raises(RuntimeFault) as exc2:
        server.cap.git("run", args=["add", "certs/sp-ingest.pfx"])
    assert exc2.value.code == "secret_file"


def test_path_outside_roots_is_actionable(tmp_path):
    from agent_runtime.config import Config
    from agent_runtime.server import Server
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir(exist_ok=True)
    cfg = Config(str(tmp_path), mode="DEVELOPMENT", allowed_read_roots=[str(tmp_path)],
                 allowed_write_roots=[str(tmp_path)], inherit_environment=["PATH"],
                 default_shell="cmd" if os.name == "nt" else "sh")
    server = Server(cfg)
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("read", str(outside))
    assert exc.value.code == "path_outside_roots"
    assert "allowed_read_roots" in exc.value.message and "restart" in exc.value.message.lower()


def test_default_env_inherits_programdata(tmp_path):
    from agent_runtime.config import Config
    cfg = Config(str(tmp_path))
    assert "ProgramData" in cfg.inherit_environment


def test_default_env_inherits_systemdrive(tmp_path, monkeypatch):
    # Without it Windows resolves ProgramData to "%SystemDrive%\ProgramData"
    # under the child's cwd, and shell caches land in the workspace.
    import agent_runtime.security as sec
    cfg = Config(str(tmp_path))
    assert "SystemDrive" in cfg.inherit_environment
    if os.name == "nt":
        monkeypatch.setenv("SystemDrive", "C:")
        env = {key.upper(): value for key, value in sec.spawn_environment(cfg, False).items()}
        assert env["SYSTEMDRIVE"] == "C:"


def test_execute_child_inherits_user_and_machine_names(tmp_path, monkeypatch):
    # getpass.getuser() needs USERNAME, and platform.machine() the processor variables, in a Windows child.
    names = ["USERNAME", "USERDOMAIN", "COMPUTERNAME", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS"]
    server = make(tmp_path)
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment
    for name in names:
        monkeypatch.setenv(name, f"lf-{name.lower()}")
    out = server.call("execute", {"command": [sys.executable, "-c",
                                              "import os; print(*[os.environ.get(n, 'MISSING') for n in "
                                              f"{names!r}], sep=',')"]})
    assert out["success"], out
    assert out["stdout"].strip().split(",") == [f"lf-{name.lower()}" for name in names]


def test_execute_child_inherits_where_windows_keeps_programs_modules_and_home(tmp_path, monkeypatch):
    # Installers and build tools (Visual Studio's, vswhere) look for programs through these, Git and ssh find home
    # through HOMEDRIVE and HOMEPATH, and pwsh finds the modules installed for Windows PowerShell through PSModulePath.
    names = ["ProgramW6432", "CommonProgramFiles", "CommonProgramFiles(x86)", "CommonProgramW6432", "ALLUSERSPROFILE",
             "PUBLIC", "HOMEDRIVE", "HOMEPATH", "OS", "PSModulePath", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL",
             "PROCESSOR_REVISION"]
    # A 64-bit Windows process sets CommonProgramFiles from CommonProgramW6432 as it starts: one value for both.
    values = {name: "lf-common" if name.startswith("CommonProgram") and "x86" not in name else f"lf-{name.lower()}"
              for name in names}
    server = make(tmp_path)
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    out = server.call("execute", {"command": [sys.executable, "-c",
                                              "import os; print(*[os.environ.get(n, 'MISSING') for n in "
                                              f"{names!r}], sep=',')"]})
    assert out["success"], out
    assert out["stdout"].strip().split(",") == list(values.values())


def test_example_config_inherits_what_the_default_does(tmp_path):
    text = (Path(__file__).resolve().parent.parent / "localforge.example.json").read_text(encoding="utf-8")
    assert json.loads(text)["inherit_environment"] == Config(str(tmp_path)).inherit_environment


def test_gh_counts_as_network(tmp_path):
    server = make(tmp_path)
    ok = server.policy.authorize_command(["gh", "pr", "list"], str(tmp_path))
    assert ok["network_classified"] is True
    local = server.policy.authorize_command(["gh", "--version"], str(tmp_path))
    assert local["network_classified"] is False
    offline = make(tmp_path, network="disabled")
    # A name with the trailing spaces or dots Windows drops is the same program.
    with pytest.raises(RuntimeFault) as dropped:
        offline.policy.authorize_command(["npx.cmd .", "install", "x"], str(tmp_path))
    assert dropped.value.code == "network_denied"
    with pytest.raises(RuntimeFault) as exc:
        offline.cap.execute(["gh", "pr", "list"])
    assert exc.value.code == "network_denied"


def test_git_tool_push_counts_as_network(tmp_path):
    # The git tool runs git by its full path (git.exe on Windows).
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    offline = make(tmp_path, network="disabled")
    with pytest.raises(RuntimeFault) as exc:
        offline.cap.git("run", ["push"])
    assert exc.value.code == "network_denied"


def test_policy_treats_full_path_git_like_git(tmp_path):
    # Internal calls pass git's full path; folder names like "installs"
    # must not count as network markers.
    exe = "git.exe" if os.name == "nt" else "git"
    full = os.path.join(os.sep, "installs", "pull", "Git", "cmd", exe)
    server = make(tmp_path)
    for args in (["status"], ["diff", "--stat"], ["push"], ["fetch", "origin"]):
        bare = server.policy.authorize_command(["git", *args], str(tmp_path))
        path = server.policy.authorize_command([full, *args], str(tmp_path))
        assert path["network_classified"] == bare["network_classified"], args
    offline = make(tmp_path, network="disabled")
    offline.policy.authorize_command([full, "status"], str(tmp_path))
    with pytest.raises(RuntimeFault) as exc:
        offline.policy.authorize_command([full, "push"], str(tmp_path))
    assert exc.value.code == "network_denied"


def test_policy_string_commands_skip_the_program_folder(tmp_path):
    # Like argv: a folder named "installs" is no network marker.
    exe = "git.exe" if os.name == "nt" else "git"
    offline = make(tmp_path, network="disabled")
    local = offline.policy.authorize_command(os.path.join(os.sep, "installs", exe) + " status", str(tmp_path), shell=True)
    assert local["network_classified"] is False
    with pytest.raises(RuntimeFault) as exc:
        offline.policy.authorize_command(os.path.join(os.sep, "Git", "cmd", exe) + " push", str(tmp_path), shell=True)
    assert exc.value.code == "network_denied"


def test_python_fallback_honors_regex(tmp_path, no_rg):
    server = make(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "hit.py").write_text("line one\nUserService here\nline three\n")
    found = server.cap.search("User.*here", fixed_string=False)
    assert found["engine"] == "python" and len(found["results"]) == 1
    literal = server.cap.search("User.*here")
    assert literal["results"] == []
    with pytest.raises(RuntimeFault) as exc:
        server.cap.search("(unclosed", fixed_string=False)
    assert exc.value.code == "invalid_arguments"


def test_empty_output_failure_explains_itself(tmp_path):
    server = make(tmp_path)
    bad = server.cap.execute([sys.executable, "-c", "raise SystemExit(7)"])
    assert bad["exit_code"] == 7 and "no output captured" in bad["stderr"]
    ok = server.cap.execute([sys.executable, "-c", "print('ok')"])
    assert "no output captured" not in ok["stderr"]


def test_replace_text_rejects_identical_and_hints_count(tmp_path):
    server = make(tmp_path)
    server.cap.filesystem("write", "a.txt", "hello")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "a.txt", old_text="hello", new_text="hello")
    assert exc.value.code == "invalid_arguments" and "identical" in exc.value.message
    (tmp_path / "b.txt").write_text("x x")
    with pytest.raises(RuntimeFault) as exc2:
        server.cap.filesystem("replace_text", "b.txt", old_text="x", new_text="y")
    assert exc2.value.code == "content_mismatch" and "expected_occurrences" in exc2.value.message
    server.cap.filesystem("replace_text", "b.txt", old_text="x", new_text="y", expected_occurrences=2)
    assert (tmp_path / "b.txt").read_text() == "y y"


def test_search_surfaces_rg_errors(tmp_path, monkeypatch):
    import subprocess
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n")
    monkeypatch.setattr("agent_runtime.capabilities.find_rg", lambda: "rg")
    real_run = subprocess.run
    stderr = {}
    def fake_error(*args, **kwargs):
        class R:
            returncode = 2
            stdout = ""
        R.stderr = stderr["text"]
        return R()
    monkeypatch.setattr(subprocess, "run", fake_error)
    try:
        # The search ran, but some files could not be read: results stay, with the error.
        stderr["text"] = "rg: ./locked.txt: Access is denied. (os error 5)"
        out = server.cap.search("UserService")
        assert out["results"] == [] and "Access is denied" in out.get("error", "")
        # A pattern ripgrep cannot compile is refused, not an empty result.
        stderr["text"] = "rg: regex parse error (line 1)"
        with pytest.raises(RuntimeFault) as bad:
            server.cap.search("UserService")
        assert bad.value.code == "invalid_arguments" and "regex parse error" in bad.value.message
    finally:
        monkeypatch.setattr(subprocess, "run", real_run)


def test_search_single_file_with_rg(tmp_path):
    import shutil
    if shutil.which("rg") is None:
        pytest.skip("rg unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hello UserService\n")
    out = server.cap.search("UserService", path="a.txt")
    assert out["engine"] == "ripgrep"
    assert len(out["results"]) == 1 and out["results"][0]["matches"][0]["line"] == 1
    assert "applied_excludes" not in out


def test_execute_timeout_above_default_warns(tmp_path):
    server = make(tmp_path)
    over = float(server.cfg.default_timeout_seconds) + 20
    out = server.cap.execute([sys.executable, "-c", "print('ok')"], timeout=over)
    assert out["success"] and "ok" in out["stdout"]
    assert "process" in out.get("warning", "")


def test_execute_timeout_at_default_has_no_warning(tmp_path):
    server = make(tmp_path)
    out = server.cap.execute([sys.executable, "-c", "print('ok')"],
                             timeout=float(server.cfg.default_timeout_seconds))
    assert out["success"] and "warning" not in out


def test_execute_schema_steers_long_waits_to_process(tmp_path):
    tools = {t["name"]: t for t in make(tmp_path).tools()}
    assert "process" in tools["execute"]["description"]
    props = tools["execute"]["inputSchema"]["properties"]
    assert "process" in props["timeout"]["description"]


def test_multi_search_runs_queries_in_one_call(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("alpha beta\n")
    (tmp_path / "b.txt").write_text("gamma delta\n")
    out = server.call("multi_search", {"searches": [
        {"query": "alpha", "label": "first"},
        {"query": "delta", "glob": ["b.txt"]},
    ]})
    assert len(out["results"]) == 2
    first, second = out["results"]
    assert first["index"] == 0 and first["label"] == "first"
    assert first["results"][0]["matches"][0]["text"] == "alpha beta"
    assert second["index"] == 1 and second["label"] is None
    assert second["results"][0]["path"] == "b.txt"


def test_multi_search_isolates_failures(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("alpha\n")
    out = server.call("multi_search", {"searches": [
        {"query": "alpha"},
        {"query": "beta", "max_file_size_bytes": 0},
        {"files_only": True, "glob": ["*.txt"]},
    ]})
    ok, bad, files = out["results"]
    assert ok["results"][0]["matches"][0]["text"] == "alpha"
    assert bad["error"]["code"] == "invalid_arguments"
    assert files["results"]


def test_multi_search_validates_input(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as empty:
        server.call("multi_search", {"searches": []})
    assert empty.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as missing:
        server.call("multi_search", {})
    assert "searches" in missing.value.message
    with pytest.raises(RuntimeFault) as many:
        server.call("multi_search", {"searches": [{"query": "x"}] * 17})
    assert many.value.code == "invalid_arguments" and "16" in many.value.message
    with pytest.raises(RuntimeFault) as shape:
        server.call("multi_search", {"searches": ["oops"]})
    assert shape.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as teach:
        server.call("multi_search", {"searches": []})
    assert '"query"' in teach.value.message


def test_multi_search_entries_take_labels(tmp_path):
    server = make(tmp_path)
    out = server.call("multi_search", {"searches": [
        {"query": "todo", "label": "todos"},
        {"query": "fixme"},
    ]})
    assert out["results"][0]["label"] == "todos"
    assert out["results"][1]["label"] is None


def _overlap_timing(server):
    """(sleep, bound) in seconds for calls that must overlap: each sleeps twice what a Python child's start can cost
    right now (see _python_child_timeout, at least 3), so serial takes over 4 starts and overlapped one sleep plus
    one start, which stays under the bound of 3."""
    start = _python_child_timeout(server)
    return 2 * start, 3 * start


def test_tool_calls_execute_concurrently(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    server = make(tmp_path)
    sleep, bound = _overlap_timing(server)
    slow = [sys.executable, "-c", f"import time; time.sleep({sleep}); print('done')"]
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(server.call, "execute", {"command": slow}) for _ in range(2)]
        results = [future.result() for future in futures]
    elapsed = time.monotonic() - started
    assert all(result["success"] and "done" in result["stdout"] for result in results)
    assert elapsed < bound, f"tool calls serialized: {elapsed:.2f}s (2 x {sleep} s sleeps, bound {bound} s)"


def test_batch_runs_calls_in_one_round_trip(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("alpha\n")
    sleep, bound = _overlap_timing(server)
    slow = [sys.executable, "-c", f"import time; time.sleep({sleep}); print('done')"]
    started = time.monotonic()
    out = server.call("batch", {"calls": [
        {"tool": "execute", "arguments": {"command": slow}, "label": "slow-1"},
        {"tool": "execute", "arguments": {"command": slow}, "label": "slow-2"},
        {"tool": "search", "arguments": {"query": "alpha", "path": str(tmp_path)},
         "label": "find"},
    ]})
    elapsed = time.monotonic() - started
    assert len(out["results"]) == 3
    slow_one, slow_two, find = out["results"]
    assert slow_one["index"] == 0 and slow_one["tool"] == "execute"
    assert slow_one["label"] == "slow-1" and "done" in slow_one["result"]["stdout"]
    assert slow_two["label"] == "slow-2" and "done" in slow_two["result"]["stdout"]
    assert find["result"]["results"][0]["matches"][0]["text"] == "alpha"
    assert elapsed < bound, f"batch calls serialized: {elapsed:.2f}s (2 x {sleep} s sleeps, bound {bound} s)"


def test_batch_isolates_failures(tmp_path):
    server = make(tmp_path)
    out = server.call("batch", {"calls": [
        {"tool": "search", "arguments": {"query": "x"}},
        {"tool": "execute", "arguments": {"command": [sys.executable, "-c", "raise SystemExit(7)"]}},
        {"tool": "bogus", "arguments": {}},
        {"tool": "batch", "arguments": {"calls": []}},
    ]})
    ok, exit7, unknown, nested = out["results"]
    assert "results" in ok["result"]
    assert exit7["result"]["exit_code"] == 7
    assert unknown["error"]["code"] == "tool_not_found"
    assert nested["error"]["code"] == "invalid_arguments"


def test_batch_validates_shape(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as empty:
        server.call("batch", {"calls": []})
    assert empty.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as missing:
        server.call("batch", {})
    assert "calls" in missing.value.message
    with pytest.raises(RuntimeFault) as many:
        server.call("batch", {"calls": [{"tool": "workspace", "arguments": {"action": "get"}}] * 17})
    assert many.value.code == "invalid_arguments" and "16" in many.value.message
    with pytest.raises(RuntimeFault) as shape:
        server.call("batch", {"calls": ["oops"]})
    assert shape.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as args:
        server.call("batch", {"calls": [{"tool": "workspace", "arguments": "get"}]})
    assert args.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as teach:
        server.call("batch", {"calls": []})
    assert '"tool"' in teach.value.message


def test_batch_accepts_host_prefixed_tool_names(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    out = server.call("batch", {"calls": [
        {"tool": "MyHost_localforge__search",
         "arguments": {"query": "alpha", "path": str(tmp_path)},
         "label": "prefixed"},
    ]})
    entry = out["results"][0]
    assert "result" in entry, entry
    assert entry["label"] == "prefixed"
    assert entry["result"]["results"][0]["matches"][0]["text"] == "alpha"


def test_batch_maps_common_tool_names(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("needle\n")
    out = server.batch([{"tool": "grep", "arguments": {"query": "needle"}},
                        {"tool": "MyHost_localforge__bash", "arguments": {"command": [sys.executable, "-c", "print(7)"]}},
                        {"tool": "nope", "arguments": {}}])
    first, second, third = out["results"]
    assert first["tool"] == "search" and first["result"]["match_count"] == 1
    assert 'no "grep" tool' in first["note"] and 'Call "search" directly' in first["note"]
    assert second["tool"] == "execute" and second["result"]["success"] and '"bash"' in second["note"]
    assert "default_shell" in second["note"] and "not in bash" in second["note"]
    assert "default_shell" not in first["note"]
    assert third["error"]["code"] == "tool_not_found" and "note" not in third

def test_batch_edits_distinct_files_in_parallel(tmp_path):
    server = make(tmp_path)
    names = ["a.txt", "b.txt", "c.txt"]
    for name in names:
        (tmp_path / name).write_text(f"old {name}\n")
    out = server.call("batch", {"calls": [
        {"tool": "filesystem", "arguments": {"action": "replace_text", "path": name,
            "old_text": f"old {name}", "new_text": f"new {name}"}}
        for name in names
    ]})
    assert all("result" in call and "replacements" in call["result"] for call in out["results"])
    for name in names:
        assert (tmp_path / name).read_text() == f"new {name}\n"


def test_batch_sequential_keeps_order_and_stops_on_success_false(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("old\n")
    out = server.call("batch", {"sequential": True, "calls": [
        {"tool": "filesystem", "arguments": {"action": "replace_text", "path": "a.txt",
            "old_text": "old", "new_text": "new"}, "label": "edit"},
        {"tool": "MyHost_localforge__filesystem", "arguments": {"action": "read", "path": "a.txt",
            "line_start": 1}, "label": "read"},
        {"tool": "execute", "arguments": {"command": [sys.executable, "-c", "raise SystemExit(3)"]},
         "label": "test"},
        {"tool": "filesystem", "arguments": {"action": "write", "path": "b.txt", "content": "x"},
         "label": "commit"},
    ]})
    edit, read, failed, skipped = out["results"]
    assert "replacements" in edit["result"]
    # The read sees the edit made by the call before it.
    assert read["tool"] == "filesystem" and read["result"]["content"] == "1\tnew"
    assert failed["result"]["success"] is False and failed["result"]["exit_code"] == 3
    assert skipped == {"index": 3, "tool": "filesystem", "label": "commit", "skipped": True,
                       "reason": "an earlier call failed (index 2)"}
    assert not (tmp_path / "b.txt").exists()
    assert out["completed"] == 2 and out["stopped_at"] == 2


def test_batch_sequential_stops_on_a_raised_error(tmp_path):
    server = make(tmp_path)
    out = server.call("batch", {"sequential": True, "calls": [
        {"tool": "workspace", "arguments": {"action": "get"}},
        {"tool": "filesystem", "arguments": {"action": "replace_text", "path": "missing.txt",
            "old_text": "a", "new_text": "b"}},
        {"tool": "filesystem", "arguments": {"action": "write", "path": "b.txt", "content": "x"}},
        {"tool": "batch", "arguments": {"calls": []}},
    ]})
    ok, failed, *skipped = out["results"]
    assert "result" in ok
    assert failed["error"]["code"] == "path_not_found"
    assert [entry["index"] for entry in skipped] == [2, 3]
    assert all(entry["skipped"] and entry["reason"] == "an earlier call failed (index 1)"
               and "result" not in entry and "error" not in entry for entry in skipped)
    assert not (tmp_path / "b.txt").exists()
    assert out["completed"] == 1 and out["stopped_at"] == 1
    # Nested batch still fails, and so stops the run.
    nested = server.call("batch", {"sequential": True, "calls": [
        {"tool": "batch", "arguments": {"calls": []}},
        {"tool": "workspace", "arguments": {"action": "get"}}]})
    assert nested["results"][0]["error"]["code"] == "invalid_arguments"
    assert nested["results"][1]["skipped"] and nested["stopped_at"] == 0


def test_batch_refuses_set_cwd_unless_sequential(tmp_path):
    server = make(tmp_path)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("in sub\n")
    (tmp_path / "a.txt").write_text("in root\n")
    refused = {"code": "invalid_arguments", "message": "set_cwd needs sequential: true in batch"}
    out = server.call("batch", {"calls": [
        {"tool": "workspace", "arguments": {"action": "set_cwd", "path": "sub"}},
        {"tool": "MyHost_localforge__workspace", "arguments": {"action": "set_cwd", "dir": "sub"}},
        {"tool": "filesystem", "arguments": {"action": "read", "path": "a.txt", "line_start": 1}},
    ]})
    first, prefixed, read = out["results"]
    assert first["error"] == refused and prefixed["error"] == refused
    assert read["result"]["content"] == "1\tin root"
    assert server.cap.workspace("get")["cwd"] == str(tmp_path)
    # In order, set_cwd works and the next call sees the new folder.
    out = server.call("batch", {"sequential": True, "calls": [
        {"tool": "workspace", "arguments": {"action": "set_cwd", "dir": "sub"}},
        {"tool": "filesystem", "arguments": {"action": "read", "path": "a.txt", "line_start": 1}},
    ]})
    assert out["stopped_at"] is None and out["results"][1]["result"]["content"] == "1\tin sub"


def test_batch_sequential_only_counts_raised_or_success_false(tmp_path):
    server = make(tmp_path, edit_checks={"*.py": [sys.executable, "-m", "py_compile", "{path}"]})
    out = server.call("batch", {"sequential": True, "calls": [
        {"tool": "filesystem", "arguments": {"action": "write", "path": "bad.py", "content": "def (:\n"}},
        {"tool": "execute", "arguments": {"command": [sys.executable, "-c", "print('ran')"]}},
    ]})
    edit, ran = out["results"]
    # A failing edit check is not a failed call; the agent reads check itself.
    assert edit["result"]["check"]["ok"] is False
    assert "ran" in ran["result"]["stdout"]
    assert out["completed"] == 2 and out["stopped_at"] is None
    with pytest.raises(RuntimeFault) as many:
        server.call("batch", {"sequential": True,
                              "calls": [{"tool": "workspace", "arguments": {"action": "get"}}] * 17})
    assert "16" in many.value.message
    with pytest.raises(RuntimeFault) as flag:
        server.call("batch", {"sequential": "yes", "calls": [{"tool": "workspace", "arguments": {"action": "get"}}]})
    assert flag.value.code == "invalid_arguments" and "sequential" in flag.value.message


def test_batch_parallel_default_shape_unchanged(tmp_path):
    server = make(tmp_path)
    calls = [{"tool": "execute", "arguments": {"command": [sys.executable, "-c", "raise SystemExit(3)"]}},
             {"tool": "workspace", "arguments": {"action": "get"}}]
    for out in (server.call("batch", {"calls": calls}),
                server.call("batch", {"calls": calls, "sequential": False})):
        assert list(out) == ["results"]
        failed, ran = out["results"]
        assert failed["result"]["exit_code"] == 3 and "result" in ran and "skipped" not in ran


def test_concurrent_edits_same_file_serialize(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one\n")

    def edit(word):
        return server.call("filesystem", {"action": "replace_text", "path": "a.txt",
            "old_text": "one", "new_text": word})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(edit, "two"), pool.submit(edit, "three")]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(("ok", future.result()))
            except RuntimeFault as e:
                outcomes.append(("fault", e.code))
    assert (tmp_path / "a.txt").read_text() in ("two\n", "three\n")
    ok = [outcome for outcome in outcomes if outcome[0] == "ok"]
    faults = [outcome for outcome in outcomes if outcome[0] == "fault"]
    assert len(ok) == 1 and len(faults) == 1 and faults[0][1] == "content_mismatch"


def test_tool_descriptions_steer_file_edits_off_execute(tmp_path):
    tools = {t["name"]: t for t in make(tmp_path).tools()}
    for name in ("execute", "process", "filesystem"):
        assert "filesystem" in tools[name]["description"]
        assert "replace_text" in tools[name]["description"]


def test_execute_child_gets_closed_stdin(tmp_path):
    # Children must never inherit the MCP control channel (stdin):
    # a child reading stdin would consume the JSON-RPC request stream,
    # and on Windows an inherited control pipe can hang the child.
    server = make(tmp_path)
    out = server.cap.execute(
        [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"])
    assert out["success"] and "''" in out["stdout"]


def test_multi_edit_applies_all_edits(tmp_path):
    server = make(tmp_path)
    (tmp_path / "app.py").write_text("def old_one():\n    pass\n\ndef old_two():\n    pass\n")
    out = server.cap.filesystem("multi_edit", "app.py", edits=[
        {"old_text": "old_one", "new_text": "new_one"},
        {"old_text": "old_two", "new_text": "new_two"},
    ])
    assert [e["replacements"] for e in out["edits"]] == [1, 1]
    assert (tmp_path / "app.py").read_text() == \
        "def new_one():\n    pass\n\ndef new_two():\n    pass\n"


def test_multi_edit_all_or_nothing(tmp_path):
    server = make(tmp_path)
    (tmp_path / "app.py").write_text("alpha beta\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "app.py", edits=[
            {"old_text": "alpha", "new_text": "ALPHA"},
            {"old_text": "missing", "new_text": "x"},
        ])
    assert exc.value.code == "content_mismatch" and "edits[1]" in exc.value.message
    assert (tmp_path / "app.py").read_text() == "alpha beta\n"


def test_multi_edit_validates_shape_counts_and_order(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("x x\n")
    with pytest.raises(RuntimeFault) as empty:
        server.cap.filesystem("multi_edit", "a.txt", edits=[])
    assert empty.value.code == "invalid_arguments" and "edits" in empty.value.message
    with pytest.raises(RuntimeFault) as shape:
        server.cap.filesystem("multi_edit", "a.txt", edits=[{"old_text": "x"}])
    assert shape.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as ident:
        server.cap.filesystem("multi_edit", "a.txt",
                              edits=[{"old_text": "x", "new_text": "x"}])
    assert ident.value.code == "invalid_arguments" and "identical" in ident.value.message
    with pytest.raises(RuntimeFault) as count:
        server.cap.filesystem("multi_edit", "a.txt",
                              edits=[{"old_text": "x", "new_text": "y"}])
    assert count.value.code == "content_mismatch" and "expected_occurrences" in count.value.message
    server.cap.filesystem("multi_edit", "a.txt",
                          edits=[{"old_text": "x", "new_text": "y", "expected_occurrences": 2}])
    assert (tmp_path / "a.txt").read_text() == "y y\n"
    # Edits apply in order against the evolving content.
    (tmp_path / "b.txt").write_text("one two\n")
    server.cap.filesystem("multi_edit", "b.txt", edits=[
        {"old_text": "one", "new_text": "1"},
        {"old_text": "two", "new_text": "2"},
    ])
    assert (tmp_path / "b.txt").read_text() == "1 2\n"


def test_multi_edit_edits_one_file_per_call_in_batch(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("old one and old two\n")
    out = server.call("batch", {"calls": [
        {"tool": "filesystem", "arguments": {"action": "multi_edit", "path": "a.txt",
            "edits": [{"old_text": "old one", "new_text": "new one"},
                      {"old_text": "old two", "new_text": "new two"}]}},
    ]})
    assert "result" in out["results"][0]
    assert (tmp_path / "a.txt").read_text() == "new one and new two\n"


def test_argument_aliases_renamed_before_dispatch(tmp_path):
    server = make(tmp_path)
    server.call("filesystem", {"action": "write", "file": "a.txt", "text": "hello world"})
    assert (tmp_path / "a.txt").read_text() == "hello world"
    server.call("filesystem", {"action": "replace_text", "file": "a.txt",
                               "old": "hello", "replacement": "hi"})
    assert (tmp_path / "a.txt").read_text() == "hi world"
    found = server.call("search", {"pattern": "hi", "path": str(tmp_path)})
    assert found["results"][0]["matches"][0]["text"] == "hi world"
    run = server.call("execute", {"cmd": [sys.executable, "-c", "print('aliased')"]})
    assert run["success"] and "aliased" in run["stdout"]
    info = server.call("workspace", {"action": "get", "dir": str(tmp_path)})
    assert info["cwd"] == str(tmp_path)


def test_aliases_never_override_canonical_names(tmp_path):
    server = make(tmp_path)
    server.cap.filesystem("write", "a.txt", "one two")
    server.call("filesystem", {"action": "replace_text", "path": "a.txt",
                               "file": "b.txt", "old_text": "one", "new_text": "1",
                               "old": "two", "new": "2"})
    # Canonical path/old_text/new_text win; the aliases are ignored.
    assert (tmp_path / "a.txt").read_text() == "1 two"
    assert not (tmp_path / "b.txt").exists()


def test_multi_search_entries_accept_aliases(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("alpha\n")
    out = server.call("multi_search", {"searches": [{"pattern": "alpha", "label": "p"}]})
    assert out["results"][0]["results"][0]["matches"][0]["text"] == "alpha"


def test_todo_lifecycle_and_persistence(tmp_path):
    import json
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"workspace_root": str(tmp_path),
        "allowed_read_roots": [str(tmp_path)], "allowed_write_roots": [str(tmp_path)]}))
    first = Server(Config.load(str(cfg_file)))
    assert first.call("todo", {"action": "get"})["todos"] == []
    added = first.call("todo", {"action": "add", "title": "Fix login"})
    assert added["id"] == 1 and added["status"] == "pending"
    first.call("todo", {"action": "add", "title": "Write tests"})
    first.call("todo", {"action": "update", "id": 1, "status": "in_progress"})
    listed = first.call("todo", {"action": "get"})["todos"]
    assert [t["id"] for t in listed] == [1, 2]
    assert listed[0]["status"] == "in_progress"
    second = Server(Config.load(str(cfg_file)))
    restored = second.call("todo", {"action": "get"})["todos"]
    assert [t["title"] for t in restored] == ["Fix login", "Write tests"]
    renamed = second.call("todo", {"action": "update", "id": 2, "title": "More tests"})
    assert renamed["title"] == "More tests"
    deleted = second.call("todo", {"action": "delete", "id": 1})
    assert deleted["deleted"] is True
    cleared = second.call("todo", {"action": "clear"})
    assert cleared["cleared"] == 1
    assert second.call("todo", {"action": "get"})["todos"] == []


def test_todos_stay_one_list_for_two_servers_on_one_config(tmp_path):
    # Quick's stdio server and a --http one share the state file: each must see the other's changes.
    import json
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"workspace_root": str(tmp_path)}))
    stdio, http = Server(Config.load(str(cfg_file))), Server(Config.load(str(cfg_file)))
    stdio.call("todo", {"action": "add", "title": "one"})
    http.call("todo", {"action": "add", "title": "two"})
    listed = stdio.call("todo", {"action": "get"})["todos"]
    assert [(t["id"], t["title"]) for t in listed] == [(1, "one"), (2, "two")]


def test_todo_validation_errors(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as blank:
        server.call("todo", {"action": "add", "title": "   "})
    assert blank.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as missing:
        server.call("todo", {"action": "add"})
    assert missing.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as unknown:
        server.call("todo", {"action": "update", "id": 99, "status": "completed"})
    assert unknown.value.code == "todo_not_found"
    with pytest.raises(RuntimeFault) as bad:
        server.call("todo", {"action": "update", "id": 1, "status": "done"})
    assert bad.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as act:
        server.call("todo", {"action": "explode"})
    assert act.value.code == "invalid_action"


def test_todo_schema_steers_task_tracking(tmp_path):
    tools = {t["name"]: t for t in make(tmp_path).tools()}
    props = tools["todo"]["inputSchema"]["properties"]
    assert set(props["action"]["enum"]) == {"get", "add", "update", "delete", "clear"}
    assert set(props["status"]["enum"]) == {"pending", "in_progress", "completed"}
    assert "restarts" in tools["todo"]["description"]


def test_tools_call_structured_content_is_opt_in(tmp_path):
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "workspace", "arguments": {"action": "get"}}}
    plain = make(tmp_path).handle(call)["result"]
    assert "structuredContent" not in plain
    text = plain["content"][0]["text"]
    assert json.loads(text)["workspace_root"] == str(tmp_path) and ", " not in text
    result = make(tmp_path, structured_content=True).handle(call)["result"]
    assert result["structuredContent"]["workspace_root"] == str(tmp_path)
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_client_logging_notifications(tmp_path):
    server = make(tmp_path, log_to_client=True)
    messages = []
    server._client_log = lambda level, message: messages.append((level, message))
    server.call("workspace", {"action": "get"})
    assert len(messages) == 1
    level, message = messages[0]
    assert level == "info" and "tool=workspace" in message and "ok" in message
    assert make(tmp_path).cfg.log_to_client is False


def test_call_log(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "tester"}}})
    (tmp_path / "secret-name.txt").write_text("hi")
    server.call("filesystem", {"action": "read", "path": "secret-name.txt"})
    with pytest.raises(RuntimeFault) as refused:
        server.call("filesystem", {"action": "read", "path": "missing.txt"})
    assert not server.call("execute", {"command": [sys.executable, "-c", "raise SystemExit(3)"]})["success"]
    server.call("batch", {"calls": [{"tool": "workspace", "arguments": {"action": "get"}}]})
    text = log.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in text.splitlines()]
    # A batch logs its calls first, then itself.
    assert [line["tool"] for line in lines] == ["filesystem", "filesystem", "execute", "workspace", "batch"]
    assert [line["result"] for line in lines] == ["ok", refused.value.code, "failed", "ok", "ok"]
    for line in lines:
        assert line["client"] == "tester" and line["at"].endswith("Z") and line["ms"] >= 0, line
        assert set(line) <= {"at", "client", "tool", "action", "git_command", "nested", "image", "outline", "full",
                             "result", "ms", "chars"}, line
    assert [line.get("nested") for line in lines] == [None, None, None, True, None]
    assert lines[0]["chars"] > 0 and "chars" not in lines[1]
    # No arguments: paths and commands stay out of the log.
    assert "secret-name" not in text and "SystemExit" not in text
    # An unexpected exception is logged as internal_error, not ok.
    def boom(name, arguments):
        raise RuntimeError("boom")
    server._dispatch = boom
    with pytest.raises(RuntimeError):
        server.call("workspace", {"action": "get"})
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["result"] == "internal_error"
    assert make(tmp_path).cfg.call_log is None


def test_call_log_names_the_action_and_git_subcommand_only(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    (tmp_path / "secret-name.txt").write_text("hi")
    server.call("filesystem", {"action": "read", "path": "secret-name.txt"})
    server.call("workspace", {"action": "get"})
    server.call("execute", {"command": [sys.executable, "-c", "print(1)"]})
    server.call("search", {"query": "hi", "path": str(tmp_path)})
    for args in (["status", "--", "secret-name.txt"], ["-c", "x.y=z", "log"], [5], [], ["a b"], ["x" * 33]):
        with pytest.raises(RuntimeFault):
            server.call("git", {"action": "run", "args": args, "cwd": str(tmp_path / "nope")})
    with pytest.raises(RuntimeFault):
        server.call("git", {"action": "status", "args": ["add"], "cwd": str(tmp_path / "nope")})
    with pytest.raises(RuntimeFault):
        server.call("filesystem", {"action": "read\\secret", "path": "x"})
    with pytest.raises(RuntimeFault):
        server.call("process", {"action": 7})
    # Inside a batch too.
    server.call("batch", {"calls": [{"tool": "todo", "arguments": {"action": "get"}}]})
    text = log.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in text.splitlines()]
    assert [(line["tool"], line.get("action"), line.get("git_command")) for line in lines] == [
        ("filesystem", "read", None), ("workspace", "get", None), ("execute", None, None), ("search", None, None),
        ("git", "run", "status"), ("git", "run", None), ("git", "run", None), ("git", "run", None),
        ("git", "run", "other"), ("git", "run", "other"), ("git", "status", None),
        ("filesystem", "other", None), ("process", None, None), ("todo", "get", None), ("batch", None, None)]
    assert "secret" not in text and "x.y" not in text and "nope" not in text


def test_call_log_errors_adds_the_start_of_what_went_wrong(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log), call_log_errors=True)
    server.call("workspace", {"action": "get"})
    with pytest.raises(RuntimeFault) as refused_call:
        server.call("filesystem", {"action": "read", "path": "missing.txt"})
    server.call("execute", {"command": [sys.executable, "-c",
                                        "import sys; sys.stderr.write('bad\\nthing ' + 'x' * 300); raise SystemExit(3)"]})
    server.call("program", {"code": "raise ValueError('boom')"})
    def boom(name, arguments):
        raise RuntimeError("boom")
    server._dispatch = boom
    with pytest.raises(RuntimeError):
        server.call("workspace", {"action": "get"})
    ok, refused, failed, program, internal = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert "error" not in ok
    # A refusal: its message.
    assert refused["error"] == refused_call.value.message and "missing.txt" in refused["error"]
    # A failed command: its error_type and exit code, then the start of its stderr, on one line, cut at 200 characters.
    assert failed["error"] == ("process_exit (exit 3): bad thing " + "x" * 300)[:200]
    # A failed program: its error's kind and message; an unexpected exception: its type and text.
    assert program["error"] == "ExecutionFailure: ValueError: boom (line 1)"
    assert internal["error"] == "RuntimeError: boom"


def test_call_log_that_cannot_be_written_warns_once_and_stops(tmp_path, capsys):
    # A folder where the file should be: every open fails.
    blocked = tmp_path.parent / (tmp_path.name + "-blocked")
    blocked.mkdir()
    server = make(tmp_path, call_log=str(blocked))
    assert server.call("workspace", {"action": "get"})["cwd"]
    # Once the path would work, logging stays off rather than resuming with a gap.
    blocked.rmdir()
    assert server.call("workspace", {"action": "get"})["cwd"]
    assert capsys.readouterr().err.count("call_log unusable") == 1
    assert not blocked.exists()


def test_call_log_config_path(tmp_path, monkeypatch):
    folder = tmp_path / "cfg"
    folder.mkdir()
    path = folder / "localforge.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "call_log": "logs/calls.jsonl"}))
    assert Config.load(str(path)).call_log == str(folder / "logs" / "calls.jsonl")
    monkeypatch.setenv("LF_TEST_LOGS", str(tmp_path / "elsewhere"))
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "call_log": "$LF_TEST_LOGS/calls.jsonl"}))
    assert Config.load(str(path)).call_log == str(tmp_path / "elsewhere" / "calls.jsonl")
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "call_log": 5}))
    with pytest.raises(ValueError, match="call_log"):
        Config.load(str(path))
    # An unset ${NAME} or %NAME% is an error naming it, not a folder named after it.
    monkeypatch.delenv("LF_TEST_UNSET", raising=False)
    for unset in ["${LF_TEST_UNSET}/calls.jsonl"] + (["%LF_TEST_UNSET%/calls.jsonl"] if os.name == "nt" else []):
        path.write_text(json.dumps({"workspace_root": str(tmp_path), "call_log": unset}))
        with pytest.raises(ValueError, match="LF_TEST_UNSET"):
            Config.load(str(path))
    # Literal $ and % in a real path still load: an admin share, a percent folder, a bare $name that isn't set.
    for literal in ("\\\\nas\\d$\\logs\\calls.jsonl", str(tmp_path / "50%" / "calls.jsonl"), str(tmp_path / "$Recycle" / "c.jsonl")):
        path.write_text(json.dumps({"workspace_root": str(tmp_path), "call_log": literal}))
        assert Config.load(str(path)).call_log == literal, literal
    # Set variables expand wherever they sit; $$ and %% stay as written.
    monkeypatch.setenv("LF_TEST_SET", "setdir")
    base = str(tmp_path)
    cases = {
        os.path.join(base, "O'Brien", "${LF_TEST_SET}", "c.jsonl"): os.path.join(base, "O'Brien", "setdir", "c.jsonl"),
        os.path.join(base, "a$$b", "c.jsonl"): os.path.join(base, "a$$b", "c.jsonl"),
        os.path.join(base, "a%%b", "c.jsonl"): os.path.join(base, "a%%b", "c.jsonl"),
    }
    if os.name == "nt":
        cases[os.path.join(base, "50%", "x", "%LF_TEST_SET%", "c.jsonl")] = os.path.join(base, "50%", "x", "setdir", "c.jsonl")
        cases[os.path.join(base, "O'Brien", "%LF_TEST_SET%", "c.jsonl")] = os.path.join(base, "O'Brien", "setdir", "c.jsonl")
    for raw, want in cases.items():
        path.write_text(json.dumps({"workspace_root": str(tmp_path), "call_log": raw}))
        assert Config.load(str(path)).call_log == want, raw


def test_workspace_get_caches_git_root(tmp_path, monkeypatch):
    import shutil
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    server.cap.execute(["git", "init"])
    calls = []
    real_run = subprocess.run
    def counting(*args, **kwargs):
        calls.append(args)
        return real_run(*args, **kwargs)
    monkeypatch.setattr(subprocess, "run", counting)
    first = server.cap.workspace("get")
    second = server.cap.workspace("get")
    assert first["repository_root"] == second["repository_root"] is not None
    assert len([c for c in calls if "rev-parse" in c[0]]) == 1


def test_replace_text_and_multi_edit_size_guard(tmp_path):
    server = make(tmp_path, max_file_read_bytes=10)
    (tmp_path / "big.txt").write_text("x" * 100)
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "big.txt", old_text="x", new_text="y")
    assert exc.value.code == "file_too_large" and "max_file_read_bytes" in exc.value.message
    assert (tmp_path / "big.txt").read_text() == "x" * 100
    with pytest.raises(RuntimeFault) as exc2:
        server.cap.filesystem("multi_edit", "big.txt",
                              edits=[{"old_text": "x", "new_text": "y"}])
    assert exc2.value.code == "file_too_large"


def test_path_locks_are_bounded_stripes(tmp_path):
    server = make(tmp_path)
    assert len(server.cap._path_locks) == 4096
    for i in range(5000):
        with server.cap._locked_paths([tmp_path / f"f{i}.txt"]):
            pass
    assert len(server.cap._path_locks) == 4096


def test_guarded_write_completes_fails_and_times_out():
    from agent_runtime.server import _guarded_write
    assert _guarded_write(lambda: None, 5) is True
    def _broken():
        raise BrokenPipeError("pipe gone")
    assert _guarded_write(_broken, 5) is False
    import time
    def _stuck():
        time.sleep(5)
    assert _guarded_write(_stuck, 0.1) is False


def test_run_stdio_bounds_pending_requests(tmp_path, monkeypatch):
    import io
    from agent_runtime import server as server_module
    monkeypatch.setattr(server_module, "MAX_PENDING_REQUESTS", 2)
    server = make(tmp_path)
    slow = [sys.executable, "-c", "import time; time.sleep(1); print('done')"]
    lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                          "params": {"name": "execute", "arguments": {"command": slow}}})
              for i in range(5)]

    class _FakeStdin:
        def __init__(self, data):
            self.buffer = io.BytesIO(data)

    monkeypatch.setattr(sys, "stdin", _FakeStdin(("\n".join(lines) + "\n").encode()))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    server.run_stdio()
    responses = [json.loads(line) for line in out.getvalue().splitlines()]
    assert len(responses) == 5
    rejected = [r for r in responses if r.get("error", {}).get("code") == -32603]
    accepted = [r for r in responses if "result" in r]
    assert len(rejected) == 3 and len(accepted) == 2
    assert all("overloaded" in r["error"]["message"] for r in rejected)


def _stdio_run(server, monkeypatch, messages, wait_after=0.0):
    """Run server.run_stdio on messages (a number there pauses that many seconds, a function waits until
    it returns true for what has been written so far); returns what was fed and what was written, each
    as [(seconds since start, message)]."""
    # perf_counter: before 3.13, monotonic on Windows ticks every 15.6 ms, so a reply and the next feed tie.
    started = time.perf_counter()
    fed = []

    def feed():
        for message in messages:
            if isinstance(message, (int, float)):
                time.sleep(message)
                continue
            if callable(message):
                deadline = time.monotonic() + 30
                while not message(out.lines) and time.monotonic() < deadline:
                    time.sleep(0.01)
                continue
            fed.append((time.perf_counter() - started, message))
            yield (json.dumps(message) + "\n").encode()

    class _Stdin:
        buffer = feed()

    class _Out:
        lines = []

        def write(self, text):
            self.lines.extend((time.perf_counter() - started, json.loads(line)) for line in text.splitlines())

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stdin", _Stdin())
    out = _Out()
    server.run_stdio(out)
    time.sleep(wait_after)  # a notification sent after the reply would show up here
    return fed, out.lines


def _sleep_call(request_id, seconds, token=None, tool="execute"):
    code = f"import time; time.sleep({seconds})"
    arguments = {"command": [sys.executable, "-c", code]} if tool == "execute" else {"code": code}
    params = {"name": tool, "arguments": arguments}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


def _progress(lines):
    return [(at, m["params"]) for at, m in lines if m.get("method") == "notifications/progress"]


def test_stdio_sends_progress_while_a_call_with_a_token_runs(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.5)
    _, lines = _stdio_run(server, monkeypatch, [_sleep_call(1, 2, token="t1")], wait_after=1)
    progress = _progress(lines)
    assert progress
    assert all(p["progressToken"] == "t1" and p["message"] == f"running {p['progress']:g} s" for _, p in progress)
    values = [p["progress"] for _, p in progress]
    assert all(a < b for a, b in zip(values, values[1:]))
    # The reply comes last: nothing after it.
    assert lines[-1][1]["id"] == 1 and "result" in lines[-1][1]


def test_stdio_sends_no_progress_without_a_token_or_with_interval_0(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.2)
    _, lines = _stdio_run(server, monkeypatch, [_sleep_call(1, 0.8)], wait_after=0.3)
    assert [m["id"] for _, m in lines] == [1]
    server = make(tmp_path, progress_interval_seconds=0)
    _, lines = _stdio_run(server, monkeypatch, [_sleep_call(2, 0.8, token=2)], wait_after=0.3)
    assert [m["id"] for _, m in lines] == [2]


def test_stdio_sends_no_progress_after_a_cancel(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.5)
    # A blocking sleep: the program runs on for a while after the cancel. The cancel is sent as soon as
    # the first progress has arrived, so every later tick falls after it.
    cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}
    fed, lines = _stdio_run(server, monkeypatch,
                            [_sleep_call(1, 3, token="c", tool="program"), lambda lines: _progress(lines), cancel],
                            wait_after=1)
    cancelled_at = fed[1][0]
    progress = _progress(lines)
    assert progress and all(at < cancelled_at for at, _ in progress)
    assert not any(m.get("id") == 1 for _, m in lines)


def test_stdio_stops_progress_when_a_call_fails(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.3)

    def fail(name, arguments, **kwargs):
        time.sleep(1.2)
        raise RuntimeFault("invalid_arguments", "it failed")

    monkeypatch.setattr(server, "call", fail)
    _, lines = _stdio_run(server, monkeypatch, [_sleep_call(1, 0, token="f")], wait_after=1)
    assert _progress(lines)
    assert lines[-1][1]["id"] == 1 and lines[-1][1]["result"]["isError"]


def test_progress_timer_is_shared_by_calls_and_restarts_for_a_later_one():
    from agent_runtime.server import _Progress
    sent = []
    progress = _Progress(sent.append, 0.05)

    def seen(token, after=0):
        return sum(m["params"]["progressToken"] == token for m in sent[after:])

    def wait_for(condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert condition()

    key_a, key_b = progress.start("a", threading.Event()), progress.start("b", threading.Event())
    timer = progress._thread
    wait_for(lambda: seen("a") and seen("b"))
    progress.stop(key_a)
    after = len(sent)
    wait_for(lambda: seen("b", after))
    assert seen("a", after) == 0 and progress._thread is timer
    progress.stop(key_b)
    timer.join(10)
    assert progress._thread is None
    key_c = progress.start("c", threading.Event())
    assert progress._thread is not timer
    wait_for(lambda: seen("c"))
    progress.stop(key_c)


def test_call_log_says_when_a_request_asked_for_progress(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    read = {"tool": "todo", "arguments": {"action": "get"}}
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "batch", "arguments": {"calls": [read]}, "_meta": {"progressToken": 7}}})
    server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "todo", "arguments": {"action": "get"}}})
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(e["tool"], e.get("progress")) for e in entries] == [("todo", None), ("batch", True), ("todo", None)]
    assert list(entries[1]) == ["at", "tool", "progress", "result", "ms", "chars"]


def test_call_log_has_no_progress_for_the_calls_inside_a_program(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "program", "arguments": {"code": "return lf.todo(action='get')"}, "_meta": {"progressToken": 7}}})
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(e["tool"], e.get("progress")) for e in entries] == [("todo", None), ("program", True)]


def test_stdio_sends_progress_to_a_call_that_still_waits_for_a_worker(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.4, max_concurrency=1)
    # The one worker is busy with call 1, so call 2 queues behind it.
    _, lines = _stdio_run(server, monkeypatch, [_sleep_call(1, 2.5), _sleep_call(2, 0, token="q")])
    progress = _progress(lines)
    first_reply = next(at for at, m in lines if m.get("id") == 1)
    # Some arrive while call 1 still holds the worker; the later ones come as call 2 runs.
    assert all(p["progressToken"] == "q" for _, p in progress) and any(at < first_reply for at, _ in progress)
    values = [p["progress"] for _, p in progress]
    assert all(a < b for a, b in zip(values, values[1:]))
    assert lines[-1][1]["id"] == 2


def test_progress_interval_must_not_be_negative(tmp_path):
    config = tmp_path / "localforge.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "progress_interval_seconds": -1}))
    with pytest.raises(ValueError, match="progress_interval_seconds"):
        Config.load(str(config))


@pytest.mark.parametrize("value", ["true", "NaN", "Infinity", "-Infinity", "1e400", "100000", "5e-324", "0.01"])
def test_progress_interval_must_be_a_sane_number(tmp_path, value):
    config = tmp_path / "localforge.json"
    config.write_text('{"workspace_root": %s, "progress_interval_seconds": %s}' % (json.dumps(str(tmp_path)), value))
    with pytest.raises(ValueError, match="progress_interval_seconds"):
        Config.load(str(config))


def test_lsp_edit_wait_is_capped(tmp_path):
    # The edit holds its path-lock stripe while the language server catches up, up to twice this.
    config = tmp_path / "localforge.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "lsp_edit_wait": {"python": 15.5}}))
    with pytest.raises(ValueError, match="lsp_edit_wait .* at most 15"):
        Config.load(str(config))
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "lsp_edit_wait": {"python": 15}}))
    assert Config.load(str(config)).lsp_edit_wait == {"python": 15}


@pytest.mark.parametrize("value", [0, 0.05])
def test_progress_interval_takes_0_or_at_least_0_05(tmp_path, value):
    config = tmp_path / "localforge.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "progress_interval_seconds": value}))
    assert Config.load(str(config)).progress_interval_seconds == value


@pytest.mark.parametrize("token, logged", [("t", True), (7, True), (1.5, True), (True, None),
                                           (float("nan"), None), (float("inf"), None), (None, None)])
def test_only_a_string_or_a_finite_number_is_a_progress_token(tmp_path, token, logged):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "todo", "arguments": {"action": "get"}, "_meta": {"progressToken": token}}})
    assert json.loads(log.read_text(encoding="utf-8"))["progress"] if logged else "progress" not in log.read_text()


def test_stdio_sends_progress_for_a_float_token_but_not_a_bool_one(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.5)
    calls = [_sleep_call(1, 1.5, token=1.5), _sleep_call(2, 1.5, token=True)]
    _, lines = _stdio_run(server, monkeypatch, calls)
    progress = _progress(lines)
    assert progress and all(p["progressToken"] == 1.5 and type(p["progressToken"]) is float for _, p in progress)


def test_the_progress_timer_starts_again_after_a_failed_write(capsys):
    from agent_runtime.server import _Progress
    sent, failures = [], [1]

    def write(message):
        if failures:
            failures.pop()
            raise RuntimeError("boom")
        sent.append(message)

    progress, cancel = _Progress(write, 0.05), threading.Event()
    key = progress.start("a", cancel)
    progress._thread.join(10)
    assert progress._thread is None and capsys.readouterr().err.count("boom") == 1
    progress.stop(key)
    key = progress.start("b", cancel)
    deadline = time.monotonic() + 10
    while not sent and time.monotonic() < deadline:
        time.sleep(0.01)
    progress.stop(key)
    assert [m["params"]["progressToken"] for m in sent[:1]] == ["b"]


def test_a_progress_timer_that_cannot_start_leaves_nothing_behind(monkeypatch):
    import agent_runtime.server as server_module
    from agent_runtime.server import _Progress
    sent = []
    progress = _Progress(sent.append, 0.05)

    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(server_module.threading, "Thread", NoThread)  # current_thread keeps working for others
    assert progress.start("a", threading.Event()) is None
    monkeypatch.undo()
    key = progress.start("b", threading.Event())
    deadline = time.monotonic() + 10
    while not sent and time.monotonic() < deadline:
        time.sleep(0.01)
    progress.stop(key)
    assert sent and {m["params"]["progressToken"] for m in sent} == {"b"}


def test_a_missing_state_file_is_silent_and_an_unreadable_one_warns(tmp_path, capsys):
    from agent_runtime.state import StateStore
    assert StateStore(tmp_path / "none.json").load() == {}
    assert capsys.readouterr().err == ""
    (tmp_path / "bad.json").write_text("{not json")
    assert StateStore(tmp_path / "bad.json").load() == {}
    assert "ignoring unreadable state file" in capsys.readouterr().err


def test_a_call_the_pool_refuses_gets_no_progress(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.05)

    def refuse(*args, **kwargs):
        raise RuntimeError("cannot schedule new futures after shutdown")
    monkeypatch.setattr(server.pool, "submit", refuse)
    _, lines = _stdio_run(server, monkeypatch, [_sleep_call(1, 0, token="r")], wait_after=0.5)
    assert _progress(lines) == []


def test_an_abnormal_exit_stops_progress_for_the_calls_it_dropped(tmp_path, monkeypatch):
    server = make(tmp_path, progress_interval_seconds=0.2, max_concurrency=1)
    lines = []

    def progress():
        return [m for m in lines if m.get("method") == "notifications/progress"]

    class _Out:
        def write(self, text):
            lines.extend(json.loads(line) for line in text.splitlines())

        def flush(self):
            pass

    def feed():
        # Call 1 holds the one worker, call 2 waits behind it with a token, then stdin breaks.
        yield (json.dumps(_sleep_call(1, 2)) + "\n").encode()
        yield (json.dumps(_sleep_call(2, 0, token="q")) + "\n").encode()
        deadline = time.monotonic() + 10
        while not progress() and time.monotonic() < deadline:
            time.sleep(0.01)
        raise RuntimeError("stdin broke")

    class _Stdin:
        buffer = feed()

    monkeypatch.setattr(sys, "stdin", _Stdin())
    with pytest.raises(RuntimeError, match="stdin broke"):
        server.run_stdio(_Out())
    sent = len(progress())
    time.sleep(1)
    assert sent and len(progress()) == sent


def test_process_write_times_out_on_full_stdin(tmp_path, monkeypatch):
    from agent_runtime import processes as processes_module
    monkeypatch.setattr(processes_module, "STDIN_WRITE_TIMEOUT_SECONDS", 0.5)
    server = make(tmp_path)
    child = [sys.executable, "-c", "import time; time.sleep(30)"]
    server.processes.start(child, process_id="stdin-hog")
    try:
        with pytest.raises(RuntimeFault) as exc:
            server.processes.write("stdin-hog", "x" * 1_000_000)
        assert exc.value.code == "stdin_blocked"
    finally:
        server.processes.stop("stdin-hog", True)


def test_job_adopt_is_best_effort():
    import subprocess
    from agent_runtime import job
    if os.name != "nt":
        job.adopt(0)
        return
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    try:
        job.adopt(proc.pid)
        # The job must really be created, not silently given up on.
        assert job._job is not None and not job._job_failed
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_adopted_child_dies_when_server_is_killed():
    import ctypes
    import subprocess
    # A stand-in server: adopts a long sleeper, prints its pid, then waits.
    helper = ("import subprocess, sys, time\n"
              "from agent_runtime import job\n"
              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
              "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
              "kill_on_close = job.WindowsJob()\n"
              "print(child.pid, kill_on_close.assign(child.pid), flush=True)\n"
              "time.sleep(60)\n")
    server = subprocess.Popen([sys.executable, "-c", helper], stdout=subprocess.PIPE, text=True,
                              cwd=str(Path(__file__).resolve().parent.parent))
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    handle = None
    try:
        line = server.stdout.readline().split()
        assert len(line) == 2, "stand-in server died before adopting its child"
        pid, assigned = line
        # SYNCHRONIZE | PROCESS_TERMINATE: wait on it, and clean up if the test fails.
        handle = kernel32.OpenProcess(0x00100001, False, int(pid))
        assert handle
        assert assigned == "True", "child was not assigned to the job"
        server.kill()  # hard kill, like taskkill /F or a crash: no atexit
        server.wait()
        assert kernel32.WaitForSingleObject(handle, 10_000) == 0, "adopted child outlived the server"
    finally:
        if handle:
            kernel32.TerminateProcess(handle, 1)
            kernel32.CloseHandle(handle)
        if server.poll() is None:
            server.kill()
            server.wait()
        server.stdout.close()


def test_kill_children_on_exit_gates_adoption(tmp_path):
    server = make(tmp_path, kill_children_on_exit=False)
    assert server.cfg.kill_children_on_exit is False
    out = server.cap.execute([sys.executable, "-c", "print('ok')"])
    assert out["success"] and "ok" in out["stdout"]


def test_edits_preserve_line_endings(tmp_path):
    server = make(tmp_path)
    lf = tmp_path / "lf.txt"
    crlf = tmp_path / "crlf.txt"
    lf.write_bytes(b"one\ntwo\nthree\n")
    crlf.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    out = server.cap.filesystem("replace_text", "lf.txt", old_text="two", new_text="TWO")
    assert lf.read_bytes() == b"one\nTWO\nthree\n"
    assert out["bytes"] == len(lf.read_bytes())
    # old_text copied from a CRLF byte read still matches.
    server.cap.filesystem("multi_edit", "crlf.txt",
                          edits=[{"old_text": "one\r\ntwo", "new_text": "1\n2"}])
    assert crlf.read_bytes() == b"1\r\n2\r\nthree\r\n"
    with pytest.raises(RuntimeFault) as same:
        server.cap.filesystem("replace_text", "crlf.txt", old_text="1\r\n", new_text="1\n")
    assert same.value.code == "invalid_arguments"
    out = server.cap.filesystem("write", "crlf.txt", "a\nb\n")
    assert crlf.read_bytes() == b"a\r\nb\r\n" and out["bytes"] == 6
    out = server.cap.filesystem("write", "new.txt", "x\ny\n")
    assert (tmp_path / "new.txt").read_bytes() == b"x\ny\n" and out["bytes"] == 4
    diff = "--- a/lf.txt\n+++ b/lf.txt\n@@ -1,3 +1,3 @@\n one\n-TWO\n+two\n three\n"
    out = server.cap.filesystem("apply_patch", ".", patch=diff)
    assert lf.read_bytes() == b"one\ntwo\nthree\n"
    assert out["files"][0]["bytes"] == len(lf.read_bytes())
    diff = "--- a/crlf.txt\n+++ b/crlf.txt\n@@ -1,2 +1,2 @@\n-a\n+A\n b\n"
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert crlf.read_bytes() == b"A\r\nb\r\n"


def test_eol_detection_edge_cases(tmp_path):
    server = make(tmp_path)
    wide = tmp_path / "wide.txt"
    wide.write_bytes("one\r\ntwo\r\n".encode("utf-16"))
    server.cap.filesystem("replace_text", "wide.txt", old_text="two", new_text="TWO", encoding="utf-16")
    assert wide.read_bytes().decode("utf-16") == "one\r\nTWO\r\n"
    out = server.cap.filesystem("write", "wide.txt", "a\nb\n", encoding="utf-16")
    assert wide.read_bytes().decode("utf-16") == "a\r\nb\r\n" and out["eol"] == "CRLF"
    # No line break yet: nothing to preserve, so content is written as sent.
    single = tmp_path / "single.txt"
    single.write_bytes(b"solo")
    out = server.cap.filesystem("write", "single.txt", "a\r\nb")
    assert single.read_bytes() == b"a\r\nb" and "eol" not in out
    (tmp_path / "empty.txt").write_text("")
    assert "the file has 0 lines" in server.cap.filesystem("read", "empty.txt", line_start=2)["note"]


def test_edits_keep_untouched_line_bytes(tmp_path):
    server = make(tmp_path)
    mixed = tmp_path / "mixed.txt"
    mixed.write_bytes(b"one\ntwo\r\nthree\r\nfour\r\n")
    server.cap.filesystem("replace_text", "mixed.txt", old_text="four", new_text="4")
    assert mixed.read_bytes() == b"one\ntwo\r\nthree\r\n4\r\n"
    stray = tmp_path / "stray.txt"
    stray.write_bytes(b"a\r\r\nb\r\n")
    server.cap.filesystem("multi_edit", "stray.txt", edits=[{"old_text": "b", "new_text": "B"}])
    assert stray.read_bytes() == b"a\r\r\nB\r\n"
    # An edit spanning a minority line ending falls back to normalized text.
    mixed.write_bytes(b"a\r\nb\nc\r\nd\r\n")
    server.cap.filesystem("replace_text", "mixed.txt", old_text="b\nc", new_text="B\nC")
    assert mixed.read_bytes() == b"a\r\nB\r\nC\r\nd\r\n"
    mixed.write_bytes(b"one\ntwo\r\nthree\r\nfour\r\n")
    diff = "--- a/mixed.txt\n+++ b/mixed.txt\n@@ -2,3 +2,3 @@\n two\n-three\n+THREE\n four\n"
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert mixed.read_bytes() == b"one\ntwo\r\nTHREE\r\nfour\r\n"
    feed = tmp_path / "feed.txt"
    feed.write_bytes(b"a\x0cb\nc\n")
    diff = "--- a/feed.txt\n+++ b/feed.txt\n@@ -1,2 +1,2 @@\n a\x0cb\n-c\n+C\n"
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert feed.read_bytes() == b"a\x0cb\nC\n"
    tail = tmp_path / "tail.txt"
    tail.write_bytes(b"one\ntwo")
    diff = "--- a/tail.txt\n+++ b/tail.txt\n@@ -1,2 +1,3 @@\n one\n two\n+three\n"
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert tail.read_bytes() == b"one\ntwo\nthree\n"


def test_read_lines_bounded_and_lf_only(tmp_path):
    server = make(tmp_path, max_read_chars=64)
    (tmp_path / "cr.txt").write_bytes(b"a\rb\nc\n")
    out = server.cap.filesystem("read", "cr.txt", line_start=1)
    assert out["content"] == "1\ta\rb\n2\tc" and out["total_lines"] == 2
    (tmp_path / "huge.txt").write_bytes(b"y" * 1_000_000 + b"\nafter\n")
    first = server.cap.filesystem("read", "huge.txt", line_start=1, line_end=1)
    assert first["content"].endswith("...[line cut]") and len(first["content"]) <= 64
    assert first["truncated"] and first["next_line"] == 2 and "total_lines" not in first
    second = server.cap.filesystem("read", "huge.txt", line_start=2)
    assert second["content"] == "2\tafter" and second["total_lines"] == 2


def test_read_lines_past_the_end_shows_the_last_lines(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("".join(f"row {n}\n" for n in range(1, 151)))
    out = server.cap.filesystem("read", "a.txt", line_start=200)
    assert "line_start 200 is past the end; the file has 150 lines" in out["note"]
    shown = out["content"].split("\n")
    assert len(shown) == 100 and shown[0] == "51\trow 51" and shown[-1] == "150\trow 150"
    assert out["line_start"] == 51 and out["line_end"] == 150 and out["total_lines"] == 150
    assert out["truncated"] is False and "next_line" not in out
    # Still within max_read_chars, keeping the last lines.
    small = make(tmp_path, max_read_chars=64)
    tail = small.cap.filesystem("read", "a.txt", line_start=151)
    assert len(tail["content"]) <= 64 and tail["content"].endswith("149\trow 149\n150\trow 150")
    (tmp_path / "empty.txt").write_text("")
    empty = server.cap.filesystem("read", "empty.txt", line_start=5)
    assert empty["content"] == "" and empty["total_lines"] == 0
    assert "line_start 5 is past the end; the file has 0 lines" in empty["note"]


@pytest.mark.parametrize("engine", ["ripgrep", "python"])
def test_search_context_near_matches_and_lone_cr(tmp_path, request, engine):
    if engine == "ripgrep" and not find_rg():
        pytest.skip("ripgrep unavailable")
    if engine == "python":
        request.getfixturevalue("no_rg")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"x\ry\nhit\nhit\nz\n")
    out = server.cap.search("hit", context_lines=1)
    assert out["engine"] == engine
    [hits] = out["results"]
    first, second = hits["matches"]
    assert first["line"] == 2 and first["before"] == ["1\tx\ry"] and first["after"] == ["3\thit"]
    assert second["line"] == 3 and second["before"] == ["2\thit"] and second["after"] == ["4\tz"]


def test_edits_count_matches_in_lf_view(tmp_path):
    server = make(tmp_path)
    # Two matches in the LF view the agent reads; only one has the
    # dominant ending. Must be a mismatch, not a silent edit of one.
    twice = tmp_path / "twice.txt"
    twice.write_bytes(b"x\r\ny\r\nz\r\nx\ny\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "twice.txt", old_text="x\ny", new_text="X\nY")
    assert exc.value.code == "content_mismatch" and "found 2" in exc.value.as_dict()["message"]
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "twice.txt", edits=[{"old_text": "x\ny", "new_text": "X\nY"}])
    assert exc.value.code == "content_mismatch"
    assert twice.read_bytes() == b"x\r\ny\r\nz\r\nx\ny\n"
    # Matching half of a CRLF pair must not leave a stray CR.
    split = tmp_path / "split.txt"
    split.write_bytes(b"a\nfoo\r\nbar\nbaz\n")
    server.cap.filesystem("replace_text", "split.txt", old_text="\nbar", new_text=" bar")
    assert split.read_bytes() == b"a\nfoo bar\nbaz\n"
    cr = tmp_path / "cr.txt"
    cr.write_bytes(b"foo\r\nbar\r\n")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("replace_text", "cr.txt", old_text="foo\r", new_text="FOO")
    assert cr.read_bytes() == b"foo\r\nbar\r\n"


def test_apply_patch_zero_context_insert(tmp_path):
    server = make(tmp_path)
    (tmp_path / "f.txt").write_bytes(b"1\n2\n3\n")
    diff = "--- a/f.txt\n+++ b/f.txt\n@@ -2,0 +3 @@\n+X\n"
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert (tmp_path / "f.txt").read_bytes() == b"1\n2\nX\n3\n"
    (tmp_path / "g.txt").write_bytes(b"1\n2\n3")
    diff = "--- a/g.txt\n+++ b/g.txt\n@@ -3,0 +4 @@\n+X\n"
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert (tmp_path / "g.txt").read_bytes() == b"1\n2\n3\nX\n"


def test_apply_patch_places_hunks_by_content(tmp_path):
    server = make(tmp_path)
    body = "".join(f"line {n}\n" for n in range(1, 21))
    (tmp_path / "f.txt").write_text(body)
    # git headers, line numbers 2 and 5 lines off, and counts that do not match the bodies.
    diff = ("diff --git a/f.txt b/f.txt\nindex 1111111..2222222 100644\n--- a/f.txt\n+++ b/f.txt\n"
            "@@ -5,9 +5,9 @@\n line 7\n-line 8\n+LINE 8\n line 9\n"
            "@@ -10,1 +10,7 @@\n line 15\n-line 16\n+LINE 16\n line 17\n")
    server.cap.filesystem("apply_patch", ".", patch=diff)
    assert (tmp_path / "f.txt").read_text() == body.replace("line 8\n", "LINE 8\n").replace("line 16\n", "LINE 16\n")
    created = ("diff --git a/new.txt b/new.txt\nnew file mode 100644\nindex 0000000..3333333\n"
               "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,5 @@\n+hello\n")
    server.cap.filesystem("apply_patch", ".", patch=created)
    assert (tmp_path / "new.txt").read_text() == "hello\n"
    # A removed line starting "-- " is not the next file's header.
    (tmp_path / "sql.txt").write_text("-- note\nkeep\n")
    server.cap.filesystem("apply_patch", ".", patch="--- a/sql.txt\n+++ b/sql.txt\n@@ -1,2 +1,1 @@\n--- note\n keep\n")
    assert (tmp_path / "sql.txt").read_text() == "keep\n"
    # Nor is a removed "-- " line followed by an added "++ " line.
    (tmp_path / "sql2.txt").write_text("-- a\nkeep\n")
    server.cap.filesystem("apply_patch", ".", patch="--- a/sql2.txt\n+++ b/sql2.txt\n@@ -1,2 +1,2 @@\n--- a\n+++ A\n keep\n")
    assert (tmp_path / "sql2.txt").read_text() == "++ A\nkeep\n"


def test_apply_patch_reports_diff_counts_and_moved_hunks(tmp_path):
    server = make(tmp_path)
    body = "".join(f"line {n}\n" for n in range(1, 21))
    (tmp_path / "f.txt").write_text(body)
    # Stated at 5 and 10, they land on lines 7 and 15.
    moved = ("--- a/f.txt\n+++ b/f.txt\n@@ -5,3 +5,3 @@\n line 7\n-line 8\n+LINE 8\n line 9\n"
             "@@ -10,3 +10,4 @@\n line 15\n-line 16\n+LINE 16\n+extra\n line 17\n")
    out = server.cap.filesystem("apply_patch", ".", patch=moved)["files"][0]
    assert out["hunks"] == [{"stated": 5, "placed": 7}, {"stated": 10, "placed": 15}]
    assert out["added"] == 3 and out["removed"] == 2
    assert out["diff"].startswith("@@ ") and "-line 8\n+LINE 8\n" in out["diff"] and "+extra\n" in out["diff"]
    # Hunks that land as stated leave the key out.
    exact = "--- a/f.txt\n+++ b/f.txt\n@@ -1,2 +1,2 @@\n-line 1\n+LINE 1\n line 2\n@@ -20,0 +21 @@\n+end\n"
    out = server.cap.filesystem("apply_patch", ".", patch=exact)["files"][0]
    assert "hunks" not in out and out["added"] == 2 and out["removed"] == 1
    assert "-line 1\n+LINE 1\n" in out["diff"] and "+end\n" in out["diff"]
    # A created file has counts but no diff, like write; the diff cap applies.
    out = server.cap.filesystem("apply_patch", ".", patch="--- /dev/null\n+++ b/n.txt\n@@ -0,0 +1,2 @@\n+a\n+b\n")
    assert out["files"][0]["created"] and out["files"][0]["added"] == 2 and "diff" not in out["files"][0]
    quiet = make(tmp_path, edit_diff_max_bytes=0)
    out = quiet.cap.filesystem("apply_patch", ".", patch="--- a/n.txt\n+++ b/n.txt\n@@ -1 +1 @@\n-a\n+A\n")["files"][0]
    assert "diff" not in out and out["added"] == 1 and out["removed"] == 1


def test_apply_patch_refuses_ambiguous_places_and_renames(tmp_path):
    server = make(tmp_path)
    (tmp_path / "amb.txt").write_text("x\nb\nm\nm\nx\nb\n")
    # Stated at line 3: the matches at lines 1 and 5 are equally near.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("apply_patch", ".", patch="--- a/amb.txt\n+++ b/amb.txt\n@@ -3,2 +3,2 @@\n x\n-b\n+B\n")
    assert exc.value.code == "content_mismatch" and "lines 1 and 5" in exc.value.message
    assert (tmp_path / "amb.txt").read_text() == "x\nb\nm\nm\nx\nb\n"
    # Hunks apply in order: the second may not land before the first.
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("apply_patch", ".", patch=(
            "--- a/amb.txt\n+++ b/amb.txt\n@@ -5,2 +5,2 @@\n x\n-b\n+B\n@@ -1,2 +1,2 @@\n m\n-m\n+M\n"))
    (tmp_path / "old.txt").write_text("x\n")
    renames = ["diff --git a/old.txt b/new.txt\nsimilarity index 90%\nrename from old.txt\nrename to new.txt\n"
               "--- a/old.txt\n+++ b/new.txt\n@@ -1 +1 @@\n-x\n+y\n",
               "--- a/old.txt\n+++ b/new.txt\n@@ -1 +1 @@\n-x\n+y\n"]
    for diff in renames:
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem("apply_patch", ".", patch=diff)
        assert exc.value.code == "invalid_arguments" and "renames old.txt to new.txt" in exc.value.message
    assert (tmp_path / "old.txt").read_text() == "x\n" and not (tmp_path / "new.txt").exists()


def test_apply_patch_refuses_a_file_named_in_two_sections(tmp_path):
    server = make(tmp_path)
    (tmp_path / "f.txt").write_text("a\nb\nc\n")
    first = "--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-a\n+A\n"
    # Each section was built from the file on disk, so the second write
    # used to drop the first one's change.
    seconds = ["--- a/f.txt\n+++ b/f.txt\n@@ -3 +3 @@\n-c\n+C\n",
               "--- a/./f.txt\n+++ b/./f.txt\n@@ -3 +3 @@\n-c\n+C\n"]
    if os.name == "nt":
        seconds.append("--- a/F.TXT\n+++ b/F.TXT\n@@ -3 +3 @@\n-c\n+C\n")
    for second in seconds:
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem("apply_patch", ".", patch=first + second)
        assert exc.value.code == "invalid_arguments" and "one section" in exc.value.message, second
    assert (tmp_path / "f.txt").read_text() == "a\nb\nc\n"


def test_apply_patch_reports_where_a_zero_length_hunk_with_context_landed(tmp_path):
    server = make(tmp_path)
    (tmp_path / "f.txt").write_text("1\n2\n3\n4\n5\n")
    # "-1,0" claims an insert, but the body has a context line: line 4.
    patch = "--- a/f.txt\n+++ b/f.txt\n@@ -1,0 +2,1 @@\n 4\n+X\n"
    out = server.cap.filesystem("apply_patch", ".", patch=patch)["files"][0]
    assert out["hunks"] == [{"stated": 1, "placed": 4}]
    assert (tmp_path / "f.txt").read_text() == "1\n2\n3\n4\nX\n5\n"
    # "-3,0" with a context line that is line 3: it landed as stated.
    (tmp_path / "g.txt").write_text("a\nb\nc\nd\n")
    patch = "--- a/g.txt\n+++ b/g.txt\n@@ -3,0 +3,2 @@\n c\n+X\n"
    out = server.cap.filesystem("apply_patch", ".", patch=patch)["files"][0]
    assert "hunks" not in out
    assert (tmp_path / "g.txt").read_text() == "a\nb\nc\nX\nd\n"


def _patch(server, name, body, stated=1):
    diff = f"--- a/{name}\n+++ b/{name}\n@@ -{stated} +{stated} @@\n{body}"
    return server.cap.filesystem("apply_patch", ".", patch=diff)["files"][0]


def test_apply_patch_ignores_trailing_whitespace_when_nothing_matches_exactly(tmp_path):
    server = make(tmp_path)
    (tmp_path / "f.txt").write_bytes(b"a  \r\nb\r\nc\t\r\n")
    out = _patch(server, "f.txt", " a\n-b\n+B\n c\n")
    # Context lines keep the file's own text.
    assert (tmp_path / "f.txt").read_bytes() == b"a  \r\nB\r\nc\t\r\n"
    assert out["hunks"] == [{"stated": 1, "placed": 1, "match": "trailing_whitespace"}]


def test_apply_patch_ignores_indentation_and_reindents_added_lines(tmp_path):
    server = make(tmp_path)
    (tmp_path / "deeper.py").write_text("    if a:\n        x = 1\n\n    y\n")
    out = _patch(server, "deeper.py", " if a:\n-    x = 1\n+    x = 2\n+    z = 3\n \n y\n")
    assert (tmp_path / "deeper.py").read_text() == "    if a:\n        x = 2\n        z = 3\n\n    y\n"
    assert out["hunks"] == [{"stated": 1, "placed": 1, "match": "whitespace"}]
    (tmp_path / "shallower.py").write_text("if a:\n    x = 1\n")
    _patch(server, "shallower.py", "     if a:\n-        x = 1\n+        x = 2\n")
    assert (tmp_path / "shallower.py").read_text() == "if a:\n    x = 2\n"
    # Old lines that shift by different amounts do not match.
    (tmp_path / "mixed.py").write_text("if a:\n        x = 1\n")
    with pytest.raises(RuntimeFault) as exc:
        _patch(server, "mixed.py", " if a:\n-    x = 1\n+    x = 2\n")
    assert exc.value.code == "content_mismatch" and "Patch hunk failed" in exc.value.message
    assert (tmp_path / "mixed.py").read_text() == "if a:\n        x = 1\n"


def test_apply_patch_ignores_typography_last(tmp_path):
    server = make(tmp_path)
    (tmp_path / "t.txt").write_text("print(\u201ca\u201d)\nsay(\u2018hi\u2019) \u2014 ok\n", encoding="utf-8")
    out = _patch(server, "t.txt", " print(\"a\")\n-say('hi') - ok\n+say('bye')\n")
    assert (tmp_path / "t.txt").read_text(encoding="utf-8") == "print(\u201ca\u201d)\nsay('bye')\n"
    assert out["hunks"] == [{"stated": 1, "placed": 1, "match": "typography"}]


def test_apply_patch_typography_pass_ignores_a_non_breaking_space_indent(tmp_path):
    server = make(tmp_path)
    (tmp_path / "n.py").write_text("if a:\n\u00a0\u00a0x = 1\n", encoding="utf-8")
    out = _patch(server, "n.py", " if a:\n-  x = 1\n+  x = 2\n")
    # Added lines keep the patch's own indent characters.
    assert (tmp_path / "n.py").read_text(encoding="utf-8") == "if a:\n  x = 2\n"
    assert out["hunks"] == [{"stated": 1, "placed": 1, "match": "typography"}]


def test_apply_patch_fallback_refuses_a_tie(tmp_path):
    server = make(tmp_path)
    (tmp_path / "tie.txt").write_text("a \nm\na \n")
    with pytest.raises(RuntimeFault) as exc:
        _patch(server, "tie.txt", "-a\n+A\n", stated=2)
    assert exc.value.code == "content_mismatch" and "lines 1 and 3" in exc.value.message
    assert (tmp_path / "tie.txt").read_text() == "a \nm\na \n"


def test_apply_patch_fallback_places_a_hunk_after_the_previous_one(tmp_path):
    server = make(tmp_path)
    (tmp_path / "after.txt").write_text("a \nb\na \nc\n")
    # Line 1 is taken by the first hunk, so the second, equally near lines 1 and 3, goes to line 3.
    diff = "--- a/after.txt\n+++ b/after.txt\n@@ -1 +1 @@\n-a \n+A\n@@ -2 +2 @@\n-a\n+Z\n"
    out = server.cap.filesystem("apply_patch", ".", patch=diff)["files"][0]
    assert (tmp_path / "after.txt").read_text() == "A\nb\nZ\nc\n"
    assert out["hunks"] == [{"stated": 2, "placed": 3, "match": "trailing_whitespace"}]


def test_apply_patch_trailing_whitespace_pass_wins_over_a_nearer_whitespace_match(tmp_path):
    server = make(tmp_path)
    (tmp_path / "order.txt").write_text("  x\nm\nx  \n")
    out = _patch(server, "order.txt", "-x\n+y\n")
    assert (tmp_path / "order.txt").read_text() == "  x\nm\ny\n"
    assert out["hunks"] == [{"stated": 1, "placed": 3, "match": "trailing_whitespace"}]


def test_apply_patch_fallbacks_never_place_a_blank_only_hunk(tmp_path):
    server = make(tmp_path)
    (tmp_path / "b.txt").write_text("a\n  \nb\n")
    with pytest.raises(RuntimeFault) as exc:
        _patch(server, "b.txt", "-\n+X\n", stated=2)
    assert exc.value.code == "content_mismatch"
    assert (tmp_path / "b.txt").read_text() == "a\n  \nb\n"


def test_edits_note_a_file_changed_since_localforge_read_or_wrote_it(tmp_path):
    server = make(tmp_path)
    f = tmp_path / "f.txt"
    f.write_text("a\nb\n")
    # Never read: no record, so no field.
    assert "changed_since_read" not in server.cap.filesystem("replace_text", "f.txt", old_text="a", new_text="A")
    # LocalForge wrote it last and nothing else did.
    out = server.cap.filesystem("replace_text", "f.txt", old_text="b", new_text="B")
    assert "changed_since_read" not in out and "note" not in out
    f.write_text("A\nB\nc\n")
    out = server.cap.filesystem("replace_text", "f.txt", old_text="c", new_text="C")
    assert out["changed_since_read"] is True and "re-read it" in out["note"]
    assert f.read_text() == "A\nB\nC\n"
    # A read records it too.
    f.write_text("x\n")
    server.cap.filesystem("read", "f.txt", line_start=1)
    assert "changed_since_read" not in server.cap.filesystem("multi_edit", "f.txt",
                                                            edits=[{"old_text": "x", "new_text": "y"}])
    f.write_text("yy\n")
    assert server.cap.filesystem("multi_edit", "f.txt", edits=[{"old_text": "yy", "new_text": "z"}])["changed_since_read"]
    f.write_text("zz\n")
    assert server.cap.filesystem("write", "f.txt", "new\n")["changed_since_read"]
    f.write_text("other\n")
    out = server.cap.filesystem("apply_patch", ".", patch="--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-other\n+patched\n")
    assert out["files"][0]["changed_since_read"] and "re-read it" in out["files"][0]["note"]
    assert f.read_text() == "patched\n"
    assert "changed_since_read" not in server.cap.filesystem("write", "f.txt", "again\n")


def test_copy_and_move_destinations_count_as_written(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("a\n")
    server.cap.filesystem("copy", "a.txt", destination="b.txt")
    (tmp_path / "b.txt").write_text("changed\n")
    assert server.cap.filesystem("replace_text", "b.txt", old_text="changed", new_text="x")["changed_since_read"]
    server.cap.filesystem("move", "b.txt", destination="c.txt")
    (tmp_path / "c.txt").write_text("moved and changed\n")
    assert server.cap.filesystem("replace_text", "c.txt", old_text="moved", new_text="m")["changed_since_read"]
    # Only the newest records are kept.
    monkeypatch.setattr("agent_runtime.capabilities.SEEN_MAX", 1)
    server.cap.filesystem("read", "a.txt")
    server.cap.filesystem("read", "c.txt")
    (tmp_path / "a.txt").write_text("forgotten\n")
    assert "changed_since_read" not in server.cap.filesystem("replace_text", "a.txt", old_text="forgotten", new_text="f")


@pytest.mark.parametrize("engine", ["ripgrep", "python"])
def test_search_folder_glob_and_exact_truncation(tmp_path, monkeypatch, request, engine):
    if engine == "ripgrep" and not find_rg():
        pytest.skip("ripgrep unavailable")
    if engine == "python":
        request.getfixturevalue("no_rg")
    server = make(tmp_path)
    for folder in ("src", "other"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.py").write_text("hit\nhit\n")
    # Run from a different directory than the search root, as the server
    # does, so a glob with a folder must still match the root-relative path.
    monkeypatch.chdir(tmp_path / "other")
    found = server.cap.search("hit", glob=["src/*.py"])
    assert found["engine"] == engine
    assert {r["path"] for r in found["results"]} == {os.path.join("src", "a.py")}
    files = server.cap.search(files_only=True, glob=["src/*.py"])
    assert [r["path"] for r in files["results"]] == [os.path.join("src", "a.py")]
    exact = server.cap.search("hit", path="src", max_results=2)
    assert exact["match_count"] == 2 and exact["truncated"] is False
    over = server.cap.search("hit", path="src", max_results=1)
    assert over["match_count"] == 1 and over["truncated"] is True
    one_file = server.cap.search("hit", path="src/a.py", max_results=2)
    assert one_file["match_count"] == 2 and one_file["truncated"] is False
    one_over = server.cap.search("hit", path="src/a.py", max_results=1)
    assert one_over["match_count"] == 1 and one_over["truncated"] is True
    all_files = server.cap.search(files_only=True, max_results=2)
    assert len(all_files["results"]) == 2 and all_files["truncated"] is False
    cut_files = server.cap.search(files_only=True, max_results=1)
    assert len(cut_files["results"]) == 1 and cut_files["truncated"] is True


@pytest.mark.parametrize("engine", ["ripgrep", "python"])
def test_search_spreads_capped_matches_across_files(tmp_path, request, engine):
    if engine == "ripgrep" and not find_rg():
        pytest.skip("ripgrep unavailable")
    if engine == "python":
        request.getfixturevalue("no_rg")
    server = make(tmp_path)
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text("hit\n" * 300)
    out = server.cap.search("hit", max_results=200)
    assert out["engine"] == engine and out["match_count"] == 200 and out["truncated"] is True
    assert sorted(entry["path"] for entry in out["results"]) == ["a.txt", "b.txt", "c.txt"]
    for entry in out["results"]:
        lines = [m["line"] for m in entry["matches"]]
        assert lines == list(range(1, len(lines) + 1)) and len(lines) in (66, 67)
    assert out["total_matches"] == 900 and out["spread"] is True
    # Under the cap nothing changes.
    whole = server.cap.search("hit", max_results=900)
    assert whole["match_count"] == 900 and whole["truncated"] is False
    assert "spread" not in whole and "total_matches" not in whole
    # A page that holds one file's matches is not spread.
    one = server.cap.search("hit", max_results=1)
    assert one["match_count"] == 1 and one["truncated"] is True and "spread" not in one


def test_python_search_total_is_exact_unless_it_stopped_early(tmp_path, no_rg):
    server = make(tmp_path)
    # max_results 1 collects at most 5: five files fill it exactly.
    for n in range(5):
        (tmp_path / f"f{n}.txt").write_text("hit\n")
    out = server.cap.search("hit", max_results=1)
    assert out["engine"] == "python" and out["total_matches"] == 5 and "total_matches_at_least" not in out
    (tmp_path / "f5.txt").write_text("hit\n")
    out = server.cap.search("hit", max_results=1)
    assert out["total_matches_at_least"] == 6 and "total_matches" not in out


@pytest.mark.parametrize("engine", ["ripgrep", "python"])
def test_search_globs_follow_ripgrep_rules(tmp_path, request, engine):
    # Expectations recorded from ripgrep 16.0.0 run from the search root;
    # the Python fallback must give the same answers.
    if engine == "ripgrep" and not find_rg():
        pytest.skip("ripgrep unavailable")
    if engine == "python":
        request.getfixturevalue("no_rg")
    server = make(tmp_path)
    for rel in ("src/a.py", "src/deep/a.py", "src/deep/er/y.cs", "a/src/x.py", "scripts/build",
                "pkg/node_modules/x.js", "pkg/build/out.txt", "pkg/dist/b.js"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("hit\n")

    def files(**kwargs):
        out = server.cap.search(files_only=True, **kwargs)
        assert out["engine"] == engine
        return sorted(Path(r["path"]).as_posix() for r in out["results"])

    # Default excludes apply at any depth; a file named like one is kept.
    assert files() == ["a/src/x.py", "scripts/build", "src/a.py", "src/deep/a.py", "src/deep/er/y.cs"]
    # A glob with a folder is anchored to the search root.
    assert files(glob=["src/*.py"]) == ["src/a.py"]
    assert files(glob=["/src/*.py"]) == ["src/a.py"]
    # ** spans any number of folders.
    assert files(glob=["src/**/*.cs"]) == ["src/deep/er/y.cs"]
    assert files(glob=["src/**"]) == ["src/a.py", "src/deep/a.py", "src/deep/er/y.cs"]
    # Case-sensitive, braces alternate, a bare name matches at any depth.
    assert files(glob=["*.PY"]) == []
    assert files(glob=["*.{py,cs}"]) == ["a/src/x.py", "src/a.py", "src/deep/a.py", "src/deep/er/y.cs"]
    assert files(glob=["build"]) == ["scripts/build"]
    # Excludes follow .gitignore: a bare name hides matching folders at any depth.
    assert files(exclude=["src"]) == ["scripts/build"]
    assert files(exclude=["a/**"]) == ["scripts/build", "src/a.py", "src/deep/a.py", "src/deep/er/y.cs"]
    # A single-file search reads only that file, not same-named files below it.
    one = server.cap.search("hit", path="src/a.py")
    assert [Path(r["path"]).as_posix() for r in one["results"]] == ["src/a.py"]
    # An explicit file path ignores excludes, as in ripgrep.
    kept = server.cap.search("hit", path="src/a.py", exclude=["*.py"])
    assert [Path(r["path"]).as_posix() for r in kept["results"]] == ["src/a.py"]
    defaults = ["a/src/x.py", "scripts/build", "src/a.py", "src/deep/a.py", "src/deep/er/y.cs"]
    # A trailing slash means a folder: the file scripts/build stays.
    assert files(exclude=["build/"]) == defaults
    assert files(exclude=["build"]) == [p for p in defaults if p != "scripts/build"]
    # A folder-only include matches no file; an empty glob is ignored.
    assert files(glob=["src/"]) == []
    assert files(glob=[""]) == defaults
    # A slash anywhere in a brace pattern anchors every alternative.
    assert files(glob=["{src/*.py,*.cs}"]) == ["src/a.py"]
    # A backslash escapes the next character; it is not a separator.
    assert files(glob=["src\\*.py"]) == []
    assert files(glob=["*\\.py"]) == ["a/src/x.py", "src/a.py", "src/deep/a.py"]
    # A class starting with ! may hold ]: [!]x] is any character but ] and x.
    assert files(glob=["[!]x]*.py"]) == ["src/a.py", "src/deep/a.py"]
    # A folder-only exclude ending in ** hides only folders below it.
    assert files(exclude=["src/**/"]) == ["a/src/x.py", "scripts/build", "src/a.py"]
    assert files(exclude=["**/"]) == []
    # Slashes alone: a single "/" is ignored (ripgrep 16), more match nothing as an include; as an exclude, ignored.
    assert files(glob=["/"]) == defaults
    assert files(glob=["//"]) == []
    assert files(exclude=["/"]) == defaults
    # A class never matches "/" (ripgrep 16), even when its range covers it; ripgrep 15 (Quick's 15.1.0) lets it.
    version = subprocess.run([find_rg(), "--version"], capture_output=True, text=True,
                             timeout=30).stdout if engine == "ripgrep" else ""
    major = re.search(r"ripgrep (\d+)", version)
    # An unknown version skips only this assertion.
    if engine == "python" or (major and int(major.group(1)) >= 16):
        assert files(glob=["*/*[ -~]*"]) == ["scripts/build", "src/a.py"]
    # A range followed by -X is extended: [a-c-z] is a to z, so y.cs matches.
    assert files(glob=["[a-c-z]*.cs"]) == ["src/deep/er/y.cs"]


def test_python_glob_fallback_is_bounded(tmp_path, no_rg):
    server = make(tmp_path)
    (tmp_path / ("a" * 40 + ".txt")).write_text("hit\n")
    deep = tmp_path.joinpath(*["x"] * 30)
    deep.mkdir(parents=True)
    (deep / "z.txt").write_text("hit\n")
    started = time.monotonic()
    for glob in ("*a*a*a*a*a*a*a*a*a*a*b", "**/x/**/x/**/x/**/x/**/x/**/y", "a********b", "**/" * 10 + "y"):
        assert server.cap.search(files_only=True, glob=[glob])["results"] == []
    assert time.monotonic() - started < 2
    with pytest.raises(RuntimeFault) as exc:
        server.cap.search(files_only=True, glob=["{a,b}" * 8])
    assert exc.value.code == "invalid_arguments"
    # Many single-choice groups expand once and must not recurse.
    assert server.cap.search(files_only=True, glob=["{a}" * 2000])["results"] == []


def test_glob_atomic_form_matches_plain_translation():
    import re
    from agent_runtime.capabilities import _glob_body, _glob_tokens
    # Includes negated and range classes, which must not be folded wrongly (found by fuzzing).
    cases = [("a**[!a]b*[!a]", "axbyc"), ("*a*b*", "xaybz"), ("**/x/**/y", "q/x/r/x/y"),
             ("*[ab]?*c", "zbqqc"), ("**/a/b/**/c", "a/b/a/b/c"), ("x/*[ -~]*", "x/ab"),
             ("*[+-0]*", "-ab"), ("**/**/b", "a/b"), ("a/**/**", "a/b/c")]
    for glob, path in cases:
        plain = re.compile("".join(rx for _, rx in _glob_tokens(glob)))
        fast = re.compile(_glob_body(glob))
        assert bool(plain.fullmatch(path)) == bool(fast.fullmatch(path)), (glob, path)
        assert plain.fullmatch(path), (glob, path)
    # A class never matches "/", even a negated one or a range over it.
    for glob, path in (("a[!x]b", "a/b"), ("x/*[ -~]*", "x/a/b"), ("*[+-0]*", "-a/b")):
        assert not re.compile(_glob_body(glob)).fullmatch(path), (glob, path)
    # Set-operation lookalikes in a class are literal, with no FutureWarning.
    import warnings
    from agent_runtime.capabilities import _glob_regex
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _glob_regex("[a&&b|~]").fullmatch("&")
        # A dash next to a dash still reads as a range: [+--] is + to -,
        # [--0] is - to 0 (so it covers "." and "/").
        plus_dash = _glob_regex("[+--]")
        assert plus_dash.fullmatch(",") and not plus_dash.fullmatch(".")
        dash_zero = _glob_regex("[--0]")
        assert dash_zero.fullmatch(".") and not dash_zero.fullmatch("1")
        assert _glob_regex("[a-]").fullmatch("-") and _glob_regex("[-a]").fullmatch("-")
    with pytest.raises(RuntimeFault) as exc:
        _glob_regex("[z-a]")
    assert exc.value.code == "invalid_arguments"


def test_glob_regex_rules():
    from agent_runtime.capabilities import _glob_regex
    # A folder-only exclude ending in ** hides what is below a folder,
    # never a top-level file.
    assert _glob_regex("**/").fullmatch("f.txt") is None
    assert _glob_regex("**/").fullmatch("a/f.txt")
    # ripgrep extends a range by a following -X ([a-c-e] is a to e) and
    # rejects [a-b--c] as the range a to "-" (checked with ripgrep 15.1.0).
    chained = _glob_regex("[a-c-e]")
    assert chained.fullmatch("d") and not chained.fullmatch("-")
    assert chained.fullmatch("e") and not chained.fullmatch("f")
    # Each step replaces the end and is checked against the start, so the
    # range can narrow ([a-c-b] is a to b) and a reversed step is an error
    # even when a later end is valid ([b-a-c]); both checked with ripgrep.
    narrowed = _glob_regex("[a-c-b]")
    assert narrowed.fullmatch("b") and not narrowed.fullmatch("c")
    for bad in ("[b-a-c]", "[z-a-z]", "[.-+-z]"):
        with pytest.raises(RuntimeFault) as exc:
            _glob_regex(bad)
        assert exc.value.code == "invalid_arguments", bad
    with pytest.raises(RuntimeFault) as exc:
        _glob_regex("[a-b--c]")
    assert exc.value.code == "invalid_arguments"
    # A dash with nothing after it stays literal.
    assert _glob_regex("[a-c-]").fullmatch("-")


def test_config_rejects_tiny_max_read_chars(tmp_path):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "max_read_chars": 20}))
    with pytest.raises(ValueError, match="at least 64"):
        Config.load(str(path))


def test_config_falls_back_to_the_server_folder(tmp_path, monkeypatch):
    import agent_runtime.config as cfg
    monkeypatch.delenv("LOCALFORGE_CONFIG", raising=False)
    monkeypatch.delenv("WIN_AGENT_RUNTIME_CONFIG", raising=False)
    home = tmp_path / "server"
    home.mkdir()
    (home / "localforge.json").write_text(json.dumps({"workspace_root": str(tmp_path), "max_processes": 7}))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(cfg, "SERVER_DIR", home)
    assert Config.load().max_processes == 7
    # A localforge.json in the working directory still comes first.
    (elsewhere / "localforge.json").write_text(json.dumps({"workspace_root": str(tmp_path), "max_processes": 3}))
    assert Config.load().max_processes == 3


def test_execute_clip_keeps_head_and_tail(tmp_path):
    server = make(tmp_path, max_capture_bytes=1000)
    out = server.cap.execute([sys.executable, "-c", "print('HEAD' + 'x' * 5000 + 'TAIL')"])
    assert out["stdout_truncated"] and len(out["stdout"].encode("utf-8")) <= 1000
    assert out["stdout"].startswith("HEAD") and out["stdout"].rstrip().endswith("TAIL")
    assert "bytes cut]" in out["stdout"]


@pytest.mark.parametrize("engine", ["ripgrep", "python"])
def test_search_context_numbered_and_per_file(tmp_path, request, engine):
    if engine == "ripgrep" and not find_rg():
        pytest.skip("ripgrep unavailable")
    if engine == "python":
        request.getfixturevalue("no_rg")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("a1\na2\nhit\n")
    (tmp_path / "b.txt").write_text("hit\nb2\nb3\n")
    out = server.cap.search("hit", context_lines=4)
    assert out["engine"] == engine
    by_path = {r["path"]: r["matches"][0] for r in out["results"]}
    assert by_path["a.txt"]["before"] == ["1\ta1", "2\ta2"] and by_path["a.txt"]["after"] == []
    assert by_path["b.txt"]["before"] == [] and by_path["b.txt"]["after"] == ["2\tb2", "3\tb3"]
    # Outside the runtime cwd, paths stay absolute.
    (tmp_path / "sub").mkdir()
    server.cap.workspace("set_cwd", "sub")
    assert all(Path(r["path"]).is_absolute() for r in server.cap.search("hit", path="..")["results"])


def test_set_cwd_resolves_a_relative_path_against_the_cwd(tmp_path):
    server = make(tmp_path)
    (tmp_path / "sub" / "inner").mkdir(parents=True)
    (tmp_path / "inner").mkdir()
    server.cap.workspace("set_cwd", "sub")
    server.cap.workspace("set_cwd", "inner")
    assert Path(server.cap.cwd) == (tmp_path / "sub" / "inner").resolve()


def test_set_cwd_needs_an_absolute_path_while_require_absolute_paths_is_on(tmp_path):
    # The cwd is shared by every chat: a relative set_cwd would land wherever another chat set it last.
    server = make(tmp_path, require_absolute_paths=True)
    (tmp_path / "sub").mkdir()
    code, message = _fault(server, "workspace", {"action": "set_cwd", "path": "sub"})
    assert code == "relative_path" and "workspace set_cwd" in message
    assert Path(server.cap.cwd) == tmp_path.resolve()
    server.call("workspace", {"action": "set_cwd", "path": str(tmp_path / "sub")})
    assert Path(server.cap.cwd) == (tmp_path / "sub").resolve()
    out = server.call("batch", {"sequential": True, "calls": [
        {"tool": "workspace", "arguments": {"action": "set_cwd", "path": str(tmp_path)}},
        {"tool": "workspace", "arguments": {"action": "set_cwd", "path": "sub"}},
    ]})
    first, relative = out["results"]
    assert out["stopped_at"] == 1 and "error" not in first and relative["error"]["code"] == "relative_path"
    assert Path(server.cap.cwd) == tmp_path.resolve()


def test_commands_resolve_cwd_against_runtime_cwd(tmp_path):
    server = make(tmp_path)
    (tmp_path / "sub" / "inner").mkdir(parents=True)
    server.cap.workspace("set_cwd", "sub")
    code = [sys.executable, "-c", "import os; print(os.getcwd())"]
    pid = server.call("process", {"action": "start", "command": code})["process_id"]
    try:
        out = server.processes.read(pid, wait_ms=5000)
        printed = out["stdout"].strip()
        assert printed.endswith("sub") and out["cwd"].endswith("sub")
    finally:
        server.processes.stop(pid, True)
    ran = server.cap.execute(code, cwd="inner")
    assert ran["stdout"].strip().endswith(os.path.join("sub", "inner"))
    assert server.cap.git("root", cwd="inner")["cwd"].endswith(os.path.join("sub", "inner"))


def test_execute_saves_cut_output_to_readable_log(tmp_path):
    # Outside the read roots on purpose: the spill folder is
    # added to them so the agent can read the log back.
    spill = tmp_path.parent / (tmp_path.name + "-spill")
    server = make(tmp_path, max_inline_output_bytes=1000, spill_dir=str(spill))
    big = server.cap.execute([sys.executable, "-c", "print('a' * 3000 + 'END')"])
    assert big["stdout_truncated"] and len(big["stdout"].encode()) <= 1000
    assert big["stdout"].rstrip().endswith("END")
    saved = Path(big["stdout_path"])
    assert saved.parent == spill.resolve()
    assert saved.read_text(encoding="utf-8").strip() == "a" * 3000 + "END"
    assert "END" in server.cap.filesystem("read", str(saved))["content"]
    small = server.cap.execute([sys.executable, "-c", "print('ok')"])
    assert not small["stdout_truncated"] and "stdout_path" not in small


def test_spill_folder_is_pruned(tmp_path, monkeypatch):
    import agent_runtime.capabilities as caps
    monkeypatch.setattr(caps, "SPILL_KEEP", 3)
    server = make(tmp_path, spill_dir=str(tmp_path / "spill"))
    (tmp_path / "spill" / "user-file.txt").write_text("keep")
    paths = []
    for n in range(5):
        paths.append(server.cap.spill("t", str(n)))
        os.utime(paths[-1], (n + 1, n + 1))
    assert sorted(os.listdir(tmp_path / "spill")) == sorted(
        ["user-file.txt"] + [os.path.basename(p) for p in paths[2:]])


def test_oversized_result_is_saved_with_preview(tmp_path):
    # max_reply_chars=0 here and in the preview tests below: they check the max_result_bytes preview, which is what a
    # reply gets with the reply cap off (test_reply_cap.py covers the cap).
    server = make(tmp_path, max_result_bytes=5000, spill_dir=str(tmp_path / "spill"), max_reply_chars=0)
    (tmp_path / "big.txt").write_text("x" * 20000)

    def call(arguments):
        response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "filesystem", "arguments": arguments}})
        return response["result"]["content"][0]["text"]

    text = call({"action": "read", "path": "big.txt", "full": True})
    assert len(text.encode()) <= 5000
    value = json.loads(text)
    # Shape change on purpose: a dict result keeps its own fields, cut, instead of a raw preview.
    assert value["result_too_large"] and value["bytes"] > 20000 and "preview" not in value
    assert value["content"].startswith("x" * 100) and "[cut: showing" in value["content"]
    saved = json.loads(Path(value["result_path"]).read_text(encoding="utf-8"))
    assert saved["content"] == "x" * 20000
    assert "result_too_large" not in json.loads(call({"action": "stat", "path": "big.txt"}))
    # A batch is fitted as a whole.
    response = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "batch", "arguments": {"calls": [{"tool": "filesystem", "arguments": {"action": "read", "path": "big.txt", "full": True}}] * 2}}})
    batch = json.loads(response["result"]["content"][0]["text"])
    assert batch["result_too_large"]
    assert len(json.loads(Path(batch["result_path"]).read_text(encoding="utf-8"))["results"]) == 2


def test_oversized_result_keeps_its_shape(tmp_path):
    server = make(tmp_path, max_result_bytes=8000, spill_dir=str(tmp_path / "spill"), max_reply_chars=0)
    body = "".join(f"line {n}\n" for n in range(1, 3001))
    (tmp_path / "big.txt").write_bytes(body.encode("utf-8"))

    def call(name, arguments):
        response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})
        return response["result"]["content"][0]["text"]

    text = call("filesystem", {"action": "read", "path": "big.txt", "full": True})
    assert len(text.encode("utf-8")) <= 8000 // 4
    value = json.loads(text)
    assert list(value)[:4] == ["result_too_large", "bytes", "result_path", "hint"]
    assert value["result_too_large"] is True and value["bytes"] > len(body)
    assert value["path"].endswith("big.txt") and "preview" not in value
    content = value["content"]
    assert content.startswith("line 1\nline 2\nline 3\n")
    head, marker = content.split("...[cut: ")
    assert head.endswith("\n") and head == body[:len(head)]
    assert marker == f"showing lines 1-{head.count(chr(10))} of 3000; full result in result_path]"
    assert json.loads(Path(value["result_path"]).read_text(encoding="utf-8"))["content"] == body

    text = call("batch", {"calls": [{"tool": "filesystem", "arguments": {"action": "read", "path": "big.txt", "full": True},
                                     "label": f"r{n}"} for n in range(2)]})
    assert len(text.encode("utf-8")) <= 8000 // 4
    batch = json.loads(text)
    assert batch["result_too_large"] and [entry["label"] for entry in batch["results"]] == ["r0", "r1"]
    assert all(entry["result"]["content"].startswith("line 1\n") for entry in batch["results"])
    assert len(json.loads(Path(batch["result_path"]).read_text(encoding="utf-8"))["results"]) == 2


def test_oversized_preview_trims_long_lists_and_falls_back(tmp_path):
    server = make(tmp_path, max_result_bytes=40000, spill_dir=str(tmp_path / "spill"), max_reply_chars=0)
    value = {"results": [{"path": f"f{n}.py", "line": n} for n in range(3000)], "name": "bad\udc80name"}
    fitted, text = server._fit_result("search", value, json.dumps(value, ensure_ascii=False))
    assert len(text.encode("utf-8")) <= 10000 and json.loads(text) == fitted
    assert fitted["results"][0] == {"path": "f0.py", "line": 0} and fitted["name"] == "bad?name"
    kept = len(fitted["results"]) - 1
    assert fitted["results"][-1] == f"...[cut: showing {kept} of 3000 items; full result in result_path]"
    # A single long line is cut by bytes.
    line = {"stdout": "y" * 50000}
    fitted, _ = server._fit_result("execute", line, json.dumps(line))
    assert fitted["stdout"].startswith("yyy") and fitted["stdout"].endswith(
        " of 50000 bytes; full result in result_path]")
    # Not a dict: today's raw-JSON preview.
    listed = ["z" * 50000]
    fitted, text = server._fit_result("x", listed, json.dumps(listed))
    assert fitted["preview"].startswith('["zzz') and len(text.encode("utf-8")) <= 40000


def test_a_cut_document_preview_suggests_what_documents_take(tmp_path):
    server = make(tmp_path, max_result_bytes=40000, spill_dir=str(tmp_path / "spill"), max_reply_chars=0)
    value = {"path": "a.pdf", "format": "pdf", "content": "word " * 20000, "pages": "1-9", "pages_total": 9,
             "truncated": True, "next_page": 10}
    fitted, _ = server._fit_result("filesystem", value, json.dumps(value))
    assert "line range" not in fitted["hint"] and "limit_bytes" not in fitted["hint"], fitted["hint"]
    assert "max_chars" in fitted["hint"] and "pages" in fitted["hint"]


def test_process_read_pages_default_to_inline_cap(tmp_path):
    server = make(tmp_path, max_inline_output_bytes=1000)
    code = [sys.executable, "-c", "import sys\nfor _ in range(200): print('y' * 99, flush=True)"]
    pid = server.processes.start(code)["process_id"]
    try:
        deadline = time.monotonic() + 10
        while server.processes.status(pid)["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        page = server.processes.read(pid)
        explicit = server.processes.read(pid, limit_bytes=1000)
        whole = server.processes.read(pid, limit_bytes=200_000)
        assert page["truncated"] and page["next_after"] == explicit["next_after"] < whole["next_after"]
    finally:
        server.processes.stop(pid, True)


def test_edits_return_a_capped_diff(tmp_path):
    server = make(tmp_path)
    assert "diff" not in server.cap.filesystem("write", "d.txt", "a\nb\nc\n")
    replaced = server.cap.filesystem("replace_text", "d.txt", old_text="b", new_text="B")
    assert replaced["diff"] == "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
    multi = server.cap.filesystem("multi_edit", "d.txt", edits=[{"old_text": "a", "new_text": "A"}])
    assert "-a\n+A\n" in multi["diff"]
    assert "diff" not in server.cap.filesystem("write", "d.txt", "A\nB\nc\n")
    # Only the ---/+++ header is dropped, not removed lines that start with --.
    server.cap.filesystem("write", "d.txt", "-- note\n")
    assert "--- note\n" in server.cap.filesystem("replace_text", "d.txt", old_text="-- note", new_text="x")["diff"]
    (tmp_path / "crlf.txt").write_bytes(b"x\r\ny\r\n")
    crlf = server.cap.filesystem("replace_text", "crlf.txt", old_text="y", new_text="z")
    assert "\r" not in crlf["diff"] and "-y\n+z\n" in crlf["diff"]
    small = make(tmp_path, edit_diff_max_bytes=10)
    cut = small.cap.filesystem("write", "d.txt", "1\n2\n3\n")
    assert cut["diff_truncated"] and len(cut["diff"].encode()) <= 10
    off = make(tmp_path, edit_diff_max_bytes=0)
    assert "diff" not in off.cap.filesystem("write", "d.txt", "q\n")


def test_edit_checks_run_on_matching_files(tmp_path):
    check = [sys.executable, "-c",
             "import sys\nif 'bad' in open(sys.argv[1]).read(): sys.exit('bad: ' + sys.argv[1])", "{path}"]
    server = make(tmp_path, edit_checks={"*.chk": check})
    assert server.cap.filesystem("write", "a.chk", "fine\n")["check"] == {"ok": True}
    bad = server.cap.filesystem("replace_text", "a.chk", old_text="fine", new_text="bad")
    assert bad["check"]["ok"] is False and bad["check"]["exit_code"] == 1
    assert "bad: " + str(tmp_path / "a.chk") in bad["check"]["output"]
    assert (tmp_path / "a.chk").read_text() == "bad\n"
    multi = server.cap.filesystem("multi_edit", "a.chk", edits=[{"old_text": "bad", "new_text": "ok"}])
    assert multi["check"] == {"ok": True}
    patched = server.cap.filesystem("apply_patch", ".", patch="--- /dev/null\n+++ b/new.chk\n@@ -0,0 +1 @@\n+bad\n")
    assert patched["files"][0]["check"]["ok"] is False
    assert "check" not in server.cap.filesystem("write", "plain.txt", "bad")
    # A mode without process execution reports the check as not run.
    no_exec = make(tmp_path, mode="WORKSPACE", edit_checks={"*.chk": check})
    denied = no_exec.cap.filesystem("write", "a.chk", "x")["check"]
    assert denied["ok"] is False and "execution" in denied["error"]


def test_config_rejects_bad_edit_checks(tmp_path):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "edit_checks": {"*.py": "python"}}))
    with pytest.raises(ValueError):
        Config.load(str(path))


def test_workspace_get_returns_project_instructions(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    assert "project_instructions" not in server.cap.workspace("get")
    server.cap.execute(["git", "init"])
    (tmp_path / "AGENTS.md").write_text("root rules")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "CLAUDE.md").write_text("sub rules")
    found = server.cap.workspace("set_cwd", "sub")["project_instructions"]
    assert [(Path(f["path"]).name, f["content"]) for f in found] == [("AGENTS.md", "root rules"), ("CLAUDE.md", "sub rules")]
    # One shared byte budget across files.
    small = make(tmp_path, max_project_instruction_bytes=4)
    small.cap.workspace("set_cwd", "sub")
    cut = small.cap.workspace("get")["project_instructions"]
    assert cut == [{"path": str((tmp_path / "AGENTS.md").resolve()), "content": "root", "truncated": True},
                   {"path": str((tmp_path / "sub" / "CLAUDE.md").resolve()), "skipped": "budget"}]
    denied = make(tmp_path, denied_paths=[str(tmp_path / "AGENTS.md")])
    assert "project_instructions" not in denied.cap.workspace("get")
    off = make(tmp_path, project_instruction_files=[])
    assert "project_instructions" not in off.cap.workspace("get")


GIT_STATE_KEYS = ("branch", "dirty", "dirty_truncated", "dirty_count", "recent_commits")


def _git_repo(path, messages):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

    def git(*args):
        return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    git("init", "-q", "-b", "work")
    for i, message in enumerate(messages):
        (path / "f.txt").write_text(f"{i}\n")
        git("add", "f.txt")
        git("commit", "-q", "-m", message)
    return git


def test_workspace_get_returns_git_state(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    git = _git_repo(tmp_path, ["one", "two", "three", "four", "five", "rotate token=abcd1234"])
    (tmp_path / "f.txt").write_text("changed\n")
    (tmp_path / "new.txt").write_text("x\n")
    server = make(tmp_path)
    info = server.cap.workspace("get")
    assert list(info)[:3] == ["workspace_root", "cwd", "repository_root"]
    assert info["branch"] == "work"
    assert info["dirty"] == [" M f.txt", "?? new.txt"]
    assert "dirty_truncated" not in info and "dirty_count" not in info
    shas = git("log", "-5", "--format=%h").split()
    # Subjects pass through the same redaction as other git output.
    assert info["recent_commits"] == [f"{shas[0]} rotate token=[REDACTED]", f"{shas[1]} five",
                                      f"{shas[2]} four", f"{shas[3]} three", f"{shas[4]} two"]
    git("checkout", "-q", "--detach")
    assert server.cap.workspace("get")["branch"] == f"(detached at {shas[0]})"


def test_workspace_get_has_no_git_state_outside_a_repo(tmp_path):
    info = make(tmp_path).cap.workspace("get")
    assert info["repository_root"] is None
    assert [key for key in GIT_STATE_KEYS if key in info] == []


def test_workspace_git_state_skips_a_field_whose_git_call_fails(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    _git_repo(tmp_path, ["one"])
    (tmp_path / "new.txt").write_text("x\n")
    real = subprocess.run

    def slow_status(cmd, *args, **kwargs):
        if "status" in cmd:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", slow_status)
    info = make(tmp_path).cap.workspace("get")
    assert info["repository_root"] and info["branch"] == "work" and len(info["recent_commits"]) == 1
    assert "dirty" not in info


def test_workspace_git_state_cuts_dirty_at_50(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    _git_repo(tmp_path, ["one"])
    for i in range(55):
        (tmp_path / f"n{i:02}.txt").write_text("x\n")
    info = make(tmp_path).cap.workspace("get")
    assert len(info["dirty"]) == 50 and info["dirty"][0] == "?? n00.txt"
    assert info["dirty_truncated"] is True and info["dirty_count"] == 55


def _fsmonitor_hook(repo):
    """Point core.fsmonitor at a script that writes MARKER; plain git status runs it."""
    marker = repo / "MARKER"
    hook = repo / "hook.sh"
    hook.write_text(f'#!/bin/sh\necho hi > "{marker.as_posix()}"\n', newline="\n")
    hook.chmod(0o755)
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", hook.as_posix()], check=True)
    # Without this the tests below would prove nothing.
    subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True)
    assert marker.exists(), "git did not run the fsmonitor hook"
    marker.unlink()
    return marker


@pytest.mark.parametrize("mode", ["READ_ONLY", "WORKSPACE"])
def test_workspace_git_state_only_in_modes_that_run_git(tmp_path, mode):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    _git_repo(tmp_path, ["one"])
    marker = _fsmonitor_hook(tmp_path)
    info = make(tmp_path, mode=mode).cap.workspace("get")
    assert info["repository_root"]
    assert [key for key in GIT_STATE_KEYS if key in info] == []
    assert not marker.exists()


def test_workspace_git_state_does_not_run_the_fsmonitor_hook(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    _git_repo(tmp_path, ["one"])
    marker = _fsmonitor_hook(tmp_path)
    info = make(tmp_path).cap.workspace("get")
    assert info["branch"] == "work" and "?? hook.sh" in info["dirty"] and len(info["recent_commits"]) == 1
    assert not marker.exists()


def test_workspace_info_reads_the_cwd_once(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        _git_repo(tmp_path / name, [f"in {name}"])
        (tmp_path / name / "AGENTS.md").write_text(f"{name} rules")
    server = make(tmp_path)
    # A parallel set_cwd to b lands right after the first read.
    reads = iter([tmp_path / "a"] + [tmp_path / "b"] * 10)
    monkeypatch.setattr(type(server.cap), "cwd", property(lambda self: next(reads).resolve()))
    info = server.cap.workspace("get")
    a = (tmp_path / "a").resolve()
    assert info["cwd"] == str(a) and Path(info["repository_root"]).resolve() == a
    assert [f["content"] for f in info["project_instructions"]] == ["a rules"]
    assert info["recent_commits"][0].endswith(" in a")


@pytest.mark.skipif(os.name != "nt", reason="CreateProcess looks in the cwd on Windows only")
def test_internal_git_and_rg_ignore_programs_in_the_cwd(tmp_path, monkeypatch):
    import agent_runtime.security as sec
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    repo, plant = tmp_path / "repo", tmp_path / "plant"
    repo.mkdir()
    plant.mkdir()
    _git_repo(repo, ["one"])
    # Stand-ins that print the user name: if one ran, its output shows.
    whoami = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"
    for name in ("git.exe", "rg.exe"):
        shutil.copy(whoami, plant / name)
    me = subprocess.run([str(whoami)], capture_output=True, text=True).stdout.strip().lower()
    has_rg = sec.find_rg() is not None
    monkeypatch.chdir(plant)
    server = make(repo)
    info = server.cap.workspace("get")
    assert info["repository_root"] and Path(info["repository_root"]).resolve() == repo.resolve()
    assert info["branch"] == "work"
    version = server.cap.git("run", ["--version"])
    assert version["stdout"].startswith("git version")
    assert me not in (version["stdout"] + version["stderr"]).lower()
    found = server.cap.search("0", path=".")
    assert "error" not in found and [r["path"] for r in found["results"]] == ["f.txt"]
    if has_rg:
        assert found["engine"] == "ripgrep"


def test_missing_git_gives_no_root_and_a_clear_fault(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.capabilities.find_program", lambda name: None)
    server = make(tmp_path)
    assert server.cap.workspace("get")["repository_root"] is None
    for call in (lambda: server.cap.git("status"), lambda: server.cap.git("diff", include_untracked=True)):
        with pytest.raises(RuntimeFault) as exc:
            call()
        assert exc.value.code == "command_not_found" and exc.value.message.startswith("Program not found: git.")


def test_project_instructions_follow_the_folder_chain_and_switch(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    (tmp_path / "repo" / "a" / "b").mkdir(parents=True)
    assert server.cap.execute(["git", "init", "-q"], cwd="repo")["success"]
    (tmp_path / "AGENTS.md").write_text("outside the repo")
    (tmp_path / "repo" / "AGENTS.md").write_text("root rules")
    (tmp_path / "repo" / "a" / "CLAUDE.md").write_text("a rules")
    (tmp_path / "repo" / "a" / "b" / "AGENTS.md").write_text("b rules")
    deep = str(tmp_path / "repo" / "a" / "b")
    # From the Git root down to the cwd, outermost first; nothing above the root.
    found = server.cap.workspace("set_cwd", deep)["project_instructions"]
    assert [entry["content"] for entry in found] == ["root rules", "a rules", "b rules"]
    # No Git root: the cwd and its parents up to workspace_root.
    (tmp_path / "plain" / "deep").mkdir(parents=True)
    (tmp_path / "plain" / "CLAUDE.md").write_text("plain rules")
    found = server.cap.workspace("set_cwd", str(tmp_path / "plain" / "deep"))["project_instructions"]
    assert [entry["content"] for entry in found] == ["outside the repo", "plain rules"]
    # One budget along the whole chain.
    small = make(tmp_path, max_project_instruction_bytes=12)
    cut = small.cap.workspace("set_cwd", deep)["project_instructions"]
    assert [entry.get("content") for entry in cut] == ["root rules", "a ", None]
    assert cut[1]["truncated"] and cut[2]["skipped"] == "budget"
    # Switched off: no instruction file is read at all, even when they exist.
    off = make(tmp_path, load_project_instructions=False)

    def boom(*args, **kwargs):
        raise AssertionError("instruction files were read")

    monkeypatch.setattr(off.cap, "_project_instructions", boom)
    assert "project_instructions" not in off.cap.workspace("set_cwd", deep)
    assert "project_instructions" not in off.cap.workspace("get")
    config = tmp_path / "lf.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "load_project_instructions": "no"}))
    with pytest.raises(ValueError):
        Config.load(str(config))


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell only")
def test_windows_powershell_curl_and_and_hint(tmp_path):
    server = make(tmp_path)
    server.cfg.default_shell = "powershell"
    # make() inherits only PATH; PowerShell needs the default set to start.
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment
    curl = server.cap.execute("(Get-Command curl).CommandType; (Get-Command wget -ErrorAction SilentlyContinue).CommandType")
    assert curl["success"] and curl["stdout"].split() == ["Application"]
    # A chain the 5.1 rewrite can't take (no right side) still fails, with the hint.
    chained = server.cap.execute("echo a &&")
    assert not chained["success"] and "&&" in chained["hint"]
    # Commands without curl/wget run as written: no prelude in the error.
    assert "Remove-Item" not in chained["stderr"] and "char:8" in chained["stderr"]
    # A curl command that opens with using still runs (prelude skipped).
    using_curl = server.cap.execute("using namespace System.Text\n[StringBuilder]::new('curl').ToString()")
    assert using_curl["success"] and using_curl["stdout"].strip() == "curl"
    assert "hint" not in server.cap.execute("echo a; echo b")
    # Statements that must open a script still work behind the prelude.
    using = server.cap.execute("using namespace System.Text\n[StringBuilder]::new('ok').ToString()")
    assert using["success"] and using["stdout"].strip() == "ok"
    # Comments and help blocks may come first; so may odd spacing.
    for script in ("# note\n<# help\n#>\nusing namespace System.Text\n[StringBuilder]::new('ok').ToString()",
                   "param\t($v = 'ok')\n$v"):
        ran = server.cap.execute(script)
        assert ran["success"] and ran["stdout"].strip() == "ok", ran["stderr"]
    # A leading comment does not stop the prelude for ordinary commands.
    assert server.cap.execute("# x\n(Get-Command curl).CommandType")["stdout"].strip() == "Application"
    # The prelude shares line 1, so error line numbers stay as written.
    assert "At line:1" in server.cap.execute("throw 'x'")["stderr"]


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell only")
def test_windows_powershell_runs_and_and_or(tmp_path):
    server = make(tmp_path)
    server.cfg.default_shell = "powershell"
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment
    both = server.cap.execute("echo one && echo two")
    assert both["success"] and both["stdout"].split() == ["one", "two"] and "hint" not in both
    failed = server.cap.execute("cmd /c exit 1 && echo no")
    assert not failed["success"] and "no" not in failed["stdout"]
    rescued = server.cap.execute("cmd /c exit 1 || echo yes")
    assert rescued["success"] and rescued["stdout"].split() == ["yes"]
    # Left to right: || sees the failed exit 1 through the skipped echo.
    assert server.cap.execute("cmd /c exit 1 && echo no || echo yes")["stdout"].split() == ["yes"]
    assert server.cap.execute('echo "a && b"')["stdout"].strip() == "a && b"


def test_powershell_51_and_or_rewrite(tmp_path):
    import agent_runtime.security as sec
    cfg = Config(str(tmp_path), default_shell="powershell")

    def script(command):
        return sec.command_for_spawn(cfg, command, True)[-1]

    # As PowerShell 7 defines them: each operator looks at $? of what ran last.
    assert script("echo one && echo two") == "echo one ; if ($?) { echo two }"
    assert script("a || b") == "a ; if (-not $?) { b }"
    assert script("a && b || c") == "a ; if ($?) { b }; if (-not $?) { c }"
    # Strings, here-strings, comments and escapes keep their && and || as written.
    for literal in ("echo 'a && b'", 'echo "a || b"', "echo 'it''s && x'", 'echo "say ""a && b"""',
                    'echo "`"a && b"', "echo @'\na && b\n'@", 'echo @"\na || b\n"@', "echo a # x && y",
                    "echo a <# x\n&& y #>", "echo a`&`& b"):
        assert script(literal) == literal, literal
    assert script("echo 'a && b' && echo \"c || d\"") == "echo 'a && b' ; if ($?) { echo \"c || d\" }"
    # A comment ends the chain before it.
    assert script("a && b # c && d") == "a ; if ($?) { b  }# c && d"
    # So do ; a newline, and the bracket that closes the block the chain is in.
    assert script("a && b; c || d\ne && f") == "a ; if ($?) { b }; c ; if (-not $?) { d }\ne ; if ($?) { f }"
    assert script("if ($ok) { a && b }") == "if ($ok) { a ; if ($?) { b  }}"
    assert script("$(a && b); @(c || d)") == "$(a ; if ($?) { b }); @(c ; if (-not $?) { d })"
    assert script("a && $(b || c) && d") == "a ; if ($?) { $(b ; if (-not $?) { c }) }; if ($?) { d }"
    # Code in a string's $( ) is code: its quotes nest and its chains are rewritten.
    assert script('echo "$("a && b")" ${x&&y}') == 'echo "$("a && b")" ${x&&y}'
    assert script('echo "x$(a && b)"') == 'echo "x$(a ; if ($?) { b })"'
    # Unsure: runs as written, as before. PowerShell 7 assigns a whole chain,
    # and ( ), [ ] and @{ } can't hold statements.
    for unsure in ("&& b", "a &&", "a && && b", "a &&\nb", "a && b |\nc", "echo 'a && b", 'echo "a && b',
                   "{ a && b", "a && b }", "echo a#b && c", "a && b <# x", "echo @'\na && b",
                   "(a && b)", "@{ k = a && b }", "$x[a && b]", "$x = a && b", "[int]$n = a || b", "$x =\n a && b",
                   "cmd /c --% a && b", "echo \u201ca && b\u201d", "echo \u2018a && b\u2019"):
        assert script(unsure) == unsure, unsure
    # Only Windows PowerShell 5.1 gets the rewrite.
    for shell in ("pwsh", "cmd", "sh"):
        spawned = sec.command_for_spawn(Config(str(tmp_path), default_shell=shell), "a && b", True)
        # cmd's is one string, ending in its /C "command".
        assert spawned.endswith('/C "a && b"') if shell == "cmd" else spawned[-1] == "a && b"


def test_auto_shell_picks_pwsh_when_installed(tmp_path, monkeypatch):
    import agent_runtime.security as sec
    monkeypatch.setattr(sec, "find_pwsh", lambda: "C:/fake/pwsh.exe")
    cfg = Config(str(tmp_path), spill_dir=str(tmp_path / "spill"))
    assert cfg.default_shell == "pwsh"
    assert sec.command_for_spawn(cfg, "echo a", True)[0] == "C:/fake/pwsh.exe"
    execute = {t["name"]: t["description"] for t in Server(cfg).tools()}["execute"]
    assert "PowerShell 7" in execute and "5.1" not in execute
    # Explicit shells are kept; auto is case-insensitive and also works from a file.
    assert Config(str(tmp_path), default_shell="cmd").default_shell == "cmd"
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "default_shell": "Auto"}))
    assert Config.load(str(path)).default_shell == "pwsh"
    monkeypatch.setattr(sec, "find_pwsh", lambda: None)
    assert Config(str(tmp_path)).default_shell == ("powershell" if os.name == "nt" else "sh")


@pytest.mark.skipif(os.name != "nt", reason="Windows install locations")
def test_find_pwsh_checks_install_folders(tmp_path, monkeypatch):
    import agent_runtime.security as sec
    # Only a pwsh.exe from a PATH entry counts: not a pwsh.cmd there, nor
    # a pwsh.exe in the current folder.
    path_dir, cwd = tmp_path / "bin", tmp_path / "cwd"
    path_dir.mkdir()
    cwd.mkdir()
    (path_dir / "pwsh.cmd").write_text("")
    (cwd / "pwsh.exe").write_text("")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    monkeypatch.delenv("ProgramW6432", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    msi = tmp_path / "pf" / "PowerShell" / "7" / "pwsh.exe"
    store = tmp_path / "local" / "Microsoft" / "WindowsApps" / "pwsh.exe"

    def clear():
        sec.find_pwsh.cache_clear()
        sec.find_program.cache_clear()

    try:
        clear()
        assert sec.find_pwsh() is None
        for exe in (store, msi):
            exe.parent.mkdir(parents=True)
            exe.write_text("")
        clear()
        assert sec.find_pwsh() == str(msi)
        msi.unlink()
        clear()
        assert sec.find_pwsh() == str(store)
        # A folder named pwsh.exe in an install location is not the program.
        msi.mkdir()
        clear()
        assert sec.find_pwsh() == str(store)
        msi.rmdir()
        (path_dir / "pwsh.exe").write_text("")
        clear()
        assert sec.find_pwsh() == str(path_dir / "pwsh.exe")
    finally:
        clear()


@pytest.mark.skipif(os.name != "nt", reason="Quick's install folder")
def test_find_rg_falls_back_to_quicks_copy(tmp_path, monkeypatch):
    import agent_runtime.security as sec
    path_dir = tmp_path / "bin"
    path_dir.mkdir()
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    bundled = tmp_path / "local" / "Programs" / "quickwork" / "resources" / "bin" / "rg.exe"

    def clear():
        sec.find_rg.cache_clear()
        sec.find_program.cache_clear()

    try:
        clear()
        assert sec.find_rg() is None
        bundled.parent.mkdir(parents=True)
        bundled.write_text("")
        clear()
        assert sec.find_rg() == str(bundled)
        # One on PATH wins over Quick's copy.
        (path_dir / "rg.exe").write_text("")
        clear()
        assert sec.find_rg() == str(path_dir / "rg.exe")
    finally:
        clear()


def test_find_program_looks_in_path_only(tmp_path, monkeypatch):
    import agent_runtime.security as sec
    ext = ".EXE" if os.name == "nt" else ""

    def fake(folder):
        folder.mkdir(exist_ok=True)
        exe = folder / ("lf-prog" + ext)
        exe.write_text("")
        exe.chmod(0o755)
        return os.path.normcase(str(exe))

    # A copy in the cwd, one in a folder named by a relative PATH entry,
    # and the real one in an absolute PATH entry.
    fake(tmp_path)
    fake(tmp_path / "rel")
    on_path = fake(tmp_path / "bin")
    monkeypatch.chdir(tmp_path)
    try:
        monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "rel", str(tmp_path / "bin")]))
        sec.find_program.cache_clear()
        assert os.path.normcase(sec.find_program("lf-prog")) == on_path
        monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "rel"]))
        sec.find_program.cache_clear()
        assert sec.find_program("lf-prog") is None
    finally:
        sec.find_program.cache_clear()


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_find_program_takes_only_exe_on_windows(tmp_path, monkeypatch):
    import agent_runtime.security as sec
    # Python runs a .cmd/.bat through cmd.exe, which treats & and | in the
    # arguments as commands; a bare name in CreateProcess only adds .exe.
    early, late = tmp_path / "early", tmp_path / "late"
    early.mkdir()
    late.mkdir()
    for name in ("lf-tool.cmd", "lf-tool.bat", "lf-tool.com", "lf-only.CMD"):
        (early / name).write_text("")
    (late / "lf-tool.EXE").write_text("")
    monkeypatch.setenv("PATH", os.pathsep.join([str(early), str(late)]))
    monkeypatch.setenv("PATHEXT", ".COM; .BAT;.CMD; .EXE")
    try:
        sec.find_program.cache_clear()
        assert sec.find_program("lf-tool") == str(late / "lf-tool.exe")
        sec.find_program.cache_clear()
        assert sec.find_program("lf-only") is None
    finally:
        sec.find_program.cache_clear()


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe runs .cmd files on Windows only")
def test_read_only_git_root_never_runs_a_cmd_shim(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    import agent_runtime.security as sec
    # With a git.cmd first on PATH, cmd.exe ran it and split a root named
    # "r&echo" at the &: a READ_ONLY server ran echo, and rev-parse
    # "returned" its own arguments.
    root, shims = tmp_path / "r&echo", tmp_path / "shims"
    root.mkdir()
    shims.mkdir()
    _git_repo(root, ["one"])
    (shims / "git.cmd").write_text("@exit /b 0\n")
    monkeypatch.setenv("PATH", os.pathsep.join([str(shims), os.environ["PATH"]]))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    try:
        sec.find_program.cache_clear()
        found = make(root, mode="READ_ONLY").cap.workspace("get")["repository_root"]
    finally:
        sec.find_program.cache_clear()
    assert found and Path(found).resolve() == root.resolve(), found


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_pwsh_string_commands_support_and_and(tmp_path):
    import agent_runtime.security as sec
    if not sec.find_pwsh():
        pytest.skip("PowerShell 7 not installed")
    server = make(tmp_path)
    server.cfg.default_shell = "pwsh"
    # make() inherits only PATH; Get-Command curl needs PATHEXT to find curl.exe.
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment
    ran = server.cap.execute("echo a && echo b")
    assert ran["success"] and ran["stdout"].split() == ["a", "b"] and "hint" not in ran
    curl = server.cap.execute("(Get-Command curl).CommandType")
    assert curl["stdout"].strip() == "Application"
    # NO_COLOR keeps pwsh errors free of ANSI colour codes, in both runners.
    failed = server.cap.execute("throw 'boom'")
    assert not failed["success"] and "boom" in failed["stderr"] and "\x1b" not in failed["stderr"]
    pid = server.processes.start("throw 'boom'")["process_id"]
    try:
        deadline = time.monotonic() + 15
        while server.processes.status(pid)["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        err = server.processes.read(pid)["stderr"]
        assert "boom" in err and "\x1b" not in err
    finally:
        server.processes.stop(pid, True)
    # Auto set after construction still spawns a real shell.
    server.cfg.default_shell = "auto"
    assert server.cap.execute("echo a && echo b")["success"]


def test_spawn_environment_adds_no_color_only_for_pwsh_shells(tmp_path, monkeypatch):
    import agent_runtime.security as sec
    monkeypatch.setattr(sec, "find_pwsh", lambda: "C:/fake/pwsh.exe")
    pwsh = Config(str(tmp_path), default_shell="pwsh", inherit_environment=["PATH"])
    assert sec.spawn_environment(pwsh, True)["NO_COLOR"] == "1"
    assert "NO_COLOR" not in sec.spawn_environment(pwsh, False)
    assert sec.spawn_environment(pwsh, True, {"NO_COLOR": ""})["NO_COLOR"] == ""
    assert "NO_COLOR" not in sec.spawn_environment(Config(str(tmp_path), default_shell="cmd"), True)


def test_spawn_environment_sets_python_utf8_mode(tmp_path):
    import agent_runtime.security as sec
    cfg = Config(str(tmp_path), default_shell="cmd", inherit_environment=["PATH"])
    env = sec.spawn_environment(cfg, False)
    assert env["PYTHONUTF8"] == "1" and "PYTHONIOENCODING" not in env
    assert sec.spawn_environment(cfg, True, {"PYTHONUTF8": "0"})["PYTHONUTF8"] == "0"
    cfg.extra_environment = {"PYTHONUTF8": "0"}
    assert sec.spawn_environment(cfg, False)["PYTHONUTF8"] == "0"


def test_spawn_environment_turns_off_git_prompts(tmp_path):
    import agent_runtime.security as sec
    cfg = Config(str(tmp_path), default_shell="cmd", inherit_environment=["PATH"])
    env = sec.spawn_environment(cfg, False)
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GCM_INTERACTIVE"] == "never" and "GIT_ASKPASS" not in env
    assert sec.spawn_environment(cfg, True, {"GIT_TERMINAL_PROMPT": "1"})["GIT_TERMINAL_PROMPT"] == "1"
    cfg.extra_environment = {"GCM_INTERACTIVE": "auto"}
    assert sec.spawn_environment(cfg, False)["GCM_INTERACTIVE"] == "auto"
    # A denied name is not added either.
    cfg.deny_environment = ["GCM_*"]
    assert "GCM_INTERACTIVE" not in sec.spawn_environment(cfg, False)


def test_git_never_waits_on_a_prompt_or_editor(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    import agent_runtime.capabilities as caps
    server = make(tmp_path, default_timeout_seconds=15)
    calls, real = [], server.cap.execute
    monkeypatch.setattr(server.cap, "execute", lambda command, **kw: calls.append(kw.get("env") or {}) or real(command, **kw))
    server.cap.git("status")
    server.cap.git("run", ["--version"])
    status, ran = calls
    for env in (status, ran):
        assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GCM_INTERACTIVE"] == "never"
        assert env["GIT_EDITOR"] == "true" and env["GIT_SEQUENCE_EDITOR"] == "true" and "GIT_ASKPASS" not in env
    assert status["GIT_OPTIONAL_LOCKS"] == "0" and "GIT_OPTIONAL_LOCKS" not in ran
    # The config's own editor wins.
    calls.clear()
    other = make(tmp_path, extra_environment={"GIT_EDITOR": "my-editor"})
    monkeypatch.setattr(other.cap, "execute", lambda command, **kw: calls.append(kw.get("env") or {}) or {})
    other.cap.git("log")
    assert "GIT_EDITOR" not in calls[0] and calls[0]["GIT_SEQUENCE_EDITOR"] == "true"
    # include_untracked's own git runs get the same.
    monkeypatch.undo()
    seen, run = [], subprocess.run
    def spy(argv, *a, **kw):
        if Path(argv[0]).stem.lower() == "git":
            seen.append(kw.get("env") or {})
        return run(argv, *a, **kw)
    monkeypatch.setattr(caps.subprocess, "run", spy)
    assert server.cap.execute(["git", "init", "-q"])["success"]
    (tmp_path / "new.txt").write_text("x\n")
    assert "new.txt" in server.cap.git("diff", include_untracked=True)["stdout"]
    assert seen and all(e["GIT_OPTIONAL_LOCKS"] == "0" and e["GIT_TERMINAL_PROMPT"] == "0" for e in seen)
    monkeypatch.undo()
    # A commit without -m fails at once instead of waiting on an editor,
    # even one that would block (set here as the repo's core.editor).
    editor = sys.executable.replace("\\", "/")
    assert server.cap.execute(["git", "config", "core.editor", f'"{editor}" -c "import time; time.sleep(60)"'])["success"]
    assert server.cap.execute(["git", "add", "new.txt"])["success"]
    started = time.monotonic()
    out = server.cap.git("run", ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit"])
    assert not out["success"] and time.monotonic() - started < 10, out
    assert "empty commit message" in out["stderr"].lower(), out


@pytest.mark.skipif(os.name != "nt", reason="Windows console code pages")
def test_server_children_print_unicode(tmp_path):
    import queue
    import threading
    text = "x \u00e9 \u65e5\u672c x"
    config = tmp_path / "lf.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "spill_dir": str(tmp_path / "spill"),
                                  "checkpoint_dir": str(tmp_path / "ck"), "lsp": False}))
    err_path = tmp_path / "server.err"
    err_file = open(err_path, "wb")
    try:
        # A fresh hidden console with the default OEM code page, like the
        # one Quick gives the server; the live server's console is untouched.
        server = subprocess.Popen([sys.executable, "-m", "agent_runtime.server"],
                                  cwd=str(Path(__file__).resolve().parent.parent),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_file,
                                  env={**os.environ, "LOCALFORGE_CONFIG": str(config)},
                                  creationflags=0x08000000)  # CREATE_NO_WINDOW
    except BaseException:
        err_file.close()
        raise
    # Read replies on a thread, so a server that hangs fails the test
    # after a timeout instead of blocking it forever.
    replies = queue.Queue()

    def pump():
        try:
            for line in iter(server.stdout.readline, b""):
                replies.put(line)
        except (OSError, ValueError):
            pass
        replies.put(b"")

    threading.Thread(target=pump, daemon=True).start()

    def server_stderr():
        return err_path.read_bytes().decode("utf-8", "replace")

    def execute(n, command, stdin=None):
        # The shipped default needs an absolute cwd (require_absolute_paths).
        arguments = {"command": command, "cwd": str(tmp_path)}
        if stdin is not None:
            arguments["input"] = stdin
        request = {"jsonrpc": "2.0", "id": n, "method": "tools/call",
                   "params": {"name": "execute", "arguments": arguments}}
        server.stdin.write((json.dumps(request) + "\n").encode())
        server.stdin.flush()
        try:
            line = replies.get(timeout=60)
        except queue.Empty:
            raise AssertionError(f"no reply in 60 s; server stderr: {server_stderr()}")
        assert line, f"server exited; stderr: {server_stderr()}"
        return json.loads(json.loads(line)["result"]["content"][0]["text"])

    # A Python child whose own subprocess pipe carries non-ASCII text:
    # this breaks if the inherited setting makes the two ends disagree.
    grandchild = ("import subprocess, sys; print(subprocess.run([sys.executable, '-c', "
                  "'print(chr(193), chr(26085))'], capture_output=True, text=True).stdout.strip())")
    try:
        cases = [(f"'{text}'", None, text),  # the default shell: pwsh, or Windows PowerShell 5.1
                 (["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"'{text}'"], None, text),
                 (["cmd", "/d", "/c", f"echo {text}"], None, text),
                 ([sys.executable, "-c", f"print({text!r})"], None, text),
                 # Stdin: count characters, since a single-byte code page
                 # round-trips UTF-8 bytes unchanged but sees 13, not 8.
                 ([sys.executable, "-c", "import sys; print(len(sys.stdin.read().strip()))"], text, str(len(text))),
                 ("(@($input) -join '').Length", text, str(len(text))),
                 ([sys.executable, "-c", grandchild], None, "\u00c1 \u65e5")]
        for n, (command, stdin, want) in enumerate(cases, 1):
            ran = execute(n, command, stdin)
            assert ran["success"] and ran["stdout"].strip() == want, (command, ran, server_stderr())
    finally:
        server.stdin.close()
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        server.stdout.close()
        err_file.close()


def test_search_reads_lines_that_are_not_utf8(tmp_path):
    if shutil.which("rg") is None:
        pytest.skip("ripgrep unavailable")
    server = make(tmp_path)
    (tmp_path / "latin.txt").write_bytes(b"one\ncaf\xe9 needle\nthree\n")
    found = server.cap.search("needle", context_lines=1)
    assert found["engine"] == "ripgrep"
    [hit] = found["results"][0]["matches"]
    assert hit["text"] == "caf\ufffd needle" and hit["before"] == ["1\tone"] and hit["after"] == ["3\tthree"]


def test_search_query_starting_with_dash(tmp_path):
    if shutil.which("rg") is None:
        pytest.skip("ripgrep unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("run --verbose\n-1 is negative\n")
    # ripgrep used to read a leading - as one of its own options.
    found = server.cap.search("--verbose")
    assert found["engine"] == "ripgrep" and [m["text"] for r in found["results"] for m in r["matches"]] == ["run --verbose"], found
    one_file = server.cap.search("-1", path=str(tmp_path / "a.txt"))
    assert [m["text"] for r in one_file["results"] for m in r["matches"]] == ["-1 is negative"], one_file
    regex = server.cap.search("-1 is", fixed_string=False)
    assert [m["text"] for r in regex["results"] for m in r["matches"]] == ["-1 is negative"], regex
    dash = server.cap.search("-")
    assert [m["text"] for r in dash["results"] for m in r["matches"]] == ["run --verbose", "-1 is negative"], dash
    near = server.cap.search("-1", context_lines=1)
    [hit] = near["results"][0]["matches"]
    assert hit["text"] == "-1 is negative" and hit["before"] == ["1\trun --verbose"], near


def test_git_shows_non_ascii_paths(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    server.cap.execute(["git", "init"])
    (tmp_path / "f\u00e9.txt").write_text("x")
    status = server.cap.git("status")
    assert "f\u00e9.txt" in status["stdout"] and "\\303" not in status["stdout"]


def test_cut_preview_drops_stale_cursors_and_keeps_own_hint(tmp_path):
    server = make(tmp_path, max_result_bytes=20000, max_reply_chars=0)
    big = "\n".join(f"{n}\tline {n} " + "x" * 50 for n in range(1, 2001))
    value = {"path": str(tmp_path / "f.txt"), "content": big, "line_start": 1, "line_end": 2000,
             "truncated": False, "next_line": 2001, "total_lines": 2000}
    fitted, _ = server._fit_result("filesystem", value, json.dumps(value))
    assert fitted["result_too_large"] and "[cut:" in fitted["content"]
    # These described the uncut content: following next_line would skip lines.
    assert "next_line" not in fitted and "line_end" not in fitted and fitted["truncated"] is True
    assert fitted["total_lines"] == 2000
    ran = {"success": True, "stdout": big, "stdout_truncated": False, "stderr": "", "stderr_truncated": False,
           "hint": "own hint", "process_id": "exec-1"}
    fitted, _ = server._fit_result("execute", ran, json.dumps(ran))
    assert fitted["stdout_truncated"] is True and fitted["stderr_truncated"] is False
    assert "result_path" in fitted["hint"] and fitted["hint"].endswith("own hint") and fitted["process_id"] == "exec-1"


def test_cut_text_snaps_to_a_line_only_near_the_limit():
    from agent_runtime.server import _cut_text
    # A short first line must not swallow a long one.
    cut = _cut_text("hdr\n" + "y" * 100000, 50000)
    assert len(cut) > 40000 and "bytes" in cut
    cut = _cut_text("\n".join("z" * 99 for _ in range(1000)), 50000)
    assert "lines 1-" in cut and len(cut) > 25000
    # Only a little over the limit: the marker would make it longer, so it stays whole.
    assert _cut_text("a" * 300, 256) == "a" * 300


def test_preview_never_cuts_paths_or_ids(tmp_path):
    server = make(tmp_path, max_result_bytes=8000, max_reply_chars=0)
    long_path = "C:\\" + "d" * 400 + "\\f.txt"
    value = {"path": long_path, "cwd": long_path, "process_id": "exec-" + "1" * 300, "content": "c" * 50000}
    fitted, _ = server._fit_result("filesystem", value, json.dumps(value))
    assert fitted["result_too_large"] and "[cut:" in fitted["content"]
    assert fitted["path"] == long_path and fitted["cwd"] == long_path and fitted["process_id"] == value["process_id"]


def test_cut_inside_nested_values_drops_parent_cursors(tmp_path):
    # A process read with format chunks: only the chunk texts are cut.
    server = make(tmp_path, max_result_bytes=120000, max_reply_chars=0)
    read = {"process_id": "p", "state": "exited", "truncated": False, "next_after": 60,
            "chunks": [{"seq": n, "stream": "stdout", "text": "a" * 4096, "at": 0.0} for n in range(1, 61)]}
    fitted, _ = server._fit_result("process", read, json.dumps(read))
    assert len(fitted["chunks"]) == 60 and "[cut:" in fitted["chunks"][0]["text"]
    assert "next_after" not in fitted and fitted["truncated"] is True
    assert "next_after" in fitted["hint"] and "limit_bytes" in fitted["hint"]
    # A list of long strings next to a cursor.
    small = make(tmp_path, max_result_bytes=40000, max_reply_chars=0)
    listed = {"lines": ["x" * 5000] * 10, "next_offset": 99, "truncated": False}
    fitted, _ = small._fit_result("filesystem", listed, json.dumps(listed))
    assert len(fitted["lines"]) == 10 and "[cut:" in fitted["lines"][0]
    assert "next_offset" not in fitted and fitted["truncated"] is True
    # Every dict that holds the cut loses its cursors, not only the innermost.
    nested = {"next_line": 5, "result": {"next_line": 7, "content": "y" * 50000}}
    fitted, _ = small._fit_result("batch", nested, json.dumps(nested))
    assert "next_line" not in fitted and "next_line" not in fitted["result"]


def test_cut_preview_hint_has_no_trailing_space(tmp_path):
    server = make(tmp_path, max_result_bytes=8000, max_reply_chars=0)
    value = {"content": "c" * 50000, "hint": ""}
    fitted, _ = server._fit_result("filesystem", value, json.dumps(value))
    assert fitted["result_too_large"] and fitted["hint"] == fitted["hint"].strip()


def test_sequential_batch_stops_once_its_time_budget_is_used(tmp_path):
    server = make(tmp_path, execute_background_after_seconds=1)
    slow = {"tool": "execute", "arguments": {"command": [sys.executable, "-c", "import time; time.sleep(1.5)"],
                                              "timeout": 10}}
    write = {"tool": "filesystem", "arguments": {"action": "write", "path": "after.txt", "content": "x"}}
    out = server.batch([slow, write], sequential=True)
    assert out["results"][0]["result"]["success"], out
    assert out["completed"] == 1 and out["stopped_at"] == 1
    assert out["results"][1]["skipped"] and "time budget" in out["results"][1]["reason"]
    assert not (tmp_path / "after.txt").exists()


def test_config_requires_room_for_the_oversized_reply(tmp_path):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "max_result_bytes": 500}))
    with pytest.raises(ValueError):
        Config.load(str(path))
    # Checked on construction too, not only when loaded from a file.
    with pytest.raises(ValueError):
        Config(str(tmp_path), max_result_bytes=500)


def test_result_with_lone_surrogate_still_fits(tmp_path):
    server = make(tmp_path, max_result_bytes=1024, max_reply_chars=0)
    value = {"name": "bad\udc80name", "pad": "p" * 2000}
    fitted, text = server._fit_result("filesystem", value, json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    assert fitted["result_too_large"] and len(text.encode("utf-8")) <= 1024
    assert "bad?name" in Path(fitted["result_path"]).read_text(encoding="utf-8")
    small = {"name": "x\udc80"}
    small_text = json.dumps(small, ensure_ascii=False)
    assert server._fit_result("filesystem", small, small_text) == (small, small_text)


def test_diff_skipped_for_large_or_binary_files(tmp_path):
    server = make(tmp_path)
    big = "line\n" * 30000
    server.cap.filesystem("write", "big.txt", big)
    assert server.cap.filesystem("write", "big.txt", big + "x\n")["diff_skipped"] == "too_large"
    replaced = server.cap.filesystem("replace_text", "big.txt", old_text="line", new_text="LINE", expected_occurrences=30000)
    assert replaced["diff_skipped"] == "too_large" and "diff" not in replaced
    (tmp_path / "bin.dat").write_bytes(b"a\x00b\n")
    assert server.cap.filesystem("write", "bin.dat", "text\n")["diff_skipped"] == "binary"
    off = make(tmp_path, edit_diff_max_bytes=0)
    assert "diff_skipped" not in off.cap.filesystem("write", "big.txt", "small\n")


def test_utf16_text_reads_and_patches_with_its_encoding(tmp_path):
    server = make(tmp_path)
    (tmp_path / "u16.txt").write_bytes("one\r\ntwo\r\n".encode("utf-16"))
    with pytest.raises(RuntimeFault, match="utf-16"):
        server.cap.filesystem("read", "u16.txt")
    assert server.cap.filesystem("read", "u16.txt", encoding="utf-16")["content"] == "one\r\ntwo\r\n"
    lines = server.cap.filesystem("read", "u16.txt", encoding="utf-16", line_start=2, line_end=2)
    assert lines["content"] == "2\ttwo"
    patch = "--- a/u16.txt\n+++ b/u16.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
    server.cap.filesystem("apply_patch", patch=patch, encoding="utf-16")
    assert (tmp_path / "u16.txt").read_bytes() == codecs.BOM_UTF16_LE + "one\r\nTWO\r\n".encode("utf-16-le")
    (tmp_path / "bin.dat").write_bytes(b"a\x00b\n")
    with pytest.raises(RuntimeFault) as fault:
        server.cap.filesystem("read", "bin.dat")
    assert "Binary file read" in str(fault.value) and "utf-16" not in str(fault.value)


@pytest.mark.parametrize("head, mime", [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff\xe0", "image/jpeg"),
    (b"GIF89a", "image/gif"),
    (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp"),
])
def test_read_returns_an_image_as_an_image_block(tmp_path, head, mime):
    server = make(tmp_path)
    data = head + bytes(range(256))
    # No extension: an image is told by its first bytes, in either read mode.
    (tmp_path / "shot").write_bytes(data)
    for arguments in ({"action": "read", "path": "shot"}, {"action": "read", "path": "shot", "line_start": 1}):
        reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "filesystem", "arguments": arguments}})["result"]
        text, image = reply["content"]
        assert json.loads(text["text"]) == {"path": str(tmp_path / "shot"), "mime_type": mime, "size": len(data)}
        assert (image["type"], image["mimeType"]) == ("image", mime)
        assert base64.b64decode(image["data"]) == data


def test_read_refuses_an_image_over_1_5_mb(tmp_path):
    server = make(tmp_path)
    png = b"\x89PNG\r\n\x1a\n"
    (tmp_path / "max.png").write_bytes(png + bytes(1_500_000 - len(png)))
    (tmp_path / "big.png").write_bytes(png + bytes(1_500_001 - len(png)))
    assert server.cap.filesystem("read", "max.png")["size"] == 1_500_000
    with pytest.raises(RuntimeFault, match="big.png is a 1500001-byte image") as fault:
        server.cap.filesystem("read", "big.png")
    assert fault.value.code == "image_too_large"


def _read_reply(server, path):
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "filesystem", "arguments": {"action": "read", "path": path}}})["result"]
    text, image = reply["content"]
    return json.loads(text["text"]), image["mimeType"], base64.b64decode(image["data"])


@pytest.mark.parametrize("mode, mime, magic", [("RGB", "image/jpeg", b"\xff\xd8"), ("RGBA", "image/png", b"\x89PNG")])
def test_read_shrinks_an_image_over_1_5_mb(tmp_path, mode, mime, magic):
    image_module = pytest.importorskip("PIL.Image")
    server = make(tmp_path)
    path = tmp_path / "big.png"
    # Noise does not compress, so the PNG is 3-4 MB.
    image_module.frombytes(mode, (1000, 1000), os.urandom(1000 * 1000 * len(mode))).save(path)
    original = path.read_bytes()
    assert len(original) > 1_500_000
    meta, sent_mime, data = _read_reply(server, "big.png")
    assert path.read_bytes() == original
    assert (meta["path"], meta["size"], meta["mime_type"], sent_mime) == (str(path), len(original), mime, mime)
    assert data.startswith(magic) and len(data) <= 1_500_000
    with image_module.open(io.BytesIO(data)) as sent:
        assert sent.mode == mode
        returned = {"width": sent.width, "height": sent.height, "bytes": len(data)}
    assert meta["resized"] == {"original": {"width": 1000, "height": 1000, "bytes": len(original)},
                               "returned": returned}
    assert "unchanged" in meta["note"]
    # An image that big must lose size, not just be re-encoded.
    if mode == "RGBA":
        assert returned["width"] < 1000


def test_read_shrink_turns_a_photo_upright_by_its_exif_orientation(tmp_path):
    image_module = pytest.importorskip("PIL.Image")
    server = make(tmp_path)
    path = tmp_path / "phone.jpg"
    exif = image_module.Exif()
    exif[0x0112] = 6  # Orientation: stored landscape, shown rotated 90 degrees
    image_module.frombytes("RGB", (2400, 1800), os.urandom(2400 * 1800 * 3)).save(path, quality=95, exif=exif)
    assert path.stat().st_size > 1_500_000
    meta, _, data = _read_reply(server, "phone.jpg")
    with image_module.open(io.BytesIO(data)) as sent:
        assert sent.height > sent.width
        assert sent.getexif().get(0x0112) in (None, 1)
    assert meta["resized"]["original"]["height"] > meta["resized"]["original"]["width"]


def test_read_shrink_scales_a_16_bit_image_to_8_bits(tmp_path):
    image_module = pytest.importorskip("PIL.Image")
    stat_module = pytest.importorskip("PIL.ImageStat")
    server = make(tmp_path)
    path = tmp_path / "depth.png"
    raw = os.urandom(1000 * 1000 * 2)
    image_module.frombytes("I;16", (1000, 1000), raw).save(path)
    assert path.stat().st_size > 1_500_000
    source_mean = sum(memoryview(raw).cast("H")) / (1000 * 1000)
    _, _, data = _read_reply(server, "depth.png")
    with image_module.open(io.BytesIO(data)) as sent:
        mean = stat_module.Stat(sent.convert("L")).mean[0]
    assert abs(mean - source_mean / 256) < 5


def test_read_of_a_big_image_pillow_cannot_decode_still_fails(tmp_path):
    pytest.importorskip("PIL.Image")
    server = make(tmp_path)
    (tmp_path / "big.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(1_500_001))
    with pytest.raises(RuntimeFault, match="could not shrink it") as fault:
        server.cap.filesystem("read", "big.png")
    assert fault.value.code == "image_too_large"


def test_read_of_a_big_image_without_pillow_names_the_extra(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)  # import PIL now raises ImportError
    server = make(tmp_path)
    (tmp_path / "big.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(1_500_001))
    with pytest.raises(RuntimeFault, match="images extra") as fault:
        server.cap.filesystem("read", "big.png")
    assert fault.value.code == "image_too_large" and "big.png is a 1500009-byte image" in fault.value.message


def test_batch_and_program_reads_of_an_image_carry_no_image(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "a.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(100))
    read = {"tool": "filesystem", "arguments": {"action": "read", "path": str(path)}}
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "batch", "arguments": {"calls": [read]}}})["result"]
    assert len(reply["content"]) == 1
    entry = json.loads(reply["content"][0]["text"])["results"][0]["result"]
    body = server.call("program", {"code": f"return lf.filesystem(action='read', path={str(path)!r})"})
    for value in (entry, body["value"]):
        assert set(value) == {"path", "mime_type", "size", "note"} and value["size"] == 108
        assert value["note"].startswith("Call filesystem read directly to see the image")


def test_batch_and_program_reads_of_a_big_image_skip_the_shrink(tmp_path, monkeypatch):
    import agent_runtime.capabilities as capabilities
    shrunk = []
    monkeypatch.setattr(capabilities, "_shrink_image", lambda path: shrunk.append(path))
    server = make(tmp_path)
    path = tmp_path / "big.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(1_500_001))
    read = {"tool": "filesystem", "arguments": {"action": "read", "path": str(path)}}
    entry = server.call("batch", {"calls": [read]})["results"][0]["result"]
    body = server.call("program", {"code": f"return lf.filesystem(action='read', path={str(path)!r})"})
    for value in (entry, body["value"]):
        assert value["mime_type"] == "image/png" and value["size"] == 1_500_009
        assert value["note"].startswith("Call filesystem read directly to see the image")
    assert shrunk == []


@pytest.mark.parametrize("sequential", [False, True])
def test_a_batch_leaves_the_image_flag_as_it_found_it(tmp_path, sequential):
    from agent_runtime.capabilities import IMAGE_KEY
    server = make(tmp_path)
    path = tmp_path / "a.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(100))
    read = {"action": "read", "path": str(path)}
    server.call("batch", {"calls": [{"tool": "filesystem", "arguments": read}], "sequential": sequential})
    # Pool threads are reused: a flag left set would strip the image from a later read on this one. Read through
    # the capability, as server.call would set the flag itself.
    assert server.cap.filesystem("read", str(path))[IMAGE_KEY]["data"]


def test_a_read_records_the_stat_from_before_it_read(tmp_path, monkeypatch):
    import agent_runtime.capabilities as capabilities
    server = make(tmp_path)
    small = tmp_path / "a.png"
    small.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(100))
    server.cap.filesystem("read", "a.png")
    assert "changed_since_read" not in server.cap.filesystem("write", "a.png", "x")
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(1_500_001))

    def shrink_while_it_changes(target):
        big.write_bytes(b"changed during the read")
        return b"\xff\xd8\xff", "image/jpeg", {"original": {"width": 1, "height": 1, "bytes": 1},
                                             "returned": {"width": 1, "height": 1, "bytes": 3}}

    monkeypatch.setattr(capabilities, "_shrink_image", shrink_while_it_changes)
    server.cap.filesystem("read", "big.png")
    assert server.cap.filesystem("write", "big.png", "y")["changed_since_read"] is True


def test_batch_and_program_edits_note_a_file_changed_since_read(tmp_path):
    server = make(tmp_path)
    f = tmp_path / "f.txt"
    f.write_text("a\n")
    server.cap.filesystem("read", "f.txt", line_start=1)
    f.write_text("bb\n")
    edit = {"tool": "filesystem", "arguments": {"action": "replace_text", "path": str(f), "old_text": "bb", "new_text": "c"}}
    assert server.call("batch", {"calls": [edit]})["results"][0]["result"]["changed_since_read"] is True
    f.write_text("dd\n")
    body = server.call("program", {"code": f"return lf.filesystem(action='replace_text', path={str(f)!r}, "
                                           "old_text='dd', new_text='e')"})
    assert body["value"]["changed_since_read"] is True and f.read_text() == "e\n"


def test_wide_byte_reads_page_by_whole_code_units(tmp_path):
    server = make(tmp_path)
    text = "one\ntwo\n"
    (tmp_path / "le.txt").write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    (tmp_path / "be.txt").write_bytes(codecs.BOM_UTF16_BE + text.encode("utf-16-be"))
    (tmp_path / "u32.txt").write_bytes(codecs.BOM_UTF32_LE + text.encode("utf-32-le"))
    (tmp_path / "u32be.txt").write_bytes(codecs.BOM_UTF32_BE + text.encode("utf-32-be"))
    for name, encoding, size in (("le.txt", "utf-16", 5), ("be.txt", "utf-16", 5), ("u32.txt", "utf-32", 7),
                                 ("u32be.txt", "utf-32", 7)):
        parts, offset = [], 0
        while True:
            page = server.cap.filesystem("read", name, encoding=encoding, offset=offset, max_bytes=size)
            parts.append(page["content"])
            offset += page["bytes_returned"]
            if not page["truncated"]:
                break
        assert "".join(parts) == text, name
    with pytest.raises(RuntimeFault, match="multiple of 2"):
        server.cap.filesystem("read", "le.txt", encoding="utf-16", offset=3)


def test_wide_file_with_another_encoding_names_the_codec(tmp_path):
    server = make(tmp_path)
    (tmp_path / "u16.txt").write_bytes(codecs.BOM_UTF16_LE + "a\n".encode("utf-16-le"))
    (tmp_path / "u32.txt").write_bytes(codecs.BOM_UTF32_LE + "a\n".encode("utf-32-le"))
    with pytest.raises(RuntimeFault, match="UTF-32 byte order mark, so pass encoding utf-32"):
        server.cap.filesystem("read", "u32.txt")
    with pytest.raises(RuntimeFault, match="pass encoding utf-16"):
        server.cap.filesystem("read", "u16.txt", line_start=1)
    with pytest.raises(RuntimeFault, match="pass encoding utf-16"):
        server.cap.filesystem("apply_patch", patch="--- a/u16.txt\n+++ b/u16.txt\n@@ -1,1 +1,1 @@\n-a\n+b\n")
    for action, args in (("replace_text", {"old_text": "a", "new_text": "b"}),
                         ("multi_edit", {"edits": [{"old_text": "a", "new_text": "b"}]})):
        with pytest.raises(RuntimeFault, match="pass encoding utf-16") as fault:
            server.cap.filesystem(action, "u16.txt", **args)
        assert fault.value.code == "binary_file"
    created = "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,1 @@\n+a\n"
    for call in (lambda: server.cap.filesystem("read", "u16.txt", encoding="bogus"),
                 lambda: server.cap.filesystem("write", "new.txt", "a\n", encoding="bogus"),
                 lambda: server.cap.filesystem("replace_text", "u16.txt", old_text="a", new_text="b", encoding="bogus"),
                 lambda: server.cap.filesystem("apply_patch", patch=created, encoding="bogus")):
        with pytest.raises(RuntimeFault, match="Unknown encoding") as fault:
            call()
        assert fault.value.code == "invalid_arguments"
    assert not (tmp_path / "new.txt").exists()
    # Already the codec the mark names: the file itself is bad, no hint.
    (tmp_path / "bad.txt").write_bytes(codecs.BOM_UTF16_LE + b"\x00\xd8" + "a".encode("utf-16-le"))
    with pytest.raises(RuntimeFault, match="not valid utf-16") as fault:
        server.cap.filesystem("replace_text", "bad.txt", old_text="a", new_text="b", encoding="utf-16")
    assert "pass encoding" not in str(fault.value)
    # No mark at all, but a wide encoding: still the file that is bad.
    (tmp_path / "odd.txt").write_bytes(b"a")
    with pytest.raises(RuntimeFault, match="not valid utf-16") as fault:
        server.cap.filesystem("replace_text", "odd.txt", old_text="a", new_text="b", encoding="utf-16")
    assert fault.value.code == "binary_file"


def test_wide_edits_keep_the_byte_order_mark(tmp_path):
    server = make(tmp_path)
    patch = "--- a/{0}\n+++ b/{0}\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
    files = {
        "be.txt": (codecs.BOM_UTF16_BE, "utf-16-be", "utf-16"),
        "bare.txt": (b"", "utf-16-le", "utf-16"),
        "le.txt": (codecs.BOM_UTF16_LE, "utf-16-le", "utf-16-le"),
        "u32.txt": (codecs.BOM_UTF32_LE, "utf-32-le", "utf-32"),
        "be16.txt": (codecs.BOM_UTF16_BE, "utf-16-be", "utf-16-be"),
        "u32be.txt": (codecs.BOM_UTF32_BE, "utf-32-be", "utf-32"),
    }
    for name, (mark, codec, encoding) in files.items():
        path = tmp_path / name
        path.write_bytes(mark + "one\ntwo\n".encode(codec))
        server.cap.filesystem("apply_patch", patch=patch.format(name), encoding=encoding)
        assert path.read_bytes() == mark + "one\nTWO\n".encode(codec), name
        server.cap.filesystem("replace_text", name, old_text="TWO", new_text="2", encoding=encoding)
        assert path.read_bytes() == mark + "one\n2\n".encode(codec), name
        server.cap.filesystem("multi_edit", name, edits=[{"old_text": "one", "new_text": "1"}], encoding=encoding)
        assert path.read_bytes() == mark + "1\n2\n".encode(codec), name
        server.cap.filesystem("write", name, "x\ny\n", encoding=encoding)
        assert path.read_bytes() == mark + "x\ny\n".encode(codec), name


def test_wide_write_converts_with_one_mark(tmp_path):
    server = make(tmp_path)
    mark = codecs.BOM_UTF16_LE
    (tmp_path / "utf8.txt").write_bytes(b"abc\n")
    (tmp_path / "utf8bom.txt").write_bytes(codecs.BOM_UTF8 + b"abc\n")
    (tmp_path / "empty.txt").write_bytes(b"")
    for name in ("utf8.txt", "utf8bom.txt", "empty.txt", "new.txt"):
        server.cap.filesystem("write", name, "hi\n", encoding="utf-16")
        assert (tmp_path / name).read_bytes() == mark + "hi\n".encode("utf-16-le"), name
    # Content that starts with its own mark still gets only one.
    server.cap.filesystem("write", "own.txt", "\ufeffhi\n", encoding="utf-16")
    assert (tmp_path / "own.txt").read_bytes() == mark + "hi\n".encode("utf-16-le")
    created = "--- /dev/null\n+++ b/made.txt\n@@ -0,0 +1,1 @@\n+\ufeffhi\n"
    server.cap.filesystem("apply_patch", patch=created, encoding="utf-16")
    assert (tmp_path / "made.txt").read_bytes() == mark + "hi\n".encode("utf-16-le")
    # An existing empty file patched with plain utf-16 gets a mark too, as write gives it.
    (tmp_path / "blank.txt").write_bytes(b"")
    added = "--- a/blank.txt\n+++ b/blank.txt\n@@ -0,0 +1,1 @@\n+hi\n"
    server.cap.filesystem("apply_patch", patch=added, encoding="utf-16")
    assert (tmp_path / "blank.txt").read_bytes() == mark + "hi\n".encode("utf-16-le")


def test_wide_files_without_a_mark_stay_without_one(tmp_path):
    server = make(tmp_path)
    # Starts with two characters above U+00FF: no NUL in the first 4 bytes.
    path = tmp_path / "cjk.txt"
    path.write_bytes("日本\nabc\n".encode("utf-16-le"))
    server.cap.filesystem("replace_text", "cjk.txt", old_text="abc", new_text="xyz", encoding="utf-16")
    assert path.read_bytes() == "日本\nxyz\n".encode("utf-16-le")
    patch = "--- a/cjk.txt\n+++ b/cjk.txt\n@@ -1,2 +1,2 @@\n 日本\n-xyz\n+abc\n"
    server.cap.filesystem("apply_patch", patch=patch, encoding="utf-16")
    assert path.read_bytes() == "日本\nabc\n".encode("utf-16-le")
    (tmp_path / "ru.txt").write_bytes("Пр\r\nabc\r\n".encode("utf-16-le"))
    out = server.cap.filesystem("write", "ru.txt", "Пр\nxyz\n", encoding="utf-16")
    assert out["eol"] == "CRLF" and "diff" in out
    assert (tmp_path / "ru.txt").read_bytes() == "Пр\r\nxyz\r\n".encode("utf-16-le")
    files = {"a16.txt": ("one\ntwo\n", "utf-16-le", "utf-16"), "j16.txt": ("日本\n語\n", "utf-16-le", "utf-16"),
             "a32.txt": ("one\ntwo\n", "utf-32-le", "utf-32")}
    for name, (text, codec, encoding) in files.items():
        (tmp_path / name).write_bytes(text.encode(codec))
        lines = server.cap.filesystem("read", name, encoding=encoding, line_start=2, line_end=2)
        assert lines["content"] == "2\t" + text.split("\n")[1], name


def test_write_reads_the_old_file_in_its_own_encoding(tmp_path):
    server = make(tmp_path)
    (tmp_path / "w.txt").write_bytes(codecs.BOM_UTF16_LE + "one\r\ntwo\r\n".encode("utf-16-le"))
    out = server.cap.filesystem("write", "w.txt", "one\nTWO\n")
    assert out["eol"] == "CRLF" and "-two" in out["diff"]
    assert (tmp_path / "w.txt").read_bytes() == codecs.BOM_UTF8 + b"one\r\nTWO\r\n"
    (tmp_path / "u8.txt").write_bytes(b"one\r\ntwo\r\n")
    out = server.cap.filesystem("write", "u8.txt", "one\nTWO\n", encoding="utf-16-le")
    assert out["eol"] == "CRLF" and "-two" in out["diff"]
    assert (tmp_path / "u8.txt").read_bytes() == "one\r\nTWO\r\n".encode("utf-16-le")


def test_project_instructions_cut_keeps_bad_bytes_visible(tmp_path):
    server = make(tmp_path, max_project_instruction_bytes=7)
    (tmp_path / "AGENTS.md").write_bytes(b"x\xffyz\xc3\xa9\xc3\xa9")
    [entry] = server.cap._project_instructions(None, tmp_path)
    assert entry["content"] == "x\ufffdyz" and entry["truncated"]


def test_project_instructions_hide_a_bom(tmp_path):
    server = make(tmp_path)
    (tmp_path / "AGENTS.md").write_bytes(b"\xef\xbb\xbfrules\n")
    [entry] = server.cap._project_instructions(None, tmp_path)
    assert entry["content"] == "rules\n", entry


def test_spill_dir_paths_and_failures(tmp_path, monkeypatch):
    import tempfile
    # Default spill folders go under %TEMP%; keep them in tmp_path.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setenv("LF_SPILL_TEST", str(tmp_path))
    expanded = make(tmp_path, spill_dir=os.path.join("$LF_SPILL_TEST", "s"))
    assert expanded.cap.spill_dir == (tmp_path / "s").resolve()
    relative = make(tmp_path, spill_dir="rel")
    assert relative.cap.spill_dir == (tmp_path / "rel").resolve()
    # Each config gets its own default folder.
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first, second = make(tmp_path / "a", spill_dir=None), make(tmp_path / "b", spill_dir=None)
    assert first.cap.spill_dir != second.cap.spill_dir
    assert first.cap.spill_dir.parent == (tmp_path / "tmp" / "localforge-results").resolve()
    # An unusable folder turns saving off instead of failing startup.
    (tmp_path / "file").write_text("x")
    broken = make(tmp_path, spill_dir=str(tmp_path / "file"), max_inline_output_bytes=1000, max_reply_chars=0)
    assert broken.cap.spill_dir is None
    big = broken.cap.execute([sys.executable, "-c", "print('a' * 3000)"])
    assert big["stdout_truncated"] and "stdout_path" not in big
    fitted, _ = broken._fit_result("filesystem", {"x": "y" * 300000}, json.dumps({"x": "y" * 300000}))
    assert fitted["result_path"] is None and "failed" in fitted["hint"]


def test_edit_miss_shows_closest_lines(tmp_path):
    server = make(tmp_path)
    (tmp_path / "app.py").write_text("import os\n\ndef total(items):\n    return  sum(items)\n\ndef other():\n    pass\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "app.py", old_text="def total(items):\n    return sum( items )",
                              new_text="def total(xs):\n    return sum(xs)")
    message = exc.value.message
    assert exc.value.code == "content_mismatch" and "found 0" in message
    # Numbered like line-mode read, and only the matched span.
    assert "3\tdef total(items):\n4\t    return  sum(items)" in message
    assert "import os" not in message and "other" not in message
    # Fewer than half of old_text's lines agree: no hint.
    with pytest.raises(RuntimeFault) as weak:
        server.cap.filesystem("replace_text", "app.py", old_text="import os\nnothing here\nnor here", new_text="x")
    assert "\t" not in weak.value.message
    # Padding old_text with unmatched lines reveals nothing past the last match.
    (tmp_path / "v.txt").write_text("x = 1\ny = 2\nz = 3\nw = 4\n")
    with pytest.raises(RuntimeFault) as padded:
        server.cap.filesystem("replace_text", "v.txt", old_text="x = 1\ny = 2\nQQQ", new_text="x")
    assert "1\tx = 1\n2\ty = 2" in padded.value.message and "z = 3" not in padded.value.message
    # At most 12 lines, each cut to 200 characters; CRLF files hint from the LF view.
    rows = "".join(f"row {n}\r\n" for n in range(1, 21))
    (tmp_path / "rows.txt").write_bytes(("k" + "x" * 300 + "\r\n" + rows).encode())
    old = "k" + "x" * 300 + "\n" + rows.replace("\r\n", "\n").replace("row 5\n", "row five\n")
    with pytest.raises(RuntimeFault) as wide:
        server.cap.filesystem("replace_text", "rows.txt", old_text=old, new_text="x")
    shown = [line for line in wide.value.message.split("\n") if "\t" in line]
    assert len(shown) == 12 and shown[0].startswith("1\tk") and shown[-1] == "12\trow 11"
    assert len(shown[0]) < 230 and "\r" not in wide.value.message


def test_edit_miss_says_when_already_applied(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.py").write_text("value = compute_total(alpha, beta)\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "a.py", old_text="value = compute(alpha)",
                              new_text="value = compute_total(alpha, beta)")
    assert "already" in exc.value.message
    # Short new_text is too common to mean anything.
    with pytest.raises(RuntimeFault) as short:
        server.cap.filesystem("replace_text", "a.py", old_text="nope", new_text="alpha")
    assert "already" not in short.value.message


def test_edit_miss_hints_multi_edit_and_repeated_matches(tmp_path):
    server = make(tmp_path)
    (tmp_path / "m.txt").write_text("one\ntwo\nthree\n")
    # The hint for a failing edit reflects the earlier edits.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "m.txt", edits=[
            {"old_text": "one", "new_text": "uno"},
            {"old_text": "uno\n two \nfour", "new_text": "x"},
        ])
    assert "edits[1]" in exc.value.message and "1\tuno\n2\ttwo" in exc.value.message
    assert (tmp_path / "m.txt").read_text() == "one\ntwo\nthree\n"
    # Too many matches for the expected one: say where they are.
    (tmp_path / "r.txt").write_text("x\ny\nx\nz\nx\n")
    with pytest.raises(RuntimeFault) as many:
        server.cap.filesystem("replace_text", "r.txt", old_text="x", new_text="X")
    assert "found 3" in many.value.message and "lines 1, 3, 5" in many.value.message
    (tmp_path / "s.txt").write_text("x\n" * 15)
    with pytest.raises(RuntimeFault) as capped:
        server.cap.filesystem("multi_edit", "s.txt", edits=[{"old_text": "x", "new_text": "X"}])
    assert "lines 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, ..." in capped.value.message


def test_missing_path_suggests_similar_names(tmp_path):
    server = make(tmp_path, denied_paths=[str(tmp_path / "src" / "secret.py")])
    (tmp_path / "src").mkdir()
    for name in ("config.py", "Config.json", "settings.py", "app.py", "secret.py", "zz.txt"):
        (tmp_path / "src" / name).write_text("x")
    with pytest.raises(RuntimeFault) as typo:
        server.cap.filesystem("read", "src/confg.py")
    assert typo.value.code == "path_not_found"
    shown = typo.value.message.split("Did you mean one of these?\n")[1].split("\n")
    assert shown == [os.path.join("src", "config.py"), os.path.join("src", "Config.json")]
    # Same stem with another extension; every action that needs the path.
    calls = {"read": {}, "stat": {}, "list": {}, "delete": {}, "move": {"destination": "m.py"},
             "copy": {"destination": "c.py"}, "replace_text": {"old_text": "a", "new_text": "b"},
             "multi_edit": {"edits": [{"old_text": "a", "new_text": "b"}]}}
    for action, extra in calls.items():
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem(action, "src/app.js", **extra)
        assert exc.value.code == "path_not_found" and os.path.join("src", "app.py") in exc.value.message, action
    # Denied paths are never suggested.
    with pytest.raises(RuntimeFault) as denied:
        server.cap.filesystem("read", "src/secrt.py")
    assert "secret.py" not in denied.value.message and "Did you mean" not in denied.value.message
    # A missing folder: name it, its nearest existing parent, and similar names there.
    with pytest.raises(RuntimeFault) as folder:
        server.cap.filesystem("read", "srcx/deep/a.py")
    message = folder.value.message
    root = tmp_path.resolve()
    assert str(root / "srcx") in message and f"nearest folder that does is {root}" in message
    assert str(root / "src") + "\n" in message + "\n"
    # Nothing outside the read roots is listed or named.
    with pytest.raises(RuntimeFault) as outside:
        server.cap.filesystem("read", str(tmp_path.parent / "nope-lf" / "x.txt"))
    assert outside.value.code == "path_not_found" and "nearest" not in outside.value.message
    assert "Did you mean" not in outside.value.message


def _exec_entries(server):
    return [p["process_id"] for p in server.processes.list() if p["process_id"].startswith("exec-")]


def _python_child_timeout(server):
    """A timeout in seconds a Python child can be trusted to print its first line within, even on a loaded PC:
    3 times the slower of two bare starts right now, plus 1, at least 3."""
    slowest = 0
    for _ in range(2):
        started = time.monotonic()
        assert server.call("execute", {"command": [sys.executable, "-c", "pass"]})["success"]
        slowest = max(slowest, time.monotonic() - started)
    return max(3, int(3 * slowest) + 1)


def test_execute_moves_to_background_on_timeout(tmp_path):
    server = make(tmp_path)
    # A loaded PC can take seconds to start a Python child, so the timeout comes from what a start costs now
    # (at least 3 s), and 'later' comes 2 s past it.
    timeout = _python_child_timeout(server)
    code = (f"import time\nprint('started', flush=True)\ntime.sleep({timeout + 2})\n"
            "print('later', flush=True)\ntime.sleep(30)")
    out = server.cap.execute([sys.executable, "-c", code], timeout=timeout)
    pid = out.get("process_id")
    try:
        assert out["success"] is False and out["error_type"] == "backgrounded" and out["exit_code"] is None
        assert "started" in out["stdout"] and "later" not in out["stdout"]
        assert pid and pid in out["hint"] and "process" in out["hint"]
        assert server.processes.status(pid)["state"] == "running"
        # Output keeps flowing; next_after skips what the result already showed.
        page = server.processes.read(pid, after=out["next_after"], wait_ms=1000 * (timeout + 10))
        assert "later" in page["stdout"] and "started" not in page["stdout"]
    finally:
        if pid:
            server.processes.stop(pid, True)


def test_execute_kill_on_timeout_and_cleanup(tmp_path):
    server = make(tmp_path)
    sleeper = [sys.executable, "-c", "import time; print('x', flush=True); time.sleep(30)"]
    killed = server.cap.execute(sleeper, timeout=0.5, kill_on_timeout=True)
    assert killed["error_type"] == "timeout" and "process_id" not in killed
    assert _exec_entries(server) == []
    # A command that ends in time leaves no process entry behind.
    ok = server.cap.execute([sys.executable, "-c", "print('ok')"])
    assert ok["success"] and "process_id" not in ok and _exec_entries(server) == []
    # No timeout given: the foreground wait is execute_background_after_seconds.
    short = make(tmp_path, execute_background_after_seconds=1)
    started = time.monotonic()
    out = short.cap.execute(sleeper)
    try:
        assert out["error_type"] == "backgrounded" and time.monotonic() - started < 10
    finally:
        short.processes.stop(out["process_id"], True)


def test_execute_kills_on_timeout_when_process_limit_is_reached(tmp_path):
    server = make(tmp_path, max_processes=1, process_ttl_seconds=1000)
    hog = server.processes.start([sys.executable, "-c", "import time; time.sleep(30)"])["process_id"]
    try:
        out = server.cap.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
        assert out["error_type"] == "timeout" and "max_processes" in out["hint"]
        assert _exec_entries(server) == []
    finally:
        server.processes.stop(hog, True)


def test_execute_waits_at_most_one_call_then_goes_on_in_the_background(tmp_path, monkeypatch):
    # Quick ends a tool call at 300 s: whatever its timeout, one execute waits at most MAX_WAIT_MS, as process wait.
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    server = make(tmp_path)
    started = time.monotonic()
    out = server.cap.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=20)
    pid = out.get("process_id")
    try:
        assert out["error_type"] == "backgrounded" and pid and time.monotonic() - started < 10, out
        assert "Quick ends a tool call at 300 s" in out["hint"] and "20 s timeout" in out["hint"], out
        assert server.processes.status(pid)["state"] == "running"
    finally:
        if pid:
            server.processes.stop(pid, True)


def test_kill_on_timeout_past_one_call_is_stopped_at_its_timeout_in_the_background(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    server = make(tmp_path)
    started = time.monotonic()
    out = server.cap.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=8, kill_on_timeout=True)
    pid = out.get("process_id")
    try:
        assert out["error_type"] == "backgrounded" and pid and time.monotonic() - started < 8, out
        assert "stopped at its 8 s timeout" in out["hint"], out
        done = server.processes.wait(pid, wait_ms=30000)
        assert done["state"] == "exited" and done["ended"] == "timeout", done
        assert 8 <= time.monotonic() - started < 30
        assert server.processes.status(pid)["ended"] == "timeout"
    finally:
        if pid:
            server.processes.stop(pid, True)
    # One that ends before its timeout is left alone.
    out = server.cap.execute([sys.executable, "-c", "import time; time.sleep(2)"], timeout=60, kill_on_timeout=True)
    assert out["error_type"] == "backgrounded", out
    done = server.processes.wait(out["process_id"], wait_ms=30000)
    assert done["state"] == "exited" and done["exit_code"] == 0 and "ended" not in done, done


def test_kill_on_timeout_past_one_call_and_an_idle_timeout_whichever_comes_first(tmp_path, monkeypatch):
    server = make(tmp_path)
    idle = _python_child_timeout(server)
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    # Its idle watcher already runs; the timeout stops a command that keeps printing.
    chatty = "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.2)"
    out = server.cap.execute([sys.executable, "-c", chatty], timeout=4, kill_on_timeout=True, idle_timeout=60)
    assert out["error_type"] == "backgrounded", out
    done = server.processes.wait(out["process_id"], wait_ms=30000)
    assert done["state"] == "exited" and done["ended"] == "timeout", done
    # A shorter idle timeout stops a silent one first.
    out = server.cap.execute([sys.executable, "-c", SILENT], timeout=60, kill_on_timeout=True, idle_timeout=idle)
    assert out["error_type"] == "backgrounded", out
    done = server.processes.wait(out["process_id"], wait_ms=30000)
    assert done["state"] == "exited" and done["ended"] == "idle_timeout", done


def test_kill_on_timeout_past_one_call_stops_what_holds_its_output_at_its_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    server = make(tmp_path)
    started = time.monotonic()
    out = server.cap.execute(_GRANDCHILD, timeout=4, kill_on_timeout=True)
    pid = out.get("process_id")
    try:
        assert out["error_type"] == "backgrounded" and pid, out
        # What it started prints for 30 s unless the timeout stops it.
        assert _pipes_close(server.processes._get(pid), 20) and time.monotonic() - started < 20
        assert server.processes.status(pid)["ended"] == "timeout"
    finally:
        if pid:
            server.processes.stop(pid, True)


def test_past_one_call_a_command_is_stopped_when_max_processes_is_reached(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    server = make(tmp_path, max_processes=1, process_ttl_seconds=1000)
    hog = server.processes.start([sys.executable, "-c", "import time; time.sleep(30)"])["process_id"]
    try:
        for kill in (False, True):
            started = time.monotonic()
            out = server.cap.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=20,
                                     kill_on_timeout=kill)
            assert out["error_type"] == "timeout" and time.monotonic() - started < 10, out
            assert "max_processes" in out["hint"] and "Quick ends a tool call at 300 s" in out["hint"], out
            assert _exec_entries(server) == []
    finally:
        server.processes.stop(hog, True)


def test_git_waits_at_most_one_call_too(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    server = make(tmp_path)
    for argv in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        assert server.cap.git("run", argv)["success"]
    # A hook that takes 3 s makes the commit slow.
    (tmp_path / ".git" / "hooks" / "pre-commit").write_bytes(b"#!/bin/sh\nsleep 3\n")
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    out = server.cap.git("run", ["commit", "-q", "--allow-empty", "-m", "slow"])
    pid = out.get("process_id")
    try:
        assert out["error_type"] == "backgrounded" and pid, out
        done = server.processes.wait(pid, wait_ms=30000)
        assert done["state"] == "exited" and done["exit_code"] == 0 and "ended" not in done, done
    finally:
        if pid:
            server.processes.stop(pid, True)


def test_kill_on_timeout_keeps_its_timeout_across_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    server = make(tmp_path)
    out = server.cap.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=4, kill_on_timeout=True)
    pid = out.get("process_id")
    try:
        assert out["error_type"] == "backgrounded" and pid, out
        restarted = time.monotonic()
        server.processes.restart(pid)
        done = server.processes.wait(pid, wait_ms=30000)
        assert done["state"] == "exited" and done["ended"] == "timeout", done
        assert 4 <= time.monotonic() - restarted < 25
    finally:
        if pid:
            server.processes.stop(pid, True)


def test_past_one_call_an_exited_command_whose_output_is_held_is_stopped_at_max_processes(tmp_path, monkeypatch):
    # The command exits after about 1 s and what it started holds its output; one call waits 5 s here.
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 5000)
    server = make(tmp_path, max_processes=1, process_ttl_seconds=1000)
    hog = server.processes.start([sys.executable, "-c", "import time; time.sleep(60)"])["process_id"]
    try:
        for kill in (False, True):
            out = server.cap.execute(_GRANDCHILD, timeout=20, kill_on_timeout=kill)
            assert out["error_type"] == "timeout" and out["exit_code"] == 0, out
            assert "exited" in out["hint"] and "max_processes" in out["hint"], out
            assert "Quick ends a tool call at 300 s" in out["hint"] and _exec_entries(server) == [], out
    finally:
        server.processes.stop(hog, True)


def test_edit_checks_stay_in_the_foreground_past_one_call(tmp_path, monkeypatch):
    # A check never outlives its timeout or the call: past one call's wait it is stopped, not moved to the background.
    monkeypatch.setattr("agent_runtime.capabilities.MAX_WAIT_MS", 500)
    slow = [sys.executable, "-c", "import time; time.sleep(30)", "{path}"]
    server = make(tmp_path, edit_checks={"*.chk": slow}, edit_check_timeout_seconds=20)
    started = time.monotonic()
    check = server.cap.filesystem("write", "a.chk", "x")["check"]
    assert check["ok"] is False and check["error_type"] == "timeout" and time.monotonic() - started < 10, check
    assert _exec_entries(server) == []


def _direct(server, name, arguments):
    """A direct tools/call, as Quick sends one, with its reply parsed."""
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}})
    return json.loads(reply["result"]["content"][0]["text"])


@pytest.mark.parametrize("kill", [False, True])
def test_the_calls_of_a_sequential_batch_share_one_calls_time(tmp_path, monkeypatch, kill):
    # Quick ends a tool call at 300 s: a command a later call of the batch starts waits only for what is left of the
    # batch's time, then goes on in the background (with kill_on_timeout until its own timeout).
    monkeypatch.setattr("agent_runtime.server.CALL_SECONDS", 3)
    server = make(tmp_path)
    holder = server.processes.start([sys.executable, "-c", "import time; time.sleep(60)"])["process_id"]
    pid = None
    try:
        started = time.monotonic()
        out = _direct(server, "batch", {"sequential": True, "calls": [
            {"tool": "process", "arguments": {"action": "wait", "process_id": holder, "wait_ms": 1500}},
            {"tool": "execute", "arguments": {"command": [sys.executable, "-c", "import time; time.sleep(60)"],
                                              "timeout": 20, "kill_on_timeout": kill}},
            {"tool": "todo", "arguments": {"action": "get"}}]})
        elapsed = time.monotonic() - started
        waited, ran = out["results"][0]["result"], out["results"][1]["result"]
        pid = ran.get("process_id")
        assert waited["reason"] == "timeout", waited
        assert ran["error_type"] == "backgrounded" and pid and "Its batch had only" in ran["hint"], ran
        assert ("stopped at its 20 s timeout" in ran["hint"]) is kill, ran["hint"]
        assert out["stopped_at"] == 1 and out["results"][2]["skipped"], out
        assert elapsed < 3 + 2.5, elapsed
    finally:
        for process_id in (holder, pid):
            if process_id:
                server.processes.stop(process_id, True)


def test_a_direct_calls_time_ends_with_it(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.server.CALL_SECONDS", 1)
    server = make(tmp_path)
    _direct(server, "todo", {"action": "get"})
    # The same thread, outside any tools/call: nothing of that call's time is left to cut this one short.
    out = server.call("execute", {"command": [sys.executable, "-c", "import time; time.sleep(2)"]})
    assert out["success"], out


def test_a_wait_in_a_sequential_batch_ends_when_its_call_has_no_time_left(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.server.CALL_SECONDS", 3)
    server = make(tmp_path)
    holder = server.processes.start([sys.executable, "-c", "import time; time.sleep(60)"])["process_id"]
    try:
        started = time.monotonic()
        out = _direct(server, "batch", {"sequential": True, "calls": [
            {"tool": "process", "arguments": {"action": "wait", "process_id": holder, "wait_ms": 1500}},
            {"tool": "process", "arguments": {"action": "wait", "process_id": holder, "wait_ms": 20000}},
            {"tool": "process", "arguments": {"action": "read", "process_id": holder, "wait_ms": 20000}}]})
        assert [entry["result"].get("reason") for entry in out["results"]] == ["timeout", "timeout", None], out
        assert time.monotonic() - started < 3 + 1.5
        # Only the waits the batch's time cut short say so.
        notes = [entry["result"].get("note", "") for entry in out["results"]]
        assert notes[0] == "" and all("all its batch had left" in note for note in notes[1:]), notes
    finally:
        server.processes.stop(holder, True)


def test_a_cut_read_keeps_the_note_its_process_has(tmp_path, monkeypatch):
    # status() notes a harmless exit (rg finding nothing, say): the batch's note goes after it, not over it.
    monkeypatch.setattr("agent_runtime.server.CALL_SECONDS", 2)
    monkeypatch.setattr("agent_runtime.processes.harmless_exit", lambda *args: "exit 1 means no match.")
    server = make(tmp_path)
    done = server.processes.start([sys.executable, "-c", "raise SystemExit(1)"])["process_id"]
    assert server.processes.wait(done, wait_ms=20000)["reason"] == "exited"
    out = _direct(server, "batch", {"sequential": True, "calls": [
        {"tool": "process", "arguments": {"action": "read", "process_id": done, "wait_ms": 20000}},
        {"tool": "process", "arguments": {"action": "read", "process_id": done, "wait_ms": 20000, "max_lines": 5}}]})
    notes = [entry["result"].get("note", "") for entry in out["results"]]
    assert all(note.startswith("exit 1 means no match. waited ") for note in notes), notes
    # A wait that times out has a running process, so no note of its own but in a race with its exit: say it has one.
    holder = server.processes.start([sys.executable, "-c", "import time; time.sleep(60)"])["process_id"]
    real = server.processes.status
    monkeypatch.setattr(server.processes, "status", lambda process_id: {**real(process_id), "note": "kept."})
    try:
        out = _direct(server, "batch", {"sequential": True, "calls": [
            {"tool": "process", "arguments": {"action": "wait", "process_id": holder, "wait_ms": 20000}}]})
        waited = out["results"][0]["result"]
        assert waited["reason"] == "timeout" and waited["note"].startswith("kept. waited "), waited
    finally:
        server.processes.stop(holder, True)


def test_an_edit_check_is_stopped_when_its_call_has_no_time_left(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.server.CALL_SECONDS", 5)
    slow = [sys.executable, "-c", "import time; time.sleep(30)", "{path}"]
    server = make(tmp_path, edit_checks={"*.chk": slow}, edit_check_timeout_seconds=20)
    started = time.monotonic()
    check = _direct(server, "filesystem", {"action": "write", "path": "a.chk", "content": "x"})["check"]
    assert check["ok"] is False and check.get("error_type") == "timeout", check
    assert "the time its call had left" in check.get("note", ""), check
    assert time.monotonic() - started < 5 + 3
    assert _exec_entries(server) == []


@pytest.mark.parametrize("in_batch", [False, True])
def test_the_edit_checks_of_one_patch_share_its_calls_time(tmp_path, monkeypatch, in_batch):
    # Five checks of 3 s each would take 15 s and more; they share the call's 5 s.
    monkeypatch.setattr("agent_runtime.server.CALL_SECONDS", 5)
    slow = [sys.executable, "-c", "import time; time.sleep(30)", "{path}"]
    server = make(tmp_path, edit_checks={"*.chk": slow}, edit_check_timeout_seconds=3)
    patch = "".join(f"--- /dev/null\n+++ b/{name}.chk\n@@ -0,0 +1 @@\n+x\n" for name in "abcde")
    arguments = {"action": "apply_patch", "path": ".", "patch": patch}
    started = time.monotonic()
    if in_batch:
        # A parallel batch's calls run on pool threads: they share its call's time all the same.
        out = _direct(server, "batch", {"calls": [{"tool": "filesystem", "arguments": arguments}]})
        out = out["results"][0]["result"]
    else:
        out = _direct(server, "filesystem", arguments)
    elapsed = time.monotonic() - started
    checks = [entry["check"] for entry in out["files"]]
    assert checks[0].get("error_type") == "timeout", checks
    assert checks[-1]["ok"] is False and checks[-1]["error"].startswith("not run"), checks
    assert elapsed < 5 + 4, elapsed
    assert _exec_entries(server) == []


def test_edit_checks_stay_bounded(tmp_path):
    slow = [sys.executable, "-c", "import time; time.sleep(30)", "{path}"]
    server = make(tmp_path, edit_checks={"*.chk": slow}, edit_check_timeout_seconds=1)
    check = server.cap.filesystem("write", "a.chk", "x")["check"]
    assert check["ok"] is False and check["error_type"] == "timeout"
    assert _exec_entries(server) == []


def test_edit_checks_keep_their_raw_exit_codes(tmp_path):
    # The check is the user's own command: exit 1 fails it, even findstr's with empty stderr.
    server = make(tmp_path, edit_checks={"*.chk": ["findstr" if os.name == "nt" else "grep", "needle", "{path}"]})
    check = server.cap.filesystem("write", "a.chk", "hay\n")["check"]
    assert check["ok"] is False and check["exit_code"] == 1 and check["error_type"] == "process_exit", check
    assert server.cap.filesystem("write", "a.chk", "needle\n")["check"] == {"ok": True}


def test_agents_cannot_ask_execute_for_raw_exit_codes(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hay\n")
    # raw_exit is the edit checks' own switch, not an argument of the tool.
    with pytest.raises(RuntimeFault, match="Unknown argument 'raw_exit'") as refused:
        server.call("execute", {"command": [GREP, "needle", "a.txt"], "raw_exit": True})
    assert refused.value.code == "invalid_arguments"
    assert server.call("execute", {"command": [GREP, "needle", "a.txt"]})["success"] is True


def test_git_and_edit_checks_skip_the_idle_timeout_default(tmp_path):
    # Silent past the 1 s default, neither is stopped: the default is for commands the agent runs.
    nap = [sys.executable, "-c", "import time; time.sleep(1.5)", "{path}"]
    server = make(tmp_path, idle_timeout_seconds=1, edit_checks={"*.chk": nap})
    assert server.cap.filesystem("write", "a.chk", "x")["check"] == {"ok": True}
    out = server.cap.git("run", ["-c", "alias.nap=!sleep 1.5", "nap"])
    assert out["success"] and out["error_type"] is None and out["duration_ms"] >= 1400, out


def test_execute_marks_output_past_the_process_buffer(tmp_path):
    server = make(tmp_path, process_buffer_bytes=5000)
    out = server.cap.execute([sys.executable, "-c", "import sys\nfor n in range(100): print(str(n) * 100, flush=True)"])
    assert out["success"] and out["stdout_truncated"]
    assert out["stdout"].startswith("...[earlier output dropped") and out["stdout"].rstrip().endswith("99" * 100)


def test_execute_marks_dropped_output_per_stream(tmp_path):
    server = make(tmp_path, process_buffer_bytes=5000)
    code = "import sys\nfor n in range(100): print(str(n) * 100, file=sys.stderr, flush=True)\nprint('done', flush=True)"
    out = server.cap.execute([sys.executable, "-c", code])
    assert out["stderr_truncated"] and out["stderr"].startswith("...[earlier output dropped"), out
    assert not out["stdout_truncated"] and out["stdout"].strip() == "done", out


def test_execute_drops_its_entry_when_the_forced_stop_times_out(tmp_path, monkeypatch):
    server = make(tmp_path)

    def stuck(process_id, force=False):
        raise subprocess.TimeoutExpired("stop", 10)

    monkeypatch.setattr(server.processes, "stop", stuck)
    out = server.cap.execute([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.5, kill_on_timeout=True)
    assert out["error_type"] == "timeout" and _exec_entries(server) == [], out


def test_execute_without_input_gives_an_empty_stdin(tmp_path):
    if shutil.which("rg") is None:
        pytest.skip("ripgrep unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("needle\n")
    # With a closed stdin pipe, rg searched that (empty) pipe instead of the cwd.
    out = server.cap.execute(["rg", "-c", "needle"])
    assert out["success"] and "a.txt" in out["stdout"], out
    # A process started without a stdin pipe says its stdin is closed.
    item = server.processes.spawn([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL)
    try:
        with pytest.raises(RuntimeFault) as exc:
            server.processes.write(item.id, "x")
        assert exc.value.code == "stdin_closed"
    finally:
        server.processes.stop(item.id, True)


# The command exits soon; what it starts keeps its output pipes and
# prints every second. The first ping gives cmd time to be put in its
# job before it starts anything. Not Python: a Store Python's children
# are started outside the caller's job.
_GRANDCHILD = ("ping -n 2 127.0.0.1 >nul & echo parent & start /b ping -n 30 127.0.0.1" if os.name == "nt"
               else "echo parent; (while :; do echo tick; sleep 1; done) &")


def _pipes_close(item, seconds=10):
    # The pipes close once whatever held them is gone.
    for pump in item.pumps:
        pump.join(seconds)
    return not any(pump.is_alive() for pump in item.pumps)


def test_execute_backgrounds_a_grandchild_holding_the_pipes(tmp_path):
    server = make(tmp_path)
    started = time.monotonic()
    out = server.cap.execute(_GRANDCHILD, timeout=5)
    elapsed = time.monotonic() - started
    pid = out.get("process_id")
    try:
        assert out["error_type"] == "backgrounded" and out["exit_code"] == 0 and pid, out
        assert "parent" in out["stdout"] and pid in out["hint"]
        # One deadline for both pipes, not a second more per pipe.
        assert elapsed < 5.9, elapsed
        # Output keeps flowing, and process stop ends what holds the pipes.
        assert server.processes.read(pid, after=out["next_after"], wait_ms=5000)["stdout"]
        item = server.processes._get(pid)
    finally:
        if pid:
            server.processes.stop(pid, True)
    assert _pipes_close(item)


def test_process_wait_ends_soon_after_exit_while_output_is_held(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": _GRANDCHILD})["process_id"]
    try:
        started = time.monotonic()
        out = server.call("process", {"action": "wait", "process_id": pid, "wait_ms": 20000})
        elapsed = time.monotonic() - started
        assert out["reason"] == "exited" and out["state"] == "exited" and out["output_held"] is True, out
        assert elapsed < 10, elapsed
    finally:
        server.processes.stop(pid, True)


# Like _GRANDCHILD, but what it leaves running prints a line a few seconds
# after the command exits.
_LATE_READY = ("ping -n 2 127.0.0.1 >nul & echo parent & start /b cmd /c ping -n 5 127.0.0.1 ^>nul "
               "^& echo daemon ready ^& ping -n 30 127.0.0.1 ^>nul" if os.name == "nt"
               else "echo parent; (sleep 4; echo daemon ready; sleep 30) &")


def test_process_wait_for_a_pattern_outlasts_the_exit_grace_while_output_is_held(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": _LATE_READY})["process_id"]
    try:
        out = server.call("process", {"action": "wait", "process_id": pid, "pattern": "daemon ready", "wait_ms": 20000})
        assert out["reason"] == "matched" and out["state"] == "exited" and out["output_held"] is True, out
    finally:
        server.processes.stop(pid, True)


def test_execute_kills_a_grandchild_holding_the_pipes_on_kill_on_timeout(tmp_path, monkeypatch):
    server = make(tmp_path)
    dropped = []
    discard = server.processes.discard
    monkeypatch.setattr(server.processes, "discard", lambda item: (dropped.append(item), discard(item)))
    out = server.cap.execute(_GRANDCHILD, timeout=5, kill_on_timeout=True)
    assert out["error_type"] == "timeout" and "process_id" not in out and _exec_entries(server) == [], out
    assert "parent" in out["stdout"] and _pipes_close(dropped[0])
    # It exited 0, so say why the reply is still a timeout.
    assert "exited" in out.get("hint", ""), out
    # The command had already exited: only what it left running was stopped.
    assert "what it left running" in out["hint"] and "the command was stopped" not in out["hint"].lower(), out


def _fake_entry(code, pumps=(), job=None, started=None):
    import types
    started = time.time() if started is None else started
    # An exited one ended as it started.
    return types.SimpleNamespace(proc=types.SimpleNamespace(pid=4242, poll=lambda: code), pumps=list(pumps),
                                 job=job, started=started, done=None if code is None else started, ended=None,
                                 lock=threading.RLock())


def _held_pump():
    import threading
    hold = threading.Event()
    pump = threading.Thread(target=hold.wait, daemon=True)
    pump.start()
    return hold, pump


def test_posix_stop_never_signals_a_group_that_is_gone(tmp_path, monkeypatch):
    import types
    import agent_runtime.processes as procs
    server = make(tmp_path)
    calls = []
    hold, pump = _held_pump()
    try:
        # Only processes.py sees POSIX: the global os module is untouched.
        with monkeypatch.context() as m:
            m.setattr(procs, "os", types.SimpleNamespace(name="posix", killpg=lambda pid, sig: calls.append(pid)))
            # Exited and nothing holds its pipes: the group is gone, and
            # its id may already belong to an unrelated group.
            server.processes._terminate_tree(_fake_entry(0))
            gone = list(calls)
            server.processes._terminate_tree(_fake_entry(None))
            server.processes._terminate_tree(_fake_entry(0, [pump]))
        assert gone == [] and calls == [4242, 4242]
    finally:
        hold.set()


def test_stop_ends_the_job_after_the_process_exits_on_its_own(tmp_path):
    import types
    server = make(tmp_path)
    ended = []
    entry = _fake_entry(None, job=types.SimpleNamespace(terminate=lambda: ended.append(True)))
    entry.proc.wait = lambda timeout=None: 0
    entry.command, entry.cwd = ["x"], str(tmp_path)
    server.processes.items = {"p": entry}
    # A graceful stop: the leader exits by itself after the stop request,
    # so _terminate_tree saw it running and never ended the job.
    server.processes._terminate_tree = lambda item, force=False: None
    server.processes.stop("p")
    assert ended == [True]


def test_active_counts_entries_whose_pipes_are_still_held(tmp_path):
    server = make(tmp_path, max_processes=5)
    hold, pump = _held_pump()
    try:
        server.processes.items = {"held": _fake_entry(0, [pump]), "done": _fake_entry(0),
                                  "running": _fake_entry(None)}
        # The held one can still be read and stopped, so it takes a slot.
        assert server.processes.active() == 2
    finally:
        hold.set()


@pytest.mark.skipif(os.name != "nt", reason="taskkill and job objects")
def test_stop_ends_the_job_when_the_process_exits_during_taskkill(tmp_path, monkeypatch):
    import types
    import agent_runtime.processes as procs
    server = make(tmp_path)
    state, ended = {"code": None}, []

    def taskkill(*args, **kwargs):
        state["code"] = 0  # exits while taskkill runs, so taskkill finds no PID
        return types.SimpleNamespace(returncode=128)

    entry = _fake_entry(None, job=types.SimpleNamespace(terminate=lambda: ended.append(True)))
    entry.proc.poll = lambda: state["code"]
    monkeypatch.setattr(procs.subprocess, "run", taskkill)
    server.processes._terminate_tree(entry, True)
    assert ended == [True]


def test_gc_keeps_an_exited_entry_whose_pipes_are_still_held(tmp_path):
    server = make(tmp_path, max_processes=1, process_ttl_seconds=1)
    hold, pump = _held_pump()
    old = time.time() - 100
    try:
        server.processes.items = {"held": _fake_entry(0, [pump], started=old), "done": _fake_entry(0, started=old),
                                  "recent1": _fake_entry(0), "recent2": _fake_entry(0)}
        server.processes._gc()
        # Past the TTL and over max_processes, but still stoppable: kept.
        assert set(server.processes.items) == {"held"}
    finally:
        hold.set()


@pytest.mark.parametrize("engine", ["ripgrep", "python"])
def test_search_groups_matches_by_file(tmp_path, request, engine):
    if engine == "ripgrep" and not find_rg():
        pytest.skip("ripgrep unavailable")
    if engine == "python":
        request.getfixturevalue("no_rg")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit one\nmiss\nhit two\n")
    (tmp_path / "b.txt").write_text("hit three\n")
    out = server.cap.search("hit", context_lines=1)
    assert out["engine"] == engine and out["match_count"] == 3 and out["truncated"] is False
    # The path once per file, not once per match.
    by_path = {r["path"]: r["matches"] for r in out["results"]}
    assert set(by_path) == {"a.txt", "b.txt"} and len(out["results"]) == 2
    assert [(m["line"], m["text"]) for m in by_path["a.txt"]] == [(1, "hit one"), (3, "hit two")]
    assert by_path["a.txt"][1]["before"] == ["2\tmiss"] and "path" not in by_path["a.txt"][0]
    # max_results still counts matches.
    capped = server.cap.search("hit", max_results=2)
    assert capped["match_count"] == 2 and capped["truncated"] is True
    assert sum(len(r["matches"]) for r in capped["results"]) == 2
    multi = server.cap.multi_search([{"query": "three"}])
    assert multi["results"][0]["results"] == [{"path": "b.txt", "matches": [{"line": 1, "text": "hit three"}]}]
    assert multi["results"][0]["match_count"] == 1
    # files_only keeps its shape.
    assert {"path": "b.txt"} in server.cap.search(files_only=True)["results"]


def test_edit_falls_back_to_typography_and_trailing_whitespace(tmp_path):
    server = make(tmp_path)
    (tmp_path / "t.py").write_text("msg = \u201chello\u201d \u2013 world\u00a0x\nkeep\n", encoding="utf-8")
    out = server.cap.filesystem("replace_text", "t.py", old_text='msg = "hello" - world x', new_text='msg = "bye"')
    assert out["match"] == "typography" and out["replacements"] == 1
    assert (tmp_path / "t.py").read_text(encoding="utf-8") == 'msg = "bye"\nkeep\n'
    (tmp_path / "w.py").write_text("def f():   \n    return \u2018a\u2019  \n\nother\n", encoding="utf-8")
    out = server.cap.filesystem("replace_text", "w.py", old_text="def f():\n    return 'a'\n",
                                new_text="def g():\n    return 'b'\n")
    assert out["match"] == "trailing_whitespace"
    assert (tmp_path / "w.py").read_text(encoding="utf-8") == "def g():\n    return 'b'\n\nother\n"
    # Exact matches win and say nothing extra.
    (tmp_path / "e.py").write_text('a = "x"\na = \u201cx\u201d\n', encoding="utf-8")
    out = server.cap.filesystem("replace_text", "e.py", old_text='a = "x"', new_text='a = "y"')
    assert "match" not in out
    assert (tmp_path / "e.py").read_text(encoding="utf-8") == 'a = "y"\na = \u201cx\u201d\n'
    # expected_occurrences applies to the fallback too.
    (tmp_path / "two.py").write_text("q(\u201cz\u201d)\nq(\u201cz\u201d)\n", encoding="utf-8")
    out = server.cap.filesystem("replace_text", "two.py", old_text='q("z")', new_text="q(1)", expected_occurrences=2)
    assert out["match"] == "typography" and (tmp_path / "two.py").read_text(encoding="utf-8") == "q(1)\nq(1)\n"


def test_edit_fallback_keeps_crlf_bytes(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "c.txt"
    path.write_bytes("a = \u201cx\u201d\r\nkeep  \r\nb = 1   \r\nc\r\n".encode("utf-8"))
    server.cap.filesystem("replace_text", "c.txt", old_text='a = "x"', new_text='a = "y"')
    assert path.read_bytes() == 'a = "y"\r\nkeep  \r\nb = 1   \r\nc\r\n'.encode("utf-8")
    out = server.cap.filesystem("multi_edit", "c.txt", edits=[
        {"old_text": 'a = "y"', "new_text": 'a = "z"'},
        {"old_text": "b = 1\nc\n", "new_text": "b = 2\nc\n"}])
    assert "match" not in out["edits"][0] and out["edits"][1]["match"] == "trailing_whitespace"
    assert path.read_bytes() == b'a = "z"\r\nkeep  \r\nb = 2\r\nc\r\n'
    # An edit over a minority-ending line leaves the other lines' endings alone.
    path.write_bytes(b"keep\nX\r\nb\nc\r\nd\r\n")
    server.cap.filesystem("replace_text", "c.txt", old_text="b\nc", new_text="B\nC")
    assert path.read_bytes() == b"keep\nX\r\nB\r\nC\r\nd\r\n"


def test_edit_fallback_refuses_ambiguous_or_line_ending_edits(tmp_path):
    server = make(tmp_path)
    ambiguous = "x = \u201ca\u201d\ny = 1\nx = \u201ca\u201d\n"
    (tmp_path / "a.py").write_text(ambiguous, encoding="utf-8")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "a.py", old_text='x = "a"', new_text='x = "b"')
    # The fallback counts and where they start, not just "found 0".
    message = exc.value.message
    assert exc.value.code == "content_mismatch" and "found 0 exact, 2 ignoring typography, 2 ignoring" in message
    assert "Matches ignoring typography start on lines 1, 3." in message, message
    (tmp_path / "b.py").write_text("foo  \nfoo \n")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("multi_edit", "b.py", edits=[{"old_text": "foo\n", "new_text": "bar\n"}])
    # Overlapping fallback matches are ambiguous too.
    (tmp_path / "o.txt").write_text("\u2013\u2013\u2013\n", encoding="utf-8")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("replace_text", "o.txt", old_text="--", new_text="+")
    # A lone CR in the edit asks for exact bytes: no fallback.
    (tmp_path / "r.txt").write_text("a  \nb\n")
    with pytest.raises(RuntimeFault):
        server.cap.filesystem("replace_text", "r.txt", old_text="a\r", new_text="a")
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == ambiguous
    assert (tmp_path / "b.py").read_text() == "foo  \nfoo \n" and (tmp_path / "r.txt").read_text() == "a  \nb\n"
    assert (tmp_path / "o.txt").read_text(encoding="utf-8") == "\u2013\u2013\u2013\n"


def test_edit_miss_hint_ignores_typography(tmp_path):
    server = make(tmp_path)
    (tmp_path / "h.py").write_text("say(\u201chi\u201d)\nnext\n", encoding="utf-8")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "h.py", old_text='say("hi")\nnope', new_text="x")
    assert "1\tsay(\u201chi\u201d)" in exc.value.message


def test_edit_fallback_tries_the_next_tier_after_a_wrong_count(tmp_path):
    server = make(tmp_path)
    # Ignoring typography finds both lines; whole lines ignoring trailing
    # whitespace find one, so that tier applies.
    (tmp_path / "n.py").write_text("x = \u201ca\u201d  \nx = \u201ca\u201d!\n", encoding="utf-8")
    out = server.cap.filesystem("replace_text", "n.py", old_text='x = "a"', new_text='x = "b"')
    assert out["match"] == "trailing_whitespace"
    assert (tmp_path / "n.py").read_text(encoding="utf-8") == 'x = "b"\nx = \u201ca\u201d!\n'


def test_edit_accepts_old_text_copied_with_line_numbers(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    path.write_text("a\nb\nc\nd\n")
    out = server.cap.filesystem("replace_text", "n.txt", old_text="2\tb\n3\tc", new_text="2\tB\n3\tC")
    assert out["match"] == "line_numbers" and out["replacements"] == 1
    assert path.read_text() == "a\nB\nC\nd\n"
    # new_text without prefixes is used as given; a final line break counts.
    server.cap.filesystem("replace_text", "n.txt", old_text="3\tC\n", new_text="X\nY\n")
    assert path.read_text() == "a\nB\nX\nY\nd\n"
    # CRLF and BOM are kept.
    path.write_bytes("\ufeffone\r\ntwo\r\n".encode("utf-8"))
    out = server.cap.filesystem("multi_edit", "n.txt", edits=[{"old_text": "2\ttwo", "new_text": "2\tTWO"}])
    assert out["edits"][0]["match"] == "line_numbers" and path.read_bytes() == "\ufeffone\r\nTWO\r\n".encode("utf-8")
    # Numbers that do not match the file there, or do not run on, are a miss.
    path.write_text("a\nb\nc\n")
    for old in ("1\tb", "1\ta\n3\tc", "2\tb\n3\tx"):
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem("replace_text", "n.txt", old_text=old, new_text="z")
        assert exc.value.code == "content_mismatch" and "line-number prefixes" in exc.value.message, old
    # Not with replace_all.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "n.txt", old_text="2\tb", new_text="z", replace_all=True)
    assert exc.value.code == "content_mismatch"
    assert path.read_text() == "a\nb\nc\n"


def test_multi_edit_refuses_line_numbers_after_the_line_count_changed(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    path.write_text("a\n}\n}\nb\n}\n")
    # The numbers come from a read taken before the call: after an edit
    # adds lines, line 5 is the "}" read as line 3.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "n.txt", edits=[
            {"old_text": "a", "new_text": "a\nc\nd"}, {"old_text": "5\t}", "new_text": "5\t};"}])
    assert exc.value.code == "content_mismatch" and "edits[1]" in exc.value.message
    assert "line count" in exc.value.message
    assert path.read_text() == "a\n}\n}\nb\n}\n"
    # Numbered edits first, or after edits that keep the line count, apply.
    out = server.cap.filesystem("multi_edit", "n.txt", edits=[
        {"old_text": "5\t}", "new_text": "5\t};"}, {"old_text": "a", "new_text": "a\nc\nd"}])
    assert [entry.get("match") for entry in out["edits"]] == ["line_numbers", None]
    assert path.read_text() == "a\nc\nd\n}\n}\nb\n};\n"
    server.cap.filesystem("multi_edit", "n.txt", edits=[
        {"old_text": "a", "new_text": "A"}, {"old_text": "4\t}", "new_text": "4\t)"}])
    assert path.read_text() == "A\nc\nd\n)\n}\nb\n};\n"


def test_multi_edit_refuses_numbered_looking_old_text_after_a_line_shift(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    path.write_text("z\nfoo\n2\tfoo\n")
    # replace_text refuses it: line 2 is "foo" and line 3 is "2<TAB>foo".
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "n.txt", old_text="2\tfoo", new_text="2\tFOO")
    assert exc.value.code == "content_mismatch"
    # After an edit adds a line above, line 2 of the edited text is "y",
    # so a check against it used to let the exact match (line 3) through.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "n.txt", edits=[
            {"old_text": "z", "new_text": "z\ny"}, {"old_text": "2\tfoo", "new_text": "2\tFOO"}])
    assert exc.value.code == "content_mismatch" and "edits[1]" in exc.value.message
    assert "line count" in exc.value.message
    assert path.read_text() == "z\nfoo\n2\tfoo\n"


def test_multi_edit_allows_line_numbers_above_an_earlier_line_shift(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    # A change below the numbered lines leaves them where they were read.
    path.write_text("a\nb\nc\nd\n")
    out = server.cap.filesystem("multi_edit", "n.txt", edits=[
        {"old_text": "d", "new_text": "d\ne"}, {"old_text": "2\tb", "new_text": "2\tB"}])
    assert [entry.get("match") for entry in out["edits"]] == [None, "line_numbers"]
    assert path.read_text() == "a\nB\nc\nd\ne\n"
    # Numbered edits ordered bottom to top apply, even when one changes
    # the line count.
    path.write_text("a\nb\nc\nd\n")
    out = server.cap.filesystem("multi_edit", "n.txt", edits=[
        {"old_text": "4\td", "new_text": "d\ne"}, {"old_text": "2\tb", "new_text": "2\tB"}])
    assert [entry.get("match") for entry in out["edits"]] == ["line_numbers", "line_numbers"]
    assert path.read_text() == "a\nB\nc\nd\ne\n"
    # A change above or at the numbered lines is refused, with a hint
    # that can be followed and no expected_occurrences advice.
    path.write_text("a\nb\nc\nd\n")
    for first in ({"old_text": "a", "new_text": "a\nx"}, {"old_text": "2\tb", "new_text": "b\nx"},
                  {"old_text": "c", "new_text": "c\nx"}):
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem("multi_edit", "n.txt", edits=[first, {"old_text": "3\tc", "new_text": "3\tC"}])
        message = exc.value.message
        assert exc.value.code == "content_mismatch" and message.startswith("edits[1]: "), first
        assert "bottom to top" in message and "expected_occurrences" not in message, first
    assert path.read_text() == "a\nb\nc\nd\n"


def test_multi_edit_refuses_line_numbers_an_earlier_entry_changed(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    body = "foo\nb\nc\n1\tfoo\n"
    path.write_text(body)
    # Line 1 was read as "foo"; the first entry changes it but keeps the
    # line count, so "1<TAB>foo" now only matches line 4 literally.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "n.txt", edits=[
            {"old_text": "foo\nb", "new_text": "bar\nb"}, {"old_text": "1\tfoo", "new_text": "1\tFOO"}])
    message = exc.value.message
    assert exc.value.code == "content_mismatch" and message.startswith("edits[1]: ")
    assert "changed those lines" in message and "expected_occurrences" not in message
    # Dropping the prefixes would edit an unrelated copy; the hint must not suggest it.
    assert "drop the prefixes" not in message and "fold this change into the earlier edit" in message
    assert path.read_text() == body
    # Without a literal copy, the same hint, not "numbers do not match".
    path.write_text("a\nb\nc\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "n.txt", edits=[
            {"old_text": "b", "new_text": "B"}, {"old_text": "2\tb", "new_text": "2\tX"}])
    assert exc.value.code == "content_mismatch" and "changed those lines" in exc.value.message
    assert path.read_text() == "a\nb\nc\n"
    # Numbered lines the earlier entry left alone apply.
    out = server.cap.filesystem("multi_edit", "n.txt", edits=[
        {"old_text": "b", "new_text": "B"}, {"old_text": "3\tc", "new_text": "3\tC"}])
    assert [entry.get("match") for entry in out["edits"]] == [None, "line_numbers"]
    assert path.read_text() == "a\nB\nC\n"


def test_numbered_clash_refusal_has_no_expected_occurrences_advice(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    path.write_text("q\nr\n1\tq\n")
    # After the shift below line 1, "1<TAB>q" is both line 1 by its
    # number and line 4 exactly.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("multi_edit", "n.txt", edits=[
            {"old_text": "r", "new_text": "r\nt"}, {"old_text": "1\tq", "new_text": "1\tQ"}])
    message = exc.value.message
    assert exc.value.code == "content_mismatch" and message.startswith("edits[1]: ")
    assert "prefixes" in message and "line 4" in message and "line 1" in message
    assert "expected_occurrences" not in message
    assert path.read_text() == "q\nr\n1\tq\n"
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "n.txt", old_text="1\tq", new_text="1\tQ")
    assert exc.value.code == "content_mismatch" and "expected_occurrences" not in exc.value.message
    assert path.read_text() == "q\nr\n1\tq\n"


def test_edit_refuses_old_text_that_reads_as_text_and_as_numbered_lines(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    # (file, the exact match's line, the numbered reading's line or None)
    for body, exact_line, numbered_line in (("a\nb\n12\tb\n", 3, 2),  # inside line 3, and line 2 is "b"
                                            ("2\tb\nb\n", 1, 2),      # starts line 1, and line 2 is "b"
                                            ("x\ny\n12\tb\n", 3, None)):  # inside line 3 only
        path.write_text(body)
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem("replace_text", "n.txt", old_text="2\tb", new_text="2\tB")
        message = exc.value.message
        assert exc.value.code == "content_mismatch" and "prefixes" in message, body
        assert f"line {exact_line}" in message and (numbered_line is None or f"line {numbered_line}" in message), body
        assert path.read_text() == body
    # Numbered data (TSV) stays editable: the match starts a line and
    # the numbered reading does not match.
    path.write_text("1\tx\n2\ty\n")
    out = server.cap.filesystem("replace_text", "n.txt", old_text="2\ty", new_text="2\tz")
    assert "match" not in out and path.read_text() == "1\tx\n2\tz\n"


def test_edit_by_line_numbers_refuses_new_text_partly_prefixed(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    path.write_text("a\nb\nc\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "n.txt", old_text="2\tb\n3\tc", new_text="2\tB\nC")
    assert exc.value.code == "invalid_arguments" and "prefix" in exc.value.message
    assert path.read_text() == "a\nb\nc\n"


def test_line_number_prefixes_are_ascii_digits(tmp_path):
    server = make(tmp_path)
    path = tmp_path / "n.txt"
    path.write_text("a\nb\n")
    # U+0662 (Arabic-Indic two) is a \d digit, not a line number.
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "n.txt", old_text="\u0662\tb", new_text="x")
    assert exc.value.code == "content_mismatch" and "line-number" not in exc.value.message
    assert path.read_text() == "a\nb\n"


def test_edit_refuses_empty_old_text(tmp_path):
    server = make(tmp_path)
    (tmp_path / "e.txt").write_text("")
    (tmp_path / "f.txt").write_text("x\n")
    for name in ("e.txt", "f.txt"):
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem("replace_text", name, old_text="", new_text="y")
        assert exc.value.code == "invalid_arguments" and "old_text" in exc.value.message
        with pytest.raises(RuntimeFault) as exc:
            server.cap.filesystem("multi_edit", name, edits=[{"old_text": "", "new_text": "y"}])
        assert exc.value.code == "invalid_arguments" and "edits[0]" in exc.value.message
    assert (tmp_path / "e.txt").read_text() == "" and (tmp_path / "f.txt").read_text() == "x\n"


def test_edit_miss_hint_skips_very_common_lines(tmp_path):
    server = make(tmp_path)
    (tmp_path / "c.txt").write_text("end\n" * 150 + "def target():\n    return 1\nend\n")
    with pytest.raises(RuntimeFault) as exc:
        server.cap.filesystem("replace_text", "c.txt", old_text="def target():\n    return 2\nend", new_text="x")
    assert "151\tdef target():" in exc.value.message


SWITCHED_WORDS = ("batch", "multi_search", "multi_edit", "edits", "sequential", "program")


def _words_in(text, words=SWITCHED_WORDS):
    return [word for word in words if re.search(rf"\b{word}\b", text)]


def _fault(server, name, args):
    with pytest.raises(RuntimeFault) as exc:
        server.call(name, args)
    return exc.value.code, exc.value.message


def test_advanced_features_default_off_and_loaded_from_config(tmp_path):
    assert Config(str(tmp_path)).advanced_features is False
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "advanced_features": True}))
    assert Config.load(str(path)).advanced_features is True
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "advanced_features": "yes"}))
    with pytest.raises(ValueError):
        Config.load(str(path))
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "bogus_key": 1}))
    with pytest.raises(Exception) as exc:
        Config.load(str(path))
    assert "bogus_key" in str(exc.value) and "advanced" not in str(exc.value)


def test_unknown_config_keys_get_a_plain_error(tmp_path):
    path = tmp_path / "lf.json"
    for keys in ({"advanced_feature": True}, {"advanced_featurez": True, "max_proceses": 3}):
        path.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
        with pytest.raises(ValueError) as exc:
            Config.load(str(path))
        message = str(exc.value)
        assert message == ("unknown config key: " if len(keys) == 1 else "unknown config keys: ") + ", ".join(keys)
        assert "advanced_features" not in message and "Did you mean" not in message


def test_switch_off_tools_list(tmp_path):
    server = make(tmp_path, advanced_features=False)
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})["result"]
    tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    by_name = {tool["name"]: tool for tool in tools}
    assert set(by_name) == {"workspace", "filesystem", "search", "git", "execute", "process", "todo", "mcp"}
    props = {name: tool["inputSchema"]["properties"] for name, tool in by_name.items()}
    assert "multi_edit" not in props["filesystem"]["action"]["enum"]
    assert "wait" in props["process"]["action"]["enum"]
    assert "edits" not in props["filesystem"] and "replace_all" in props["filesystem"]
    assert {"pattern", "tail_lines"} <= set(props["process"])
    assert "include_untracked" in props["git"]
    # "For file edits, prefer ..." is plain English, not the edits argument.
    assert _words_in(json.dumps(tools).replace("For file edits,", "")) == []
    assert init["instructions"].startswith("LocalForge rules:") and _words_in(init["instructions"]) == []
    assert _words_in(json.dumps(server.call("workspace", {"action": "get"}))) == []
    # The rest of the surface is the same as with advanced_features.
    full = {tool["name"]: tool for tool in make(tmp_path).tools()}
    for name in ("workspace", "todo"):
        assert by_name[name] == full[name]
    assert props["filesystem"]["action"]["enum"] == [action for action in full["filesystem"]["inputSchema"]["properties"]["action"]["enum"] if action != "multi_edit"]


def test_switch_off_keeps_ungated_features_as_on(tmp_path):
    # replace_all, include_untracked and process wait are on in both modes.
    off = {tool["name"]: tool for tool in make(tmp_path, advanced_features=False).tools()}
    full = {tool["name"]: tool for tool in make(tmp_path).tools()}
    for name in ("process", "git", "execute"):
        assert off[name] == full[name]
    off_fs, full_fs = off["filesystem"]["inputSchema"]["properties"], full["filesystem"]["inputSchema"]["properties"]
    for key in ("old_text", "new_text", "expected_occurrences", "replace_all"):
        assert off_fs[key] == full_fs[key]


def test_switch_off_ungated_features_work(tmp_path):
    server = make(tmp_path, advanced_features=False)
    (tmp_path / "a.txt").write_text("one one\n")
    out = server.call("filesystem", {"action": "replace_text", "path": "a.txt", "old_text": "one", "new_text": "two",
                                     "replace_all": True})
    assert out["replacements"] == 2 and (tmp_path / "a.txt").read_text() == "two two\n"
    pid = server.call("process", {"action": "start", "command": [
        sys.executable, "-c", "print('row 1'); print('READY', flush=True)"]})["process_id"]
    ready = server.call("process", {"action": "wait", "process_id": pid, "pattern": "READY", "tail_lines": 1,
                                    "wait_ms": 20000})
    assert ready["reason"] == "matched" and ready["matched"] == "READY" and len(ready["tail"].splitlines()) == 1
    if shutil.which("git"):
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        diff = server.call("git", {"action": "diff", "include_untracked": True})
        assert diff["success"] and "+two two" in diff["stdout"]


def test_switch_off_tools_list_names_plain_routes(tmp_path):
    # Each step the switch takes away is described the plain way instead.
    tools = {tool["name"]: tool for tool in make(tmp_path, advanced_features=False).tools()}
    fs = tools["filesystem"]["inputSchema"]["properties"]
    routes = (
        (tools["search"]["description"],
         'one regex with | and fixed_string false (e.g. "foo|bar"), or several searches sent in the same turn'),
        (tools["filesystem"]["description"], "apply_patch for several changes in one all-or-nothing step, "),
        (fs["action"]["description"],
         "Several changes to one file: one apply_patch (all-or-nothing) instead of one replace_text per change."),
    )
    full = json.dumps(make(tmp_path).tools(), ensure_ascii=False)
    for text, route in routes:
        assert route in text
        assert json.dumps(route, ensure_ascii=False)[1:-1] not in full


def test_switch_off_calls_match_unknown_names(tmp_path):
    server = make(tmp_path, advanced_features=False)
    (tmp_path / "a.txt").write_text("one one\n")

    def same(name, args, word):
        # The same call with word swapped for a name that never existed.
        fake = "zz" + word
        fake_args = json.loads(json.dumps(args).replace(f'"{word}"', f'"{fake}"'))
        code, message = _fault(server, name, args)
        other_code, other_message = _fault(server, fake if name == word else name, fake_args)
        assert code == other_code
        # Did-you-mean hints follow the name given, so compare up to them.
        assert message.split(" Did you mean")[0] == other_message.split(" Did you mean")[0].replace(fake, word)
        assert _words_in(message.replace(word, "")) == []

    same("batch", {"calls": [{"tool": "todo", "arguments": {"action": "get"}}], "sequential": True}, "batch")
    same("multi_search", {"searches": [{"query": "one"}]}, "multi_search")
    same("filesystem", {"action": "multi_edit", "path": "a.txt"}, "multi_edit")
    same("filesystem", {"action": "multi_edit", "path": "a.txt", "edits": [{"old_text": "one", "new_text": "two"}]}, "edits")
    assert (tmp_path / "a.txt").read_text() == "one one\n"


def test_switch_off_messages(tmp_path):
    server = make(tmp_path, advanced_features=False)
    (tmp_path / "a.txt").write_text("one one\n")
    code, message = _fault(server, "filesystem", {"action": "replace_text", "path": "a.txt", "old_text": "one", "new_text": "two"})
    assert code == "content_mismatch" and "expected_occurrences (or replace_all: true)" in message
    assert _words_in(message) == []
    code, message = _fault(server, "filesystem", {"action": "read", "path": "a.txt", "bogus": 1})
    assert message.startswith("Unknown argument 'bogus'.") and _words_in(message) == []
    code, message = _fault(server, "process", {"action": "read", "process_id": "p1", "tail": 1})
    assert message.startswith("Unknown argument 'tail'.") and "tail_lines" in message and _words_in(message) == []
    _, message = _fault(server, "git", {"action": "diff", "untracked": True})
    assert "include_untracked" in message and _words_in(message) == []
    big = make(tmp_path, advanced_features=False, max_result_bytes=1024, max_reply_chars=0)
    (tmp_path / "big.txt").write_text("x" * 5000)
    reply = big.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "filesystem", "arguments": {"action": "read", "path": "big.txt"}}})
    text = reply["result"]["content"][0]["text"]
    assert "result_too_large" in text and _words_in(text) == []


def test_replace_text_miss_message_has_no_count_tip(tmp_path):
    (tmp_path / "a.txt").write_text("one one\n")
    for on in (True, False):
        code, message = _fault(make(tmp_path, advanced_features=on), "filesystem",
                               {"action": "replace_text", "path": "a.txt", "old_text": "zebra", "new_text": "two"})
        assert code == "content_mismatch" and message.startswith("Expected 1 occurrence(s), found 0.")
        assert "expected_occurrences" not in message and "replace all of them" not in message


def test_example_config_leaves_out_advanced_features():
    text = (Path(__file__).resolve().parent.parent / "localforge.example.json").read_text(encoding="utf-8")
    assert "advanced_features" not in text


def test_example_config_inherits_systemdrive():
    # A config list replaces the default one, so the example needs it too.
    text = (Path(__file__).resolve().parent.parent / "localforge.example.json").read_text(encoding="utf-8")
    assert "SystemDrive" in json.loads(text)["inherit_environment"]


def test_instructions_name_process_wait_and_workspace_get():
    from agent_runtime import server as srv
    for text in (srv.INSTRUCTIONS, srv.SWITCH_OFF_INSTRUCTIONS):
        assert "process start, then process wait" in text
        assert "read with wait_ms" not in text
        assert "Call workspace get once at task start; follow project_instructions." in text


def test_multi_edit_miss_message_has_no_count_tip(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one one\n")
    code, message = _fault(server, "filesystem", {"action": "multi_edit", "path": "a.txt",
                                                  "edits": [{"old_text": "zebra", "new_text": "two"}]})
    assert code == "content_mismatch" and message.startswith("edits[0]: expected 1 occurrence(s), found 0.")
    assert "expected_occurrences" not in message and "replace_all" not in message
    _, message = _fault(server, "filesystem", {"action": "multi_edit", "path": "a.txt",
                                               "edits": [{"old_text": "one", "new_text": "two"}]})
    assert "pass expected_occurrences (or replace_all) when it repeats." in message


def test_missing_program_is_a_clear_fault(tmp_path):
    server = make(tmp_path)
    name = "lf-no-such-program-4821"
    for tool, args in (("process", {"action": "start", "command": [name, "x"]}), ("execute", {"command": [name, "x"]})):
        code, message = _fault(server, tool, args)
        assert code == "command_not_found" and message.startswith(f"Program not found: {name}.")
        assert ("PATH" in message) == (os.name == "nt")
    # Nothing started, so nothing is left in the process table.
    assert not server.processes.items


def test_require_absolute_paths_guards_writes_and_commands(tmp_path):
    # One server serves every chat and task, and a set_cwd anywhere moves its cwd, so edits and commands must say where.
    server = make(tmp_path, require_absolute_paths=True)
    (tmp_path / "a.txt").write_text("one")
    a = str(tmp_path / "a.txt")
    refused = [
        ("filesystem", {"action": "write", "path": "b.txt", "content": "x"}),
        ("filesystem", {"action": "write", "file": "b.txt", "text": "x"}),
        ("filesystem", {"action": "replace_text", "path": "a.txt", "old_text": "one", "new_text": "two"}),
        ("filesystem", {"action": "delete", "path": "a.txt"}),
        ("filesystem", {"action": "mkdir"}),
        ("filesystem", {"action": "copy", "path": a, "destination": "c.txt"}),
        ("filesystem", {"action": "move", "path": "a.txt", "destination": str(tmp_path / "c.txt")}),
        ("filesystem", {"action": "apply_patch", "path": ".", "patch": ""}),
        ("git", {"action": "status"}),
        ("git", {"action": "status", "cwd": "."}),
        ("execute", {"command": [sys.executable, "-c", "print(1)"]}),
        ("process", {"action": "start", "command": [sys.executable, "-c", "print(1)"]}),
    ]
    if os.name == "nt":
        # Rooted but driveless: follows the current drive.
        refused.append(("filesystem", {"action": "write", "path": "\\x.txt", "content": "x"}))
    # Reads and searches too: a relative read can pick up another chat's file and feed it to an absolute write.
    refused += [
        ("filesystem", {"action": "list"}),
        ("filesystem", {"action": "read", "path": "a.txt", "cwd": "."}),
        ("filesystem", {"action": "copy", "path": "a.txt", "destination": str(tmp_path / "c.txt")}),
        ("search", {"query": "one"}),
        ("search", {"query": "one", "path": "."}),
    ]
    # Every filesystem action is guarded, so a new one can't slip past.
    from agent_runtime.server import SCHEMAS
    for action in SCHEMAS["filesystem"]["properties"]["action"]["enum"]:
        refused.append(("filesystem", {"action": action, "path": "a.txt", "destination": "z.txt", "content": "x",
                                       "old_text": "one", "new_text": "two", "patch": "",
                                       "edits": [{"old_text": "one", "new_text": "two"}]}))
    for tool, args in refused:
        code, message = _fault(server, tool, args)
        assert code == "relative_path", (tool, args, code)
        assert "shared" in message, message
    assert "none given" in _fault(server, "filesystem", {"action": "mkdir"})[1]
    assert (tmp_path / "a.txt").read_text() == "one" and not (tmp_path / "b.txt").exists()
    assert not (tmp_path / "z.txt").exists()
    assert not (tmp_path / "c.txt").exists() and not server.processes.items

    # Calls that name absolute locations, or relative ones under an absolute cwd, still work.
    assert server.call("filesystem", {"action": "read", "path": a})["content"] == "one"
    assert server.call("filesystem", {"action": "read", "path": "a.txt", "cwd": str(tmp_path)})["content"] == "one"
    hits = server.call("search", {"query": "one", "path": ".", "cwd": str(tmp_path)})
    # Hits come back absolute, so an edit built from one names the file that was read.
    assert hits["match_count"] == 1 and hits["results"][0]["path"] == a
    assert "exit_code" in server.call("git", {"action": "root", "cwd": str(tmp_path)})
    assert server.call("filesystem", {"action": "replace_text", "path": a, "old_text": "one", "new_text": "two"})
    assert server.call("filesystem", {"action": "copy", "path": "a.txt", "destination": "c.txt", "cwd": str(tmp_path)})
    assert server.call("execute", {"command": [sys.executable, "-c", "print(1)"], "cwd": str(tmp_path)})["exit_code"] == 0
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", "print(1)"],
                                  "cwd": str(tmp_path)})["process_id"]
    assert server.call("process", {"action": "wait", "process_id": pid, "wait_ms": 20000})["exit_code"] == 0
    assert (tmp_path / "a.txt").read_text() == "two"

    # batch entries go through the same guard.
    out = server.call("batch", {"calls": [{"tool": "filesystem", "arguments": {"action": "write", "path": "d.txt", "content": "x"}}]})
    assert out["results"][0]["error"]["code"] == "relative_path" and not (tmp_path / "d.txt").exists()

    # Off by default only in tests (make); the shipped default is on.
    assert Config(str(tmp_path)).require_absolute_paths is True
    config = tmp_path / "lf.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "require_absolute_paths": "yes"}))
    with pytest.raises(ValueError):
        Config.load(str(config))


def test_require_absolute_paths_modes_instructions_and_checks(tmp_path):
    # A mode that forbids the call says so, instead of asking for an absolute path first.
    readonly = make(tmp_path, "READ_ONLY", require_absolute_paths=True)
    assert _fault(readonly, "filesystem", {"action": "write", "path": "b.txt", "content": "x"})[0] == "permission_denied"
    # Reads are allowed there, so they are guarded.
    assert _fault(readonly, "filesystem", {"action": "read", "path": "b.txt"})[0] == "relative_path"
    workspace = make(tmp_path, "WORKSPACE", require_absolute_paths=True)
    assert _fault(workspace, "git", {"action": "status"})[0] == "execution_denied"
    assert _fault(workspace, "execute", {"command": ["x"]})[0] == "execution_denied"
    assert _fault(workspace, "filesystem", {"action": "write", "path": "b.txt", "content": "x"})[0] == "relative_path"

    # The rule is in the instructions only when it applies.
    for advanced in (True, False):
        on = make(tmp_path, require_absolute_paths=True, advanced_features=advanced).instructions
        off = make(tmp_path, require_absolute_paths=False, advanced_features=advanced).instructions
        assert "absolute path/cwd" in on and "absolute path/cwd" not in off
    # Off, search hits keep the short form.
    (tmp_path / "a.txt").write_text("one")
    assert make(tmp_path).call("search", {"query": "one", "path": "."})["results"][0]["path"] == "a.txt"

    # An edit check runs in the edited file's folder, not the shared cwd.
    (tmp_path / "repo").mkdir()
    (tmp_path / "elsewhere").mkdir()
    check = [sys.executable, "-c", "import os, sys; sys.exit(0 if os.path.normcase(os.getcwd()) == "
             "os.path.normcase(os.path.dirname(sys.argv[1])) else 3)", "{path}"]
    server = make(tmp_path, require_absolute_paths=True, edit_checks={"*.chk": check})
    server.call("workspace", {"action": "set_cwd", "path": str(tmp_path / "elsewhere")})
    out = server.call("filesystem", {"action": "write", "path": str(tmp_path / "repo" / "x.chk"), "content": "x"})
    assert out["check"] == {"ok": True}, out


def test_per_call_cwd_keeps_each_chat_in_its_own_folder(tmp_path):
    # Two chats share one server: B's set_cwd must not move where A's relative paths go.
    a, b = tmp_path / "a", tmp_path / "b"
    for folder, text in ((a, "alpha"), (b, "beta")):
        folder.mkdir()
        (folder / "f.txt").write_text(text)
    server = make(tmp_path, require_absolute_paths=True)
    server.call("workspace", {"action": "set_cwd", "path": str(b)})
    A = str(a)
    assert server.call("filesystem", {"action": "read", "path": "f.txt", "cwd": A})["content"] == "alpha"
    server.call("filesystem", {"action": "write", "path": "g.txt", "content": "x", "cwd": A})
    server.call("filesystem", {"action": "copy", "path": "f.txt", "destination": "h.txt", "cwd": A})
    server.call("filesystem", {"action": "move", "path": "h.txt", "destination": "i.txt", "cwd": A})
    assert sorted(p.name for p in a.iterdir()) == ["f.txt", "g.txt", "i.txt"]
    assert sorted(p.name for p in b.iterdir()) == ["f.txt"]
    hits = server.call("search", {"query": "alpha", "cwd": A})
    # i.txt is a copy of f.txt, so both match.
    assert sorted(h["path"] for h in hits["results"]) == [str(a / "f.txt"), str(a / "i.txt")]
    multi = server.call("multi_search", {"searches": [{"query": "alpha", "cwd": A, "label": "a"},
                                                     {"query": "beta", "label": "b"}]})
    first, second = multi["results"]
    # Only the entry without a location fails.
    assert first["match_count"] == 2 and second["error"]["code"] == "relative_path", multi
    assert "searches[1]" in second["error"]["message"]
    # A missing name gets suggestions from the call's cwd, not the shared one.
    code, message = _fault(server, "filesystem", {"action": "read", "path": "f.tx", "cwd": A})
    assert code == "path_not_found" and "f.txt" in message, message
    # cwd itself must be an absolute folder.
    assert _fault(server, "filesystem", {"action": "read", "path": "f.txt", "cwd": "a"})[0] == "relative_path"
    assert _fault(server, "search", {"query": "x", "cwd": str(a / "f.txt")})[0] == "not_directory"
    # READ_ONLY guards reads too, and cwd works there.
    readonly = make(tmp_path, "READ_ONLY", require_absolute_paths=True)
    assert readonly.call("filesystem", {"action": "read", "path": "f.txt", "cwd": A})["content"] == "alpha"

    # Off, a relative cwd resolves against the runtime cwd, and hits are relative to the call's cwd.
    loose = make(tmp_path)
    assert loose.call("filesystem", {"action": "read", "path": "f.txt", "cwd": "a"})["content"] == "alpha"
    assert loose.call("search", {"query": "alpha", "path": "f.txt", "cwd": A})["results"][0]["path"] == "f.txt"


def test_per_call_cwd_reaches_every_change_and_keeps_the_path_policy(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    (a / "f.txt").write_text("one\n")
    server = make(tmp_path, require_absolute_paths=True, denied_paths=[str(tmp_path / "secret")])
    # The shared cwd points at b; every call below names a.
    server.call("workspace", {"action": "set_cwd", "path": str(b)})
    A = str(a)
    # apply_patch takes its file names from the diff headers: they resolve under the call's cwd.
    patch = ("--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+fresh\n"
             "--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-one\n+two\n")
    server.call("filesystem", {"action": "apply_patch", "patch": patch, "cwd": A})
    server.call("filesystem", {"action": "multi_edit", "path": "f.txt", "cwd": A,
                               "edits": [{"old_text": "two", "new_text": "three"}]})
    server.call("filesystem", {"action": "mkdir", "path": "d", "cwd": A})
    server.call("filesystem", {"action": "write", "path": "d/x.txt", "content": "x", "cwd": A})
    server.call("filesystem", {"action": "delete", "path": "d", "recursive": True, "cwd": A})
    assert (a / "new.txt").read_text().strip() == "fresh" and (a / "f.txt").read_text() == "three\n"
    assert not (a / "d").exists() and sorted(p.name for p in b.iterdir()) == []
    # The shared cwd did not move.
    assert server.call("workspace", {"action": "get"})["cwd"] == str(b)

    # cwd passes the same path policy as a path: denied stays denied, read-only roots stay read-only.
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "s.txt").write_text("s")
    assert _fault(server, "filesystem", {"action": "read", "path": "s.txt", "cwd": str(tmp_path / "secret")})[0] == "path_denied"
    assert _fault(server, "search", {"query": "s", "cwd": str(tmp_path / "secret")})[0] == "path_denied"
    server.paths.write_roots = [b.resolve()]
    code, _ = _fault(server, "filesystem", {"action": "write", "path": "y.txt", "content": "y", "cwd": A})
    assert code == "path_outside_roots" and not (a / "y.txt").exists()
    assert server.call("filesystem", {"action": "read", "path": "f.txt", "cwd": A})["content"].rstrip() == "three"

    # An entry that is not an object still fails the whole call with a clear error, as before, not a crash.
    code, message = _fault(server, "multi_search", {"searches": ["oops", {"query": "three", "cwd": A}]})
    assert code == "invalid_arguments" and "searches[0] must be an object" in message

    # With advanced_features off the tools still take cwd.
    off = make(tmp_path, advanced_features=False)
    props = {t["name"]: t["inputSchema"]["properties"]
             for t in off.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
    assert "cwd" in props["filesystem"] and "cwd" in props["search"]


@pytest.mark.parametrize("python_engine", [False, True])
def test_files_only_with_a_query_lists_the_files_that_match(tmp_path, monkeypatch, python_engine):
    if python_engine:
        monkeypatch.setattr("agent_runtime.capabilities.find_rg", lambda: None)
    else:
        from agent_runtime.security import find_rg
        if find_rg() is None:
            pytest.skip("ripgrep unavailable")
    (tmp_path / "a.py").write_text("x = 1\nTODO one\nTODO two\n")
    (tmp_path / "b.py").write_text("nothing here\n")
    (tmp_path / "c.txt").write_text("TODO three\n")
    server = make(tmp_path)
    out = server.call("search", {"query": "TODO", "files_only": True, "path": ".", "context_lines": 2})
    assert out["engine"] == ("python" if python_engine else "ripgrep"), out
    # Like rg -l: one entry per file whose content matches, no match lines.
    assert sorted(r["path"] for r in out["results"]) == ["a.py", "c.txt"], out
    assert all(set(r) == {"path"} for r in out["results"]) and "content matches" in out["note"]
    # One match per file, so max_results counts files: a file with many hits can't use up the page.
    (tmp_path / "lock.txt").write_text("TODO\n" * 50)
    (tmp_path / "d.txt").write_text("TODO four\n")
    every = server.call("search", {"query": "TODO", "files_only": True, "path": ".", "max_results": 10})
    assert sorted(r["path"] for r in every["results"]) == ["a.py", "c.txt", "d.txt", "lock.txt"], every
    assert every["match_count"] == 4 and not every["truncated"], every
    page = server.call("search", {"query": "TODO", "files_only": True, "path": ".", "max_results": 2})
    assert len(page["results"]) == 2 and page["truncated"] and "content matches" in page["note"], page
    # An empty query counts as none: file names.
    empty = server.call("search", {"query": "", "files_only": True, "path": ".", "glob": ["*.py"]})
    assert sorted(r["path"] for r in empty["results"]) == ["a.py", "b.py"] and "note" not in empty, empty
    # The multi_search example in the tool description does exactly this.
    multi = server.call("multi_search", {"searches": [{"query": "TODO", "files_only": True, "glob": ["*.py"]}]})
    assert [r["path"] for r in multi["results"][0]["results"]] == ["a.py"], multi
    # Without a query it still lists files by name.
    names = server.call("search", {"files_only": True, "path": ".", "glob": ["*.py"]})
    assert sorted(r["path"] for r in names["results"]) == ["a.py", "b.py"] and "note" not in names


def test_a_cancelled_execute_stops_its_command(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    server = make(tmp_path)
    late = tmp_path / "late.txt"
    # Writes a file after its sleep unless it is stopped before. The sleep is twice what a Python start can cost
    # right now (see _python_child_timeout, at least 3 s), so a slow stop on a loaded PC still beats it.
    start = _python_child_timeout(server)
    sleep = 2 * start
    child = [sys.executable, "-c", f"import pathlib, time; time.sleep({sleep}); pathlib.Path({str(late)!r}).write_text('x')"]
    request = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
               "params": {"name": "execute", "arguments": {"command": child, "timeout": 30}}}
    started = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(server.handle, request)
        time.sleep(0.5)
        server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
        # MCP: a cancelled request gets no reply.
        assert future.result(timeout=10) is None
    assert time.monotonic() - started < sleep
    # A child that survived would have written by now: its start plus its sleep.
    time.sleep(max(0, started + sleep + start + 1 - time.monotonic()))
    assert not late.exists() and not server.processes.items


SILENT = "import time; print('asking', flush=True); time.sleep(30)"


def test_execute_stops_a_command_silent_past_its_idle_timeout(tmp_path):
    server = make(tmp_path)
    # The idle clock starts at spawn, so a child's start counts as silence, and on a loaded PC a Python child can
    # take over 3 s to print its first line (then the idle stop's taskkill /F gives it exit code 1). So the timeout
    # comes from what a start costs now, at least 3 s; the child stays quiet for 10 times that, so a slow start
    # can't make it exit before the idle stop.
    idle = _python_child_timeout(server)
    silent = f"import time; print('asking', flush=True); time.sleep({10 * idle})"
    started = time.monotonic()
    out = server.call("execute", {"command": [sys.executable, "-c", silent], "idle_timeout": idle})
    assert out["success"] is False and out["error_type"] == "idle_timeout", out
    assert "asking" in out["stdout"] and f"no output for {idle} s" in out["hint"], out
    assert "process write" in out["hint"] and time.monotonic() - started < 4 * idle and _exec_entries(server) == []
    # Output resets the clock: printing every 0.3 s for 2 s past the idle timeout outlives it.
    chatty = server.call("execute", {"command": [sys.executable, "-c", (
        f"import time\nfor n in range({int((idle + 2) / 0.3)}): print(n, flush=True); time.sleep(0.3)")],
        "inactivity_timeout": str(idle)})
    assert chatty["success"] and chatty["error_type"] is None, chatty


def test_idle_timeout_defaults_from_config_and_is_checked(tmp_path):
    server = make(tmp_path, idle_timeout_seconds=1)
    assert server.cap.execute([sys.executable, "-c", SILENT])["error_type"] == "idle_timeout"
    # 0 turns it off for one call.
    off = server.cap.execute([sys.executable, "-c", "import time; time.sleep(2)"], idle_timeout=0)
    assert off["success"], off
    for bad in (-1, 86401, float("inf"), float("nan")):
        with pytest.raises(RuntimeFault) as exc:
            server.cap.execute([sys.executable, "-c", "pass"], idle_timeout=bad)
        assert exc.value.code == "invalid_arguments"
        with pytest.raises(RuntimeFault) as exc:
            server.processes.start([sys.executable, "-c", "pass"], idle_timeout=bad)
        assert exc.value.code == "invalid_arguments"
    path = tmp_path / "localforge.json"
    for bad in (-1, 86401, "5", True):
        path.write_text(json.dumps({"workspace_root": str(tmp_path), "idle_timeout_seconds": bad}))
        with pytest.raises(ValueError, match="idle_timeout_seconds"):
            Config.load(str(path))
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "idle_timeout_seconds": 2.5}))
    assert Config.load(str(path)).idle_timeout_seconds == 2.5


def test_process_ends_a_silent_process_at_its_idle_timeout(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", SILENT],
                                  "idle_timeout": 1})["process_id"]
    done = server.call("process", {"action": "wait", "process_id": pid, "wait_ms": 20000})
    assert done["state"] == "exited" and done["ended"] == "idle_timeout", done
    assert server.processes.status(pid)["ended"] == "idle_timeout"
    assert server.processes.read(pid)["ended"] == "idle_timeout"
    # Without one, nothing ends it, and status has no ended key.
    quiet = server.processes.start([sys.executable, "-c", SILENT])["process_id"]
    try:
        assert "ended" not in server.processes.wait(quiet, wait_ms=1500)
    finally:
        server.processes.stop(quiet, True)
    # An execute moved to the background keeps its idle timeout.
    out = server.cap.execute([sys.executable, "-c", SILENT], timeout=0.5, idle_timeout=2)
    assert out["error_type"] == "backgrounded", out
    later = server.processes.wait(out["process_id"], wait_ms=20000)
    assert later["state"] == "exited" and later["ended"] == "idle_timeout", later


def test_process_wait_caps_wait_ms_at_270_seconds_and_read_stays_at_60(tmp_path, monkeypatch):
    from agent_runtime import processes as processes_module
    server = make(tmp_path)
    clock = [1000.0]

    class FakeTime:  # a quiet process never wakes the wait, so each condition wait just advances the clock
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def monotonic():
            return clock[0]

    class FakeCond:
        def __init__(self, real):
            self.real = real

        def wait(self, timeout=None):
            clock[0] += timeout

        def __getattr__(self, name):
            return getattr(self.real, name)

    quiet = server.processes.start([sys.executable, "-c", SILENT])["process_id"]
    item = server.processes._get(quiet)
    real_cond = item.chunk_cond
    try:
        item.chunk_cond = FakeCond(real_cond)
        monkeypatch.setattr(processes_module, "time", FakeTime())
        for call, asked, limit in ((server.processes.wait, 100_000, 100), (server.processes.wait, 10 ** 9, 270),
                                   (server.processes.wait, -5, 0), (server.processes.read, 10 ** 9, 60)):
            clock[0] = 1000.0
            call(quiet, wait_ms=asked)
            assert abs(clock[0] - 1000.0 - limit) <= 0.25, (call.__name__, asked, clock[0] - 1000.0)
        clock[0] = 1000.0
        server.processes.wait(quiet)
        assert abs(clock[0] - 1000.0 - 60) <= 0.25, "the default stays 60 s"
    finally:
        item.chunk_cond = real_cond
        monkeypatch.undo()
        server.processes.stop(quiet, True)


READY_THEN_SLEEP = "import time; print('ready', flush=True); time.sleep(30)"


@pytest.mark.parametrize("call", [{"action": "interrupt"}, {"action": "write", "text": "\u0003"}])
def test_process_interrupt_sends_ctrl_c(tmp_path, call):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", READY_THEN_SLEEP]})["process_id"]
    try:
        assert server.processes.wait(pid, pattern="ready", wait_ms=20000)["reason"] == "matched"
        started = time.monotonic()
        out = server.call("process", {**call, "process_id": pid})
        assert out["interrupted"] is True and out["exited"] is True and out["state"] == "exited", out
        assert time.monotonic() - started < 5
        with pytest.raises(RuntimeFault) as exc:
            server.call("process", {"action": "interrupt", "process_id": pid})
        assert exc.value.code == "process_exited"
    finally:
        server.processes.stop(pid, True)


def test_process_interrupt_says_when_the_process_kept_running(tmp_path):
    server = make(tmp_path)
    ignores = ("import signal, time; signal.signal(getattr(signal, 'SIGBREAK', signal.SIGINT), signal.SIG_IGN); "
               "print('ready', flush=True); time.sleep(30)")
    pid = server.processes.start([sys.executable, "-c", ignores])["process_id"]
    try:
        assert server.processes.wait(pid, pattern="ready", wait_ms=20000)["reason"] == "matched"
        out = server.call("process", {"action": "interrupt", "process_id": pid})
        assert out["interrupted"] is True and out["exited"] is False and out["state"] == "running", out
    finally:
        server.processes.stop(pid, True)


def test_process_interrupt_is_unsupported_when_the_signal_fails(tmp_path, monkeypatch):
    server = make(tmp_path)
    pid = server.processes.start([sys.executable, "-c", READY_THEN_SLEEP])["process_id"]

    def refuse(*args):
        raise OSError("no console")

    try:
        monkeypatch.setattr(os, "kill" if os.name == "nt" else "killpg", refuse)
        out = server.call("process", {"action": "interrupt", "process_id": pid})
        monkeypatch.undo()
        assert out["interrupted"] is False and out["interrupt"] == "unsupported" and "no console" in out["note"], out
        assert out["state"] == "running", out
    finally:
        monkeypatch.undo()
        server.processes.stop(pid, True)


def test_process_idle_timeout_from_config_and_through_restart(tmp_path):
    # Without the argument, start takes idle_timeout_seconds.
    server = make(tmp_path, idle_timeout_seconds=1)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", SILENT]})["process_id"]
    assert server.processes.wait(pid, wait_ms=20000)["ended"] == "idle_timeout"
    # restart keeps the one start was given.
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": [sys.executable, "-c", SILENT],
                                  "idle_timeout": 1})["process_id"]
    try:
        server.call("process", {"action": "restart", "process_id": pid})
        done = server.processes.wait(pid, wait_ms=20000)
        assert done["state"] == "exited" and done["ended"] == "idle_timeout", done
    finally:
        server.processes.stop(pid, True)


# Exits after about 1 s; what it starts holds stderr open, silent, for about 11 s.
_SILENT_GRANDCHILD = ("ping -n 2 127.0.0.1 >nul & echo parent & start /b ping -n 12 127.0.0.1 >nul" if os.name == "nt"
                      else "echo parent; (sleep 12) &")


def test_idle_timeout_leaves_a_command_that_exited_alone(tmp_path):
    server = make(tmp_path)
    pid = server.call("process", {"action": "start", "command": _SILENT_GRANDCHILD, "idle_timeout": 3})["process_id"]
    try:
        out = server.processes.wait(pid, wait_ms=20000)
        assert out["state"] == "exited" and out.get("output_held"), out
        # Past the idle limit counted from its last output, still held: not stopped, not labelled.
        time.sleep(4)
        status = server.processes.status(pid)
        assert "ended" not in status, status
        assert server.processes.wait(pid, wait_ms=500).get("output_held"), status
    finally:
        server.processes.stop(pid, True)


def test_idle_stop_is_retried_once_and_a_failure_recorded(tmp_path, monkeypatch):
    server = make(tmp_path)
    stop, calls = server.processes._stop, []

    def flaky(item, force):
        calls.append(force)
        if len(calls) == 1:
            raise OSError("taskkill missing")
        stop(item, force)

    monkeypatch.setattr(server.processes, "_stop", flaky)
    pid = server.processes.start([sys.executable, "-c", SILENT], idle_timeout=1)["process_id"]
    done = server.processes.wait(pid, wait_ms=20000)
    assert done["state"] == "exited" and done["ended"] == "idle_timeout" and len(calls) == 2, (done, calls)
    assert "stop_error" not in done, done

    def broken(item, force):
        raise OSError("taskkill missing")

    monkeypatch.setattr(server.processes, "_stop", broken)
    pid = server.processes.start([sys.executable, "-c", SILENT], idle_timeout=1)["process_id"]
    try:
        deadline = time.monotonic() + 20
        while "stop_error" not in server.processes.status(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        status = server.processes.status(pid)
        assert status["state"] == "running" and "taskkill missing" in status["stop_error"], status
    finally:
        monkeypatch.undo()
        server.processes.stop(pid, True)


GREP = "findstr" if os.name == "nt" else "grep"


def test_idle_stop_that_times_out_is_retried_and_recorded(tmp_path, monkeypatch):
    server = make(tmp_path)
    calls = []

    def hung(item, force):
        calls.append(force)
        raise subprocess.TimeoutExpired("taskkill", 15)
    monkeypatch.setattr(server.processes, "_stop", hung)
    pid = server.processes.start([sys.executable, "-c", SILENT], idle_timeout=1)["process_id"]
    try:
        deadline = time.monotonic() + 20
        while "stop_error" not in server.processes.status(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        status = server.processes.status(pid)
        assert len(calls) == 2 and "TimeoutExpired" in status["stop_error"], (status, calls)
        assert status["state"] == "running" and status["ended"] == "idle_timeout", status
    finally:
        monkeypatch.undo()
        server.processes.stop(pid, True)


def test_execute_whose_idle_stop_failed_keeps_the_command_as_a_process(tmp_path, monkeypatch):
    server = make(tmp_path)

    def broken(item, force):
        raise OSError("taskkill missing")
    monkeypatch.setattr(server.processes, "_stop", broken)
    out = server.cap.execute([sys.executable, "-c", SILENT], timeout=6, idle_timeout=1)
    monkeypatch.undo()
    try:
        assert out["error_type"] == "idle_timeout" and "taskkill missing" in out["stop_error"], out
        assert "may still be running" in out["hint"] and f"process stop {out['process_id']}" in out["hint"], out
        assert server.call("process", {"action": "status", "process_id": out["process_id"]})["state"] == "running"
        stopped = server.call("process", {"action": "stop", "process_id": out["process_id"], "force": True})
        # The stop worked: no stale stop_error next to exited.
        assert stopped["state"] == "exited" and "stop_error" not in stopped, stopped
    finally:
        if "process_id" in out:
            server.processes.stop(out["process_id"], True)


def test_an_idle_stop_that_raises_after_the_process_exited_sets_no_stop_error(tmp_path, monkeypatch):
    server = make(tmp_path)
    real, items = server.processes._stop, []

    def raises_after(item, force):
        # The stop worked, then something after it failed (a job.terminate on a gone job, say).
        items.append(item)
        real(item, force)
        raise OSError("job already closed")
    monkeypatch.setattr(server.processes, "_stop", raises_after)
    out = server.cap.execute([sys.executable, "-c", SILENT], timeout=6, idle_timeout=1)
    for watcher in [t for t in threading.enumerate() if "_watch_idle" in t.name]:
        watcher.join(30)
    assert items and items[0].proc.poll() is not None and items[0].stop_error is None, items[0].stop_error
    assert out["error_type"] == "idle_timeout" and "stop_error" not in out, out


class _LingeringPump:
    """A pump that reports alive until it is joined, as one still reading the last of a dead process's output."""

    def __init__(self, real):
        self.real, self.alive = real, True

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.real.join(timeout)
        self.alive = False


def test_an_idle_stop_that_raises_waits_for_the_output_pumps_before_it_calls_the_process_held(tmp_path, monkeypatch):
    server = make(tmp_path)
    real, items = server.processes._stop, []

    def raises_after(item, force):
        items.append(item)
        real(item, force)
        item.pumps = [_LingeringPump(p) for p in item.pumps]  # the process is gone; its pumps are about to end
        raise OSError("job already closed")
    monkeypatch.setattr(server.processes, "_stop", raises_after)
    out = server.cap.execute([sys.executable, "-c", SILENT], timeout=6, idle_timeout=1)
    for watcher in [t for t in threading.enumerate() if "_watch_idle" in t.name]:
        watcher.join(30)
    assert items and items[0].proc.poll() is not None and items[0].stop_error is None, items[0].stop_error
    assert out["error_type"] == "idle_timeout" and "stop_error" not in out, out


def test_an_idle_stop_that_raises_as_the_process_exits_waits_for_the_pumps_too(tmp_path, monkeypatch):
    server = make(tmp_path)
    real, items = server.processes._stop, []

    def raises_after(item, force):
        items.append(item)
        real(item, force)
        item.proc.wait(10)
        item.pumps = [_LingeringPump(p) for p in item.pumps]
        if len(items) < 2:
            raise OSError("job already closed")
        # Wrapped only after the last try, so the polls _stop itself makes don't count.
        poll, running = item.proc.poll, [True]

        def late_exit():
            # The watcher's first look still sees it running; it is gone by the next.
            if running[0]:
                running[0] = False
                return None
            return poll()
        item.proc.poll = late_exit
        raise OSError("job already closed")
    monkeypatch.setattr(server.processes, "_stop", raises_after)
    server.cap.execute([sys.executable, "-c", SILENT], timeout=6, idle_timeout=1)
    for watcher in [t for t in threading.enumerate() if "_watch_idle" in t.name]:
        watcher.join(30)
    assert items and items[0].stop_error is None, items[0].stop_error


class _EndlessPump:
    """A pump that never ends: each join waits its whole timeout. Only the idle watcher's joins are recorded:
    execute's own join of a process's pumps lands here too, whenever the loaded PC runs it."""

    def __init__(self, timeouts):
        self.timeouts = timeouts

    def is_alive(self):
        return True

    def join(self, timeout=None):
        if "_watch_idle" in threading.current_thread().name:
            self.timeouts.append(timeout)
        time.sleep(timeout or 0)


def test_an_idle_stop_shares_one_deadline_across_the_pumps(tmp_path, monkeypatch):
    server = make(tmp_path)
    real, items, timeouts = server.processes._stop, [], []

    def raises_after(item, force):
        items.append(item)
        real(item, force)
        item.proc.wait(10)
        item.pumps = [_EndlessPump(timeouts), _EndlessPump(timeouts)]
        raise OSError("job already closed")
    monkeypatch.setattr(server.processes, "_stop", raises_after)
    server.cap.execute([sys.executable, "-c", SILENT], timeout=6, idle_timeout=1)
    for watcher in [t for t in threading.enumerate() if "_watch_idle" in t.name]:
        watcher.join(30)
    # The first join may take the whole 1 s deadline, so the second has nothing left (a deadline per pump gives it 1 s).
    assert items and len(timeouts) == 2 and timeouts[0] <= 1 and timeouts[1] <= 0.5, timeouts
    # Something still holds the output, so the failed stop is news.
    assert "job already closed" in items[0].stop_error


class _RecordedPump:
    """A pump that notes each join, so a test can tell whether the idle watcher waited on it."""

    def __init__(self, real, joins):
        self.real, self.joins = real, joins

    def is_alive(self):
        return self.real.is_alive()

    def join(self, timeout=None):
        self.joins.append(timeout)
        self.real.join(timeout)


def test_an_idle_stop_that_raises_while_the_process_runs_does_not_wait_on_its_pumps(tmp_path, monkeypatch):
    server = make(tmp_path)
    joins = []

    def broken(item, force):
        item.pumps = [p if isinstance(p, _RecordedPump) else _RecordedPump(p, joins) for p in item.pumps]
        raise OSError("taskkill missing")
    pid = None
    try:
        with monkeypatch.context() as patch:  # undone before the real stop below
            patch.setattr(server.processes, "_stop", broken)
            pid = server.processes.start([sys.executable, "-c", SILENT], idle_timeout=1)["process_id"]
            deadline = time.monotonic() + 20
            while "stop_error" not in server.processes.status(pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            status = server.processes.status(pid)
            # A live process never ends its pumps: waiting on them only delays the stop_error.
            assert status["state"] == "running" and "taskkill missing" in status["stop_error"] and not joins, (status, joins)
    finally:
        if pid:
            server.processes.stop(pid, True)


def test_execute_whose_idle_stop_is_still_running_keeps_the_command_as_a_process(tmp_path, monkeypatch):
    server = make(tmp_path)
    release = threading.Event()

    def hung(item, force):
        release.wait(30)
    monkeypatch.setattr(server.processes, "_stop", hung)
    out = server.cap.execute([sys.executable, "-c", SILENT], timeout=3, idle_timeout=1)
    try:
        assert out["error_type"] == "idle_timeout" and "process_id" in out and "stop_error" not in out, out
        assert "still in progress" in out["hint"] and f"process stop {out['process_id']}" in out["hint"], out
        assert server.call("process", {"action": "status", "process_id": out["process_id"]})["state"] == "running"
    finally:
        release.set()
        monkeypatch.undo()
        if "process_id" in out:
            server.processes.stop(out["process_id"], True)


def test_execute_counts_no_match_exits_as_success(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hay\n")
    for command in ([GREP, "needle", "a.txt"], [GREP.upper() + ".exe" if os.name == "nt" else GREP, "needle", "a.txt"],
                    f"{GREP} needle a.txt"):
        out = server.cap.execute(command)
        assert out["success"] is True and out["exit_code"] == 1 and out["error_type"] is None, out
        assert "no matches" in out["note"], out
    # Exit 1 with stderr (a missing file) still fails, as does a chain, whose exit code is not grep's own.
    missing = server.cap.execute([GREP, "needle", "missing.txt"])
    assert missing["success"] is False and missing["error_type"] == "process_exit" and "note" not in missing, missing
    chained = server.cap.execute(f"{GREP} needle a.txt && echo found")
    assert chained["success"] is False and "note" not in chained, chained
    if shutil.which("rg"):
        rg = server.cap.execute(["rg", "needle", "a.txt"])
        assert rg["success"] and rg["exit_code"] == 1 and "no matches" in rg["note"], rg
    # git grep and git diff --exit-code/--quiet, also through the git tool.
    (tmp_path / "b.txt").write_text("straw\n")
    diff = server.cap.execute(["git", "diff", "--no-index", "--exit-code", "a.txt", "b.txt"])
    assert diff["success"] and diff["exit_code"] == 1 and "differences found" in diff["note"], diff
    assert server.cap.git("run", ["diff", "--no-index", "--quiet", "a.txt", "b.txt"])["success"]
    grep = server.cap.git("run", ["grep", "--no-index", "needle"])
    assert grep["success"] and grep["exit_code"] == 1 and "no matches" in grep["note"], grep
    # Without --exit-code or --quiet, an exit 1 from git diff is left alone.
    plain = server.cap.execute(["git", "diff", "--no-index", "a.txt", "b.txt"])
    assert plain["success"] is False and "note" not in plain, plain
    # A sequential batch goes on past a no-match search.
    batch = server.call("batch", {"sequential": True, "calls": [
        {"tool": "execute", "arguments": {"command": [GREP, "needle", "a.txt"]}},
        {"tool": "execute", "arguments": {"command": [sys.executable, "-c", "print('next')"]}}]})
    assert batch["stopped_at"] is None and batch["completed"] == 2, batch


@pytest.mark.skipif(os.name != "nt", reason="robocopy is Windows only")
def test_execute_counts_robocopy_info_exits_as_success(tmp_path):
    server = make(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.txt").write_text("x")
    copied = server.cap.execute(["robocopy", "src", "dst"])
    assert copied["success"] and copied["exit_code"] == 1 and "no failure" in copied["note"], copied
    failed = server.cap.execute(["robocopy", "nowhere", "dst"])
    assert failed["success"] is False and failed["exit_code"] >= 8 and "note" not in failed, failed


def test_process_status_notes_a_no_match_exit(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hay\n")
    pid = server.processes.start([GREP, "needle", "a.txt"])["process_id"]
    done = server.processes.wait(pid, wait_ms=20000)
    assert done["exit_code"] == 1 and "no matches" in done["note"], done
    assert "no matches" in server.processes.status(pid)["note"]
    failed = server.processes.start([sys.executable, "-c", "raise SystemExit(1)"])["process_id"]
    assert "note" not in server.processes.wait(failed, wait_ms=20000)


def test_process_status_counts_stderr_the_buffer_dropped(tmp_path):
    # The no-match note needs empty stderr: stderr trimmed from the buffer still counts.
    server = make(tmp_path, process_buffer_bytes=16)
    pid = server.processes.start([GREP, "needle", "missing.txt"])["process_id"]
    done = server.processes.wait(pid, wait_ms=20000)
    assert done["state"] == "exited" and done["exit_code"] and "note" not in done, done


def test_process_status_gives_no_note_while_its_pumps_still_read(tmp_path, monkeypatch):
    from agent_runtime.processes import ProcessManager
    gate, pump = threading.Event(), ProcessManager._pump

    def late_stderr(self, item, pipe, stream):
        # stderr is read only once the gate opens, as when its pump lags the exit.
        if stream == "stderr":
            gate.wait(20)
        pump(self, item, pipe, stream)

    monkeypatch.setattr(ProcessManager, "_pump", late_stderr)
    server = make(tmp_path)
    pid = server.processes.start([GREP, "needle", "missing.txt"])["process_id"]
    try:
        deadline = time.monotonic() + 20
        while server.processes.status(pid)["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        early = server.processes.status(pid)
        assert early["state"] == "exited" and "note" not in early, early
    finally:
        gate.set()
    done = server.processes.wait(pid, wait_ms=20000)
    assert done["exit_code"] and "note" not in done, done


def test_harmless_exit_sees_chains_only_outside_quotes(tmp_path):
    from agent_runtime.processes import harmless_exit
    assert harmless_exit('rg "a|b" f', 1, True) == "exit code 1: no matches"
    assert harmless_exit("rg 'x;y&z' f", 1, True) == "exit code 1: no matches"
    # A line break or a lone & starts another command, whose exit code it is.
    assert harmless_exit("rg foo f\nexit 1", 1, True) is None
    assert harmless_exit("rg foo f & exit 1", 1, True) is None
    assert harmless_exit('rg "foo" f|more', 1, True) is None
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hay\n")
    out = server.cap.execute(f'{GREP} "a|b" a.txt')
    assert out["success"] is True and out["exit_code"] == 1 and "no matches" in out["note"], out


def test_harmless_exit_gives_no_note_when_quotes_are_escaped_or_unpaired(tmp_path):
    from agent_runtime.processes import harmless_exit
    # The \" leaves a lone " behind, so the chain's last command (false) is the one that exited.
    assert harmless_exit('grep "a\\"b" f ; false "c" ; false "d"', 1, True) is None
    # PowerShell's `" is a literal quote: the ; in it is a real separator.
    assert harmless_exit('rg `"a;b`" f', 1, True) is None
    assert harmless_exit("rg don't f", 1, True) is None
    assert harmless_exit('rg "a|b" f', 1, True) == "exit code 1: no matches"
    assert harmless_exit("rg 'x;y&z' f", 1, True) == "exit code 1: no matches"


def test_harmless_exit_reads_a_backslash_before_a_closing_quote_as_part_of_a_path():
    from agent_runtime.processes import harmless_exit
    # \" before a space or the end closes a quoted folder; only \" before more text escapes the quote.
    assert harmless_exit('rg foo "C:\\dir\\"', 1, True) == "exit code 1: no matches"
    assert harmless_exit('robocopy "C:\\a\\" "D:\\b\\"', 1, True).startswith("robocopy exit code 1")
    # Even quotes, so only the escaped-quote rule can refuse it.
    assert harmless_exit('grep "a\\"b\\"c" f', 1, True) is None


def test_harmless_exit_skips_git_options_and_their_values():
    from agent_runtime.processes import harmless_exit
    grep = "exit code 1: no matches"
    assert harmless_exit(["git", "-C", "repo", "-c", "core.pager=cat", "grep", "needle"], 1, False) == grep
    assert harmless_exit(["git", "-c", "x=y", "diff", "--quiet"], 1, False) == "exit code 1: differences found"
    for option in ("--git-dir", "--work-tree", "--namespace"):
        assert harmless_exit(["git", option, "x", "grep", "needle"], 1, False) == grep, option
        assert harmless_exit(["git", f"{option}=x", "grep", "needle"], 1, False) == grep, option
        # The value is not the subcommand, even when it reads like one.
        assert harmless_exit(["git", option, "grep", "log"], 1, False) is None, option


def _read_all_lines(server, pid, **args):
    """Pages of a filtered process read, from 0 until more is false."""
    pages, after = [], 0
    while True:
        page = server.call("process", {"action": "read", "process_id": pid, "after": after, **args})
        pages.append(page)
        after = page["next_after"]
        if not page["more"]:
            return pages


def test_process_read_filters_lines_with_grep_and_max_lines(tmp_path):
    server = make(tmp_path)
    code = ("import sys\nfor n in range(10):\n    print(f'row {n}', flush=True)\n"
            "    print(f'err {n}', file=sys.stderr, flush=True)\nsys.stdout.write('tail without newline')")
    pid = server.processes.start([sys.executable, "-c", code])["process_id"]
    assert server.processes.wait(pid, wait_ms=20000)["state"] == "exited"
    pages = _read_all_lines(server, pid, grep=r"^row [2-7]$|without", max_lines=2)
    assert [[line["text"] for line in page["lines"]] for page in pages] == [
        ["row 2", "row 3"], ["row 4", "row 5"], ["row 6", "row 7"], ["tail without newline"]], pages
    assert all(line["stream"] == "stdout" for page in pages for line in page["lines"])
    assert pages[0]["more"] is True and "stdout" not in pages[0] and "chunks" not in pages[0]
    # Read to the end, nothing is left, the unfinished last line included.
    done = server.call("process", {"action": "read", "process_id": pid, "after": pages[-1]["next_after"], "max_lines": 50})
    assert done["lines"] == [] and done["more"] is False, done
    # max_lines alone pages through both streams, oldest first, each line once.
    every = _read_all_lines(server, pid, max_lines=3)
    texts = [line["text"] for page in every for line in page["lines"]]
    assert sorted(texts) == sorted([f"row {n}" for n in range(10)] + [f"err {n}" for n in range(10)]
                                   + ["tail without newline"]), texts
    assert {line["stream"] for page in every for line in page["lines"] if line["text"].startswith("err")} == {"stderr"}
    assert [t for t in texts if t.startswith("row")] == [f"row {n}" for n in range(10)]
    # Without grep or max_lines, read is unchanged.
    plain = server.call("process", {"action": "read", "process_id": pid})
    assert "row 0" in plain["stdout"] and "err 0" in plain["stderr"] and "lines" not in plain
    for bad in ({"grep": "(unclosed"}, {"max_lines": 0}):
        with pytest.raises(RuntimeFault) as exc:
            server.call("process", {"action": "read", "process_id": pid, **bad})
        assert exc.value.code == "invalid_arguments"


def test_process_read_lines_keeps_an_unfinished_line_until_it_ends(tmp_path):
    server = make(tmp_path)
    code = ("import sys, time\nsys.stdout.write('first\\nhal'); sys.stdout.flush(); time.sleep(1.5)\n"
            "sys.stdout.write('f done\\nnext\\n'); sys.stdout.flush(); time.sleep(30)")
    pid = server.processes.start([sys.executable, "-c", code])["process_id"]
    try:
        assert server.processes.wait(pid, pattern="first", wait_ms=20000)["reason"] == "matched"
        page = server.call("process", {"action": "read", "process_id": pid, "max_lines": 10})
        assert [line["text"] for line in page["lines"]] == ["first"] and page["more"] is False, page
        later = server.call("process", {"action": "read", "process_id": pid, "after": page["next_after"],
                                        "max_lines": 1, "wait_ms": 20000})
        assert [line["text"] for line in later["lines"]] == ["half done"] and later["more"] is True, later
        rest = server.call("process", {"action": "read", "process_id": pid, "after": later["next_after"],
                                       "max_lines": 10})
        assert [line["text"] for line in rest["lines"]] == ["next"] and rest["more"] is False, rest
    finally:
        server.processes.stop(pid, True)


def test_process_read_lines_puts_an_unfinished_last_line_where_it_arrived(tmp_path):
    server = make(tmp_path)
    # stdout's unfinished line comes before stderr's line, then both streams close.
    code = ("import sys, time; sys.stdout.write('abc'); sys.stdout.flush(); time.sleep(0.5); "
            "sys.stderr.write('x\\n'); sys.stderr.flush()")
    pid = server.processes.start([sys.executable, "-c", code])["process_id"]
    assert server.processes.wait(pid, wait_ms=20000)["state"] == "exited"
    page = server.call("process", {"action": "read", "process_id": pid, "max_lines": 10})
    assert [(line["stream"], line["text"]) for line in page["lines"]] == [("stdout", "abc"), ("stderr", "x")], page
    # Cut right after it, the next page goes on with the line that came after.
    first = server.call("process", {"action": "read", "process_id": pid, "max_lines": 1})
    assert [line["text"] for line in first["lines"]] == ["abc"] and first["more"] is True, first
    rest = server.call("process", {"action": "read", "process_id": pid, "after": first["next_after"], "max_lines": 10})
    assert [line["text"] for line in rest["lines"]] == ["x"] and rest["more"] is False, rest


def test_process_read_lines_pages_by_limit_bytes(tmp_path):
    server = make(tmp_path)
    pid = server.processes.start([sys.executable, "-c", "for n in range(6): print(f'line {n:04}')"])["process_id"]
    assert server.processes.wait(pid, wait_ms=20000)["state"] == "exited"
    # 9 bytes a line: 20 hold two lines, not three.
    pages = _read_all_lines(server, pid, max_lines=100, limit_bytes=20)
    assert [[line["text"] for line in page["lines"]] for page in pages] == [
        ["line 0000", "line 0001"], ["line 0002", "line 0003"], ["line 0004", "line 0005"]], pages
    # A line over the limit still comes back, alone.
    one = server.call("process", {"action": "read", "process_id": pid, "max_lines": 100, "limit_bytes": 1})
    assert [line["text"] for line in one["lines"]] == ["line 0000"] and one["more"] is True, one


def test_lines_read_puts_a_closed_streams_unfinished_line_at_the_cursor(tmp_path):
    server = make(tmp_path)
    # stdout's unfinished line has its chunk before the cursor; its stream closes (the parent exits) only after
    # the first read, while a grandchild keeps stderr open and writes x and y.
    grandchild = ("import sys, time\n"
                  "time.sleep(0.5); sys.stderr.write('x\\n'); sys.stderr.flush()\n"
                  "time.sleep(0.5); sys.stderr.write('y\\n'); sys.stderr.flush(); time.sleep(30)")
    code = ("import subprocess, sys, time\n"
            "sys.stdout.write('abc'); sys.stdout.flush()\n"
            f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], stdout=subprocess.DEVNULL,\n"
            "                 stdin=subprocess.DEVNULL)\n"
            "time.sleep(12)")
    pid = server.processes.start([sys.executable, "-c", code])["process_id"]
    try:
        assert server.processes.wait(pid, pattern=r"^y$", wait_ms=20000)["reason"] == "matched"
        first = server.call("process", {"action": "read", "process_id": pid, "max_lines": 1})
        assert [line["text"] for line in first["lines"]] == ["x"] and first["more"] is True, first
        stdout_pump = server.processes._get(pid).pumps[0]
        deadline = time.monotonic() + 20
        while stdout_pump.is_alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        rest = server.call("process", {"action": "read", "process_id": pid, "after": first["next_after"],
                                       "max_lines": 10})
        got = [(line["stream"], line["text"]) for line in rest["lines"]]
        assert got == [("stdout", "abc"), ("stderr", "y")], rest
    finally:
        server.processes.stop(pid, True)


def test_plain_read_with_a_wait_returns_the_rest_of_a_chunk_at_once_and_then_waits(tmp_path):
    server = make(tmp_path)
    # One write, so most likely one chunk: a cursor inside it leaves the rest of it unread.
    pid = server.processes.start([sys.executable, "-c", (
        "import sys, time; sys.stdout.write('Compiled\\nTests passed\\nDone\\n'); sys.stdout.flush(); time.sleep(30)")]
    )["process_id"]
    try:
        first = server.processes.wait(pid, pattern="Compiled", wait_ms=20000)
        assert first["reason"] == "matched", first
        began = time.monotonic()
        rest = server.processes.read(pid, after=first["next_after"], wait_ms=10000)
        assert rest["stdout"].replace("\r\n", "\n") == "Tests passed\nDone\n", rest
        assert time.monotonic() - began < 5
        # Nothing is left now: the next one waits its time.
        began = time.monotonic()
        idle = server.processes.read(pid, after=rest["next_after"], wait_ms=1000)
        assert idle["stdout"] == "" and time.monotonic() - began >= 0.9, idle
        # A lines cursor stops inside the chunk the same way.
        page = server.call("process", {"action": "read", "process_id": pid, "max_lines": 1})
        assert [line["text"] for line in page["lines"]] == ["Compiled"], page
        began = time.monotonic()
        rest = server.processes.read(pid, after=page["next_after"], wait_ms=10000)
        assert rest["stdout"].replace("\r\n", "\n") == "Tests passed\nDone\n", rest
        assert time.monotonic() - began < 5
    finally:
        server.processes.stop(pid, True)


def test_process_plain_read_goes_on_from_a_lines_or_wait_cursor(tmp_path):
    server = make(tmp_path)
    # One write, so most likely one chunk.
    pid = server.processes.start([sys.executable, "-c", (
        "import sys; sys.stdout.write(''.join(f'row {n}\\n' for n in range(5)))")])["process_id"]
    assert server.processes.wait(pid, wait_ms=20000)["state"] == "exited"
    page = server.call("process", {"action": "read", "process_id": pid, "max_lines": 2})
    assert [line["text"] for line in page["lines"]] == ["row 0", "row 1"] and page["more"] is True, page
    plain = server.call("process", {"action": "read", "process_id": pid, "after": page["next_after"]})
    assert plain["stdout"].replace("\r\n", "\n") == "row 2\nrow 3\nrow 4\n", plain
    # From a wait match, a plain read goes on with the line after it.
    pid = server.processes.start([sys.executable, "-c", (
        "import sys, time; sys.stdout.write('Compiled\\nTests passed\\n'); sys.stdout.flush(); time.sleep(30)")])["process_id"]
    try:
        first = server.processes.wait(pid, pattern="Compiled", wait_ms=20000)
        assert first["reason"] == "matched", first
        rest = server.processes.read(pid, after=first["next_after"])
        assert rest["stdout"].replace("\r\n", "\n") == "Tests passed\n", rest
    finally:
        server.processes.stop(pid, True)
    # An unfinished line a plain read showed does not come again after a wait that matched nothing.
    pid = server.processes.start([sys.executable, "-c", (
        "import sys, time; sys.stdout.write('abc'); sys.stdout.flush(); time.sleep(30)")])["process_id"]
    try:
        shown = server.processes.read(pid, wait_ms=10000)
        assert shown["stdout"] == "abc", shown
        idle = server.processes.wait(pid, pattern="never", after=shown["next_after"], wait_ms=300)
        assert idle["reason"] == "timeout", idle
        assert server.processes.read(pid, after=idle["next_after"])["stdout"] == ""
    finally:
        server.processes.stop(pid, True)


def test_tools_list_marks_only_the_searches_read_only(tmp_path):
    # A host may ask less before a call that changes nothing; every other tool can write, run or stop something.
    tools = make(tmp_path).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert {tool["name"] for tool in tools if tool.get("annotations", {}).get("readOnlyHint")} == {"search", "multi_search"}


def test_a_json_string_argument_may_hold_raw_line_breaks(tmp_path):
    # Models often send an array as a JSON string whose strings hold real line breaks, which strict JSON refuses.
    path = tmp_path / "x.txt"
    path.write_text("a\nb\n")
    make(tmp_path).call("filesystem", {"action": "multi_edit", "path": str(path),
                                       "edits": '[{"old_text": "a\nb", "new_text": "c\nd"}]'})
    assert path.read_text() == "c\nd\n"


def test_a_json_string_argument_that_is_not_json_says_why(tmp_path):
    with pytest.raises(RuntimeFault) as exc:
        make(tmp_path).call("filesystem", {"action": "multi_edit", "path": str(tmp_path / "x.txt"),
                                           "edits": '[{"old_text": "C:\\Users", "new_text": "x"}]'})
    assert exc.value.code == "invalid_arguments"
    assert "edits: expected an array (a JSON list), got " in exc.value.message
    assert "(not valid JSON: Invalid \\escape" in exc.value.message


def test_an_argv_array_with_shell_true_goes_through_the_shell(tmp_path):
    # It used to fail with an internal error. Its items reach the shell as words, so && works.
    out = make(tmp_path).call("execute", {"command": ["echo", "one", "&&", "echo", "two"], "shell": True})
    assert out["success"], out
    assert out["stdout"].split() == ["one", "two"]
    # It is a shell command, so allow_shell_commands false refuses it as it refuses a string.
    with pytest.raises(RuntimeFault) as exc:
        make(tmp_path, allow_shell_commands=False).call("execute", {"command": ["echo", "x"], "shell": True})
    assert exc.value.code == "shell_denied"


@pytest.mark.parametrize("shell", ["cmd", "powershell", "pwsh"] if os.name == "nt" else ["sh"])
def test_an_argv_array_with_shell_true_hands_each_item_on_as_one_word(tmp_path, shell):
    # Quotes, spaces, an empty item and a trailing backslash reach the program as they are, while && still works.
    # cmd used to get the quotes in its line escaped as \", which it doesn't read, and Windows PowerShell 5.1 dropped
    # the quotes inside an item and an empty one.
    if shell == "pwsh" and not find_pwsh():
        pytest.skip("needs pwsh")
    items = ["", "a b", "C:\\dir with space\\", "it's", "plain"]
    if shell != "cmd":
        items += ['say "hi"', '{"a":1}', 'x\\"y']
    server = make(tmp_path)
    server.cfg.default_shell = shell
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment
    out = server.call("execute", {"command": [sys.executable, "-c", "import sys, json; print(json.dumps(sys.argv[1:]))",
                                              *items, "&&", "echo", "done"], "shell": True})
    assert out["success"], out
    lines = out["stdout"].splitlines()
    assert json.loads(lines[0]) == items and lines[-1].strip() == "done"
    if shell == "cmd":
        # cmd reads every quote as its own, and a line break ends its command, so an item holding one is refused
        # rather than let the && after it be quoted, or cut the line short.
        for item in ('x\\"y', "a\nb", "a\rb"):
            with pytest.raises(RuntimeFault) as exc:
                server.call("execute", {"command": ["echo", item], "shell": True})
            assert exc.value.code == "invalid_command" and "double quote or a line break" in exc.value.message


@pytest.mark.skipif(os.name != "nt", reason="cmd shims are a Windows thing")
def test_an_argv_array_runs_a_cmd_shim_found_on_path(tmp_path, monkeypatch):
    # npx, npm and tsc are .cmd shims on Windows: an argv array naming one used to fail with "Program not found".
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "lf-shim.cmd").write_text("@echo shim %*\r\n")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    server = make(tmp_path)
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment  # cmd.exe needs more than PATH
    out = server.call("execute", {"command": ["lf-shim", "one", "two words"]})
    assert out["success"], out
    assert out["stdout"].strip() == 'shim one "two words"'
    # cmd.exe would read & | < > ^ % and quotes in an argument as its own syntax.
    with pytest.raises(RuntimeFault) as exc:
        server.call("execute", {"command": ["lf-shim", "a&b"]})
    assert exc.value.code == "invalid_command" and "lf-shim.cmd" in exc.value.message


@pytest.mark.skipif(os.name != "nt", reason="cmd shims are a Windows thing")
def test_a_cmd_shim_whose_path_holds_cmd_syntax_is_refused(tmp_path, monkeypatch):
    # cmd.exe would run what follows the & in the folder's name as a command of its own.
    tools = tmp_path / "R&D"
    tools.mkdir()
    (tools / "lf-shim.cmd").write_text("@echo shim %*\r\n")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    with pytest.raises(RuntimeFault) as exc:
        make(tmp_path).call("execute", {"command": ["lf-shim", "one"]})
    assert exc.value.code == "invalid_command" and "in its path" in exc.value.message


@pytest.mark.skipif(os.name != "nt", reason="cmd shims are a Windows thing")
def test_a_cmd_script_named_with_its_extension_is_checked_too(tmp_path, monkeypatch):
    # By name with .cmd or .bat (any case, and with the trailing spaces or dots Windows drops), or by its path, it
    # runs through cmd.exe all the same: "a&ver" used to run ver.
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "lf-shim.cmd").write_text("@echo shim %*\r\n")
    (tools / "lf-other.bat").write_text("@echo bat %*\r\n")
    risky = tmp_path / "R&D"
    risky.mkdir()
    (risky / "lf-other.cmd").write_text("@echo other %*\r\n")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    server = make(tmp_path)
    server.cfg.inherit_environment = Config(str(tmp_path)).inherit_environment
    assert server.call("execute", {"command": ["lf-shim.cmd", "one"]})["stdout"].strip() == "shim one"
    assert server.call("execute", {"command": ["lf-other.bat", "one"]})["stdout"].strip() == "bat one"
    for command, said in ((["lf-shim.cmd", "a&ver"], "in its arguments"), ([str(tools / "lf-shim.cmd"), "a|b"], "in its arguments"),
                          ([str(risky / "lf-other.cmd"), "one"], "in its path"), (["LF-SHIM.CMD", "a&b"], "in its arguments"),
                          (["lf-other.bat", "a&b"], "in its arguments"), (["lf-shim.cmd ", "a&b"], "in its arguments"),
                          ([str(tools / "lf-shim.cmd") + " .", "a&b"], "in its arguments")):
        with pytest.raises(RuntimeFault) as exc:
            server.call("execute", {"command": command})
        assert exc.value.code == "invalid_command" and said in exc.value.message, command


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe is a Windows thing")
def test_a_missing_cmd_shell_names_itself(tmp_path, monkeypatch):
    missing = str(tmp_path / "no such" / "cmd.exe")
    monkeypatch.setenv("COMSPEC", missing)
    with pytest.raises(RuntimeFault) as exc:
        make(tmp_path).call("execute", {"command": "echo hi"})
    assert exc.value.code == "command_not_found" and exc.value.message.startswith(f"Program not found: {missing}.")
