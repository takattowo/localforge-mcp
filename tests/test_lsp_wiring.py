"""Language servers wired into LocalForge: config, the lsp tool, edit checks, read warm-up, change notices."""
import json
from pathlib import Path

import pytest
import test_lsp as tl
from agent_runtime import lsp
from agent_runtime.config import Config
from agent_runtime.errors import RuntimeFault
from agent_runtime.server import Server
from test_runtime import make


def load(tmp_path, **keys):
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
    return Config.load(str(cfg_file))


@pytest.mark.parametrize("keys, message", [
    ({"lsp": "yes"}, "lsp must be true or false"),
    ({"lsp_check_edits": 1}, "lsp_check_edits must be true or false"),
    ({"lsp_languages": "python"}, "lsp_languages must be a list of: python, typescript, csharp"),
    ({"lsp_languages": ["go"]}, "lsp_languages must be a list of: python, typescript, csharp"),
    ({"lsp_languages": ["csharp"]}, 'csharp needs its repos in lsp_opt_in'),
    ({"lsp_overrides": {"python": ""}}, "lsp_overrides must map a language"),
    ({"lsp_overrides": {"go": "x"}}, "lsp_overrides must map a language"),
    ({"lsp_tsserver": ""}, "lsp_tsserver must be a tsserver.js path or null"),
    ({"lsp_opt_in": {"csharp": "C:/repo"}}, "lsp_opt_in must map a language to a list of folders"),
    ({"lsp_idle_timeout": {"python": 0}}, "lsp_idle_timeout must map a language to a positive number of seconds"),
    ({"lsp_edit_wait": {"python": True}}, "lsp_edit_wait must map a language to a positive number of seconds"),
    ({"lsp_edit_wait": {"go": 2}}, "lsp_edit_wait must map a language to a positive number of seconds"),
    ({"lsp_max_open": 0}, "lsp_max_open must be positive"),
])
def test_config_refuses_bad_lsp_keys(tmp_path, keys, message):
    with pytest.raises(ValueError, match=message):
        load(tmp_path, **keys)


def test_config_lsp_defaults_and_expanded_paths(tmp_path):
    cfg = load(tmp_path)
    assert (cfg.lsp, cfg.lsp_languages, cfg.lsp_overrides, cfg.lsp_tsserver, cfg.lsp_opt_in, cfg.lsp_idle_timeout,
            cfg.lsp_edit_wait, cfg.lsp_max_open, cfg.lsp_check_edits) == (
        True, ["python", "typescript"], {}, None, {}, {}, {}, 200, True)
    cfg = load(tmp_path, lsp_languages=["python", "csharp"], lsp_opt_in={"csharp": ["~/repo"]},
               lsp_overrides={"python": "~/bp.exe"}, lsp_tsserver="~/tsserver.js", lsp_edit_wait={"python": 4.5})
    home = Path("~").expanduser()
    assert cfg.lsp_opt_in == {"csharp": [str(home / "repo")]} and cfg.lsp_overrides == {"python": str(home / "bp.exe")}
    assert cfg.lsp_tsserver == str(home / "tsserver.js") and cfg.lsp_edit_wait == {"python": 4.5}


def test_tests_build_servers_with_lsp_off(tmp_path):
    assert make(tmp_path).cfg.lsp is False
    assert make(tmp_path, lsp=True).cfg.lsp is False  # only the lsp mark turns it on
    assert Server(Config(str(tmp_path))).cfg.lsp is False


@pytest.mark.lsp
def test_a_test_marked_lsp_may_turn_it_on(tmp_path):
    assert make(tmp_path).cfg.lsp is False
    assert make(tmp_path, lsp=True).cfg.lsp is True


# --- a Server whose python server is the fake ---

@pytest.fixture
def lsp_server(tmp_path, monkeypatch):
    """build(spec=None, **cfg) -> (Server with lsp on, its workspace tmp_path/ws); the fake's files stay in tmp_path."""
    made = []

    def build(spec=None, **cfg):
        ws = tmp_path / "ws"
        ws.mkdir(exist_ok=True)
        spec = spec or tl.lint_spec(tmp_path)
        monkeypatch.setattr(lsp, "default_specs", lambda: {"python": spec})
        server = make(ws, lsp=True, **cfg)
        made.append(server)
        return server, ws
    yield build
    for server in made:
        server.cleanup()


def names(server):
    return {t["name"] for t in server.tools()}


@pytest.mark.lsp
def test_the_lsp_tool_is_listed_only_when_lsp_can_run(lsp_server, tmp_path):
    server, ws = lsp_server()
    assert "lsp" in names(server) and len(names(server)) == 12
    assert "lsp" not in names(make(ws))
    assert "lsp" not in names(make(ws, lsp=True, mode="WORKSPACE"))  # a mode that runs no programs runs no servers
    with pytest.raises(RuntimeFault, match="Unknown tool: lsp"):
        make(ws).call("lsp", {"action": "status"})


@pytest.mark.lsp
def test_one_manager_made_on_first_use_with_the_read_roots_and_closed_by_cleanup(lsp_server):
    server, ws = lsp_server()
    assert server.cap.lsp.existing() is None  # building the server starts nothing
    f = tl.touch(ws / "a.py")
    r = server.call("lsp", {"action": "hover", "path": str(f), "line": 1, "symbol": "x", "wait": 15})
    m = server.cap.lsp.existing()
    assert r["status"] == "ok" and m is not None
    assert server.call("lsp", {"action": "status"})["servers"][0]["root"] == str(ws.resolve())
    assert server.cap.lsp.existing() is m
    server.cleanup()
    r = server.call("lsp", {"action": "hover", "path": str(f), "line": 1, "symbol": "x"})
    assert (r["status"], r["reason"]) == ("unavailable", "the language servers are shut down")


@pytest.mark.lsp
def test_the_lsp_tool_passes_positions_and_returns_the_manager_results(lsp_server, tmp_path):
    ws = tmp_path / "ws"
    f = tl.touch(ws / "a.py", "def foo():\n    return foo\n")
    where = {"uri": lsp.path_to_uri(f), "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}}}
    server, _ = lsp_server(tl.fake_spec(tmp_path, responses={"textDocument/definition": where}))
    r = server.call("lsp", {"action": "definition", "path": str(f), "line": "2", "symbol": "foo", "wait": 15})
    assert r["status"] == "ok" and r["locations"][0]["line"] == 1 and r["locations"][0]["column"] == 5
    [request] = tl.logged(tmp_path, "textDocument/definition")
    assert request["params"]["position"] == {"line": 1, "character": 11}
    for action in ("references", "implementations", "hover", "calls", "symbols", "diagnostics"):
        assert server.call("lsp", {"action": action, "path": str(f), "line": 2, "symbol": "foo"})["status"] in (
            "ok", "timeout"), action
    r = server.call("lsp", {"action": "workspace_symbols", "query": "foo", "root": str(ws), "language": "python"})
    assert r["status"] == "ok"
    assert server.call("lsp", {"action": "restart", "language": "python"})["status"] == "ok"
    assert server.call("lsp", {"action": "stop"})["servers"][0]["state"] == "stopped"


@pytest.mark.lsp
def test_lsp_input_errors_are_invalid_arguments(lsp_server):
    server, ws = lsp_server()
    f = tl.touch(ws / "a.py")
    for args, message in [({"action": "hover", "path": str(f), "line": 9, "symbol": "x"}, "line 9 is out of range"),
                          ({"action": "hover", "path": str(f), "line": 1}, "give a symbol on the line or a column"),
                          ({"action": "hover", "path": str(f)}, "lsp hover needs line"),
                          ({"action": "symbols"}, "lsp symbols needs path"),
                          ({"action": "workspace_symbols"}, "lsp workspace_symbols needs query"),
                          ({"action": "calls", "path": str(f), "line": 1, "symbol": "x", "direction": "up"},
                           "direction"),
                          ({"action": "nope"}, "Unknown lsp action")]:
        with pytest.raises(RuntimeFault, match=message) as e:
            server.call("lsp", args)
        assert e.value.code in ("invalid_arguments", "invalid_action"), args
    with pytest.raises(RuntimeFault) as e:
        server.call("lsp", {"action": "hover", "path": str(ws / "missing.py"), "line": 1, "symbol": "x"})
    assert e.value.code == "path_not_found"


@pytest.mark.lsp
def test_the_lsp_tool_runs_in_batch_and_program(lsp_server):
    server, ws = lsp_server()
    r = server.call("batch", {"calls": [{"tool": "lsp", "arguments": {"action": "status"}}]})
    assert r["results"][0]["result"]["status"] == "ok"
    r = server.call("program", {"code": "return lf.lsp(action='status')['status']", "session": "wirelsp"})
    assert r["ok"] and r["value"] == "ok"


@pytest.mark.lsp
def test_lsp_needs_absolute_paths(lsp_server):
    server, ws = lsp_server(require_absolute_paths=True)
    with pytest.raises(RuntimeFault) as e:
        server.call("lsp", {"action": "symbols", "path": "a.py"})
    assert e.value.code == "relative_path"
    with pytest.raises(RuntimeFault) as e:
        server.call("lsp", {"action": "stop", "root": "ws"})
    assert e.value.code == "relative_path"


def started(server, path):
    """Start path's server through the lsp tool and wait until it is ready."""
    assert server.call("lsp", {"action": "symbols", "path": str(path), "wait": 15})["status"] == "ok"


def opened(tmp_path, path):
    return [e for e in tl.logged(tmp_path, "textDocument/didOpen")
            if lsp.uri_key(e["params"]["textDocument"]["uri"]) == lsp.uri_key(lsp.path_to_uri(path))]


# --- reads warm the file up (D6) ---

@pytest.mark.lsp
def test_a_text_read_prefetches_the_file_on_a_ready_server(lsp_server, tmp_path):
    server, ws = lsp_server()
    a, b, c = tl.touch(ws / "a.py"), tl.touch(ws / "b.py", "E1\nx\n"), tl.touch(ws / "c.py")
    server.call("filesystem", {"action": "read", "path": str(a)})
    assert server.cap.lsp.existing() is None  # a read never makes the manager, so it starts nothing
    started(server, a)
    server.call("filesystem", {"action": "read", "path": str(b)})
    server.call("filesystem", {"action": "read", "path": str(c), "line_start": 1})
    tl.wait_until(lambda: opened(tmp_path, b) and opened(tmp_path, c))


@pytest.mark.lsp
def test_reads_skip_prefetch_for_other_files_and_never_fail_on_it(lsp_server, tmp_path, monkeypatch):
    server, ws = lsp_server()
    a = tl.touch(ws / "a.py")
    started(server, a)
    calls = []
    monkeypatch.setattr(server.cap.lsp.existing(), "prefetch", lambda p: calls.append(p) or 1 / 0)
    tl.touch(ws / "notes.txt", "x")
    tl.touch(ws / "node_modules" / "m.py")
    (ws / "pkg").mkdir()
    for path in (ws / "notes.txt", ws / "node_modules" / "m.py", ws / "pkg"):
        server.call("filesystem", {"action": "read", "path": str(path)})
    assert calls == []
    assert server.call("filesystem", {"action": "read", "path": str(a)})["content"] == "x = 1\n"  # it raised
    assert calls == [a.resolve()]
