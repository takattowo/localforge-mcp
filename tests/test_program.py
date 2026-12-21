"""The program tool: a Python program that calls LocalForge tools in this server."""
import json
import os
import sys
import time
from pathlib import Path

import pytest
from agent_runtime.config import Config
from agent_runtime.errors import RuntimeFault
from test_runtime import make


def run(server, code, **arguments):
    return server.call("program", {"code": code, **arguments})


def test_program_limits_and_concurrency_come_from_the_config(tmp_path):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path)}))
    cfg = Config.load(str(path))
    assert (cfg.program_timeout_seconds, cfg.program_max_timeout_seconds, cfg.program_max_calls) == (120, 280, 5000)
    # A running program holds one pool slot, so there are more of them.
    assert cfg.max_concurrency == 16
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "program_timeout_seconds": 30,
                                "program_max_timeout_seconds": 60, "program_max_calls": 7}))
    cfg = Config.load(str(path))
    assert (cfg.program_timeout_seconds, cfg.program_max_timeout_seconds, cfg.program_max_calls) == (30, 60, 7)
    for key in ("program_timeout_seconds", "program_max_timeout_seconds", "program_max_calls"):
        path.write_text(json.dumps({"workspace_root": str(tmp_path), key: 0}))
        with pytest.raises(ValueError, match=f"{key} must be positive"):
            Config.load(str(path))


def test_program_returns_its_value_and_prints_to_logs(tmp_path):
    server = make(tmp_path)
    assert run(server, "return 1 + 1") == {"ok": True, "value": 2, "calls": []}
    body = run(server, "print('a', 2)\nprint('b', end='')\nprint('c\\nd')\nx = 3")
    # No return gives None; each printed line is one log entry.
    assert body == {"ok": True, "value": None, "logs": ["a 2", "bc", "d"], "calls": []}
    # Sets and tuples come back as lists.
    assert run(server, "return {'s': {1}, 't': (1, 2)}")["value"] == {"s": [1], "t": [1, 2]}


def test_program_chains_tool_calls_and_counts_the_completed_ones(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one\ntwo\n")
    body = run(server, f"""
hits = lf.search(query="two", path={str(tmp_path)!r})
lines = [m["line"] for f in hits["results"] for m in f["matches"]]
read = lf.filesystem(action="read", path={str(tmp_path / "a.txt")!r}, line_start=2, line_end=2)
return lines, read["content"]
""")
    assert body["value"] == [[2], "2\ttwo"]
    # A completed call is only counted: the program already has its result.
    assert body["completed"] == {"search": 1, "filesystem": 1}
    assert body["calls"] == [] and list(body)[-2:] == ["completed", "calls"]


def test_a_refused_call_raises_and_a_failed_command_returns_success_false(tmp_path):
    server = make(tmp_path, require_absolute_paths=True)
    body = run(server, f"""
try:
    lf.filesystem(action="read", path="a.txt")
except LocalForgeError as e:
    refused = [e.type, e.message]
res = lf.execute(command=[{sys.executable!r}, "-c", "raise SystemExit(3)"], cwd={str(tmp_path)!r})
return refused, res["success"], res["exit_code"]
""")
    assert body["ok"], body
    (code, message), success, exit_code = body["value"]
    assert code == "relative_path" and "absolute" in message
    assert (success, exit_code) == (False, 3)
    # Both show in the call rows, with their input; neither is counted as completed.
    assert [(c["tool"], c["status"]) for c in body["calls"]] == [("filesystem", "error"), ("execute", "error")]
    assert body["calls"][0]["input"] == '{"action":"read","path":"a.txt"}'
    assert "completed" not in body
    # Uncaught, the refusal ends the program.
    body = run(server, 'x = 1\nlf.filesystem(action="read", path="a.txt")')
    assert not body["ok"] and body["error"]["kind"] == "ToolFailure"
    assert body["error"]["message"].startswith("LocalForgeError: relative_path: ")
    assert body["error"]["message"].endswith("(line 2)")
    assert [c["status"] for c in body["calls"]] == ["error"]


def test_a_failing_program_says_what_went_wrong_and_where(tmp_path):
    server = make(tmp_path)
    # An empty program, or one with only comments, is a no-op.
    for code in ("", "  \n", "# nothing to do\n"):
        assert run(server, code) == {"ok": True, "value": None, "calls": []}, repr(code)
    assert run(server, "x = 1\nreturn x / 0") == {
        "ok": False, "error": {"kind": "ExecutionFailure", "message": "ZeroDivisionError: division by zero (line 2)"},
        "calls": []}
    body = run(server, "x = 1\nreturn (")
    assert body["error"]["kind"] == "ParseError" and "(line 2)" in body["error"]["message"]
    # The program's own frames give the line, not the runner's.
    body = run(server, "def f():\n    raise KeyError('k')\n\nf()")
    assert body["error"]["message"] == "KeyError: 'k' (line 2)"
    with pytest.raises(RuntimeFault) as bad:
        run(server, 5)
    assert bad.value.code == "invalid_arguments"


def test_programs_reach_every_tool_but_program(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one\n")
    body = run(server, f"""
names = sorted(vars(lf))
both = lf.batch(calls=[{{"tool": "workspace", "arguments": {{"action": "get"}}}},
                       {{"tool": "todo", "arguments": {{"action": "get"}}}}])
found = lf.multi_search(searches=[{{"query": "one", "path": {str(tmp_path)!r}}}])
try:
    lf.search({{"query": "one"}})
except TypeError as e:
    positional = str(e)
return names, [r["index"] for r in both["results"] if "result" in r], len(found["results"]), positional
""")
    names, ran, found, positional = body["value"]
    assert names == ["batch", "execute", "filesystem", "git", "mcp", "multi_search", "process", "search", "todo",
                     "workspace"]
    assert ran == [0, 1] and found == 1
    assert "keyword arguments" in positional
    assert body["completed"] == {"batch": 1, "multi_search": 1}
    # Nor does batch run a program.
    out = server.call("batch", {"calls": [{"tool": "program", "arguments": {"code": "return 1"}}]})
    assert out["results"][0]["error"] == {"code": "invalid_arguments", "message": "batch cannot nest program calls"}


def test_processes_are_shared_with_direct_calls(tmp_path):
    server = make(tmp_path)
    child = [sys.executable, "-c", "print('READY', flush=True)"]
    started = run(server, f'return lf.process(action="start", command={child!r}, process_id="from-program")')
    assert started["value"]["process_id"] == "from-program"
    waited = server.call("process", {"action": "wait", "process_id": "from-program", "pattern": "READY"})
    assert "READY" in waited["tail"]
    server.call("process", {"action": "start", "command": child, "process_id": "direct"})
    waited = run(server, 'return lf.process(action="wait", process_id="direct", pattern="READY")["tail"]')
    assert "READY" in waited["value"]


def test_tools_list_describes_program_with_its_limits(tmp_path):
    tools = {t["name"]: t for t in make(tmp_path).tools()}
    program = tools["program"]
    text = program["description"]
    # Quick cuts tool descriptions at about 2,048 characters.
    assert len(text) <= 1900, len(text)
    assert "Limits: 120 s (timeout_seconds, up to 280), 5000 calls" in text
    assert "(default 120, max 280)" in program["inputSchema"]["properties"]["timeout_seconds"]["description"]
    for rule in ("lf.filesystem", "LocalForgeError", "success False", "keep(name=value)", "unique session",
                 "print()", "os.system", "or return less"):
        assert rule in text, rule
    assert program["inputSchema"]["required"] == ["code"]
    # A default over the most a program may ask for is advertised as that most, which is what a run gets.
    tools = {t["name"]: t for t in make(tmp_path, program_timeout_seconds=90, program_max_timeout_seconds=60,
                                         program_max_calls=7).tools()}
    assert "Limits: 60 s (timeout_seconds, up to 60), 7 calls" in tools["program"]["description"]
    # Like batch and multi_search, it needs advanced_features.
    off = make(tmp_path, advanced_features=False)
    assert "program" not in {t["name"] for t in off.tools()}
    with pytest.raises(RuntimeFault) as missing:
        run(off, "return 1")
    assert missing.value.code == "tool_not_found"


def test_a_failed_program_is_an_error_result(tmp_path):
    server = make(tmp_path)

    def call(code):
        return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "program", "arguments": {"code": code}}})["result"]

    ok, failed = call("return 'fine'"), call("raise ValueError('nope')")
    assert "isError" not in ok and json.loads(ok["content"][0]["text"])["value"] == "fine"
    assert failed["isError"] is True and json.loads(failed["content"][0]["text"])["error"]["kind"] == "ExecutionFailure"


def test_kept_values_are_variables_in_later_programs_as_copies(tmp_path):
    server = make(tmp_path)
    # keep() saves at once: the values outlive a program that fails afterwards.
    first = run(server, "files = ['a', 'b']\nkeep(files=files, n=2)\nfiles.append('c')\nraise RuntimeError('boom')")
    assert not first["ok"] and first["kept"] == ["files", "n"]
    body = run(server, "return files, n")
    assert body["value"] == [["a", "b"], 2] and body["kept"] == ["files", "n"]
    # A program may still use a kept name for its own variable.
    assert run(server, "n = 5\nreturn n")["value"] == 5
    # Pickled, so types come back as they were.
    run(server, "import datetime\nkeep(seen={'a', 'b'}, deep={'s': frozenset([1])}, day=datetime.date(2026, 11, 27))")
    body = run(server, "return type(seen).__name__, sorted(seen), type(deep['s']).__name__, day.isoformat()")
    assert body["value"] == ["set", ["a", "b"], "frozenset", "2026-11-27"]


def test_each_session_has_its_own_kept_values(tmp_path):
    server = make(tmp_path)
    run(server, "keep(x='a')", session="task-a")
    run(server, "keep(x='default')")
    assert run(server, "return x", session="task-a")["value"] == "a"
    assert run(server, "return x")["value"] == "default"
    other = run(server, "return 'x' in globals()", session="task-b")
    # An empty session adds no kept field.
    assert other["value"] is False and "kept" not in other


def test_forget_drops_one_value_or_all_of_the_session(tmp_path):
    server = make(tmp_path)
    run(server, "keep(a=1, b=2, c=3)")
    # Values are bound when a program starts, so forget() shows from the next one.
    run(server, "forget('a')")
    assert run(server, "return 'a' in globals(), b")["value"] == [False, 2]
    assert run(server, "return 0")["kept"] == ["b", "c"]
    cleared = run(server, "forget()\nreturn b")
    assert cleared["value"] == 2 and "kept" not in cleared
    assert run(server, "return 'b' in globals()")["value"] is False


def test_forget_takes_several_names(tmp_path):
    server = make(tmp_path)
    run(server, "keep(a=1, b=2, c=3)")
    run(server, "forget('a', 'c')")
    assert run(server, "return 0")["kept"] == ["b"]


def test_keep_refuses_names_programs_already_have(tmp_path):
    server = make(tmp_path)
    for name in ("lf", "keep", "forget", "print", "LocalForgeError", "list", "__name__", "1x", "a-b", "if"):
        body = run(server, f"try:\n    keep(fine=1, **{{{name!r}: 2}})\nexcept ValueError as e:\n    return str(e)")
        assert f'"{name}"' in body["value"] and "pick another" in body["value"], body
        # Nothing in that call is kept.
        assert "kept" not in body
    body = run(server, "try:\n    keep({'a': 1})\nexcept TypeError as e:\n    return str(e)")
    assert "keep(name=value)" in body["value"]


def test_keep_refuses_what_the_program_defined_and_what_cannot_be_pickled(tmp_path):
    server = make(tmp_path)
    body = run(server, """
def f():
    pass

class C:
    def m(self):
        pass

out = []
for value in (f, C, C(), lambda: 1, [f], {"m": C().m}):
    try:
        keep(v=value)
    except TypeError as e:
        out.append(str(e))
try:
    import threading
    keep(lock=threading.Lock())
except TypeError as e:
    out.append(str(e))
return out
""")
    *defined, lock = body["value"]
    assert len(defined) == 6 and all("define it again in the next program" in m for m in defined), defined
    assert lock.startswith('keep: "lock" can\'t be pickled: ') and "lock" in lock[30:]
    assert "kept" not in body
    # A module's own function is kept by reference.
    run(server, "import os.path\nkeep(join=os.path.join)")
    assert run(server, "return join('a', 'b')")["value"] == os.path.join("a", "b")


def test_kept_values_past_the_cap_drop_the_oldest_across_sessions(tmp_path, monkeypatch):
    import pickle
    from agent_runtime import program
    size = len(pickle.dumps("x" * 10, pickle.HIGHEST_PROTOCOL))
    # Room for two such values.
    monkeypatch.setattr(program, "KEEP_BYTES", size * 2 + size // 2)
    server = make(tmp_path)
    run(server, "keep(a='x' * 10)", session="one")
    run(server, "keep(b='x' * 10)", session="two")
    # Setting a again makes it the newest.
    run(server, "keep(a='x' * 10)", session="one")
    third = run(server, "keep(c='x' * 10)\nreturn 0", session="one")
    assert third["kept"] == ["a", "c"]
    assert run(server, "return 'b' in globals()", session="two")["value"] is False
    big = run(server, "try:\n    keep(d='x' * 1000)\nexcept ValueError as e:\n    return str(e)", session="one")
    assert f"over the {size * 2 + size // 2}-byte cap" in big["value"] and big["kept"] == ["a", "c"]


def test_the_call_limit_stops_the_program(tmp_path):
    server = make(tmp_path, program_max_calls=2)
    body = run(server, "for _ in range(5):\n    lf.todo(action='get')\nreturn 'done'")
    assert not body["ok"] and body["error"]["kind"] == "ToolCallLimitExceeded"
    # A failed run has no value, so every call keeps its row: the model must see which side effects happened.
    assert "completed" not in body and [c["status"] for c in body["calls"]] == ["completed", "completed"]
    # Catching the stop does not let the program go on calling.
    body = run(server, "for _ in range(5):\n    try:\n        lf.todo(action='get')\n    except BaseException:\n        pass\n"
                       "return 'swallowed'")
    assert body["error"]["kind"] == "ToolCallLimitExceeded" and len(body["calls"]) == 2


def test_a_timeout_stops_a_loop_of_calls_and_a_pure_python_loop(tmp_path):
    # todo get is fast enough to reach 5000 calls in a second.
    server = make(tmp_path, program_timeout_seconds=1, program_max_calls=10 ** 9)
    for code in ("while True:\n    lf.todo(action='get')",
                 "while True:\n    pass",
                 # except Exception does not catch the stop.
                 "while True:\n    try:\n        x = [1] * 10\n    except Exception:\n        pass"):
        started = time.monotonic()
        body = run(server, code)
        assert time.monotonic() - started < 4, code
        assert body["error"]["kind"] == "TimeoutExceeded", body


def test_a_program_can_ask_for_more_time_up_to_the_most(tmp_path):
    server = make(tmp_path, program_timeout_seconds=1, program_max_timeout_seconds=3)

    def timed(**arguments):
        started = time.monotonic()
        body = run(server, "while True:\n    pass", **arguments)
        return body["error"]["kind"], time.monotonic() - started

    (by_default, default_s), (asked, asked_s), (capped, capped_s) = timed(), timed(timeout_seconds=2), timed(timeout_seconds=60)
    assert by_default == asked == capped == "TimeoutExceeded"
    # Wide gaps between the three limits, so a busy machine doesn't make this flaky.
    assert default_s < 1.8 and 1.9 <= asked_s < 2.8 and 2.9 <= capped_s < 4.5, (default_s, asked_s, capped_s)


def test_the_reply_comes_back_at_the_limit_while_a_call_or_a_blocking_call_runs_on(tmp_path):
    server = make(tmp_path, program_timeout_seconds=1)
    sleeper = [sys.executable, "-c", "import time; time.sleep(4)"]
    started = time.monotonic()
    body = run(server, f"lf.execute(command={sleeper!r}, timeout=10)\nreturn 1")
    assert time.monotonic() - started < 3.5
    # The call still runs in LocalForge; the program stops waiting for it.
    assert body["error"]["kind"] == "TimeoutExceeded" and [c["status"] for c in body["calls"]] == ["interrupted"]
    started = time.monotonic()
    body = run(server, "import time\ntime.sleep(3)\nreturn 1")
    assert time.monotonic() - started < 2.9 and body["error"]["kind"] == "TimeoutExceeded"
    # A call a program's own thread still runs when the program returns shows as interrupted.
    body = run(server, f"import threading, time\nthreading.Thread(target=lambda: lf.execute(command={sleeper!r})).start()\n"
                       "time.sleep(0.5)\nreturn 'left early'")
    assert body["value"] == "left early" and [c["status"] for c in body["calls"]] == ["interrupted"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_limit_also_covers_turning_the_value_into_json_and_a_finished_program_makes_no_calls(tmp_path):
    server = make(tmp_path, program_timeout_seconds=1)
    started = time.monotonic()
    body = run(server, "class Slow:\n    def __str__(self):\n        while True:\n            pass\n\nreturn Slow()")
    assert time.monotonic() - started < 4 and body["error"]["kind"] == "TimeoutExceeded"
    # A thread the program left behind can't call tools once the program has returned.
    body = run(server, "import threading, time\n\ndef later():\n    time.sleep(0.5)\n"
                       "    lf.todo(action='add', title='after the reply')\n\nthreading.Thread(target=later).start()\nreturn 1")
    assert body["ok"]
    time.sleep(1.5)
    assert server.call("todo", {"action": "get"})["todos"] == []


def _reply_bytes(body):
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())


def test_a_reply_over_the_cap_is_saved_whole_and_comes_back_as_its_path_and_a_preview(tmp_path, monkeypatch):
    from agent_runtime import program
    monkeypatch.setattr(program, "REPLY_BYTES", 1000)
    server = make(tmp_path)
    run(server, "keep(x=1)")
    body = run(server, "return 'x' * 5000")
    assert _reply_bytes(body) <= 1000 and body["ok"] and body["kept"] == ["x"]
    saved = Path(body["spilled"]["path"]).read_text(encoding="utf-8")
    assert body["spilled"]["bytes"] == len(saved.encode()) and json.loads(saved)["value"] == "x" * 5000
    assert len(body["preview"]) > 500 and saved.startswith(body["preview"])
    # The saved reply is under the read roots, so the model can read it.
    assert server.call("filesystem", {"action": "stat", "path": body["spilled"]["path"]})["size"] > 5000
    # A failing program that spills keeps its error at the top level.
    body = run(server, "print('x' * 5000)\nraise RuntimeError('boom')")
    assert _reply_bytes(body) <= 1000 and not body["ok"] and body["spilled"]["path"]
    assert body["error"]["kind"] == "ExecutionFailure" and "boom" in body["error"]["message"]


def test_a_spilled_reply_keeps_the_calls_that_fit_and_counts_the_rest(tmp_path, monkeypatch):
    from agent_runtime import program
    monkeypatch.setattr(program, "REPLY_BYTES", 2000)
    server = make(tmp_path)
    # Every other call fails, so half keep a row and the rest are only counted.
    body = run(server, """
for i in range(20):
    if i % 2:
        try:
            lf.filesystem(action="stat", path="missing-" + "\u65e5\u672c\u8a9e" * 40)
        except LocalForgeError:
            pass
    else:
        lf.todo(action="get")
return "\u65e5\u672c" * 3000
""")
    assert _reply_bytes(body) <= 2000 and body["ok"] and body["completed"] == {"todo": 10}
    assert len(body["calls"]) + body.get("calls_omitted", 0) == 10 and body["calls"]
    assert all(row["status"] == "error" for row in body["calls"])
    assert json.loads(Path(body["spilled"]["path"]).read_text(encoding="utf-8"))["value"] == "\u65e5\u672c" * 3000
    # A failed run keeps every row, still within the cap.
    limited = make(tmp_path, program_max_calls=40)
    body = run(limited, "while True:\n    lf.todo(action='get')")
    assert _reply_bytes(body) <= 2000 and body["error"]["kind"] == "ToolCallLimitExceeded"
    assert len(body["calls"]) + body["calls_omitted"] == 40


def test_a_spilled_reply_shows_the_first_and_last_calls_and_a_short_preview(tmp_path, monkeypatch):
    from agent_runtime import program
    monkeypatch.setattr(program, "PREVIEW_BYTES", 300)
    monkeypatch.setattr(program, "REPLY_BYTES", 3000)
    server = make(tmp_path, program_max_calls=200)
    body = run(server, "while True:\n    lf.todo(action='get')")
    assert body["error"]["kind"] == "ToolCallLimitExceeded" and body["spilled"]["path"]
    # The whole list is in the saved file; the reply shows its two ends.
    assert len(body["calls"]) == 10 and body["calls_omitted"] == 190
    saved = json.loads(Path(body["spilled"]["path"]).read_text(encoding="utf-8"))
    assert body["calls"] == saved["calls"][:5] + saved["calls"][-5:]
    assert len(body["preview"].encode()) <= 300


def test_only_the_newest_spill_keep_saved_files_are_kept(tmp_path, monkeypatch):
    from agent_runtime import capabilities, program
    monkeypatch.setattr(program, "REPLY_BYTES", 1000)
    # Pinned: the real SPILL_KEEP (500) would need 500 files here.
    monkeypatch.setattr(capabilities, "SPILL_KEEP", 100)
    server = make(tmp_path)
    spill = Path(server.cap.spill_dir)
    for i in range(105):
        old = spill / f"lf-old-{i:03}.json"
        old.write_text("{}")
        os.utime(old, (1_000_000_000 + i, 1_000_000_000 + i))
    (spill / "notes.json").write_text("{}")
    path = Path(run(server, "return 'x' * 5000")["spilled"]["path"])
    left = {item.name for item in spill.iterdir()}
    assert len([name for name in left if name.startswith("lf-")]) == 100
    assert path.name in left and path.name.startswith("lf-program-result-") and "notes.json" in left
    assert "lf-old-005.json" not in left and "lf-old-006.json" in left


def test_a_reply_that_cannot_be_saved_is_an_internal_error_within_the_cap(tmp_path, monkeypatch):
    from agent_runtime import program
    monkeypatch.setattr(program, "REPLY_BYTES", 1000)
    server = make(tmp_path)

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(server.cap, "spill", broken)
    body = run(server, "for _ in range(30):\n    lf.todo(action='get')\nreturn 'x' * 5000")
    assert _reply_bytes(body) <= 1000 and not body["ok"]
    assert body["error"]["kind"] == "InternalError" and "disk full" in body["error"]["message"]


def test_prints_past_the_log_cap_are_dropped_with_a_warning(tmp_path, monkeypatch):
    from agent_runtime import program
    monkeypatch.setattr(program, "LOG_CHARS", 10)
    body = run(make(tmp_path), "for _ in range(5):\n    print('abc')")
    assert body["logs"] == ["abc", "abc"] and body["warnings"] == ["logs: over 10 characters, later prints dropped"]


def _tools_call(server, request_id, name, arguments):
    return server.handle({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}})


def _cancel(server, request_id):
    return server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                          "params": {"requestId": request_id, "reason": "user"}})


def test_a_cancelled_program_stops_and_gets_no_reply(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    server = make(tmp_path)
    started = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(_tools_call, server, 7, "program", {"code": "keep(y=2)\nwhile True:\n    pass"})
        time.sleep(0.5)
        assert _cancel(server, 7) is None
        # MCP: a cancelled request gets no reply.
        assert future.result(timeout=10) is None
    assert time.monotonic() - started < 5
    # keep() ran before the cancel, so its value stays.
    assert run(server, "return y")["value"] == 2
    # A cancel for a finished or unknown request is ignored.
    assert _cancel(server, 7) is None and _cancel(server, "nope") is None
    assert _tools_call(server, 7, "program", {"code": "return 3"})["result"]["content"][0]["text"].startswith('{"ok":true')


def test_run_stdio_cancels_a_program_even_when_every_worker_is_busy(tmp_path, monkeypatch):
    import io
    server = make(tmp_path, max_concurrency=1)
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "program", "arguments": {"code": "while True:\n    pass"}}},
             # Read at once, so it can come before the call starts: it still counts.
             {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
             {"jsonrpc": "2.0", "id": 2, "method": "ping"}]

    class _FakeStdin:
        buffer = io.BytesIO("".join(json.dumps(line) + "\n" for line in lines).encode())

    monkeypatch.setattr(sys, "stdin", _FakeStdin())
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    started = time.monotonic()
    server.run_stdio()
    assert time.monotonic() - started < 10
    assert [json.loads(line)["id"] for line in out.getvalue().splitlines()] == [2]


def test_a_request_cancelled_while_it_waits_for_a_worker_never_runs(tmp_path, monkeypatch):
    import io
    server = make(tmp_path, max_concurrency=1)
    ran = tmp_path / "ran.txt"
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "program", "arguments": {"code": "import time\ntime.sleep(1)"}}},
             # Queued behind the program on the only worker, then cancelled before it starts.
             {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "execute", "arguments": {
                  "command": [sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]}}},
             {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}},
             # Not JSON-RPC 2.0: refused, and nothing is left behind for it.
             {"jsonrpc": "1.0", "id": 3, "method": "tools/call", "params": {"name": "todo"}}]

    class _FakeStdin:
        buffer = io.BytesIO("".join(json.dumps(line) + "\n" for line in lines).encode())

    monkeypatch.setattr(sys, "stdin", _FakeStdin())
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    server.run_stdio()
    replies = {reply["id"]: reply for reply in map(json.loads, out.getvalue().splitlines())}
    assert sorted(replies) == [1, 3] and replies[3]["error"]["code"] == -32600
    assert not ran.exists() and server._cancels == {}


def test_a_program_is_one_call_log_line_after_its_calls(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    run(server, "lf.todo(action='get')\nreturn 1")
    run(server, "raise ValueError('secret-ish')")
    text = log.read_text(encoding="utf-8")
    # Like a batch: its calls first, then itself; a program that fails is logged as failed.
    lines = list(map(json.loads, text.splitlines()))
    assert [(line["tool"], line["result"]) for line in lines] == [
        ("todo", "ok"), ("program", "ok"), ("program", "failed")]
    # A call inside a program logs its action; the program itself has none.
    assert [line.get("action") for line in lines] == ["get", None, None]
    # Never the code or what it returned.
    assert "secret-ish" not in text and "lf.todo" not in text


def test_the_stdio_server_runs_programs_and_keeps_stdout_for_replies(tmp_path):
    import subprocess
    config = tmp_path / "lf.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "spill_dir": str(tmp_path / "spill"),
                                  "checkpoint_dir": str(tmp_path / "ck"), "advanced_features": True, "lsp": False}))
    (tmp_path / "a.txt").write_bytes(b"one\n")
    code = f"""
import pprint, sys
print("to logs")
sys.stdout.write("stray write\\n")
pprint.pprint({{"stray": "pprint"}})
return lf.filesystem(action="read", path={str(tmp_path / "a.txt")!r})["content"]
"""

    def call(request_id, arguments):
        return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"name": "program", "arguments": arguments}}

    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                call(3, {"code": code}),
                # Without the cancel this would run for the default 120 s.
                call(4, {"code": "while True:\n    pass"}),
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 4}}]
    err = tmp_path / "server.err"
    with open(err, "wb") as err_file:
        # A hidden console of its own, so the live server's console code page is untouched.
        server = subprocess.Popen([sys.executable, "-m", "agent_runtime.server"],
                                  cwd=str(Path(__file__).resolve().parent.parent),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_file,
                                  env={**os.environ, "LOCALFORGE_CONFIG": str(config)},
                                  creationflags=0x08000000 if os.name == "nt" else 0)
        started = time.monotonic()
        out, _ = server.communicate("".join(json.dumps(m) + "\n" for m in messages).encode(), timeout=60)
    assert server.returncode == 0 and time.monotonic() - started < 30
    # Every stdout line is a JSON-RPC message: the program's stray writes went to stderr.
    replies = {reply["id"]: reply for reply in map(json.loads, out.decode().splitlines())}
    assert "stray write" in err.read_text(encoding="utf-8", errors="replace")
    assert "program" in {tool["name"] for tool in replies[2]["result"]["tools"]}
    body = json.loads(replies[3]["result"]["content"][0]["text"])
    assert body["value"] == "one\n" and body["logs"] == ["to logs"], body
    # The cancelled call gets no reply.
    assert sorted(replies) == [1, 2, 3]
