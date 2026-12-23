import io
import itertools
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_runtime import lsp


# --- specs and resolution ---

def test_default_specs_cover_the_three_languages():
    specs = lsp.default_specs()
    py, ts, cs = specs["python"], specs["typescript"], specs["csharp"]
    assert py.argv == ["basedpyright-langserver", "--stdio"]
    assert py.extensions == [".py", ".pyi"]
    assert (py.startup_timeout, py.ready_timeout, py.edit_wait, py.query_timeout, py.idle_timeout) == (15, 30, 3, 5, 600)
    assert ts.argv == ["typescript-language-server", "--stdio"]
    assert ".tsx" in ts.extensions and ".cts" in ts.extensions
    assert (ts.ready_timeout, ts.edit_wait, ts.idle_timeout) == (60, 2, 300)
    assert cs.argv == ["csharp-ls"] and cs.extensions == [".cs"]
    assert (cs.ready_timeout, cs.query_timeout, cs.idle_timeout) == (90, 15, 300)
    assert cs.opt_in and not py.opt_in and not ts.opt_in
    assert "*.sln" in cs.root_markers and "pyproject.toml" in py.root_markers


def test_resolve_command_missing_program_is_unavailable():
    spec = lsp.ServerSpec(language="x", argv=["no-such-langserver-xyz", "--stdio"], install_hint="pip install xyz")
    argv, reason = lsp.resolve_command(spec)
    assert argv is None
    assert "no-such-langserver-xyz" in reason and "pip install xyz" in reason


def test_resolve_command_override_path(tmp_path):
    exe = tmp_path / ("server.exe" if os.name == "nt" else "server")
    exe.write_text("")
    spec = lsp.ServerSpec(language="x", argv=["server", "--stdio"])
    argv, reason = lsp.resolve_command(spec, {"x": str(exe)})
    assert reason is None
    assert argv == [str(exe), "--stdio"]


def test_resolve_command_override_missing_file(tmp_path):
    spec = lsp.ServerSpec(language="x", argv=["server"])
    argv, reason = lsp.resolve_command(spec, {"x": str(tmp_path / "nope.exe")})
    assert argv is None and "nope.exe" in reason


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe shims are Windows only")
def test_resolve_command_cmd_shim_runs_through_cmd(tmp_path):
    shim = tmp_path / "server.cmd"
    shim.write_text("@echo off\n")
    ok, reason = lsp.resolve_command(lsp.ServerSpec(language="x", argv=["server", "--stdio"]), {"x": str(shim)})
    assert reason is None
    assert ok[:2] == ["cmd.exe", "/c"] and ok[2:] == [str(shim), "--stdio"]
    # Windows drops trailing spaces and dots from a file name, so one named so is a shim all the same.
    named, reason = lsp.resolve_command(lsp.ServerSpec(language="x", argv=["server", "--stdio"]), {"x": str(shim) + " ."})
    assert reason is None and named[:2] == ["cmd.exe", "/c"]
    for bad in ["a&b", "a|b", "a<b", "a>b", "a^b", "%PATH%", 'a"b']:
        argv, reason = lsp.resolve_command(lsp.ServerSpec(language="x", argv=["server", bad]), {"x": str(shim)})
        assert argv is None and "cmd.exe" in reason, bad


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe shims are Windows only")
def test_resolve_command_cmd_shim_path_with_cmd_syntax(tmp_path):
    spec = lsp.ServerSpec(language="x", argv=["server", "--stdio"])
    for folder, allowed in [("R&D", False), ("a (x86)", False), ("b @c", False), ("plain(1)", True)]:
        shim = tmp_path / folder / "server.cmd"  # ( ) and @ only matter with a space
        shim.parent.mkdir()
        shim.write_text("@echo off\n")
        argv, reason = lsp.resolve_command(spec, {"x": str(shim)})
        allowed = allowed and " " not in str(shim)  # a space in tmp_path makes ( ) matter too
        assert (argv is not None) == allowed, folder
        assert allowed or "cmd.exe" in reason


def test_resolve_tsserver_walks_up_then_configured(tmp_path):
    project = tmp_path / "repo" / "packages" / "app"
    project.mkdir(parents=True)
    configured = tmp_path / "ts5" / "tsserver.js"
    configured.parent.mkdir()
    configured.write_text("")
    # nothing in node_modules: the configured path
    path, reason = lsp.resolve_tsserver(project, configured)
    assert (path, reason) == (str(configured), None)
    # node_modules higher up wins over the configured path
    found = tmp_path / "repo" / "node_modules" / "typescript" / "lib" / "tsserver.js"
    found.parent.mkdir(parents=True)
    found.write_text("")
    path, reason = lsp.resolve_tsserver(project, configured)
    assert Path(path) == found and reason is None


def test_resolve_tsserver_unavailable(tmp_path):
    path, reason = lsp.resolve_tsserver(tmp_path, tmp_path / "missing.js")
    assert path is None
    assert "install TypeScript 5.x in the project, or set the lsp_tsserver config key" in reason


SDKS = "10.0.101 [C:\\dotnet\\sdk]\n10.0.105 [C:\\dotnet\\sdk]\n10.0.204 [C:\\dotnet\\sdk]\n11.0.101 [C:\\dotnet\\sdk]\n"


def _global_json(folder, version, roll=None):
    sdk = {"version": version}
    if roll:
        sdk["rollForward"] = roll
    (folder / "global.json").write_text(json.dumps({"sdk": sdk}))


def test_check_dotnet_sdk_latest_feature_within_major(tmp_path):
    _global_json(tmp_path, "10.0.100", "latestFeature")
    sub = tmp_path / "src"
    sub.mkdir()
    calls = []
    version, reason = lsp.check_dotnet_sdk(sub, lambda argv: calls.append(argv) or SDKS)
    assert (version, reason) == ("10.0.204", None)
    assert calls == [["dotnet", "--list-sdks"]]


def test_check_dotnet_sdk_major_mismatch(tmp_path):
    _global_json(tmp_path, "10.0.100", "latestFeature")
    version, reason = lsp.check_dotnet_sdk(tmp_path, lambda argv: "11.0.101 [C:\\dotnet\\sdk]\n")
    assert version is None
    assert "10.0.100" in reason and "11.0.101" in reason and "latestFeature" in reason


@pytest.mark.parametrize("pin, roll, want", [
    ("10.0.101", None, "10.0.101"),            # the default is patch: the pinned one when installed
    ("10.0.101", "patch", "10.0.101"),
    ("10.0.102", "patch", "10.0.105"),         # else the latest patch of its band
    ("10.0.101", "latestPatch", "10.0.105"),
    ("10.0.101", "feature", "10.0.105"),       # lowest band at or above, then its latest patch
    ("10.0.200", "feature", "10.0.204"),
    ("10.0.106", "feature", "10.0.204"),       # band up
    ("10.0.101", "minor", "10.0.105"),
    ("10.0.101", "latestMinor", "10.0.204"),
    ("10.0.101", "major", "10.0.105"),
    ("10.0.101", "latestMajor", "11.0.101"),
    ("10.0.101", "disable", "10.0.101"),
    ("10.0.102", "disable", None),
])
def test_check_dotnet_sdk_roll_forward(tmp_path, pin, roll, want):
    _global_json(tmp_path, pin, roll)
    version, reason = lsp.check_dotnet_sdk(tmp_path, lambda argv: SDKS)
    assert version == want
    assert (reason is None) == (want is not None)


def test_check_dotnet_sdk_exact_patch_and_nearest_global_json(tmp_path):
    _global_json(tmp_path, "11.0.101")
    inner = tmp_path / "inner"
    inner.mkdir()
    _global_json(inner, "10.0.105", "patch")
    assert lsp.check_dotnet_sdk(inner, lambda argv: SDKS) == ("10.0.105", None)


def test_check_dotnet_sdk_without_global_json_or_dotnet(tmp_path):
    assert lsp.check_dotnet_sdk(tmp_path, lambda argv: SDKS) == ("11.0.101", None)

    def missing(argv):
        raise FileNotFoundError("dotnet")
    version, reason = lsp.check_dotnet_sdk(tmp_path, missing)
    assert version is None and "dotnet" in reason


def test_global_json_comments_and_bad_values(tmp_path):
    gj = tmp_path / "global.json"
    gj.write_text('{\n // pinned\n "sdk": {"version": "10.0.105", /* why */ "rollForward": "disable",'
                  ' "note": "a//b /* c */"}\n}')
    assert lsp.check_dotnet_sdk(tmp_path, lambda argv: SDKS) == ("10.0.105", None)
    for text, words in [('{"sdk": "x"}', "sdk"), ('{"sdk": {"version": 10}}', "version"),
                        ('{"sdk": {"version": "10.0.100", "rollForward": ["a"]}}', "rollForward"),
                        ('{"sdk": {"version": "10.0.100", "rollForward": "sideways"}}', "rollForward"),
                        ("{nope", "cannot read")]:
        gj.write_text(text)
        version, reason = lsp.check_dotnet_sdk(tmp_path, lambda argv: SDKS)
        assert version is None and words in reason, text


def test_default_run_survives_bad_bytes():
    out = lsp._default_run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'10.0.100 [\\x81\\xff]\\n')"])
    assert out.startswith("10.0.100 [")


def test_find_solution(tmp_path):
    assert lsp.find_solution(tmp_path) is None
    (tmp_path / "App.csproj").write_text("")
    assert lsp.find_solution(tmp_path) is None
    (tmp_path / "App.slnx").write_text("")
    assert lsp.find_solution(tmp_path) == tmp_path / "App.slnx"


# --- URIs and positions ---

def test_uri_round_trip(tmp_path):
    f = tmp_path / "dir with space" / "a.py"
    uri = lsp.path_to_uri(f)
    assert uri.startswith("file:///") and "%20" in uri
    assert lsp.uri_key(uri) == lsp.uri_key(lsp.path_to_uri(str(f)))
    assert Path(lsp.uri_key(uri)) == Path(os.path.normcase(str(f.resolve())))


@pytest.mark.skipif(os.name != "nt", reason="drive letters and case folding are Windows only")
def test_uri_key_windows_case_and_quoted_colon():
    assert lsp.uri_key("file:///d%3A/Repo/Src/A.py") == lsp.uri_key("file:///D:/repo/src/a.py")
    assert lsp.uri_key("file:///D:/repo/./src/../src/a.py") == "d:\\repo\\src\\a.py"


@pytest.mark.skipif(os.name != "nt", reason="drive letters and UNC paths are Windows only")
def test_uri_key_localhost_and_unc():
    local = os.path.normcase("D:\\x\\a.py")
    assert lsp.uri_key("file://localhost/D:/x/a.py") == lsp.uri_key("file:///D:/x/a.py") == local
    assert lsp.uri_key("file://server/share/a.py") == os.path.normcase("\\\\server\\share\\a.py")


def test_uri_key_leaves_other_schemes():
    assert lsp.uri_key("untitled:Untitled-1") == "untitled:Untitled-1"


def test_utf16_columns_with_emoji():
    line = "a😀b = é😀😀x"
    # a=0, 😀=1-2, b=3, ' '=4, '='=5, ' '=6, é=7, 😀=8-9, 😀=10-11, x=12
    assert lsp.utf16_column(line, 2) == 3
    assert lsp.utf16_column(line, line.index("x")) == 12
    assert lsp.utf16_column(line, len(line)) == 13
    for i in range(len(line) + 1):
        assert lsp.char_index(line, lsp.utf16_column(line, i)) == i
    assert lsp.char_index(line, 2) == 2  # inside the emoji's surrogate pair: the char after it
    assert lsp.char_index(line, 99) == len(line)


def test_find_symbol_whole_words_and_occurrence():
    line = "foo = foobar(foo, _foo, foo)"
    assert lsp.find_symbol(line, "foo") == 0
    assert lsp.find_symbol(line, "foo", 2) == 13
    assert lsp.find_symbol(line, "foo", 3) == 24
    assert lsp.find_symbol(line, "foo", 4) is None
    assert lsp.find_symbol(line, "foobar") == 6
    assert lsp.find_symbol(line, "bar") is None


# --- framing and the fake server ---

FAKE = Path(__file__).with_name("fake_lsp_server.py")


class Chunky(io.RawIOBase):
    """A raw stream that hands out at most 3 bytes per read, like a pipe under load."""

    def __init__(self, data):
        self.data, self.pos = data, 0

    def readable(self):
        return True

    def readinto(self, buf):
        n = min(3, len(buf), len(self.data) - self.pos)
        buf[:n] = self.data[self.pos:self.pos + n]
        self.pos += n
        return n


def test_framing_split_reads_and_multibyte_bodies():
    first = {"jsonrpc": "2.0", "method": "x", "params": {"text": "é😀 ünïcode"}}
    second = {"jsonrpc": "2.0", "id": 7, "result": ["😀" * 50]}
    data = lsp.encode_message(first) + b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n" \
        + lsp.encode_message(second)
    stream = Chunky(data)
    assert lsp.read_message(stream) == first
    assert lsp.read_message(stream) == second
    assert lsp.read_message(stream) is None


def test_framing_eof_inside_a_body():
    data = lsp.encode_message({"jsonrpc": "2.0", "method": "x"})
    assert lsp.read_message(Chunky(data[:-2])) is None


def scenario(tmp_path, **keys):
    keys.setdefault("log", str(tmp_path / "fake.log"))
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(keys), encoding="utf-8")
    return [sys.executable, "-u", str(FAKE), str(path)]


def read_log(tmp_path):
    path = tmp_path / "fake.log"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_fake_server_answers_initialize(tmp_path):
    argv = scenario(tmp_path, capabilities={"hoverProvider": True})
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        proc.stdin.write(lsp.encode_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
        proc.stdin.flush()
        reply = lsp.read_message(proc.stdout)
        assert reply["id"] == 1 and reply["result"]["capabilities"] == {"hoverProvider": True}
        proc.stdin.write(lsp.encode_message({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(5) == 0
    finally:
        proc.kill()
        proc.communicate()
    assert [e.get("method") for e in read_log(tmp_path)] == ["initialize", "exit"]


# --- the client ---

def wait_until(predicate, timeout=30):  # it returns when the predicate holds: a fake server's Python start can take seconds under load
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "condition not met in time"
        time.sleep(0.02)


def logged(tmp_path, method):
    return [e for e in read_log(tmp_path) if e.get("method") == method]


@pytest.fixture
def make(tmp_path):
    made = []

    def make(settings=None, **keys):
        client = lsp.LspClient(scenario(tmp_path, **keys), tmp_path, settings=settings,
                               initialization_options={"opt": 1})
        made.append(client)
        client.start(10)
        return client
    yield make
    for client in made:
        client.close()


def test_initialize_declares_capabilities(make, tmp_path):
    client = make(capabilities={"hoverProvider": True})
    assert client.server_capabilities == {"hoverProvider": True}
    assert not client.pull_diagnostics
    wait_until(lambda: logged(tmp_path, "initialized"))
    assert [e["method"] for e in read_log(tmp_path)] == ["initialize", "initialized"]
    params = logged(tmp_path, "initialize")[0]["params"]
    caps = params["capabilities"]
    assert caps["general"]["positionEncodings"] == ["utf-16"]
    td = caps["textDocument"]
    assert td["synchronization"]["didSave"] is True and td["synchronization"]["dynamicRegistration"] is False
    assert td["publishDiagnostics"]["versionSupport"] is True
    assert td["diagnostic"]["dynamicRegistration"] is True
    assert td["hover"]["contentFormat"] == ["markdown", "plaintext"]
    assert td["documentSymbol"]["hierarchicalDocumentSymbolSupport"] is True
    for key in ("definition", "references", "implementation", "callHierarchy"):
        assert key in td
    assert caps["window"]["workDoneProgress"] is True
    ws = caps["workspace"]
    assert ws["configuration"] is True and ws["workspaceFolders"] is True and "symbol" in ws
    assert params["rootUri"] == lsp.path_to_uri(tmp_path)
    assert params["workspaceFolders"][0]["uri"] == params["rootUri"]
    assert params["initializationOptions"] == {"opt": 1} and params["processId"] == os.getpid()


def test_static_diagnostic_provider_means_pull(make):
    assert make(capabilities={"diagnosticProvider": {"interFileDependencies": False}}).pull_diagnostics


def test_request_results_and_errors(make):
    client = make(responses={"textDocument/hover": {"contents": "hi"}},
                  errors={"textDocument/definition": {"code": -32801, "message": "content modified"}})
    assert client.request("textDocument/hover", {}, 5) == {"contents": "hi"}
    with pytest.raises(lsp.LspError) as e:
        client.request("textDocument/definition", {}, 5)
    assert e.value.kind == "error" and e.value.code == -32801 and "content modified" in str(e.value)


def test_timeout_sends_cancel_request(make, tmp_path):
    client = make(delays={"slow/op": 5.0})  # the bounds below only have to tell a 0.2 s timeout from waiting the 5 s out
    started = time.monotonic()
    with pytest.raises(lsp.LspError) as e:
        client.request("slow/op", {}, 0.2)
    assert e.value.kind == "timeout" and time.monotonic() - started < 4
    wait_until(lambda: logged(tmp_path, "$/cancelRequest"))
    assert logged(tmp_path, "$/cancelRequest")[0]["params"] == {"id": logged(tmp_path, "slow/op")[0]["id"]}


def test_server_death_fails_pending_requests(make):
    client = make(crash_after=2, stderr=["boom on stderr"])  # initialize, initialized, then the crash
    started = time.monotonic()
    with pytest.raises(lsp.LspError) as e:
        client.request("textDocument/hover", {}, 10)
    assert e.value.kind == "dead" and time.monotonic() - started < 5
    assert "boom on stderr" in str(e.value) and client.dead
    with pytest.raises(lsp.LspError) as e:
        client.request("textDocument/hover", {}, 10)
    assert e.value.kind == "dead"


class BlockingStdin(io.RawIOBase):
    """Server stdin whose writes block until released, like a server that stopped reading."""

    def __init__(self):
        self.entered, self.release, self.written = threading.Event(), threading.Event(), []

    def writable(self):
        return True

    def write(self, data):
        self.entered.set()
        self.release.wait(5)
        self.written.append(bytes(data))
        return len(data)


class FakeProc:
    def __init__(self):
        read_end, self._write_end = os.pipe()
        self.stdin, self.stdout, self.stderr = BlockingStdin(), open(read_end, "rb"), io.BytesIO()
        self.pid, self.returncode = 0, None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        if self.returncode is None:
            self.returncode = -9
            os.close(self._write_end)


def test_request_given_up_in_the_queue_is_never_written(tmp_path):
    proc = FakeProc()
    ticks = itertools.count()
    # Time stands still until the writer is stuck on the first write, then each look moves it 1 s.
    clock = lambda: next(ticks) if proc.stdin.entered.is_set() else 0  # noqa: E731
    client = lsp.LspClient(["fake"], tmp_path, spawn=lambda argv, cwd, env: (proc, proc.kill), clock=clock)
    client.connect()
    try:
        for method in ("first", "second"):
            with pytest.raises(lsp.LspError) as e:
                client.request(method, {}, 0.5)
            assert e.value.kind == "timeout"
        proc.stdin.release.set()
        wait_until(lambda: len(proc.stdin.written) >= 2)
        time.sleep(0.2)
        sent = [lsp.read_message(io.BytesIO(data)) for data in proc.stdin.written]
        assert [m["method"] for m in sent] == ["first", "$/cancelRequest"]
        assert sent[1]["params"] == {"id": sent[0]["id"]}
    finally:
        client.close()


# --- server requests, notifications, progress, close ---

def test_answers_server_requests(make, tmp_path):
    settings = {"python": {"analysis": {"typeCheckingMode": "basic"}}}
    client = make(settings=settings, after_initialized=[
        {"id": 1, "method": "workspace/configuration",
         "params": {"items": [{"section": "python.analysis"}, {"section": "nope"}, {}]}},
        {"id": 2, "method": "client/registerCapability", "params": {"registrations": [
            {"id": "w1", "method": "workspace/didChangeWatchedFiles", "registerOptions": {"watchers": []}}]}},
        {"id": 3, "method": "window/workDoneProgress/create", "params": {"token": "t"}},
        {"id": 4, "method": "workspace/workspaceFolders"},
        {"id": 5, "method": "window/showMessageRequest", "params": {"type": 1, "message": "?"}},
        {"id": 6, "method": "client/unregisterCapability", "params": {"unregisterations": [
            {"id": "w1", "method": "workspace/didChangeWatchedFiles"}]}},
        {"id": 7, "method": "custom/unknown"}])
    wait_until(lambda: len([e for e in read_log(tmp_path) if "reply_to" in e]) == 7)
    replies = {e["reply_to"]: e for e in read_log(tmp_path) if "reply_to" in e}
    assert replies[1]["result"] == [{"typeCheckingMode": "basic"}, None, settings]
    for i in (2, 3, 5, 6):
        assert replies[i]["result"] is None and replies[i]["error"] is None
    assert replies[4]["result"] == client.folders()
    assert replies[7]["error"]["code"] == -32601
    assert client.registrations == {} and not client.pull_diagnostics


def test_refresh_requests_are_acknowledged(make, tmp_path):
    # basedpyright's node process dies on an error reply to workspace/diagnostic/refresh
    client = make(after_initialized=[{"id": 1, "method": "workspace/diagnostic/refresh"},
                                     {"id": 2, "method": "workspace/semanticTokens/refresh"}])
    wait_until(lambda: len([e for e in read_log(tmp_path) if "reply_to" in e]) == 2)
    assert [(e["result"], e["error"]) for e in read_log(tmp_path) if "reply_to" in e] == [(None, None)] * 2
    assert client.diagnostics_refreshed == 1


def test_pull_registration_is_recorded(make):
    client = make(pull=True)
    assert client.wait_for(lambda: client.pull_diagnostics, 5)
    assert client.registrations["pull-1"]["method"] == "textDocument/diagnostic"


def publish(uri, version, diagnostics):
    return {"method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "version": version, "diagnostics": diagnostics}}


def test_push_diagnostics_stored_with_version(make, tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    uri = lsp.path_to_uri(f)
    # Servers answer with file:///d%3A/... for file:///D:/...
    sent = "file:///" + uri[8].lower() + "%3A" + uri[10:] if os.name == "nt" else uri
    diag = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
            "message": "bad", "severity": 1}
    client = make(after_initialized=[publish(sent, 2, []), publish(sent, 3, [diag])],
                  send_on={"textDocument/didOpen": [publish("$uri", "$version", [diag, diag])]})
    key = lsp.uri_key(uri)
    assert client.wait_for(lambda: client.diagnostics.get(key, {}).get("version") == 3, 5)
    entry = client.diagnostics[key]
    assert entry["diagnostics"] == [diag] and entry["uri"] == sent and entry["seq"] == client.diagnostics_seq == 2
    client.notify("textDocument/didOpen", {"textDocument": {
        "uri": uri, "languageId": "python", "version": 5, "text": f.read_text()}})
    assert client.wait_for(lambda: client.diagnostics[key]["version"] == 5, 5)
    assert len(client.diagnostics[key]["diagnostics"]) == 2 and client.diagnostics[key]["seq"] == 3


def progress(token, value):
    return {"method": "$/progress", "params": {"token": token, "value": value}}


def test_progress_tracking(make):
    client = make(after_initialized=[
        progress("t2", {"kind": "begin", "title": "Indexing"}),
        progress("t2", {"kind": "end", "message": "done"}),
        progress("t1", {"kind": "begin", "title": "Loading", "message": "0/2"}),
        progress("t1", {"kind": "report", "message": "1/2", "percentage": 50})],
        send_on={"custom/finish": [progress("t1", {"kind": "end"})]})
    assert client.wait_for(lambda: "1/2" in client.progress_text(), 5)
    assert client.progress_active()
    assert client.progress_text() == "Loading: 1/2"
    assert client.progress["t2"]["done"] and client.progress["t2"]["message"] == "done"
    client.request("custom/finish", {}, 5)  # the end goes out before the answer
    assert not client.progress_active()
    assert client.progress_text() == "Loading: 1/2"  # the last known text stays


def test_logs_and_stderr_rings(make):
    client = make(stderr=["warming up"], after_initialized=[
        {"method": "window/logMessage", "params": {"type": 3, "message": "hello"}},
        {"method": "window/showMessage", "params": {"type": 1, "message": "oops"}}])
    assert client.wait_for(lambda: len(client.logs) == 2 and client.stderr, 5)
    assert list(client.logs) == ["info: hello", "error: oops"]
    assert client.stderr[0] == "warming up"


def test_report_or_end_for_an_unknown_token_is_ignored(make):
    client = make(after_initialized=[progress("x", {"kind": "report", "message": "m"}),
                                     progress("y", {"kind": "end"}), progress("z", {"kind": "begin"})])
    wait_until(lambda: "z" in client.progress)
    assert set(client.progress) == {"z"}


def test_finished_tokens_are_pruned_and_reports_after_end_do_not_reopen(make):
    client = make(after_initialized=[
        progress("t1", {"kind": "begin", "title": "A"}), progress("t1", {"kind": "end"}),
        progress("t2", {"kind": "begin", "title": "B"}), progress("t2", {"kind": "end"}),
        progress("t2", {"kind": "report", "message": "late"}),
        progress("t3", {"kind": "begin", "title": "C"}), progress("t3", {"kind": "end"}),
        {"method": "window/logMessage", "params": {"type": 3, "message": "sentinel"}}])
    assert client.wait_for(lambda: client.logs, 5)
    assert set(client.progress) == {"t2", "t3"}  # finished ones go, except the newest before a begin
    assert client.progress["t2"]["done"] and not client.progress_active()


def process_alive(pid):
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


@pytest.mark.skipif(os.name != "nt", reason="job objects are Windows only")
def test_kill_tree_reaches_an_orphaned_grandchild(tmp_path):
    # The base interpreter: a venv's python.exe is a launcher that starts the real one before the job is set,
    # which is a race default_spawn shares with LocalForge's other job users.
    python = getattr(sys, "_base_executable", None) or sys.executable
    # The child waits for "go" on stdin, sent once default_spawn has returned with the job set.
    script = ("import subprocess, sys, time; sys.stdin.readline(); "
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); print(p.pid, flush=True)")
    proc, kill_tree = lsp.default_spawn([python, "-c", script], str(tmp_path), None)
    try:
        proc.stdin.write(b"go\n")
        proc.stdin.flush()
        grandchild = int(proc.stdout.readline())
        assert proc.wait(10) == 0 and process_alive(grandchild)  # its parent is gone
    finally:
        kill_tree()
    wait_until(lambda: not process_alive(grandchild))


def test_wait_for_uses_the_clock(tmp_path):
    proc = FakeProc()
    ticks = itertools.count(0, 10)
    client = lsp.LspClient(["fake"], tmp_path, spawn=lambda argv, cwd, env: (proc, proc.kill),
                           clock=lambda: next(ticks))
    client.connect()
    try:
        started = time.monotonic()
        assert client.wait_for(lambda: False, 5) is False
        assert time.monotonic() - started < 3  # a real wait would take 5 s
    finally:
        client.close()


def test_close_kills_a_server_that_ignores_shutdown_and_exit(make, tmp_path):
    client = make(ignore_exit=True, delays={"shutdown": 30})
    started = time.monotonic()
    client.close()
    assert time.monotonic() - started < 15  # about 5 s by design: the bound only has to beat a hang under load
    assert client.proc.poll() is not None and client.dead
    assert logged(tmp_path, "shutdown") and logged(tmp_path, "exit")  # exit even after shutdown timed out


def test_unencodable_params_fail_only_that_call(make):
    client = make(responses={"textDocument/hover": {"contents": "hi"}})
    for bad in ({"x": object()}, {"x": "\ud800"}):
        with pytest.raises(lsp.LspError) as e:
            client.request("textDocument/hover", bad, 1)
        assert e.value.kind == "error" and "encode" in str(e.value)
        with pytest.raises(lsp.LspError, match="encode"):
            client.notify("x/y", bad)
    assert client.request("textDocument/hover", {}, 5) == {"contents": "hi"} and not client.dead


def test_notify_after_death_raises_dead(make):
    client = make(crash_after=2)
    client.notify("x/y")  # the crash
    assert client.wait_for(lambda: client.dead, 5)
    with pytest.raises(lsp.LspError) as e:
        client.notify("x/y")
    assert e.value.kind == "dead"


class BrokenStdin(io.RawIOBase):
    def writable(self):
        return True

    def write(self, data):
        raise RuntimeError("pipe trouble")


def test_any_write_failure_kills_the_client(tmp_path):
    proc = FakeProc()
    proc.stdin = BrokenStdin()
    client = lsp.LspClient(["fake"], tmp_path, spawn=lambda argv, cwd, env: (proc, proc.kill))
    client.connect()
    try:
        with pytest.raises(lsp.LspError) as e:
            client.request("x", {}, 5)
        assert e.value.kind == "dead" and "cannot write" in str(e.value) and "pipe trouble" in str(e.value)
    finally:
        client.close()


def test_a_server_that_stops_reading_is_dead(tmp_path):
    proc = FakeProc()
    client = lsp.LspClient(["fake"], tmp_path, spawn=lambda argv, cwd, env: (proc, proc.kill))
    client.connect()
    try:
        with pytest.raises(lsp.LspError) as e:
            for _ in range(1100):  # the writer is stuck on the first; the rest queue up
                client.notify("x/y", {})
        assert e.value.kind == "dead" and "stopped reading" in str(e.value)
    finally:
        proc.stdin.release.set()
        client.close()


def test_bad_server_requests_get_invalid_params(make, tmp_path):
    make(after_initialized=[
        {"id": 1, "method": "workspace/configuration", "params": {"items": [None]}},
        {"id": 2, "method": "client/registerCapability", "params": {"registrations": [{"method": "x"}]}},
        {"id": 3, "method": "workspace/configuration", "params": "nope"}])
    wait_until(lambda: len([e for e in read_log(tmp_path) if "reply_to" in e]) == 3)
    assert [(e["reply_to"], e["error"]["code"]) for e in read_log(tmp_path) if "reply_to" in e] == [
        (1, -32602), (2, -32602), (3, -32602)]


def test_unreadable_frame_is_skipped_but_bad_length_is_fatal(make):
    log = lsp.encode_message({"jsonrpc": "2.0", "method": "window/logMessage",
                              "params": {"type": 3, "message": "still here"}}).decode()
    client = make(raw=["Content-Length: 5\r\n\r\n{bad}", log, "Content-Length: abc\r\n\r\n{}"])
    assert client.wait_for(lambda: client.dead, 5)
    assert list(client.logs) == ["info: still here"] and "unreadable" in client.dropped
    assert "framing" in client.dead


def test_connect_after_close_spawns_nothing(tmp_path):
    spawned = []
    client = lsp.LspClient(["no-such-server"], tmp_path, spawn=lambda *args: spawned.append(args))
    client.close()
    with pytest.raises(lsp.LspError, match="closed before it started"):
        client.connect()
    assert spawned == []


def test_start_fails_cleanly(tmp_path):
    for keys, timeout, kind in [({"errors": {"initialize": {"code": -32603, "message": "no"}}}, 10, "error"),
                                ({"delays": {"initialize": 3}}, 0.5, "timeout")]:
        client = lsp.LspClient(scenario(tmp_path, **keys), tmp_path)
        with pytest.raises(lsp.LspError) as e:
            client.start(timeout)
        assert e.value.kind == kind and client.dead
    client = lsp.LspClient([str(tmp_path / "no-such-server.exe")], tmp_path)
    with pytest.raises(lsp.LspError) as e:
        client.start(1)
    assert e.value.kind == "dead" and "cannot start" in str(e.value)


# --- the manager ---

def fake_spec(tmp_path, language="python", extensions=(".py",), root_markers=(), **keys):
    return lsp.ServerSpec(language=language, argv=scenario(tmp_path, **keys), extensions=list(extensions),
                          root_markers=list(root_markers), query_timeout=2)


def missing_spec(language="python", ext=".py", markers=("pyproject.toml",)):
    return lsp.ServerSpec(language=language, argv=["no-such-langserver-xyz"], extensions=[ext],
                          root_markers=list(markers))


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class StepClock:
    """A clock that moves on by step at every reading: a wait loop on it ends after a set number of
    readings on any box (the lock waits read it about twice per 50 ms poll, the client once)."""

    def __init__(self, step=0.05):
        self.now, self.step, self._lock = 0.0, step, threading.Lock()

    def __call__(self):
        with self._lock:
            self.now += self.step
            return self.now


def touch(path, text="x = 1\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))  # no \r\n on Windows
    return path


def real(path):
    return str(path.resolve())


@pytest.fixture
def manager(tmp_path):
    made = []

    def manager(specs, roots=None, **kw):
        m = lsp.LspManager(roots or [tmp_path], specs=specs, **kw)
        made.append(m)
        return m
    yield manager
    for m in made:
        m.close_all()


def ok(m, path):
    wait_until(lambda: m.ensure(path)["status"] == "ok", 15)  # a loaded laptop can take over 5 s


def test_root_by_markers_globs_and_workspace_root(manager, tmp_path):
    ws = tmp_path / "ws"
    touch(tmp_path / "pyproject.toml", "")  # above the workspace root: never reached
    touch(ws / "proj" / "pyproject.toml", "")
    m = manager({"python": missing_spec()}, [ws])
    assert m.ensure(touch(ws / "proj" / "pkg" / "a.py"))["root"] == real(ws / "proj")
    loose = m.ensure(touch(ws / "other" / "deep" / "B.PY"))  # no marker up to the root: the root's top folder
    assert (loose["language"], loose["root"]) == ("python", real(ws / "other"))
    assert m.ensure(touch(ws / "top.py"))["root"] == real(ws)  # a file right in the root keeps the root
    assert m.ensure(touch(tmp_path / "elsewhere" / "c.py"))["root"] == real(tmp_path)  # markers up first
    lone = manager({"python": missing_spec(markers=("no-such-marker-xyz",))}, [ws])
    assert lone.ensure(tmp_path / "elsewhere" / "c.py")["root"] == real(tmp_path / "elsewhere")
    touch(ws / "app" / "App.sln", "")
    cs = manager({"csharp": missing_spec("csharp", ".cs", ["*.sln"])}, [ws], opt_in={"csharp": [str(ws)]})
    assert cs.ensure(touch(ws / "app" / "src" / "Main.cs", "class A {}\n"))["root"] == real(ws / "app")


def test_unavailable_without_a_spec_or_a_command(manager, tmp_path):
    m = manager({"python": missing_spec()})
    r = m.ensure(touch(tmp_path / "notes.xyz", ""))
    assert r["status"] == "unavailable" and "no language server for .xyz" in r["reason"]
    r = m.ensure(touch(tmp_path / "a.py"))  # resolved inline: unavailable on the first call
    assert (r["status"], r["state"], r["language"]) == ("unavailable", "unavailable", "python")
    assert "no-such-langserver-xyz" in r["reason"]
    assert m.ensure(tmp_path / "a.py")["reason"] == r["reason"]  # kept until restart


def test_typescript_without_tsserver_is_unavailable(manager, tmp_path):
    r = manager({"typescript": fake_spec(tmp_path, "typescript", [".ts"])}).ensure(touch(tmp_path / "a.ts"))
    assert r["status"] == "unavailable" and "tsserver" in r["reason"]
    assert not logged(tmp_path, "initialize")


def test_an_error_while_resolving_is_unavailable_at_once(manager, tmp_path, monkeypatch):
    def unreadable(root, configured=None):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(lsp, "resolve_tsserver", unreadable)
    r = manager({"typescript": fake_spec(tmp_path, "typescript", [".ts"])}).ensure(touch(tmp_path / "a.ts"))
    assert (r["status"], r["reason"]) == ("unavailable", "PermissionError: [Errno 13] Access is denied")


def test_tsserver_path_goes_in_initialization_options(manager, tmp_path):
    ts = touch(tmp_path / "ts5" / "tsserver.js", "")
    spec = fake_spec(tmp_path, "typescript", [".ts"])
    spec.initialization_options = {"preferences": {"x": 1}}
    m = manager({"typescript": spec}, tsserver=str(ts))
    ok(m, touch(tmp_path / "src" / "a.ts"))
    opts = logged(tmp_path, "initialize")[0]["params"]["initializationOptions"]
    assert opts == {"preferences": {"x": 1}, "tsserver": {"path": str(ts)}}
    assert spec.initialization_options == {"preferences": {"x": 1}}  # the spec itself is untouched


def test_csharp_opt_in_sdk_check_and_solution(manager, tmp_path):
    spec = fake_spec(tmp_path, "csharp", [".cs"], ["*.sln"])
    spec.opt_in = True
    repo = tmp_path / "repo"
    sln = touch(repo / "App.sln", "")
    f = touch(repo / "src" / "A.cs", "class A {}\n")
    r = manager({"csharp": spec}).ensure(f)
    assert r["status"] == "unavailable" and "opt_in" in r["reason"]
    touch(repo / "global.json", '{"sdk": {"version": "10.0.100"}}')
    r = settled(manager({"csharp": spec}, opt_in={"csharp": [str(repo)]}, run=lambda argv: "8.0.100 [sdk]\n"), f)
    assert r["status"] == "unavailable" and "10.0.100" in r["reason"] and "8.0.100" in r["reason"]
    ok(manager({"csharp": spec}, opt_in={"csharp": [str(repo)]}, run=lambda argv: "10.0.102 [sdk]\n"), f)
    assert [e["argv"] for e in read_log(tmp_path) if "argv" in e] == [["--solution", real(sln)]]


def test_lazy_start_then_wait_until_ready(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path, start_delay=4)})
    f = touch(tmp_path / "a.py")
    started = time.monotonic()
    r = m.ensure(f)
    # ensure answers at once; the 4 s start delay is what a blocking ensure would wait out.
    assert (r["status"], r["state"]) == ("starting", "starting") and time.monotonic() - started < 3
    assert m.ensure(f, wait=60)["status"] == "ok"
    assert len(logged(tmp_path, "initialize")) == 1


def test_served_is_true_for_a_server_a_check_would_start_and_starts_none(manager, tmp_path):
    ts = touch(tmp_path / "ts5" / "tsserver.js", "")
    cs_spec, repo, cs = csharp_repo(tmp_path)
    m = manager({"python": fake_spec(tmp_path), "typescript": fake_spec(tmp_path, "typescript", [".ts"]),
                 "csharp": cs_spec}, tsserver=str(ts))
    assert m.served(touch(tmp_path / "a.py")) and m.served(touch(tmp_path / "a.ts"))
    assert not m.served(cs)  # opt-in is not given for the repo
    assert not m.served(touch(tmp_path / "notes.xyz"))  # no spec for it
    assert m.status() == [] and not logged(tmp_path, "initialize")  # nothing was created or started
    assert manager({"csharp": cs_spec}, opt_in={"csharp": [str(repo)]}).served(cs)
    assert not manager({"typescript": fake_spec(tmp_path, "typescript", [".ts"])}).served(
        tmp_path / "a.ts")  # no tsserver
    assert not manager({"python": missing_spec()}).served(tmp_path / "a.py")  # no command
    m.close_all()
    assert not m.served(tmp_path / "a.py")  # python was never started here, and a closed manager serves none


def csharp_repo(tmp_path):
    spec = fake_spec(tmp_path, "csharp", [".cs"], ["*.sln"])
    spec.opt_in = True
    repo = tmp_path / "repo"
    touch(repo / "App.sln", "")
    return spec, repo, touch(repo / "src" / "A.cs", "class A {}\n")


def settled(m, f):
    wait_until(lambda: m.ensure(f)["status"] != "starting", 15)
    return m.ensure(f)


def test_a_resolution_error_is_unavailable_with_a_reason(manager, tmp_path, monkeypatch):
    spec, repo, f = csharp_repo(tmp_path)

    def unreadable(root):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(lsp, "find_solution", unreadable)
    m = manager({"csharp": spec}, opt_in={"csharp": [str(repo)]}, run=lambda argv: "10.0.102 [sdk]\n")
    r = settled(m, f)
    assert (r["state"], r["reason"]) == ("unavailable", "PermissionError: [Errno 13] Access is denied")


def test_the_first_csharp_op_returns_starting_while_the_sdk_check_runs(manager, tmp_path):
    spec, repo, f = csharp_repo(tmp_path)

    def slow_run(argv):
        time.sleep(4)
        return "10.0.102 [sdk]\n"
    m = manager({"csharp": spec}, opt_in={"csharp": [str(repo)]}, run=slow_run)
    started = time.monotonic()
    assert m.ensure(f)["status"] == "starting" and time.monotonic() - started < 3
    ok(m, f)


def test_start_errors_are_failed_with_a_reason_and_close_the_client(manager, tmp_path, monkeypatch):
    f = touch(tmp_path / "a.py")
    r = settled(manager({"python": fake_spec(tmp_path, errors={"initialize": {"code": -32603, "message": "no"}})}), f)
    assert r["state"] == "failed" and r["reason"].startswith("start failed: initialize: no")

    def bad_spawn(argv, cwd, env):
        raise ValueError("embedded null character")
    r = settled(manager({"python": fake_spec(tmp_path)}, spawn=bad_spawn), f)
    assert r["state"] == "failed" and "cannot start" in r["reason"] and "embedded null character" in r["reason"]
    procs = []

    def spawn(argv, cwd, env):
        proc, kill_tree = lsp.default_spawn(argv, cwd, env)
        procs.append(proc)
        return proc, kill_tree

    def broken_start(self, timeout=15):
        self.connect()
        raise RuntimeError("boom")
    monkeypatch.setattr(lsp.LspClient, "start", broken_start)
    r = settled(manager({"python": fake_spec(tmp_path)}, spawn=spawn), f)
    assert (r["state"], r["reason"]) == ("failed", "start failed: RuntimeError: boom")
    wait_until(lambda: procs and procs[0].poll() is not None, 10)  # closed, not left running


def test_ensure_after_close_all_is_unavailable(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path)})
    m.close_all()
    r = m.ensure(touch(tmp_path / "a.py"))
    assert (r["status"], r["reason"]) == ("unavailable", "the language servers are shut down")
    time.sleep(0.3)
    assert not logged(tmp_path, "initialize")


def test_stop_during_a_slow_launch_wins(manager, tmp_path):
    spec, repo, f = csharp_repo(tmp_path)

    def slow_run(argv):
        time.sleep(0.5)
        return "10.0.102 [sdk]\n"
    m = manager({"csharp": spec}, opt_in={"csharp": [str(repo)]}, run=slow_run)
    assert m.ensure(f)["status"] == "starting"
    m.stop()
    time.sleep(1.5)
    assert m.status()[0]["state"] == "stopped" and not logged(tmp_path, "initialize")


def test_close_all_waits_for_a_client_still_booting(manager, tmp_path):
    procs = []

    def spawn(argv, cwd, env):
        proc, kill_tree = lsp.default_spawn(argv, cwd, env)
        procs.append(proc)
        return proc, kill_tree
    m = manager({"python": fake_spec(tmp_path, start_delay=5)}, spawn=spawn)
    m.ensure(touch(tmp_path / "a.py"))
    wait_until(lambda: procs)
    started = time.monotonic()
    m.close_all(timeout=6)
    assert time.monotonic() - started < 5.5 and procs[0].poll() is not None


def test_stop_by_language_and_root(manager, tmp_path):
    a, b = touch(tmp_path / "one" / "a.py"), touch(tmp_path / "two" / "b.py")
    for folder in ("one", "two"):
        touch(tmp_path / folder / "marker", "")
    m = manager({"python": fake_spec(tmp_path, root_markers=["marker"])})
    ok(m, a)
    ok(m, b)
    m.stop(language="typescript")
    m.stop(language="python", root=tmp_path / "one")
    assert {st["root"]: st["state"] for st in m.status()} == {real(tmp_path / "one"): "stopped",
                                                              real(tmp_path / "two"): "ready"}


def test_loading_while_a_token_is_open_then_ready_after_ready_timeout(manager, tmp_path):
    clock = Clock()
    spec = fake_spec(tmp_path, after_initialized=[progress("t", {"kind": "begin", "title": "Indexing", "message": "3/9"})])
    m = manager({"python": spec}, clock=clock)
    f = touch(tmp_path / "a.py")
    wait_until(lambda: m.ensure(f)["state"] == "loading")
    r = m.ensure(f)
    assert r["status"] == "starting" and r["progress"] == "Indexing: 3/9"
    clock.now = spec.ready_timeout + 1  # some servers never end a token
    assert m.ensure(f)["status"] == "ok"


def test_idle_stop_closes_in_the_background(manager, tmp_path):
    clock = Clock()
    spec = fake_spec(tmp_path, delays={"shutdown": 1})
    spec.idle_timeout = 60
    m = manager({"python": spec}, clock=clock)
    f = touch(tmp_path / "a.py")
    ok(m, f)
    clock.now = 59
    m.reap()
    assert m.status()[0]["state"] == "ready"
    clock.now = 61
    started = time.monotonic()
    m.reap()
    assert time.monotonic() - started < 0.5  # close() runs on its own thread
    assert (m.status()[0]["state"], m.status()[0]["pid"]) == ("stopped", None)
    wait_until(lambda: logged(tmp_path, "exit"))
    assert m.ensure(f)["status"] == "starting"  # the next use starts it again


def test_a_use_while_loading_keeps_the_server_from_idling(manager, tmp_path):
    clock = Clock()
    spec = fake_spec(tmp_path, after_initialized=[progress("t", {"kind": "begin", "title": "Indexing"})])
    spec.idle_timeout, spec.ready_timeout = 60, 200
    m = manager({"python": spec}, clock=clock)
    f = touch(tmp_path / "a.py")
    wait_until(lambda: m.ensure(f)["state"] == "loading")
    clock.now = 50
    assert m.ensure(f)["state"] == "loading"  # a use, though not ready yet
    clock.now = 100
    m.reap()
    assert m.status()[0]["state"] == "loading"


def test_a_caller_waiting_on_a_loading_server_keeps_it_from_idling(manager, tmp_path):
    clock = Clock()
    spec = fake_spec(tmp_path, after_initialized=[progress("t", {"kind": "begin", "title": "Indexing"})])
    spec.idle_timeout, spec.ready_timeout = 60, 200
    m = manager({"python": spec}, clock=clock)
    f = touch(tmp_path / "a.py")
    wait_until(lambda: m.ensure(f)["state"] == "loading")

    def later():
        time.sleep(0.3)
        clock.now = 100  # past idle_timeout since the call began; the waiter's ticks are uses
        time.sleep(0.3)
        m.reap()
        clock.now = 300  # past ready_timeout: ready
    threading.Thread(target=later, daemon=True).start()
    assert m.ensure(f, wait=250)["status"] == "ok"


def test_close_all_is_bounded_by_its_timeout(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path, ignore_exit=True, delays={"shutdown": 30})})
    ok(m, touch(tmp_path / "a.py"))
    started = time.monotonic()
    m.close_all(timeout=1)
    assert time.monotonic() - started < 2.5


# --- document sync ---

def doc_events(tmp_path):
    return [(e["method"].split("/")[1], e["params"]["textDocument"].get("version"))
            for e in read_log(tmp_path) if e.get("method", "").startswith("textDocument/did")]


def test_sync_opens_once_then_changes_and_saves(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path)})
    f = touch(tmp_path / "a.py", "\ufeffx = 1\n")
    wait_until(lambda: m.sync(f)["status"] == "ok")
    assert m.sync(f)["version"] == 1  # unchanged: nothing sent
    touch(f, "x = 2\n")
    assert m.sync(f)["version"] == 2
    wait_until(lambda: len(doc_events(tmp_path)) == 3)
    assert doc_events(tmp_path) == [("didOpen", 1), ("didChange", 2), ("didSave", None)]
    opened = logged(tmp_path, "textDocument/didOpen")[0]["params"]["textDocument"]
    assert opened == {"uri": lsp.path_to_uri(f), "languageId": "python", "version": 1, "text": "x = 1\n"}
    assert logged(tmp_path, "textDocument/didChange")[0]["params"]["contentChanges"] == [{"text": "x = 2\n"}]


def test_language_ids_by_extension(manager, tmp_path):
    ts = touch(tmp_path / "ts5" / "tsserver.js", "")
    spec = fake_spec(tmp_path, "typescript", [".ts", ".tsx", ".js", ".jsx"])
    m = manager({"typescript": spec}, tsserver=str(ts))
    for name in ("a.ts", "b.tsx", "c.js", "d.jsx"):
        f = touch(tmp_path / name, "let x = 1\n")
        wait_until(lambda: m.sync(f)["status"] == "ok")
    wait_until(lambda: len(logged(tmp_path, "textDocument/didOpen")) == 4)
    assert [e["params"]["textDocument"]["languageId"] for e in logged(tmp_path, "textDocument/didOpen")] == [
        "typescript", "typescriptreact", "javascript", "javascriptreact"]


def test_least_recently_used_documents_are_closed(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path)}, max_open=2)
    a, b, c = (touch(tmp_path / n) for n in ("a.py", "b.py", "c.py"))
    wait_until(lambda: m.sync(a)["status"] == "ok")
    for f in (b, a, c):  # b is now the least recent
        m.sync(f)
    wait_until(lambda: logged(tmp_path, "textDocument/didClose"))
    assert [e["params"]["textDocument"]["uri"] for e in logged(tmp_path, "textDocument/didClose")] == [
        lsp.path_to_uri(b)]
    assert m.status()[0]["open_docs"] == 2


def test_set_text_pushes_memory_text_then_sync_rereads_disk(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path)})
    f = touch(tmp_path / "a.py", "x = 1\n")
    ok(m, f)
    assert m.set_text(f, "x = 'a'\n")["version"] == 1
    assert m.set_text(f, "x = 'b'\n")["version"] == 2
    assert m.document(f)["text"] == "x = 'b'\n" and m.document(f)["version"] == 2
    assert m.sync(f)["version"] == 3
    wait_until(lambda: len(doc_events(tmp_path)) == 4)
    assert doc_events(tmp_path) == [("didOpen", 1), ("didChange", 2), ("didChange", 3), ("didSave", None)]
    assert logged(tmp_path, "textDocument/didOpen")[0]["params"]["textDocument"]["text"] == "x = 'a'\n"
    assert [e["params"]["contentChanges"][0]["text"] for e in logged(tmp_path, "textDocument/didChange")] == [
        "x = 'b'\n", "x = 1\n"]
    assert f.read_text() == "x = 1\n"


def test_deleted_file_is_closed_and_refused(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path)})
    f = touch(tmp_path / "a.py")
    wait_until(lambda: m.sync(f)["status"] == "ok")
    f.unlink()
    with pytest.raises(lsp.LspInputError, match="cannot read"):
        m.sync(f)
    wait_until(lambda: logged(tmp_path, "textDocument/didClose"))
    assert m.document(f) is None


# --- operations ---

def rng(line, char, end=None):
    return {"start": {"line": line, "character": char},
            "end": {"line": line, "character": char + 1 if end is None else end}}


def test_position_from_symbol_occurrence_or_column(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path)})
    f = touch(tmp_path / "a.py", "x = 1\ns = '😀' + foo(foo)\n")
    ok(m, f)
    for kw in ({"symbol": "foo"}, {"symbol": "foo", "occurrence": 2}, {"column": 3}):
        assert m.definition(f, 2, **kw)["status"] == "ok"
    sent = [e["params"] for e in logged(tmp_path, "textDocument/definition")]
    # the emoji is two UTF-16 units: foo at str index 10 is UTF-16 column 11
    assert [p["position"] for p in sent] == [
        {"line": 1, "character": 11}, {"line": 1, "character": 15}, {"line": 1, "character": 2}]
    assert sent[0]["textDocument"] == {"uri": lsp.path_to_uri(f)}


def test_position_refusals_name_the_line(manager, tmp_path):
    m = manager({"python": missing_spec()})
    f = touch(tmp_path / "a.py", "x = 1\n" + "y" * 300 + "\n")
    for kw, words in [({"symbol": "foo"}, "'x = 1'"), ({}, "symbol"), ({"column": 9}, "column 9"),
                      ({"symbol": "x", "occurrence": 2}, "occurrence 2")]:
        with pytest.raises(lsp.LspInputError, match=words):
            m.definition(f, 1, **kw)
    with pytest.raises(lsp.LspInputError, match="line 9"):
        m.definition(f, 9, symbol="x")
    with pytest.raises(lsp.LspInputError) as e:
        m.definition(f, 2, symbol="z")
    assert "y" * 120 in str(e.value) and "y" * 121 not in str(e.value)


def test_locations_links_dedupe_sort_and_preview(manager, tmp_path):
    a = touch(tmp_path / "a.py", "foo\n")
    b = touch(tmp_path / "b.py", "def 😀f(): pass\n    target_here = 1\n")
    ub = lsp.path_to_uri(b)
    m = manager({"python": fake_spec(tmp_path, responses={
        "textDocument/definition": [
            {"uri": ub, "range": rng(1, 4)},
            {"targetUri": ub, "targetRange": rng(0, 0, 15), "targetSelectionRange": rng(0, 6)},
            {"uri": ub, "range": rng(1, 4)},
            {"uri": "untitled:Untitled-1", "range": rng(2, 3)},
            {"uri": lsp.path_to_uri(a), "range": rng(0, 0)}],
        "textDocument/implementation": {"uri": ub, "range": rng(1, 4)}})})
    ok(m, a)
    r = m.definition(a, 1, symbol="foo")
    assert (r["status"], r["language"], r["root"], r["total"], r["truncated"]) == (
        "ok", "python", real(tmp_path), 4, False)
    target = {"path": real(b), "line": 2, "column": 5, "preview": "target_here = 1"}
    assert r["locations"] == [
        {"path": real(a), "line": 1, "column": 1, "preview": "foo"},
        {"path": real(b), "line": 1, "column": 6, "preview": "def 😀f(): pass"},  # UTF-16 6 is str index 5
        target,
        {"path": "untitled:Untitled-1", "line": 3, "column": 4, "preview": None}]
    assert m.implementations(a, 1, symbol="foo")["locations"] == [target]


def test_references_cap_and_include_declaration(manager, tmp_path):
    a = touch(tmp_path / "a.py", "foo\n" * 105)
    refs = [{"uri": lsp.path_to_uri(a), "range": rng(i, 0)} for i in reversed(range(105))]
    m = manager({"python": fake_spec(tmp_path, responses={"textDocument/references": refs})})
    ok(m, a)
    r = m.references(a, 1, symbol="foo")
    assert (r["total"], r["truncated"], len(r["locations"])) == (105, True, 100)
    assert [p["line"] for p in r["locations"]] == list(range(1, 101))
    assert logged(tmp_path, "textDocument/references")[0]["params"]["context"] == {"includeDeclaration": False}


def test_content_modified_is_retried_once(manager, tmp_path):
    modified = {"$error": {"code": -32801, "message": "content modified"}}
    a = touch(tmp_path / "a.py", "foo\n")
    loc = {"uri": lsp.path_to_uri(a), "range": rng(0, 0)}
    m = manager({"python": fake_spec(tmp_path, sequences={
        "textDocument/definition": [modified, [loc], modified, modified]})})
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["total"] == 1
    r = m.definition(a, 1, symbol="foo")
    assert r["status"] == "error" and "content modified" in r["message"]
    assert len(logged(tmp_path, "textDocument/definition")) == 4


def test_calls_share_one_deadline_across_both_requests_and_the_retry(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "foo\n")
    item = {"name": "foo", "kind": 12, "uri": lsp.path_to_uri(a), "range": span(0, 0), "selectionRange": rng(0, 0)}
    modified = {"$error": {"code": -32801, "message": "content modified"}}
    spec = fake_spec(tmp_path, responses={"textDocument/prepareCallHierarchy": [item]},
                     sequences={"callHierarchy/incomingCalls": [modified, []]})
    spec.query_timeout = 1.8  # each request below "takes" 0.6 s of the fake clock: 0.6 + 0.6 + 0.6 passes it
    clock = Clock()  # a fake clock moved by hand: a stalled box can't change how many requests go out
    m = manager({"python": spec}, clock=clock)
    ok(m, a)
    client, budgets = server_of(m).client, []
    real_request = client.request

    def request(method, params, timeout):
        budgets.append((clock(), timeout))
        try:
            return real_request(method, params, timeout)
        finally:
            clock.now += 0.6
    monkeypatch.setattr(client, "request", request)
    r = m.calls(a, 1, symbol="foo")
    assert r["status"] == "ok"
    first = budgets[0][0]
    assert len(budgets) == 3 and all(at + timeout <= first + 1.8 + 1e-9 for at, timeout in budgets), budgets
    assert len(logged(tmp_path, "callHierarchy/incomingCalls")) == 2  # retried within it


def test_calls_give_up_the_content_modified_retry_once_the_budget_is_spent(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "foo\n")
    item = {"name": "foo", "kind": 12, "uri": lsp.path_to_uri(a), "range": span(0, 0), "selectionRange": rng(0, 0)}
    modified = {"$error": {"code": -32801, "message": "content modified"}}
    spec = fake_spec(tmp_path, responses={"textDocument/prepareCallHierarchy": [item]},
                     sequences={"callHierarchy/incomingCalls": [modified, []]})
    spec.query_timeout = 1.8  # two requests of 0.9 s on the fake clock spend it all
    clock = Clock()
    m = manager({"python": spec}, clock=clock)
    ok(m, a)
    client, budgets = server_of(m).client, []
    real_request = client.request

    def request(method, params, timeout):
        budgets.append((clock(), timeout))
        try:
            return real_request(method, params, timeout)
        finally:
            clock.now += 0.9
    monkeypatch.setattr(client, "request", request)
    r = m.calls(a, 1, symbol="foo")
    assert len(budgets) == 2  # no third request: the retry would start past the deadline
    assert r["status"] == "error" and "content modified" in r["message"]
    assert len(logged(tmp_path, "callHierarchy/incomingCalls")) == 1


def test_calls_slow_reply_is_a_timeout_status(manager, tmp_path):
    a = touch(tmp_path / "a.py", "foo\n")
    item = {"name": "foo", "kind": 12, "uri": lsp.path_to_uri(a), "range": span(0, 0), "selectionRange": rng(0, 0)}
    spec = fake_spec(tmp_path, responses={"textDocument/prepareCallHierarchy": [item]},
                     delays={"callHierarchy/incomingCalls": 1})
    spec.query_timeout = 0.2
    m = manager({"python": spec})
    ok(m, a)
    r = m.calls(a, 1, symbol="foo")
    assert r["status"] == "timeout" and "incomingCalls" in r["message"]


def test_calls_ask_with_a_floor_once_the_deadline_has_passed(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "foo\n")
    item = {"name": "foo", "kind": 12, "uri": lsp.path_to_uri(a), "range": span(0, 0), "selectionRange": rng(0, 0)}
    spec = fake_spec(tmp_path, responses={"textDocument/prepareCallHierarchy": [item]})
    spec.query_timeout = 0.2
    clock = Clock()
    m = manager({"python": spec}, clock=clock)
    ok(m, a)
    client, budgets = server_of(m).client, []
    real_request = client.request

    def request(method, params, timeout):
        budgets.append((method, timeout))
        try:
            return real_request(method, params, timeout)
        finally:
            clock.now += 0.5  # each request "takes" longer than the whole budget
    monkeypatch.setattr(client, "request", request)
    m.calls(a, 1, symbol="foo")
    assert [method for method, _ in budgets[:2]] == ["textDocument/prepareCallHierarchy", "callHierarchy/incomingCalls"]
    assert budgets[1][1] == 0.05  # not zero or negative: a spent budget still gets the floor


def test_no_content_modified_retry_when_the_pause_would_pass_the_deadline(manager, tmp_path):
    modified = {"$error": {"code": -32801, "message": "content modified"}}
    a = touch(tmp_path / "a.py", "foo\n")
    spec = fake_spec(tmp_path, sequences={"textDocument/definition": [modified, []]},
                     delays={"textDocument/definition": 0.88})
    spec.query_timeout = 1.0
    m = manager({"python": spec})
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["status"] in ("error", "timeout")
    time.sleep(0.3)
    assert len(logged(tmp_path, "textDocument/definition")) == 1


def test_slow_reply_is_a_timeout_status(manager, tmp_path):
    spec = fake_spec(tmp_path, delays={"textDocument/definition": 1})
    spec.query_timeout = 0.2
    m = manager({"python": spec})
    a = touch(tmp_path / "a.py", "foo\n")
    ok(m, a)
    r = m.definition(a, 1, symbol="foo")
    assert r["status"] == "timeout" and "definition" in r["message"]


def test_only_the_kept_locations_are_read(manager, tmp_path, monkeypatch):
    targets = [{"uri": lsp.path_to_uri(tmp_path / "t" / f"f{n % 300}.py"), "range": rng(n, 0)} for n in range(500)]
    m = manager({"python": fake_spec(tmp_path, responses={"textDocument/references": targets})})
    f = touch(tmp_path / "a.py", "foo\n")
    ok(m, f)
    read, real_reader = set(), lsp._line_reader

    def counting_reader():
        line = real_reader()

        def counted(path, n):
            read.add(path)
            return line(path, n)
        return counted
    monkeypatch.setattr(lsp, "_line_reader", counting_reader)
    r = m.references(f, 1, symbol="foo")
    assert (r["total"], len(r["locations"]), r["truncated"]) == (500, 100, True)
    assert read == {p["path"] for p in r["locations"]}


def test_a_malformed_reply_is_an_error_status(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path, responses={"textDocument/definition": [None]})})
    f = touch(tmp_path / "a.py", "foo\n")
    ok(m, f)
    r = m.definition(f, 1, symbol="foo")
    assert r["status"] == "error" and r["message"].startswith("unexpected reply: AttributeError")
    with pytest.raises(lsp.LspInputError):  # bad input still reaches the caller
        m.definition(f, 9, symbol="foo")


def test_unencodable_text_is_an_error_and_keeps_the_record(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path)})
    f = touch(tmp_path / "a.py", "x = 1\n")
    ok(m, f)
    m.sync(f)
    before = m.document(f)
    for _ in range(2):
        r = m.set_text(f, "a\ud800")
        assert r["status"] == "error" and "cannot encode" in r["message"]
    after = m.document(f)
    assert (after["version"], after["hash"], after["text"]) == (before["version"], before["hash"], before["text"])


def test_workspace_symbols_by_root_reuses_a_server_below_it(manager, tmp_path):
    touch(tmp_path / "proj" / "marker", "")
    f = touch(tmp_path / "proj" / "a.py")
    m = manager({"python": fake_spec(tmp_path, root_markers=["marker"], responses={"workspace/symbol": []})})
    ok(m, f)
    r = m.workspace_symbols("x", root=tmp_path, language="python")
    assert (r["status"], r["root"]) == ("ok", real(tmp_path / "proj"))
    assert len(logged(tmp_path, "initialize")) == 1


def test_client_for_a_dead_client_is_none(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path, crash_after=2)})
    f = touch(tmp_path / "a.py")
    ok(m, f)
    client = m.client_for(f)
    client.notify("textDocument/didSave", {"textDocument": {"uri": lsp.path_to_uri(f)}})  # the fake dies on it
    wait_until(lambda: client.dead)
    assert m.client_for(f) is None


def test_files_over_5_mb_are_refused(manager, tmp_path):
    m = manager({"python": missing_spec()})
    f = touch(tmp_path / "big.py", "x = 1\n" * 1_000_000)
    with pytest.raises(lsp.LspInputError, match="too big for the language server: 6.0 MB"):
        m.sync(f)


def test_hover_shapes_as_plain_text(manager, tmp_path):
    shapes = [
        {"contents": {"kind": "markdown", "value": "```python\ndef foo() -> int\n```\n---\nDocs"}},
        {"contents": "plain"},
        {"contents": {"language": "python", "value": "x: int"}},
        {"contents": [{"language": "python", "value": "a"}, "b"]},
        None,
        {"contents": "y" * 3000}]
    m = manager({"python": fake_spec(tmp_path, sequences={"textDocument/hover": shapes})})
    a = touch(tmp_path / "a.py", "foo\n")
    ok(m, a)
    texts = [m.hover(a, 1, symbol="foo")["text"] for _ in shapes]
    assert texts[:5] == ["def foo() -> int\n---\nDocs", "plain", "x: int", "a\n\nb", ""]
    assert texts[5] == "y" * 2000


def span(start, end):
    return {"start": {"line": start, "character": 0}, "end": {"line": end, "character": 0}}


def test_symbols_flatten_tree_and_symbol_information(manager, tmp_path):
    a = touch(tmp_path / "a.py", "class A:\n    def m(self): pass\nx = 1\n")
    tree = [{"name": "A", "kind": 5, "detail": "class A", "range": span(0, 1), "selectionRange": rng(0, 6),
             "children": [{"name": "m", "kind": 6, "range": span(1, 1), "selectionRange": rng(1, 8)}]},
            {"name": "x", "kind": 13, "range": span(2, 2), "selectionRange": rng(2, 0)}]
    flat = [{"name": "x", "kind": 14, "containerName": "A", "location": {"uri": lsp.path_to_uri(a), "range": span(2, 2)}}]
    m = manager({"python": fake_spec(tmp_path, sequences={"textDocument/documentSymbol": [tree, flat]})})
    ok(m, a)
    assert m.symbols(a)["symbols"] == [
        {"depth": 0, "name": "A", "kind": "class", "detail": "class A", "line": 1, "end_line": 2},
        {"depth": 1, "name": "m", "kind": "method", "detail": "", "line": 2, "end_line": 2},
        {"depth": 0, "name": "x", "kind": "variable", "detail": "", "line": 3, "end_line": 3}]
    assert m.symbols(a)["symbols"] == [
        {"depth": 0, "name": "x", "kind": "constant", "detail": "A", "line": 3, "end_line": 3}]


def test_symbols_cap_keeps_depth_first_order(manager, tmp_path):
    a = touch(tmp_path / "a.py")
    leaf = {"kind": 13, "range": span(0, 0), "selectionRange": rng(0, 0)}
    tree = [{**leaf, "name": f"s{i}", "children": [{**leaf, "name": f"c{i}"}]} for i in range(3)]
    m = manager({"python": fake_spec(tmp_path, responses={"textDocument/documentSymbol": tree})})
    ok(m, a)
    r = m.symbols(a, max_results=3)
    assert [s["name"] for s in r["symbols"]] == ["s0", "c0", "s1"] and (r["total"], r["truncated"]) == (6, True)
    r = m.symbols(a)
    assert (len(r["symbols"]), r["total"], r["truncated"]) == (6, 6, False)


def test_workspace_symbols_by_file_or_root(manager, tmp_path):
    a = touch(tmp_path / "a.py", "foo\n")
    b = touch(tmp_path / "b.py", "x\ndef foo(): pass\n")
    found = [{"name": "foo", "kind": 12, "containerName": "b",
              "location": {"uri": lsp.path_to_uri(b), "range": rng(1, 4)}},
             {"name": "foo2", "kind": 12, "location": {"uri": lsp.path_to_uri(b)}}]  # a WorkspaceSymbol, no range
    m = manager({"python": fake_spec(tmp_path, responses={"workspace/symbol": found})})
    ok(m, a)
    r = m.workspace_symbols("foo", path=a)
    assert r["symbols"] == [
        {"name": "foo", "kind": "function", "container": "b", "path": real(b), "line": 2, "column": 5,
         "preview": "def foo(): pass"},
        {"name": "foo2", "kind": "function", "container": "", "path": real(b), "line": 1, "column": 1,
         "preview": "x"}]
    assert (r["total"], r["truncated"]) == (2, False)
    assert logged(tmp_path, "workspace/symbol")[0]["params"] == {"query": "foo"}
    assert m.workspace_symbols("foo", root=tmp_path, language="python")["total"] == 2
    with pytest.raises(lsp.LspInputError, match="root"):
        m.workspace_symbols("foo")


def test_calls_incoming_and_outgoing(manager, tmp_path):
    a = touch(tmp_path / "a.py", "def foo(): pass\n")
    b = touch(tmp_path / "b.py", "def bar():\n    foo(); foo()\n")
    ua, ub = lsp.path_to_uri(a), lsp.path_to_uri(b)
    item = {"name": "foo", "kind": 12, "uri": ua, "range": span(0, 0), "selectionRange": rng(0, 4)}
    bar = {"name": "bar", "kind": 12, "uri": ub, "range": span(0, 1), "selectionRange": rng(0, 4)}
    m = manager({"python": fake_spec(tmp_path, responses={
        "textDocument/prepareCallHierarchy": [item],
        "callHierarchy/incomingCalls": [{"from": bar, "fromRanges": [rng(1, 10), rng(1, 4)]}],
        "callHierarchy/outgoingCalls": [{"to": bar, "fromRanges": [rng(0, 0)]}]})})
    ok(m, a)
    r = m.calls(a, 1, symbol="foo")
    assert (r["status"], r["item"]) == ("ok", "foo")
    assert r["calls"] == [{"name": "bar", "kind": "function", "path": real(b), "line": 1, "column": 5,
                           "preview": "def bar():", "call_path": real(b), "call_lines": [2]}]
    assert logged(tmp_path, "callHierarchy/incomingCalls")[0]["params"] == {"item": item}
    out = m.calls(a, 1, symbol="foo", direction="outgoing")
    assert out["calls"][0]["name"] == "bar" and out["calls"][0]["call_lines"] == [1]
    assert out["calls"][0]["call_path"] == real(a)  # outgoing call lines are in the queried file
    assert logged(tmp_path, "callHierarchy/outgoingCalls")
    with pytest.raises(lsp.LspInputError, match="direction"):
        m.calls(a, 1, symbol="foo", direction="sideways")


def test_calls_with_nothing_to_prepare(manager, tmp_path):
    a = touch(tmp_path / "a.py", "foo\n")
    m = manager({"python": fake_spec(tmp_path)})
    ok(m, a)
    r = m.calls(a, 1, symbol="foo")
    assert (r["status"], r["item"], r["calls"]) == ("ok", None, [])
    assert not logged(tmp_path, "callHierarchy/incomingCalls")


def test_closing_a_document_drops_its_diagnostics(manager, tmp_path):
    diag = {"range": rng(0, 0), "message": "bad", "severity": 1}
    spec = fake_spec(tmp_path, send_on={"textDocument/didOpen": [publish("$uri", "$version", [diag])]})
    m = manager({"python": spec}, max_open=1)
    a, b = touch(tmp_path / "a.py"), touch(tmp_path / "b.py")
    wait_until(lambda: m.sync(a)["status"] == "ok")
    client = m.client_for(a)
    key = lsp.uri_key(lsp.path_to_uri(a))
    assert client.wait_for(lambda: key in client.diagnostics, 5)
    m.sync(b)  # closes a
    assert key not in client.diagnostics
    assert client.wait_for(lambda: lsp.uri_key(lsp.path_to_uri(b)) in client.diagnostics, 5)


def test_files_changed_reaches_servers_whose_root_holds_the_file(manager, tmp_path):
    ws1, ws2 = tmp_path / "one", tmp_path / "two"
    a, b = touch(ws1 / "a.py"), touch(ws2 / "b.py")
    m = manager({"python": fake_spec(tmp_path)}, [ws1, ws2])
    ok(m, a)
    m.files_changed([(a, 2), (b, 1), (ws1 / "gone.py", 3)])
    wait_until(lambda: logged(tmp_path, "workspace/didChangeWatchedFiles"))
    assert logged(tmp_path, "workspace/didChangeWatchedFiles")[0]["params"] == {"changes": [
        {"uri": lsp.path_to_uri(a), "type": 2}, {"uri": lsp.path_to_uri(ws1 / "gone.py"), "type": 3}]}
    assert m.client_for(b) is None and m.client_for(a) is not None


def test_one_restart_after_a_crash_then_failed_until_restart(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path, crash_after=2, stderr=["boom"])})  # dies on the didOpen
    a = touch(tmp_path / "a.py", "foo\n")
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["status"] == "starting"  # restarted once
    ok(m, a)
    r = m.definition(a, 1, symbol="foo")
    assert (r["status"], r["state"]) == ("unavailable", "failed")
    assert "crashed twice" in r["reason"] and r["stderr"] == ["boom"]
    assert m.ensure(a)["state"] == "failed" and len(logged(tmp_path, "initialize")) == 2
    m.restart(language="python")
    assert m.ensure(a)["status"] == "starting"
    wait_until(lambda: len(logged(tmp_path, "initialize")) == 3)


def test_the_crash_budget_is_per_episode(manager, tmp_path):
    clock = Clock()
    m = manager({"python": fake_spec(tmp_path, crash_after=2)}, clock=clock)  # dies on the didOpen
    a = touch(tmp_path / "a.py", "foo\n")
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["status"] == "starting"  # restarted once
    ok(m, a)
    clock.now = 700  # that client ran 700 s: its crash starts a new episode
    assert m.definition(a, 1, symbol="foo")["status"] == "starting"
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["state"] == "failed"  # two crashes within seconds


def test_a_clean_stop_resets_the_crash_count(manager, tmp_path):
    m = manager({"python": fake_spec(tmp_path, crash_after=2)})
    a = touch(tmp_path / "a.py", "foo\n")
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["status"] == "starting"
    ok(m, a)
    m.stop()
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["status"] == "starting"  # restarted, not failed


def test_an_idle_stop_resets_the_crash_count(manager, tmp_path):
    clock = Clock()
    spec = fake_spec(tmp_path, crash_after=2)  # dies on the didOpen
    spec.idle_timeout = 10
    m = manager({"python": spec}, clock=clock)
    a = touch(tmp_path / "a.py", "foo\n")
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["status"] == "starting"  # crashed once
    ok(m, a)
    clock.now = 20
    m.reap()  # idle past 10 s: a clean stop
    ok(m, a)
    assert m.definition(a, 1, symbol="foo")["status"] == "starting"  # restarted, not failed


def test_a_crash_episode_counts_from_the_first_death(manager, tmp_path):
    clock = Clock()
    m = manager({"python": fake_spec(tmp_path, crash_after=2)}, clock=clock)  # dies on its first notification
    a = touch(tmp_path / "a.py", "foo\n")
    for now in (0, 700):  # the restart waits for a use, at 700; that client dies at once
        clock.now = now
        ok(m, a)
        m.files_changed([(a, 2)])
        wait_until(lambda: m.status()[0]["state"] != "ready")
    assert m.status()[0]["state"] == "stopped"  # 700 s after the first death: a new episode, not failed


class RootExited:
    """A server process whose root can be marked exited while its pipes stay open, as when a child holds them."""

    def __init__(self, proc):
        self.proc, self.exited = proc, False

    def __getattr__(self, name):
        return getattr(self.proc, name)

    def poll(self):
        return 1 if self.exited else self.proc.poll()


def test_an_exited_root_counts_as_a_crash(manager, tmp_path):
    procs = []

    def spawn(argv, cwd, env):
        proc, kill_tree = lsp.default_spawn(argv, cwd, env)
        procs.append(RootExited(proc))
        return procs[-1], kill_tree
    m = manager({"python": fake_spec(tmp_path)}, spawn=spawn)
    f = touch(tmp_path / "a.py")
    ok(m, f)
    procs[0].exited = True
    assert m.ensure(f)["status"] == "starting"  # restarted once
    wait_until(lambda: len(procs) == 2)


def test_an_op_never_sends_to_a_client_that_replaced_the_acquired_one(manager, tmp_path, monkeypatch):
    m = manager({"python": fake_spec(tmp_path, start_delay=0.5)})
    f = touch(tmp_path / "a.py", "foo\n")
    ok(m, f)
    real, hooked = m._acquire, []

    def acquire(*args, **kw):
        got = real(*args, **kw)
        if not hooked:  # a restart lands between the acquire and the push
            hooked.append(1)
            m.restart()
            m.ensure(f)
        return got
    monkeypatch.setattr(m, "_acquire", acquire)
    assert m.definition(f, 1, symbol="foo")["status"] == "starting"
    ok(m, f)
    assert not logged(tmp_path, "textDocument/didOpen") and not logged(tmp_path, "textDocument/definition")


def test_status_fields(manager, tmp_path):
    clock = Clock()
    m = manager({"python": fake_spec(tmp_path, pull=True, stderr=["warming"],
                                     after_initialized=[progress("t", {"kind": "begin", "title": "Indexing"})])},
                clock=clock)
    a = touch(tmp_path / "a.py")
    wait_until(lambda: m.ensure(a)["state"] == "loading")
    clock.now = 100  # past ready_timeout
    assert m.sync(a)["status"] == "ok"
    wait_until(lambda: m.status()[0]["pull_diagnostics"] and m.status()[0]["stderr"])
    st = m.status()[0]
    assert set(st) == {"language", "root", "state", "pid", "uptime_s", "open_docs", "progress", "reason",
                       "stderr", "pull_diagnostics"}
    assert (st["language"], st["root"], st["state"], st["open_docs"], st["progress"], st["reason"]) == (
        "python", real(tmp_path), "ready", 1, "Indexing", None)
    assert isinstance(st["pid"], int) and st["uptime_s"] == 100 and st["stderr"] == ["warming"]


# --- diagnostics ---

def lint_spec(tmp_path, settle=0.3, wait=2, pull=True, extra=None, **lint):
    """A fake that diagnoses E1/W1/I1/H1 words in the open text, by pull or by push."""
    spec = fake_spec(tmp_path, pull=pull, lint={"mode": "pull" if pull else "push", **lint}, **(extra or {}))
    spec.diag_settle, spec.edit_wait = settle, wait
    return spec


def pulls(tmp_path):
    return [e["params"] for e in logged(tmp_path, "textDocument/diagnostic")]


def test_diagnostics_fields_order_columns_and_cap(manager, tmp_path):
    a = touch(tmp_path / "a.py", "x = W1 + H2\n\U0001F600 E3 I4\nE5\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    r = m.diagnostics(a, max_results=3)
    assert (r["status"], r["language"], r["root"], "stale" in r) == ("ok", "python", real(tmp_path), False)
    assert r["counts"] == {"error": 2, "warning": 1, "information": 1, "hint": 1}
    assert (r["total"], r["truncated"]) == (5, True)
    entry = {"source": "fake"}
    assert r["diagnostics"] == [  # errors first, then by line and column; columns in characters
        {**entry, "severity": "error", "line": 2, "column": 3, "end_line": 2, "message": "problem E3", "code": "E3"},
        {**entry, "severity": "error", "line": 3, "column": 1, "end_line": 3, "message": "problem E5", "code": "E5"},
        {**entry, "severity": "warning", "line": 1, "column": 5, "end_line": 1, "message": "problem W1", "code": "W1"}]
    assert [d["severity"] for d in m.diagnostics(a)["diagnostics"]][3:] == ["hint", "information"]


def test_pull_before_settle_is_stale_so_it_pulls_again(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, stale_pulls=1)})  # the first pull after a change is old
    ok(m, a)
    assert m.diagnostics(a)["total"] == 1
    touch(a, "E1\nE2\n")
    r = m.diagnostics(a)
    assert (r["status"], r["total"]) == ("ok", 2)


def test_pull_after_a_refresh_is_fresh_before_settle(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    # each pull answers 0.4 s late, so the refresh after the stale one comes past the 0.25 s guard
    m = manager({"python": lint_spec(tmp_path, settle=10, wait=12, stale_pulls=1, refresh=True,
                                     extra={"delays": {"textDocument/diagnostic": 0.4}})})
    ok(m, a)
    m.diagnostics(a)
    touch(a, "E1\nE2\n")
    before, started = len(pulls(tmp_path)), time.monotonic()
    r = m.diagnostics(a)
    assert (r["status"], r["total"]) == ("ok", 2) and time.monotonic() - started < 5  # well before settle
    assert len(pulls(tmp_path)) - before == 2  # the stale one, then one more on the refresh


def test_an_early_refresh_does_not_make_a_stale_pull_fresh(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    # pulls answer for the old text for 0.6 s after a change, and a refresh comes right after it;
    # settle 2 s leaves 1.4 s between that window and the settled pull
    m = manager({"python": lint_spec(tmp_path, settle=2.0, wait=3, stale_for=0.6, late_refresh=0.02)})
    ok(m, a)
    assert m.diagnostics(a)["status"] == "ok"
    touch(a, "E1\nE2\n")
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], r["new_count"]) == ("ok", 1)


def test_a_diagnostic_without_severity_counts_as_an_error(manager, tmp_path):
    a = touch(tmp_path / "a.py", "x\n")
    m = manager({"python": fake_spec(tmp_path, send_on={"textDocument/didOpen": [
        publish("$uri", "$version", [{"range": rng(0, 0), "message": "no severity"}])]})})
    ok(m, a)
    r = m.diagnostics(a)
    assert r["counts"]["error"] == 1 and r["diagnostics"][0]["severity"] == "error"


def test_unchanged_pull_reuses_the_stored_items(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1 W2\n")
    m = manager({"python": lint_spec(tmp_path, settle=0)})
    ok(m, a)
    first, second = m.diagnostics(a), m.diagnostics(a)
    assert second["total"] == 2 and second["diagnostics"] == first["diagnostics"]
    sent = pulls(tmp_path)
    assert "previousResultId" not in sent[0] and sent[-1]["previousResultId"] == "1"


def test_a_full_pull_without_a_result_id_forgets_the_old_one(manager, tmp_path):
    a = touch(tmp_path / "a.py", "x\n")
    full = {"kind": "full", "items": []}
    spec = fake_spec(tmp_path, pull=True, sequences={"textDocument/diagnostic": [{**full, "resultId": "r1"}, full]})
    spec.diag_settle = 0
    m = manager({"python": spec})
    ok(m, a)
    for _ in range(3):
        assert m.diagnostics(a)["status"] == "ok"
    assert [p.get("previousResultId") for p in pulls(tmp_path)] == [None, "r1", None]


def test_a_record_keeps_every_error_and_200_others_with_exact_counts(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1 E2\n" + "W1\n" * 500)
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    r = m.diagnostics(a, max_results=1000)
    assert (r["total"], r["counts"]["error"], r["counts"]["warning"], r["truncated"]) == (502, 2, 500, True)
    assert len(r["diagnostics"]) == 202 and len(m.document(a)["diag"]["items"]) == 202


def test_no_fresh_set_in_time_is_a_timeout_with_the_last_one(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, settle=30, wait=0.6)})  # no refresh, settle never comes
    ok(m, a)
    r = m.diagnostics(a)
    assert (r["status"], r["stale"], r["total"]) == ("timeout", True, 1)


def test_a_stale_set_keeps_the_columns_of_its_own_text(manager, tmp_path):
    a = touch(tmp_path / "a.py", "\U0001F600\U0001F600 E1\n")
    m = manager({"python": lint_spec(tmp_path, pull=False, wait=0.5, quiet_changes=True)})
    ok(m, a)
    assert m.diagnostics(a)["diagnostics"][0]["column"] == 4
    touch(a, "ab E1\n")  # nothing is published for the edit
    r = m.diagnostics(a)
    assert (r["status"], r["stale"], r["diagnostics"][0]["column"]) == ("timeout", True, 4)


def test_nothing_known_is_a_timeout_that_says_so(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, pull=False, wait=0.4, push_delay=30)})
    ok(m, a)
    r = m.diagnostics(a)
    assert (r["status"], r["known"], r["total"], "stale" in r) == ("timeout", False, 0, False)


def test_push_keeps_the_set_for_the_current_version(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, pull=False, stale_push=True)})  # a late push for the old text
    ok(m, a)
    assert m.diagnostics(a)["total"] == 1
    touch(a, "E1\nE2\nW3\n")
    r = m.diagnostics(a)
    assert (r["status"], r["counts"]["error"], r["counts"]["warning"]) == ("ok", 2, 1)


def test_push_collects_for_half_a_second_and_keeps_the_last(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1 W2\n")
    m = manager({"python": lint_spec(tmp_path, pull=False, empty_first=True, push_delay=0.05)})
    ok(m, a)
    r = m.diagnostics(a)
    assert (r["status"], r["total"]) == ("ok", 2)


def test_a_push_without_a_version_counts_once_the_change_settled(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    # no versions: the old set is replayed at once, the real one goes out 0.8 s after the change
    m = manager({"python": lint_spec(tmp_path, pull=False, settle=1.0, wait=3, no_version=True, stale_push=True,
                                     push_delay=0.8)})
    ok(m, a)
    assert m.diagnostics(a)["total"] == 1
    touch(a, "E1\nE2\n")
    r = m.diagnostics(a)
    assert (r["status"], r["total"]) == ("ok", 2)


def test_empty_first_push_while_busy_is_not_final(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    busy = {"textDocument/didChange": [progress("t", {"kind": "begin", "title": "Checking"})]}
    m = manager({"python": lint_spec(tmp_path, pull=False, wait=3, empty_first=True, push_delay=0.8,
                                     extra={"send_on": busy})})
    ok(m, a)
    m.diagnostics(a)
    touch(a, "E1\nE2\n")
    r = m.diagnostics(a)  # [] at once, the real set 0.8 s later: past the 0.5 s collection
    assert (r["status"], r["total"]) == ("ok", 2)


def test_a_late_pull_registration_still_pulls(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, extra={"pull_delay": 1.5})})  # basedpyright: ~1.5 s after ready
    ok(m, a)
    assert not m.client_for(a).pull_diagnostics  # ready before the registration came
    r = m.diagnostics(a)
    assert (r["status"], r["total"]) == ("ok", 1) and pulls(tmp_path)


def test_content_modified_or_server_cancelled_pulls_again(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, pull_errors=[-32801, -32802])})
    ok(m, a)
    r = m.diagnostics(a)
    assert (r["status"], r["total"]) == ("ok", 1) and len(pulls(tmp_path)) >= 3


def test_no_pull_once_the_deadline_has_passed(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, wait=0)})
    ok(m, a)
    wait_until(lambda: m.client_for(a).pull_diagnostics)
    assert m.diagnostics(a)["status"] == "timeout" and not pulls(tmp_path)


def test_diagnostics_has_one_deadline_for_the_start_and_the_fresh_set(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "E1\n")
    clock = StepClock(0.03)  # readings, not wall time: a loaded box can't stretch the budget
    m = manager({"python": lint_spec(tmp_path, settle=30, wait=0.5)}, clock=clock)  # never fresh
    ok(m, a)  # started first: a slow start can't use the wait up
    deadlines, real_fresh = [], m._fresh_diag
    monkeypatch.setattr(m, "_fresh_diag", lambda s, client, path, deadline: deadlines.append(deadline)
                        or real_fresh(s, client, path, deadline))
    before = clock.now
    r = m.diagnostics(a, wait=3)
    assert r["status"] == "timeout"
    # one deadline, start + 3 from its first reading (a reading by another thread meanwhile adds a step)
    assert deadlines and all(before + 3 < d <= before + 3 + 3 * 0.03 for d in deadlines), (before, deadlines)


def test_diagnostics_waits_past_edit_wait_when_asked(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, settle=1.0, wait=0.3)})  # a fresh pull needs 1 s
    ok(m, a)
    assert m.diagnostics(a)["status"] == "timeout"  # edit_wait alone is too short
    touch(a, "E1\nE2\n")
    r = m.diagnostics(a, wait=3)
    assert (r["status"], r["total"]) == ("ok", 2)


def test_an_unchanged_pull_after_a_version_change_keeps_the_items(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1 W2\n")
    m = manager({"python": lint_spec(tmp_path, settle=0, rid_by_items=True)})  # same items, same resultId
    ok(m, a)
    first = m.diagnostics(a)
    touch(a, "E1 W2\nx\n")  # a new version with the same diagnostics: the pull answers unchanged
    r = m.diagnostics(a)
    assert (r["status"], r["total"], r["diagnostics"]) == ("ok", 2, first["diagnostics"])
    assert pulls(tmp_path)[-1]["previousResultId"].startswith("i")


# --- prefetch ---

def test_prefetch_caches_the_baseline_for_check_edit(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    assert m.prefetch(a)
    wait_until(lambda: ((m.document(a) or {}).get("diag") or {}).get("fresh"), 10)
    touch(a, "E1\nE2\n")
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], r["new_count"]) == ("ok", 1)
    assert changes(tmp_path) == ["E1\nE2\n"]  # the old text was never pushed again


def test_prefetch_without_a_ready_server_does_nothing(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    assert m.prefetch(a) is False and m.prefetch(touch(tmp_path / "notes.xyz", "")) is False
    time.sleep(0.5)
    assert m.status() == [] and not logged(tmp_path, "initialize")


def test_prefetch_runs_one_worker_per_file_two_at_most_and_skips_ignored_folders(manager, tmp_path):
    a, b, c = (touch(tmp_path / f"{n}.py", "E1\n") for n in "abc")
    m = manager({"python": lint_spec(tmp_path, extra={"delays": {"textDocument/diagnostic": 6}})})
    ok(m, a)
    assert [m.prefetch(a) for _ in range(10)] == [True] + [False] * 9  # a's worker is still pulling
    assert m.prefetch(b) and not m.prefetch(c)
    assert not m.prefetch(touch(tmp_path / "node_modules" / "d.py", "E1\n"))


def test_prefetch_returns_at_once_while_the_pull_is_slow(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, extra={"delays": {"textDocument/diagnostic": 6}})})
    ok(m, a)
    started = time.monotonic()
    assert m.prefetch(a) and time.monotonic() - started < 2


# --- check_edit ---

def changes(tmp_path):
    return [e["params"]["contentChanges"][0]["text"] for e in logged(tmp_path, "textDocument/didChange")]


def test_check_edit_uses_a_cached_baseline(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    assert m.diagnostics(a)["status"] == "ok"
    touch(a, "E1\nE2\n")  # the edit tool wrote it
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], r["language"], r["new_count"], r["fixed_count"], r["error_count"]) == ("ok", "python", 1, 0, 2)
    assert r["new_errors"] == [{"line": 2, "column": 1, "end_line": 2, "message": "problem E2", "code": "E2",
                                "source": "fake"}]
    assert isinstance(r["ms"], int) and changes(tmp_path) == ["E1\nE2\n"]  # never back to the old text
    assert m.document(a)["text"] == "E1\nE2\n"
    touch(a, "E2\n")
    r = m.check_edit(a, "E1\nE2\n", "E2\n")  # cached by the last check
    assert (r["new_count"], r["fixed_count"], r["error_count"]) == (0, 1, 1)
    assert changes(tmp_path) == ["E1\nE2\n", "E2\n"]


def test_check_edit_baseline_follows_a_change_in_another_file(manager, tmp_path):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "x\n")
    m = manager({"python": lint_spec(tmp_path, cross=True, rid_by_items=True)})
    ok(m, a)
    m.sync(b)
    assert m.diagnostics(a)["total"] == 1  # cached as the baseline
    touch(b, "X1\n")
    m.sync(b)  # b breaks a name a uses: a gets an X1 error without an edit of its own
    touch(a, "E1\nW2\n")
    r = m.check_edit(a, "E1\n", "E1\nW2\n")
    assert (r["status"], r["new_count"], r["error_count"]) == ("ok", 0, 2)
    assert changes(tmp_path)[-1] == "E1\nW2\n" and "E1\n" not in changes(tmp_path)  # a fetch, not a push


def test_two_checks_in_a_row_on_one_file_use_the_cache(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    m.check_edit(a, "E1\n", "E1\nE2\n")
    sent = len(read_log(tmp_path))
    r = m.check_edit(a, "E1\nE2\n", "E2\n")
    assert (r["status"], r["new_count"], r["fixed_count"]) == ("ok", 0, 1)
    assert read_log(tmp_path)[sent]["method"] == "textDocument/didChange"  # no baseline fetch before it


def test_a_push_re_baseline_falls_back_for_a_file_not_published_again(manager, tmp_path):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "x\n")
    m = manager({"python": lint_spec(tmp_path, pull=False)})  # it publishes only the file that changed
    ok(m, a)
    m.sync(b)
    assert m.diagnostics(a)["status"] == "ok"
    touch(b, "y\n")
    m.sync(b)  # the epoch moves: a's baseline needs a fresh set, and no push for a comes
    touch(a, "E1\nE2\n")
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], r["new_count"], r["error_count"]) == ("ok", 1, 2)


def test_files_changed_voids_cached_baselines_only_for_a_file_not_open(manager, tmp_path):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "x\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    assert m.diagnostics(a)["status"] == "ok"  # cached as the baseline
    touch(a, "E1\nE2\n")
    m.files_changed([(a, 2)])  # the edit tools send this first; the server still holds a's pushed text
    wait_until(lambda: logged(tmp_path, "workspace/didChangeWatchedFiles"))
    sent = len(read_log(tmp_path))
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], r["new_count"]) == ("ok", 1)
    assert read_log(tmp_path)[sent]["method"] == "textDocument/didChange"  # no baseline fetch first
    touch(b, "y\n")
    m.files_changed([(b, 2)])  # b is not open: what a sees may change
    wait_until(lambda: len(logged(tmp_path, "workspace/didChangeWatchedFiles")) == 2)
    sent = len(read_log(tmp_path))
    touch(a, "E2\n")
    r = m.check_edit(a, "E1\nE2\n", "E2\n")
    assert (r["status"], r["fixed_count"]) == ("ok", 1)
    assert read_log(tmp_path)[sent]["method"] == "textDocument/diagnostic"  # fetched again first


def test_check_edit_without_a_cached_baseline(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\nE2\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], r["new_count"]) == ("ok", 1)
    assert logged(tmp_path, "textDocument/didOpen")[0]["params"]["textDocument"]["text"] == "E1\n"
    assert changes(tmp_path) == ["E1\nE2\n"]


def test_check_edit_new_errors_are_a_multiset_and_line_shifts_do_not_count(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    r = m.check_edit(a, "E1\n", "x\n\nE1\nW5\n")  # moved down, plus a warning
    assert (r["new_count"], r["fixed_count"], r["error_count"]) == (0, 0, 1)
    r = m.check_edit(a, "x\n\nE1\nW5\n", "E1\nE1\n")
    assert (r["new_count"], r["fixed_count"], r["new_errors"][0]["line"]) == (1, 0, 2)


def test_check_edit_pairs_an_error_whose_message_drifted_on_an_unchanged_line(manager, tmp_path):
    a = touch(tmp_path / "a.py", "type A\nE1\n")
    m = manager({"python": lint_spec(tmp_path, quote=True)})  # messages name the first line, like a type
    ok(m, a)
    r = m.check_edit(a, "type A\nE1\n", "type B\nE1\n")  # an edit elsewhere changes the type E1 names
    assert (r["status"], r["new_count"], r["fixed_count"], r["error_count"]) == ("ok", 0, 0, 1)
    r = m.check_edit(a, "type B\nE1\n", "type C\nE1 x\n")  # its own line changed too: new
    assert (r["status"], r["new_count"], r["fixed_count"]) == ("ok", 1, 1)


def test_check_edit_pairs_a_drifted_error_on_a_line_that_moved(manager, tmp_path):
    a = touch(tmp_path / "a.py", "type A\nE1\n")
    m = manager({"python": lint_spec(tmp_path, quote=True)})
    ok(m, a)
    r = m.check_edit(a, "type A\nE1\n", "type B\nx\nx\nx\nE1\n")  # its line moved down 3, its message drifted
    assert (r["status"], r["new_count"], r["fixed_count"], r["error_count"]) == ("ok", 0, 0, 1)


def test_check_edit_same_text_on_another_line_is_a_new_error(manager, tmp_path):
    a = touch(tmp_path / "a.py", "type A\nE1\nfoo\nbar\n")
    m = manager({"python": lint_spec(tmp_path, quote=True)})
    ok(m, a)
    r = m.check_edit(a, "type A\nE1\nfoo\nbar\n", "type B\nfoo\nbar\nE1\n")  # E1 removed above, added below
    assert (r["status"], r["new_count"], r["fixed_count"]) == ("ok", 1, 1)


def test_line_map_follows_unchanged_lines_and_skips_huge_texts():
    assert lsp._line_map(["t", "e", "f", "b"], ["u", "f", "b", "e"]) == {3: 2, 4: 3}
    # a common prefix and suffix map as they are; the middle's lines shift back by the prefix
    assert lsp._line_map(["p", "t", "e", "f", "b", "s"], ["p", "u", "f", "b", "e", "s"]) == {1: 1, 4: 3, 5: 4, 6: 6}
    assert lsp._line_map(["x"] * 20_001, ["x"]) == {}
    assert lsp._line_map(["a"] + ["x"] * 2_001, ["a"] + ["y"] * 2_001) == {}  # a middle over MAX_DIFF_LINES


def test_line_map_of_a_one_line_edit_in_a_big_file_is_fast():
    old = ["}"] * 5_000  # repeated lines: difflib over all of them is quadratic
    new = old[:2_500] + ["x"] + old[2_501:]
    started = time.monotonic()
    moved = lsp._line_map(old, new)
    assert time.monotonic() - started < 1
    assert len(moved) == 4_999 and moved[1] == 1 and moved[5_000] == 5_000 and 2_501 not in moved


def test_line_map_of_a_middle_of_repeated_lines_is_fast():
    old, new = ["}"] * 1_000, ["}", "x"] * 500  # cubic in difflib without junk: 21 s
    started = time.monotonic()
    lsp._line_map(old, new)
    assert time.monotonic() - started < 5  # the cubic case is 21 s: the bound only has to beat it under load


def test_line_map_of_a_long_old_middle_against_a_short_new_one_is_capped(monkeypatch):
    old = [f"l{k % 7}" for k in range(1_000)]  # a short new middle never autojunks, so the cost cap bounds it
    new = [f"l{k % 7}" for k in range(199)]
    new[0] = "changed"

    def boom(*args, **kwargs):
        raise AssertionError("diffed")
    monkeypatch.setattr(lsp.difflib, "SequenceMatcher", boom)  # the cap returns before any diff work
    assert lsp._line_map(["a"] + old, ["a"] + new) == {}  # 1000 x 199 is over the cost cap


def test_line_map_keeps_a_repeated_line_whose_neighbours_all_changed():
    old = ["head"] + [x for k in range(150) for x in ("}", f"old{k}")] + ["tail"]
    new = ["head"] + [x for k in range(150) for x in ("}", f"new{k}")] + ["tail"]
    moved = lsp._line_map(old, new)  # "}" is junk in a 300-line middle: difflib alone leaves it unmapped
    assert all(moved[i] == i for i in range(2, 301, 2))  # every "}" is paired
    assert 3 not in moved  # a changed line stays unmapped


def test_line_map_never_pairs_by_index_across_a_shift():
    # difflib maps A, B three lines down; "}" sits at the same index in both texts but behind A, B in the old one
    moved = lsp._line_map(["A", "B", "}", "C"], ["x", "y", "}", "A", "B", "C"])
    assert moved == {1: 4, 2: 5, 4: 6}  # the old "}" stays unmapped: pairing it with new line 3 would cross
    assert [moved[k] for k in sorted(moved)] == sorted(moved.values())


def test_line_map_index_pair_skips_a_new_line_another_old_line_took():
    # the first old "}" maps to new line 3; the second sits at index 3 of both texts, whose new line is taken
    assert lsp._line_map(["}", "p", "}"], ["a", "b", "}", "q"]) == {1: 3}


def test_line_map_index_pair_needs_the_mapped_line_below_to_land_above():
    # the old "}" would pair with new line 3, but the A, B below it map to new lines 1 and 2
    assert lsp._line_map(["x", "y", "}", "A", "B"], ["A", "B", "}", "z", "w"]) == {4: 1, 5: 2}


def test_a_clean_check_never_maps_lines(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)

    def boom(old_lines, new_lines):
        raise AssertionError("_line_map called")
    monkeypatch.setattr(lsp, "_line_map", boom)
    r = m.check_edit(a, "E1\n", "E1\nx\n")  # nothing left over
    assert (r["status"], r["new_count"], r["fixed_count"]) == ("ok", 0, 0)
    r = m.check_edit(a, "E1\nx\n", "E1\nE2\n")  # only a new error left: nothing to pair it with
    assert (r["status"], r["new_count"], r["fixed_count"]) == ("ok", 1, 0)


def test_check_edit_caps_new_errors_at_20(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\nE2\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    r = m.check_edit(a, "E1\nE2\n", "".join(f"E{n}\n" for n in range(10, 35)))
    assert (r["new_count"], len(r["new_errors"]), r["fixed_count"], r["error_count"]) == (25, 20, 2, 25)
    assert [e["code"] for e in r["new_errors"]][:2] == ["E10", "E11"]


def test_check_edit_never_waits_for_a_start(manager, tmp_path):
    m = manager({"python": lint_spec(tmp_path, extra={"start_delay": 3})})
    a = touch(tmp_path / "a.py", "E1\n")
    started = time.monotonic()
    r = m.check_edit(a, "", "E1\n")
    assert r["status"] == "starting" and time.monotonic() - started < 1.5
    ok(m, a)  # the check began the start
    assert len(logged(tmp_path, "initialize")) == 1


def test_check_edit_unavailable(manager, tmp_path):
    m = manager({"python": missing_spec()})
    r = m.check_edit(touch(tmp_path / "notes.xyz", ""), "", "x")
    assert r["status"] == "unavailable" and "no language server" in r["reason"]
    r = m.check_edit(touch(tmp_path / "a.py"), "", "x")  # the first call already knows
    assert r["status"] == "unavailable" and "no-such-langserver-xyz" in r["reason"]


def test_check_edit_timeout_and_pending_while_busy(manager, tmp_path):
    a, b = touch(tmp_path / "one" / "a.py", "E1\n"), touch(tmp_path / "two" / "b.py", "E1\n")
    busy = {"textDocument/didOpen": [progress("t", {"kind": "begin", "title": "Checking"})]}
    quiet = lint_spec(tmp_path / "one", pull=False, wait=0.4, push_delay=30)
    loading = lint_spec(tmp_path / "two", pull=False, wait=0.4, push_delay=30, extra={"send_on": busy})
    loading.ready_timeout = 0  # ready though a token stays open
    for path, spec, want in ((a, quiet, "timeout"), (b, loading, "pending")):
        m = manager({"python": spec}, [path.parent])
        ok(m, path)
        m.sync(path)
        started = time.monotonic()
        r = m.check_edit(path, "E1\n", "E1\nE2\n")
        assert r["status"] == want and "new_errors" not in r and r["message"]
        assert time.monotonic() - started < 2 * 0.4 + 2


def test_check_edit_server_error(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, extra={"errors": {
        "textDocument/diagnostic": {"code": -32603, "message": "boom"}}})})
    ok(m, a)
    r = m.check_edit(a, "E1\n", "E2\n")
    assert r["status"] == "error" and "boom" in r["message"]
    assert m.document(a)["text"] == "E2\n"
    wait_until(lambda: changes(tmp_path) == ["E2\n"])  # new_text went out all the same; the fake logs it a bit later


def test_check_edit_times_itself_with_the_manager_clock(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    me, skew = threading.get_ident(), {"on": False}

    def clock():  # this thread's first reading once on is 100 s early: ms must show it
        if skew["on"] and threading.get_ident() == me:
            skew["on"] = False
            return time.monotonic() - 100
        return time.monotonic()
    m = manager({"python": lint_spec(tmp_path)}, clock=clock)
    ok(m, a)
    skew["on"] = True
    r = m.check_edit(a, "E1\n", "E1\nE2\n")  # its deadline passed at once: a timeout, timed all the same
    assert 100_000 <= r["ms"] < 110_000


def test_check_edit_can_time_out_in_the_after_phase_only(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, settle=1.0, wait=0.4)})  # a fresh pull needs 1 s
    ok(m, a)
    assert m.prefetch(a)  # its fetch has the ready_timeout, so it gets fresh
    wait_until(lambda: ((m.document(a) or {}).get("diag") or {}).get("fresh"), 10)
    touch(a, "E1\nE2\n")
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], "new_errors" in r) == ("timeout", False)
    assert changes(tmp_path) == ["E1\nE2\n"]  # the baseline came from the cache


def test_check_edit_baseline_is_not_cached_after_set_text(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    assert m.diagnostics(a)["status"] == "ok"  # cached for E1
    m.set_text(a, "W1\n")  # the server's copy is not old_text any more
    touch(a, "E1\nE2\n")
    r = m.check_edit(a, "E1\n", "E1\nE2\n")
    assert (r["status"], r["new_count"]) == ("ok", 1)
    assert changes(tmp_path) == ["W1\n", "E1\n", "E1\nE2\n"]  # old_text went out again for the baseline


def test_check_edit_two_files_at_once(manager, tmp_path):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "W1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    out = {}

    def check(path, new):
        out[path.name] = m.check_edit(path, path.read_text(), new)
    threads = [threading.Thread(target=check, args=args) for args in ((a, "E1\nE2\nE3\n"), (b, "E4\n"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert [(out[n]["status"], out[n]["new_count"]) for n in ("a.py", "b.py")] == [("ok", 2), ("ok", 1)]
    assert m._doc_locks == {}  # an entry lives only while its file is held or awaited


def test_a_late_push_after_a_close_does_not_block_the_reopen(manager, tmp_path):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "x\n")
    m = manager({"python": lint_spec(tmp_path, pull=False, late_on_close=True)}, max_open=1)
    ok(m, a)
    m.sync(a)
    assert m.set_text(a, "E1\nE2\n")["version"] == 2
    m.sync(b)  # the LRU closes a; the fake then pushes a late set for a at version 2
    wait_until(lambda: logged(tmp_path, "textDocument/didClose"))
    time.sleep(0.5)
    r = m.diagnostics(a)
    assert (r["status"], r["total"]) == ("ok", 1)
    assert logged(tmp_path, "textDocument/didOpen")[-1]["params"]["textDocument"]["version"] == 3


# --- the per-document lock ---

def in_thread(fn, *args):
    out = {}
    t = threading.Thread(target=lambda: out.update(r=fn(*args)), daemon=True)
    t.start()
    return t, out


def gate(m, monkeypatch):
    """Hold m's diagnostics waits (inside a check_edit, under the file's lock) until go is set."""
    entered, go, real = threading.Event(), threading.Event(), m._fresh_diag

    def gated(*args):
        entered.set()
        go.wait(10)
        return real(*args)
    monkeypatch.setattr(m, "_fresh_diag", gated)
    return entered, go


def test_an_op_waits_for_an_edit_check_on_the_same_file(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "E1\nE3\n")  # the disk differs from new_text, so a sync in between shows
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    entered, go = gate(m, monkeypatch)
    t, out = in_thread(m.check_edit, a, "E1\n", "E1\nE2\n")
    assert entered.wait(10)  # the check holds the lock now
    order = []
    h, hover = in_thread(lambda: (m.hover(a, 1, column=1), order.append("hover"))[0])
    time.sleep(0.3)
    order.append("release")
    go.set()
    t.join(10)
    h.join(10)
    assert order == ["release", "hover"] and hover["r"]["status"] == "ok"
    assert (out["r"]["status"], out["r"]["new_count"]) == ("ok", 1)
    assert changes(tmp_path) == ["E1\nE2\n", "E1\nE3\n"]  # the hover's sync came after the check


def test_other_files_do_not_wait_for_an_edit_check(manager, tmp_path):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "x\n")
    m = manager({"python": lint_spec(tmp_path, extra={"delays": {"textDocument/diagnostic": 2}})})
    ok(m, a)
    t, out = in_thread(m.check_edit, a, "E1\n", "E1\nE2\n")
    wait_until(lambda: logged(tmp_path, "textDocument/didOpen"))
    started = time.monotonic()
    assert m.hover(b, 1, column=1)["status"] == "ok" and time.monotonic() - started < 1.5
    t.join(10)


def test_a_held_file_is_busy_after_twice_edit_wait(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    clock = StepClock()
    m = manager({"python": lint_spec(tmp_path, wait=0.2)}, clock=clock)
    ok(m, a)
    with m._hold(a, clock() + 5):  # another call holds a
        started = clock()
        t, out = in_thread(lambda: m.hover(a, 1, column=1))
        t.join(5 * 1.4)
    r = out["r"]
    assert (r["status"], r["message"], r["busy"]) == ("timeout", "busy: another call holds this file", True)
    assert clock.now - started >= 2 * 0.2 + 1 and not logged(tmp_path, "textDocument/hover")


def test_a_held_document_is_not_closed_by_the_lru(manager, tmp_path, monkeypatch):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "x\n")
    m = manager({"python": lint_spec(tmp_path)}, max_open=1)
    ok(m, a)
    entered, go = gate(m, monkeypatch)
    t, out = in_thread(m.check_edit, a, "E1\n", "E1\nE2\n")
    assert entered.wait(10)  # a is held
    assert m.sync(b)["status"] == "ok"
    go.set()
    t.join(10)
    assert (out["r"]["status"], out["r"]["new_count"]) == ("ok", 1)
    assert lsp.path_to_uri(a) not in [e["params"]["textDocument"]["uri"] for e in logged(tmp_path, "textDocument/didClose")]


def server_of(m):
    return next(iter(m._servers.values()))


def test_a_deleted_open_file_is_closed_and_moves_the_epoch(manager, tmp_path):
    a, b = touch(tmp_path / "a.py"), touch(tmp_path / "b.py")
    m = manager({"python": fake_spec(tmp_path)})
    ok(m, a)
    m.sync(b)
    epoch = server_of(m).epoch
    b.unlink()
    m.files_changed([(b, 3)])
    assert m.document(b) is None and server_of(m).epoch > epoch  # files importing b see it gone
    wait_until(lambda: logged(tmp_path, "textDocument/didClose"))


def test_a_close_moves_the_epoch_only_for_text_the_disk_lacks(manager, tmp_path):
    a, b = touch(tmp_path / "a.py"), touch(tmp_path / "b.py")
    m = manager({"python": fake_spec(tmp_path)}, max_open=1)
    ok(m, a)
    m.set_text(a, "y = 2\n")
    epoch = server_of(m).epoch
    m.sync(b)  # the LRU closes a, whose text the disk never had
    assert server_of(m).epoch == epoch + 1
    m.sync(a)  # the LRU closes b, synced from disk
    assert server_of(m).epoch == epoch + 1


def test_text_over_5_mb_is_refused_before_it_is_sent(manager, tmp_path):
    a = touch(tmp_path / "a.py")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    big = "x" * 6_000_000
    with pytest.raises(lsp.LspInputError, match="too big for the language server: 6.0 MB"):
        m.set_text(a, big)
    r = m.check_edit(a, "x = 1\n", big)
    assert r["status"] == "error" and "too big for the language server: 6.0 MB" in r["message"]
    time.sleep(0.3)
    assert changes(tmp_path) == [] and not logged(tmp_path, "textDocument/didOpen")  # old_text never went out either


def test_an_unencodable_reopen_keeps_its_floor(manager, tmp_path):
    a, b = touch(tmp_path / "a.py"), touch(tmp_path / "b.py")
    m = manager({"python": fake_spec(tmp_path)}, max_open=1)
    ok(m, a)
    m.sync(a)
    m.sync(b)  # the LRU closes a at version 1
    assert m.set_text(a, "a\ud800")["status"] == "error"
    m.sync(a)
    wait_until(lambda: len(logged(tmp_path, "textDocument/didOpen")) == 3)
    assert logged(tmp_path, "textDocument/didOpen")[-1]["params"]["textDocument"]["version"] == 2


def test_a_manager_bug_is_not_an_unexpected_reply(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "foo\n")
    m = manager({"python": fake_spec(tmp_path)})
    ok(m, a)

    def broken(contents):
        raise RuntimeError("manager bug")
    monkeypatch.setattr(lsp, "_hover_text", broken)
    with pytest.raises(RuntimeError, match="manager bug"):
        m.hover(a, 1, column=1)


def test_a_resolver_exception_is_unavailable_for_that_call_only(manager, tmp_path, monkeypatch):
    real, seen = lsp.resolve_command, []

    def flaky(spec, overrides=None):
        seen.append(spec.language)
        if len(seen) == 1:
            raise OSError(5, "Access is denied")
        return real(spec, overrides)
    monkeypatch.setattr(lsp, "resolve_command", flaky)
    m = manager({"python": fake_spec(tmp_path)})
    a = touch(tmp_path / "a.py")
    r = m.ensure(a)
    assert (r["status"], r["reason"]) == ("unavailable", "OSError: [Errno 5] Access is denied")
    ok(m, a)  # the next call resolves again


def test_diagnostics_waits_for_a_fresh_set_without_the_lock(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, extra={"delays": {"textDocument/diagnostic": 30}})})
    ok(m, a)
    in_thread(m.diagnostics, a, 30)
    wait_until(lambda: pulls(tmp_path))  # it waits for the pull now
    started = time.monotonic()
    assert m.hover(a, 1, column=1)["status"] == "ok" and time.monotonic() - started < 1.5


def test_diagnostics_never_returns_a_set_for_replaced_text_as_fresh(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, extra={"delays": {"textDocument/diagnostic": 0.6}})})
    ok(m, a)
    m.sync(a)
    time.sleep(0.5)  # past diag_settle: the next pull is fresh when sent
    t, out = in_thread(m.diagnostics, a, 5)
    wait_until(lambda: pulls(tmp_path))  # its pull, answered for E1 in 0.6 s
    m.set_text(a, "E1\nE2\n")
    t.join(10)
    r = out["r"]
    codes = [d["code"] for d in r["diagnostics"]]
    assert (r["status"], codes) == ("ok", ["E1", "E2"]) or (r["status"], r.get("stale")) == ("timeout", True)


def test_check_edit_lock_waits_come_out_of_its_deadline(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    clock = StepClock(0.02)  # small steps: other threads' readings add little to ms
    m = manager({"python": lint_spec(tmp_path, settle=1.2, wait=1.0)}, clock=clock)
    ok(m, a)
    with m._hold(a, clock() + 5):  # another call holds a for 1.8 of the check's 2 x edit_wait
        started = clock()
        t, out = in_thread(m.check_edit, a, "E1\n", "E1\nE2\n")
        wait_until(lambda: clock.now >= started + 1.8, 10)
    t.join(10)
    r = out["r"]
    assert (r["status"], r["busy"]) == ("timeout", True)  # under one edit_wait left: no fresh baseline
    # one deadline, the lock wait included; a baseline given its own edit_wait would end past 2,800
    assert 2 * 1000 <= r["ms"] < 2 * 1000 + 500


def test_check_edit_is_busy_when_the_check_lock_stays_taken(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    clock = StepClock()
    m = manager({"python": lint_spec(tmp_path, wait=1.0)}, clock=clock)
    ok(m, a)
    with server_of(m).check_lock:  # another check runs on this server past the deadline
        t, out = in_thread(m.check_edit, a, "E1\n", "E1\nE2\n")
        t.join(5 * 2)
    r = out["r"]
    assert (r["status"], r["busy"], r["message"]) == ("timeout", True, "busy: another edit check runs on this server")
    assert not logged(tmp_path, "textDocument/didOpen")  # nothing was pushed


def test_a_short_lock_wait_then_an_indexing_server_is_pending_not_busy(manager, tmp_path):
    a = touch(tmp_path / "a.py", "E1\n")
    indexing = {"textDocument/didOpen": [progress("t", {"kind": "begin", "title": "Checking"})]}
    spec = lint_spec(tmp_path, pull=False, wait=0.4, push_delay=30, extra={"send_on": indexing})
    spec.ready_timeout = 0  # ready though a token stays open
    clock = StepClock(0.01)
    m = manager({"python": spec}, clock=clock)
    ok(m, a)
    m.sync(a)
    with m._hold(a, clock() + 5):
        started = clock.now
        t, out = in_thread(m.check_edit, a, "E1\n", "E1\nE2\n")
        wait_until(lambda: m._doc_locks[lsp._key(a)].users == 2)  # the check waits for a's lock
        assert clock.now - started < 0.4  # let go under one edit_wait on the check's own clock
    t.join(10)
    assert out["r"]["status"] == "pending" and "busy" not in out["r"]


def test_no_pause_after_content_modified_when_the_deadline_is_near(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, wait=0.14, pull_errors=[-32801])})
    ok(m, a)
    slept = []

    class Time:  # lsp's time module, its sleeps recorded
        def __getattr__(self, name):
            return getattr(time, name)

        def sleep(self, seconds):
            slept.append(seconds)
            time.sleep(seconds)
    monkeypatch.setattr(lsp, "time", Time())
    r = m.diagnostics(a)
    assert r["status"] == "timeout" and pulls(tmp_path) and 0.1 not in slept


def test_a_file_gone_before_the_push_is_closed_at_once(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "foo\n")
    m = manager({"python": fake_spec(tmp_path)})
    ok(m, a)
    m.sync(a)
    real_acquire = m._acquire

    def acquire(*args):
        out = real_acquire(*args)
        a.unlink()  # after the up-front read, before the read under a's lock
        return out
    monkeypatch.setattr(m, "_acquire", acquire)
    started = time.monotonic()
    with pytest.raises(lsp.LspInputError, match="cannot read"):
        m.hover(a, 1, column=1)
    assert time.monotonic() - started < 0.9 and m.document(a) is None


def test_an_oversize_new_text_leaves_the_document_alone(manager, tmp_path):
    a = touch(tmp_path / "a.py", "x = 1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    m.sync(a)
    r = m.check_edit(a, "y = 2\n", "x" * 6_000_000)
    assert r["status"] == "error" and "too big for the language server: 6.0 MB" in r["message"]
    assert changes(tmp_path) == [] and m.document(a)["text"] == "x = 1\n"


def test_a_prefetch_frees_its_file_when_its_thread_fails_or_ends(manager, tmp_path, monkeypatch):
    a = touch(tmp_path / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)})
    ok(m, a)
    real_start, starts = threading.Thread.start, []

    def start(self):
        starts.append(self)
        if len(starts) == 1:
            raise RuntimeError("can't start new thread")
        real_start(self)
    monkeypatch.setattr(threading.Thread, "start", start)
    assert m.prefetch(a) is False
    assert m.prefetch(a) is True  # the failed start left nothing behind
    wait_until(lambda: not m._prefetching, 10)
    assert m.prefetch(a) is True  # nor does a worker that ended


def test_prefetch_skips_ignored_folders_below_the_root_in_any_case(manager, tmp_path):
    root = tmp_path / "venv" / "proj"
    a = touch(root / "a.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path)}, [root])
    ok(m, a)
    assert m.prefetch(a)  # venv is above the root: not ignored
    assert not m.prefetch(touch(root / "Node_Modules" / "x.py", "E1\n"))


def test_prefetch_measures_ignored_folders_from_the_workspace_root_not_a_package_root(manager, tmp_path):
    root = tmp_path / "proj"
    touch(root / "node_modules" / "lodash" / "setup.py", "")
    lib = touch(root / "node_modules" / "lodash" / "index.py", "E1\n")
    m = manager({"python": lint_spec(tmp_path, extra={"root_markers": ["setup.py"]})}, [root])
    ok(m, lib)  # its server runs for the package root
    assert m.route(lib)[1] == (root / "node_modules" / "lodash").resolve()
    assert not m.prefetch(lib)


def test_a_disk_change_under_an_open_doc_moves_the_epoch_on_close(manager, tmp_path):
    a, b = touch(tmp_path / "a.py"), touch(tmp_path / "b.py")
    m = manager({"python": fake_spec(tmp_path)}, max_open=1)
    ok(m, a)
    m.sync(a)
    touch(a, "y = 2\n")  # written behind the open doc
    m.files_changed([(a, 2)])
    epoch = server_of(m).epoch
    m.sync(b)  # the LRU closes a, whose open text the disk no longer holds
    assert server_of(m).epoch == epoch + 1


def test_concurrent_checks_on_one_server_stay_exact(manager, tmp_path):
    a, b = touch(tmp_path / "a.py", "E1\n"), touch(tmp_path / "b.py", "x\n")
    m = manager({"python": lint_spec(tmp_path, wait=3, cross=True,
                                     extra={"delays": {"textDocument/diagnostic": 0.6}})})
    ok(m, a)
    m.sync(a)
    m.sync(b)
    assert m.diagnostics(b)["status"] == "ok"  # b's baseline is cached
    before = len(pulls(tmp_path))
    ta, outa = in_thread(m.check_edit, a, "E1\n", "E1\nx\n")
    wait_until(lambda: len(pulls(tmp_path)) > before)  # a's baseline pull is out
    touch(b, "X1\n")  # b's edit adds an error in a (cross)
    tb, outb = in_thread(m.check_edit, b, "x\n", "X1\n")
    ta.join(10)
    tb.join(10)
    assert (outa["r"]["status"], outa["r"]["new_count"]) == ("ok", 0)  # b's error is not a's edit's
    assert outb["r"]["status"] == "ok"


def test_a_file_grown_past_5_mb_is_closed_and_moves_the_epoch(manager, tmp_path):
    a = touch(tmp_path / "a.py")
    m = manager({"python": fake_spec(tmp_path)})
    ok(m, a)
    m.sync(a)
    epoch = server_of(m).epoch
    touch(a, "x = 1\n" * 1_000_000)
    with pytest.raises(lsp.LspInputError, match="too big for the language server"):
        m.sync(a)
    assert m.document(a) is None and server_of(m).epoch > epoch  # the server no longer keeps the old text
    wait_until(lambda: logged(tmp_path, "textDocument/didClose"))


def test_a_close_moves_the_epoch_when_the_disk_changed_behind_the_doc(manager, tmp_path):
    a, b = touch(tmp_path / "a.py"), touch(tmp_path / "b.py")
    m = manager({"python": fake_spec(tmp_path)}, max_open=1)
    ok(m, a)
    m.sync(a)
    touch(a, "y = 2\n")  # changed outside LocalForge: no files_changed
    epoch = server_of(m).epoch
    m.sync(b)  # the LRU closes a, whose open text the disk no longer holds
    assert server_of(m).epoch == epoch + 1
