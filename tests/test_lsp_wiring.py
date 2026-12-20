"""Language servers wired into LocalForge: config, the lsp tool, edit checks, read warm-up, change notices."""
import itertools
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_lsp as tl
from agent_runtime import lsp, lsp_bridge, security
from agent_runtime.config import Config
from agent_runtime.errors import RuntimeFault
from agent_runtime.server import SCHEMAS, Server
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
    assert "lsp" not in names(make(ws, lsp=True, mode="READ_ONLY"))
    assert "lsp" not in names(make(ws, lsp=True, lsp_languages=[]))  # no language left: off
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
def test_the_language_enum_lists_the_configured_languages(tmp_path):
    def languages(server):
        [tool] = [t for t in server.tools() if t["name"] == "lsp"]
        return tool["inputSchema"]["properties"]["language"]["enum"]
    assert languages(make(tmp_path, lsp=True)) == ["python", "typescript"]
    server = make(tmp_path, lsp=True, lsp_languages=["python", "csharp"], lsp_opt_in={"csharp": [str(tmp_path)]})
    assert languages(server) == ["python", "csharp"]
    assert SCHEMAS["lsp"]["properties"]["language"]["enum"] == ["python", "typescript", "csharp"]


@pytest.mark.lsp
def test_the_lsp_config_keys_reach_the_specs_and_the_manager(tmp_path, monkeypatch):
    server = make(tmp_path, lsp=True, lsp_edit_wait={"python": 4.5}, lsp_idle_timeout={"python": 7})
    assert (server.cap.lsp.specs["python"].edit_wait, server.cap.lsp.specs["python"].idle_timeout) == (4.5, 7)
    assert set(make(tmp_path, lsp=True, lsp_languages=["typescript"]).cap.lsp.specs) == {"typescript"}
    seen = {}

    class Spy:
        def __init__(self, roots, **kw):
            seen.update(kw)

        def close_all(self):
            pass
    monkeypatch.setattr(lsp, "LspManager", Spy)
    bp, ts, repo = str(tmp_path / "bp.exe"), str(tmp_path / "tsserver.js"), str(tmp_path / "repo")
    server = make(tmp_path, lsp=True, lsp_overrides={"python": bp}, lsp_tsserver=ts,
                  lsp_opt_in={"csharp": [repo]}, lsp_max_open=7)
    server.cap.lsp.manager()
    assert (seen["overrides"], seen["tsserver"], seen["opt_in"], seen["max_open"]) == (
        {"python": bp}, ts, {"csharp": [repo]}, 7)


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
def test_results_in_denied_paths_are_left_out_and_outside_the_roots_lose_their_preview(lsp_server, tmp_path):
    ws = tmp_path / "ws"
    f = tl.touch(ws / "a.py", "def foo():\n    return foo\n")
    secret = tl.touch(ws / "secrets" / "s.py", "PASSWORD = foo\n")
    lib = tl.touch(tmp_path / "lib" / "lib.py", "foo = 1\n")

    def at(path):
        return {"uri": lsp.path_to_uri(path), "range": {"start": {"line": 0, "character": 0},
                                                        "end": {"line": 0, "character": 3}}}
    places = [at(f), at(secret), at(lib)]
    symbols = [{"name": "foo", "kind": 12, "location": at(p)} for p in (f, secret)]
    server, _ = lsp_server(tl.fake_spec(tmp_path, responses={
        "textDocument/references": places, "textDocument/definition": places, "workspace/symbol": symbols}),
        denied_paths=[str(ws / "secrets")])
    for action in ("references", "definition"):
        r = server.call("lsp", {"action": action, "path": str(f), "line": 1, "symbol": "foo", "wait": 15})
        paths = {Path(p["path"]).name: p for p in r["locations"]}
        assert set(paths) == {"a.py", "lib.py"} and r["omitted"] == 1, action
        assert paths["a.py"]["preview"] == "def foo():" and paths["lib.py"]["preview"] is None
        assert paths["lib.py"]["line"] == 1 and "1 result in denied paths left out" in r["note"]
    r = server.call("lsp", {"action": "workspace_symbols", "query": "foo", "path": str(f)})
    assert [Path(s["path"]).name for s in r["symbols"]] == ["a.py"] and r["omitted"] == 1
    assert "PASSWORD" not in json.dumps(r)


@pytest.mark.lsp
def test_screen_checks_every_entry_not_only_the_first(lsp_server, tmp_path):
    server, ws = lsp_server(denied_paths=[str(tmp_path / "ws" / "secrets")])
    result = {"things": [{"name": "no place"}, {"path": str(ws / "secrets" / "k.py"), "line": 1},
                         {"path": str(ws / "a.py"), "line": 1}], "total": 3}
    r = server.cap.lsp._screen(result)
    assert [t.get("name") or Path(t["path"]).name for t in r["things"]] == ["no place", "a.py"]
    assert r["omitted"] == 1 and r["total"] == 2


@pytest.mark.lsp
def test_screen_drops_an_entry_that_is_not_a_dict(lsp_server, tmp_path):
    server, ws = lsp_server(denied_paths=[str(tmp_path / "ws" / "secrets")])
    result = {"things": ["raw text", {"path": str(ws / "a.py"), "line": 1}], "total": 2}
    r = server.cap.lsp._screen(result)  # an entry it can't check is left out, not passed through
    assert [Path(t["path"]).name for t in r["things"]] == ["a.py"]
    assert r["omitted"] == 1 and r["total"] == 1


@pytest.mark.lsp
def test_calls_are_screened_by_the_entry_path_and_keep_their_call_path(lsp_server, tmp_path):
    ws = tmp_path / "ws"
    f = tl.touch(ws / "a.py", "def foo():\n    return foo\n")
    secret = tl.touch(ws / "secrets" / "s.py", "PASSWORD = foo\n")
    lib = tl.touch(tmp_path / "lib" / "lib.py", "def helper(): pass\n")

    def item(path, name):
        return {"name": name, "kind": 12, "uri": lsp.path_to_uri(path), "range": tl.rng(0, 0, 3),
                "selectionRange": tl.rng(0, 0, 3)}
    call = {"fromRanges": [tl.rng(1, 4)]}
    spec = tl.fake_spec(tmp_path, responses={
        "textDocument/prepareCallHierarchy": [item(f, "foo")],
        "callHierarchy/incomingCalls": [{"from": item(f, "caller"), **call}, {"from": item(secret, "hidden"), **call}],
        "callHierarchy/outgoingCalls": [{"to": item(lib, "helper"), **call}, {"to": item(secret, "hidden"), **call}]})
    server, _ = lsp_server(spec, denied_paths=[str(ws / "secrets")])
    args = {"action": "calls", "path": str(f), "line": 1, "symbol": "foo", "wait": 15}
    r = server.call("lsp", {**args, "direction": "incoming"})
    [kept] = r["calls"]
    assert (kept["name"], Path(kept["path"]).name, kept["call_path"]) == ("caller", "a.py", kept["path"])
    assert kept["preview"] == "def foo():" and kept["call_lines"] == [2]
    assert r["omitted"] == 1 and "1 result in denied paths left out" in r["note"] and "PASSWORD" not in json.dumps(r)
    assert r["total"] == 1  # the denied entry is not counted
    r = server.call("lsp", {**args, "direction": "outgoing"})
    [kept] = r["calls"]  # the callee outside the read roots keeps its place, not its preview; call_path is the queried file
    assert (kept["name"], Path(kept["path"]).name, kept["preview"]) == ("helper", "lib.py", None)
    assert Path(kept["call_path"]).resolve() == f.resolve() and kept["call_lines"] == [2] and r["omitted"] == 1


@pytest.mark.lsp
def test_location_links_and_workspace_symbols_are_screened_too(lsp_server, tmp_path):
    ws = tmp_path / "ws"
    f = tl.touch(ws / "a.py", "def foo():\n    return foo\n")
    secret = tl.touch(ws / "secrets" / "s.py", "PASSWORD = foo\n")

    def link(path):
        return {"targetUri": lsp.path_to_uri(path), "targetRange": tl.rng(0, 0, 14), "targetSelectionRange": tl.rng(0, 4, 7)}
    symbols = [{"name": "foo", "kind": 12, "containerName": "mod", "location": {"uri": lsp.path_to_uri(f)}},  # no range
               {"name": "hidden", "kind": 12, "containerName": "vault", "location": {"uri": lsp.path_to_uri(secret)}}]
    spec = tl.fake_spec(tmp_path, responses={"textDocument/definition": [link(f), link(secret)], "workspace/symbol": symbols})
    server, _ = lsp_server(spec, denied_paths=[str(ws / "secrets")])
    r = server.call("lsp", {"action": "definition", "path": str(f), "line": 1, "symbol": "foo", "wait": 15})
    [place] = r["locations"]
    assert (Path(place["path"]).name, place["line"], place["column"], place["preview"]) == ("a.py", 1, 5, "def foo():")
    assert r["omitted"] == 1 and "PASSWORD" not in json.dumps(r)
    r = server.call("lsp", {"action": "workspace_symbols", "query": "foo", "path": str(f)})
    [sym] = r["symbols"]
    assert (sym["name"], sym["container"], sym["line"], sym["column"]) == ("foo", "mod", 1, 1)  # no range: line 1
    assert r["omitted"] == 1 and "vault" not in json.dumps(r) and r["total"] == 1


@pytest.mark.lsp
def test_screen_covers_any_result_list_of_places(lsp_server, tmp_path):
    ws = tmp_path / "ws"
    f, secret = tl.touch(ws / "a.py"), tl.touch(ws / "secrets" / "s.py")
    server, _ = lsp_server(denied_paths=[str(ws / "secrets")])
    r = server.cap.lsp._screen({"things": [{"path": str(secret), "preview": "PASSWORD"}, {"path": str(f)}], "total": 2})
    assert r["things"] == [{"path": str(f)}] and (r["omitted"], r["total"]) == (1, 1)


@pytest.mark.parametrize("raw, text", [(b"x = 1\n", True), (b"x = 1\x00\n", False), (b"\xff\xfex\x00", False),
                                       (b"\xfe\xff\x00x", False), (b"#" * 9000 + b"\x00", True)])
def test_text_is_false_for_utf16_and_nul_in_the_first_8_kb(raw, text):
    assert lsp_bridge._text(raw) is text  # the manager reads UTF-8; a NUL after 8 KB is what _refuse_binary lets through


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


@pytest.mark.lsp
def test_servers_get_the_environment_without_denied_variables(lsp_server, monkeypatch):
    server, ws = lsp_server()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "not-for-servers")
    monkeypatch.setenv("LF_TEST_TOKEN", "not-for-servers")  # a name glob (*TOKEN*), not a listed name
    envs, real_spawn = [], lsp.default_spawn
    monkeypatch.setattr(lsp, "default_spawn", lambda argv, cwd, env: envs.append(env) or real_spawn(argv, cwd, env))
    started(server, tl.touch(ws / "a.py"))
    assert envs and envs[0] is not None and "PATH" in {k.upper() for k in envs[0]}
    assert not {"AWS_SECRET_ACCESS_KEY", "LF_TEST_TOKEN"} & {k.upper() for k in envs[0]}


@pytest.mark.lsp
def test_servers_get_extra_environment_minus_denied_names(lsp_server, monkeypatch):
    server, ws = lsp_server(extra_environment={"LF_TEST_EXTRA": "yes", "LF_TEST_EXTRA_TOKEN": "no"})
    envs, real_spawn = [], lsp.default_spawn
    monkeypatch.setattr(lsp, "default_spawn", lambda argv, cwd, env: envs.append(env) or real_spawn(argv, cwd, env))
    started(server, tl.touch(ws / "a.py"))
    assert envs[0]["LF_TEST_EXTRA"] == "yes" and "LF_TEST_EXTRA_TOKEN" not in envs[0]


def test_child_environment_layers_os_then_extra_then_the_servers_own(monkeypatch):
    monkeypatch.setenv("LF_T_OS", "os")
    monkeypatch.setenv("LF_T_BOTH", "os")
    monkeypatch.setenv("LF_T_OS_TOKEN", "secret")
    cfg = SimpleNamespace(deny_environment=["*_TOKEN"], extra_environment={
        "LF_T_BOTH": "extra", "LF_T_NUM": 5, "LF_T_X_TOKEN": "no", "LF_T_OWN": "extra"})
    env = security.child_environment(cfg, {"LF_T_OWN": "own", "LF_T_NEW": "own"})
    assert {k: v for k, v in env.items() if k.startswith("LF_T_")} == {
        "LF_T_OS": "os", "LF_T_BOTH": "extra", "LF_T_NUM": "5", "LF_T_OWN": "own", "LF_T_NEW": "own"}
    assert "PATH" in {k.upper() for k in env}  # the whole environment, not an allowlist
    assert security.child_environment(cfg)["LF_T_OWN"] == "extra"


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


# --- edits report new errors (D3) ---

def edit(server, action, path, **args):
    shapes = {"write": {"content": args.get("new", "")},
              "replace_text": {"old_text": args.get("old"), "new_text": args.get("new")},
              "multi_edit": {"edits": [{"old_text": args.get("old"), "new_text": args.get("new")}]}}
    return server.call("filesystem", {"action": action, "path": str(path), **shapes[action]})


@pytest.mark.lsp
@pytest.mark.parametrize("action", ["write", "replace_text", "multi_edit"])
def test_each_edit_gets_an_lsp_block_by_the_edit_result_rule(lsp_server, action):
    server, ws = lsp_server()
    a = tl.touch(ws / "a.py", "x = 1\n")
    first = edit(server, action, a, old="x = 1\n", new="x = 2\n")
    assert first["lsp"]["status"] == "starting" and first["lsp"]["message"]  # the edit started it, never waited
    started(server, a)
    r = edit(server, action, a, old="x = 2\n", new="x = E2\n")
    assert (r["lsp"]["new_count"], r["lsp"]["fixed_count"], r["lsp"]["new_errors"][0]["code"]) == (1, 0, "E2")
    assert r["lsp"]["new_errors"][0]["line"] == 1 and "severity" not in r["lsp"]["new_errors"][0]
    r = edit(server, action, a, old="x = E2\n", new="x = 3\n")
    assert r["lsp"] == {"new_errors": [], "new_count": 0, "fixed_count": 1}
    assert edit(server, action, a, old="x = 3\n", new="x = 4\n")["lsp"] == "ok"
    assert (ws / "a.py").read_text() == "x = 4\n"


@pytest.mark.lsp
def test_apply_patch_puts_a_block_on_each_file(lsp_server):
    server, ws = lsp_server()
    a, b = tl.touch(ws / "a.py", "x = 1\n"), tl.touch(ws / "b.py", "y = 1\n")
    started(server, a)
    patch = ("--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = E5\n"
             "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-y = 1\n+y = 2\n"
             "--- /dev/null\n+++ b/c.txt\n@@ -0,0 +1 @@\n+text\n")
    files = server.call("filesystem", {"action": "apply_patch", "path": str(ws), "patch": patch})["files"]
    by_name = {Path(f["path"]).name: f for f in files}
    assert by_name["a.py"]["lsp"]["new_count"] == 1 and by_name["b.py"]["lsp"] == "ok" and "lsp" not in by_name["c.txt"]


@pytest.mark.lsp
def test_apply_patch_checks_within_one_budget_then_skips_the_rest(lsp_server, tmp_path, monkeypatch):
    server, ws = lsp_server(tl.lint_spec(tmp_path, wait=1, extra={"delays": {"textDocument/diagnostic": 30}}))
    files = [tl.touch(ws / f"m{n}.py", "x = 1\n") for n in range(8)]
    started(server, files[0])
    m, asked = server.cap.lsp.existing(), []
    real_check = m.check_edit
    monkeypatch.setattr(m, "check_edit", lambda path, *a, **k: asked.append(path) or real_check(path, *a, **k))
    patch = "".join(f"--- a/{f.name}\n+++ b/{f.name}\n@@ -1 +1 @@\n-x = 1\n+x = 2\n" for f in files)
    r = server.call("filesystem", {"action": "apply_patch", "path": str(ws), "patch": patch})
    blocks = [f["lsp"] for f in r["files"]]
    assert len(asked) == 1  # the server never answered the first: the other 7 were not asked, not 8 x the wait
    assert blocks[0]["status"] == "timeout" and blocks[1:] == [{"status": "skipped"}] * 7
    assert "edit checks skipped for 7 files (server busy or not answering); call lsp diagnostics for them" in r["note"]


@pytest.mark.lsp
def test_no_block_without_a_server_for_the_file_or_with_lsp_off(lsp_server, tmp_path):
    server, ws = lsp_server()
    assert "lsp" not in edit(server, "write", ws / "notes.txt", new="E1\n")
    assert "lsp" not in edit(server, "write", ws / "node_modules" / "m.py", new="E1\n")
    assert server.cap.lsp.existing() is None
    off = make(tmp_path / "ws")
    assert "lsp" not in edit(off, "write", ws / "a.py", new="E1\n")


@pytest.mark.lsp
def test_unavailable_shows_once_per_language_root_and_reason(lsp_server):
    server, ws = lsp_server(tl.missing_spec(markers=()))
    a = tl.touch(ws / "a.py")
    r = edit(server, "write", a, new="x = 2\n")
    assert r["lsp"]["status"] == "unavailable" and "no-such-langserver-xyz not found" in r["lsp"]["reason"]
    assert "lsp" not in edit(server, "write", a, new="x = 3\n")
    assert "lsp" not in edit(server, "write", ws / "b.py", new="x = 3\n")  # same server, same reason


@pytest.mark.lsp
def test_the_manager_hears_of_the_write_before_the_check_with_texts_decoded_like_its_own(lsp_server, monkeypatch):
    server, ws = lsp_server()
    a = ws / "a.py"
    a.write_bytes(b"\xef\xbb\xbfx = 1\r\n\xff\n")
    m = server.cap.lsp.manager()
    seen = []
    monkeypatch.setattr(m, "files_changed", lambda changes: seen.append(("changed", changes)))
    monkeypatch.setattr(m, "check_edit", lambda p, old, new: seen.append(("check", p, old, new)) or {
        "status": "timeout", "busy": True, "message": "busy"})
    r = edit(server, "write", a, new="x = 2\n")  # keeps the byte order mark
    assert r["lsp"] == {"status": "busy"} and a.read_bytes().startswith(b"\xef\xbb\xbf")
    assert seen == [("changed", [(a.resolve(), 2)]), ("check", a.resolve(), "x = 1\r\n\ufffd\n", "x = 2\n")]
    seen.clear()
    edit(server, "write", ws / "new.py", new="y = 1\n")
    assert seen == [("changed", [((ws / "new.py").resolve(), 1)]), ("check", (ws / "new.py").resolve(), "", "y = 1\n")]


@pytest.mark.lsp
def test_a_utf16_file_gets_no_check(lsp_server):
    server, ws = lsp_server()
    a = tl.touch(ws / "a.py")
    started(server, a)
    u = ws / "u.py"
    r = server.call("filesystem", {"action": "write", "path": str(u), "content": "x = E1\n", "encoding": "utf-16"})
    assert u.read_bytes().startswith(b"\xff\xfe") and "lsp" not in r
    r = server.call("filesystem", {"action": "replace_text", "path": str(u), "old_text": "E1", "new_text": "E2",
                                   "encoding": "utf-16"})
    assert "lsp" not in r


@pytest.mark.lsp
def test_apply_patch_marks_only_files_that_would_have_been_checked_as_skipped(lsp_server, monkeypatch):
    server, ws = lsp_server()
    bridge = server.cap.lsp
    started(server, tl.touch(ws / "a.py"))
    bridge.specs["python"].edit_wait = 0  # the budget is spent before the first file
    monkeypatch.setattr(lsp, "MAX_FILE_BYTES", 64)
    files = {"text.py": b"x = 1\n", "u16.py": "x = 1\n".encode("utf-16"), "nul.py": b"x = 1\n\x00",
             "big.py": b"x = 1\n" + b"#" * 100}
    items = []
    for name, data in files.items():
        path = ws / name
        path.write_bytes(data)
        items.append((path, bridge.before(path)))
        path.write_bytes(data + b"#")  # the edit
    blocks, note = bridge.after_patch(items)
    assert blocks == [{"status": "skipped"}, None, None, None]  # UTF-16, a NUL and over 5 MB were never checked
    assert note == "edit checks skipped for 1 file (time budget); call lsp diagnostics for them"
    assert bridge.after_edit(*items[0], check=False) == {"status": "skipped"}  # W-A's failure path ignores this


@pytest.mark.lsp
def test_apply_patch_counts_no_skipped_file_when_no_server_is_ready_for_it(lsp_server):
    server, ws = lsp_server(tl.missing_spec(markers=()))
    bridge = server.cap.lsp
    a = tl.touch(ws / "a.py", "x = 1\n")
    bridge.specs["python"].edit_wait = 0  # past the deadline before the first file
    items = [(a, bridge.before(a))]
    a.write_text("x = 2\n")
    blocks, note = bridge.after_patch(items)  # no server installed: a check would have shown nothing either
    assert blocks == [None] and note is None
    assert server.cap.lsp.existing().status() == []  # and none was started for it


@pytest.mark.lsp
def test_apply_patch_on_a_server_still_starting_skips_the_rest_and_says_so(lsp_server, tmp_path):
    server, ws = lsp_server(tl.lint_spec(tmp_path, extra={"delays": {"initialize": 3}}))
    bridge = server.cap.lsp
    paths = [tl.touch(ws / f"{name}.py", "x = 1\n") for name in "abcd"]
    items = [(p, bridge.before(p)) for p in paths]
    for p in paths:
        p.write_text("x = 2\n")
    blocks, note = bridge.after_patch(items)  # the first check starts the server: a cold start
    assert blocks[0]["status"] == "starting" and blocks[1:] == [{"status": "skipped"}] * 3
    assert note == "edit checks skipped for 3 files (server busy or not answering); call lsp diagnostics for them"


@pytest.mark.lsp
def test_apply_patch_skips_a_file_whose_server_was_never_started_after_a_starting_answer(lsp_server, tmp_path):
    ts = tl.touch(tmp_path / "ts5" / "tsserver.js", "")
    server, ws = lsp_server(tl.lint_spec(tmp_path, extra={"delays": {"initialize": 3}}), lsp_tsserver=str(ts))
    bridge = server.cap.lsp
    bridge.specs["typescript"] = tl.fake_spec(tmp_path, "typescript", [".ts"])  # a second language, no server yet
    bridge._extensions.add(".ts")
    paths = [tl.touch(ws / "a.py", "x = 1\n"), tl.touch(ws / "b.ts", "x = 1\n")]
    items = [(p, bridge.before(p)) for p in paths]
    for p in paths:
        p.write_text("x = 2\n")
    blocks, note = bridge.after_patch(items)  # the python server answers starting: the .ts file is not checked
    assert blocks[0]["status"] == "starting" and blocks[1] == {"status": "skipped"}
    assert note == "edit checks skipped for 1 file (server busy or not answering); call lsp diagnostics for them"
    assert [s["language"] for s in bridge.existing().status()] == ["python"]  # and none was started for it


@pytest.mark.lsp
def test_apply_patch_skips_what_is_left_once_the_deadline_passes_after_ok_results(lsp_server, monkeypatch):
    server, ws = lsp_server()
    bridge = server.cap.lsp
    a, b = tl.touch(ws / "a.py", "x = 1\n"), tl.touch(ws / "b.py", "y = 1\n")
    started(server, a)
    bridge.specs["python"].edit_wait = 30  # a deadline of 60 s on the clock below: a stalled box can't time the check out
    items = [(p, bridge.before(p)) for p in (a, b)]
    for p in (a, b):
        p.write_text("z = 2\n")
    ticks = iter([0, 1])  # the deadline, then the first file: inside it; every later reading is past it
    monkeypatch.setattr(lsp_bridge, "time", SimpleNamespace(monotonic=lambda: next(ticks, 99)))
    blocks, note = bridge.after_patch(items)
    assert blocks == ["ok", {"status": "skipped"}]
    assert note == "edit checks skipped for 1 file (time budget); call lsp diagnostics for them"


@pytest.mark.lsp
def test_lsp_failures_never_fail_the_edit(lsp_server, monkeypatch):
    server, ws = lsp_server()
    a = tl.touch(ws / "a.py")
    m = server.cap.lsp.manager()
    monkeypatch.setattr(m, "check_edit", lambda *a: 1 / 0)
    r = edit(server, "write", a, new="x = 2\n")
    assert r["lsp"]["status"] == "error" and "ZeroDivisionError" in r["lsp"]["message"]
    monkeypatch.setattr(m, "check_edit", lambda *a: {"status": "error", "message": "boom", "language": "python"})
    assert edit(server, "write", a, new="x = 3\n")["lsp"] == {"status": "error", "message": "boom"}
    assert a.read_text() == "x = 3\n"


@pytest.mark.lsp
def test_two_edits_of_one_file_leave_the_server_with_the_last_text(lsp_server, monkeypatch):
    server, ws = lsp_server()
    a = tl.touch(ws / "a.py", "x = 1\n")
    started(server, a)
    m = server.cap.lsp.existing()
    entered, go, real = threading.Event(), threading.Event(), m.check_edit

    def held_first(p, old, new):
        if not entered.is_set():
            entered.set()
            go.wait(10)
        return real(p, old, new)
    monkeypatch.setattr(m, "check_edit", held_first)
    blocks = {}
    first = threading.Thread(target=lambda: blocks.update(first=edit(server, "write", a, new="x = E1\n")["lsp"]))
    first.start()
    assert entered.wait(10)
    second = threading.Thread(target=lambda: blocks.update(second=edit(server, "write", a, new="x = 2\n")["lsp"]))
    second.start()
    time.sleep(0.5)  # the second edit gets its chance to run while the first check is held
    go.set()
    first.join(20)
    second.join(20)
    assert a.read_text() == "x = 2\n" and m.document(a)["text"] == "x = 2\n"
    assert blocks["first"]["new_count"] == 1 and blocks["second"]["fixed_count"] == 1


@pytest.mark.lsp
def test_an_open_file_written_without_a_check_is_synced(lsp_server, tmp_path):
    server, ws = lsp_server(lsp_check_edits=False)
    a = tl.touch(ws / "a.py", "x = 1\n")
    started(server, a)  # symbols opened a
    assert "lsp" not in edit(server, "write", a, new="x = 2\n")
    tl.wait_until(lambda: [e for e in tl.logged(tmp_path, "textDocument/didChange")
                           if e["params"]["contentChanges"][0]["text"] == "x = 2\n"])
    assert "lsp" not in edit(server, "write", ws / "b.py", new="E1\n")  # not open, no check: nothing at all
    assert not opened(tmp_path, ws / "b.py")


@pytest.mark.lsp
def test_edit_checks_and_the_lsp_block_both_show(lsp_server):
    server, ws = lsp_server(edit_checks={"*.py": [sys.executable, "-c", "pass"]})
    a = tl.touch(ws / "a.py")
    started(server, a)
    r = edit(server, "write", a, new="x = 2\n")
    assert r["check"]["ok"] and r["lsp"] == "ok"


# --- deletes, moves and copies tell the servers (D4) ---

def spy(server, ws, monkeypatch):
    """files_changed calls on the server's manager, as sorted [(path relative to ws, kind)] per call."""
    m = server.cap.lsp.manager()
    seen, real = [], m.files_changed

    def record(changes):
        seen.append(sorted((Path(p).resolve().relative_to(ws.resolve()).as_posix(), k) for p, k in changes))
        return real(changes)
    monkeypatch.setattr(m, "files_changed", record)
    return seen


def fs(server, action, path, **args):
    return server.call("filesystem", {"action": action, "path": str(path), **args})


@pytest.mark.lsp
def test_file_delete_move_and_copy_send_one_change_batch_each(lsp_server, monkeypatch):
    server, ws = lsp_server()
    a, n = tl.touch(ws / "a.py"), tl.touch(ws / "n.txt", "x")
    seen = spy(server, ws, monkeypatch)
    fs(server, "copy", a, destination=str(ws / "b.py"))
    fs(server, "move", a, destination=str(ws / "c.py"))
    fs(server, "copy", ws / "b.py", destination=str(ws / "c.py"), overwrite=True)
    fs(server, "delete", ws / "b.py")
    fs(server, "delete", n)
    assert seen == [[("b.py", 1)], [("a.py", 3), ("c.py", 1)], [("c.py", 2)], [("b.py", 3)]]
    assert not [k for k in fs(server, "delete", ws / "c.py") if k == "lsp"]


@pytest.mark.lsp
def test_a_move_onto_an_open_file_syncs_it(lsp_server, tmp_path):
    server, ws = lsp_server()
    a, c = tl.touch(ws / "a.py", "moved = 1\n"), tl.touch(ws / "c.py")
    started(server, c)  # c is open
    fs(server, "move", a, destination=str(c), overwrite=True)
    tl.wait_until(lambda: [e for e in tl.logged(tmp_path, "textDocument/didChange")
                           if e["params"]["contentChanges"][0]["text"] == "moved = 1\n"])


@pytest.mark.lsp
def test_folder_delete_move_and_copy_list_the_files_servers_know(lsp_server, monkeypatch):
    server, ws = lsp_server()
    for name in ("pkg/x.py", "pkg/sub/y.py", "pkg/z.txt", "pkg/node_modules/w.py"):
        tl.touch(ws / name)
    seen = spy(server, ws, monkeypatch)
    fs(server, "copy", ws / "pkg", destination=str(ws / "cp"), recursive=True)
    fs(server, "move", ws / "pkg", destination=str(ws / "mv"))
    fs(server, "delete", ws / "mv", recursive=True)
    assert seen == [[("cp/sub/y.py", 1), ("cp/x.py", 1)],
                    [("mv/sub/y.py", 1), ("mv/x.py", 1), ("pkg/sub/y.py", 3), ("pkg/x.py", 3)],
                    [("mv/sub/y.py", 3), ("mv/x.py", 3)]]


@pytest.mark.lsp
def test_a_folder_past_the_cap_gets_a_restart_note(lsp_server, monkeypatch):
    server, ws = lsp_server()
    for name in ("pkg/a.py", "pkg/b.py", "pkg/c.py"):
        tl.touch(ws / name)
    seen = spy(server, ws, monkeypatch)
    monkeypatch.setattr(lsp_bridge, "MAX_FOLDER_FILES", 2)
    r = fs(server, "delete", ws / "pkg", recursive=True)
    assert f"language servers may be stale for {(ws / 'pkg').resolve()}; call lsp restart" in r["note"]
    assert seen == [[("pkg/a.py", 3), ("pkg/b.py", 3)]]


@pytest.mark.lsp
def test_a_folder_with_exactly_the_cap_of_files_gets_no_note(lsp_server, monkeypatch):
    server, ws = lsp_server()
    for name in ("pkg/a.py", "pkg/b.py", "pkg/c.txt"):
        tl.touch(ws / name)
    server.cap.lsp.manager()
    monkeypatch.setattr(lsp_bridge, "MAX_FOLDER_FILES", 2)
    assert "note" not in fs(server, "delete", ws / "pkg", recursive=True)


@pytest.mark.lsp
def test_a_tree_of_empty_folders_stops_the_walk_at_the_entry_cap(lsp_server, monkeypatch):
    server, ws = lsp_server()
    for n in range(10):
        (ws / "pkg" / f"d{n}").mkdir(parents=True)
    tl.touch(ws / "pkg" / "z" / "x.py")
    seen = spy(server, ws, monkeypatch)
    monkeypatch.setattr(lsp_bridge, "MAX_FOLDER_WALK", 5)
    r = fs(server, "delete", ws / "pkg", recursive=True)
    assert "language servers may be stale" in r["note"] and seen == []


@pytest.mark.lsp
def test_a_walk_past_walk_seconds_stops_there_and_says_so(lsp_server, monkeypatch):
    server, ws = lsp_server()
    for name in ("pkg/a.py", "pkg/b.py", "pkg/c.py"):
        tl.touch(ws / name)
    seen = spy(server, ws, monkeypatch)
    w = lsp_bridge.WALK_SECONDS
    # The deadline is 0 + w: looks 1 (folder pkg) and 2 (a.py) come at it, 3 (b.py) past it.
    ticks = itertools.chain([0, w, w], itertools.count(w + 1))

    class Time:  # lsp_bridge's time module, only its monotonic faked
        def __getattr__(self, name):
            return getattr(time, name)

        def monotonic(self):
            return next(ticks)
    monkeypatch.setattr(lsp_bridge, "time", Time())
    r = fs(server, "delete", ws / "pkg", recursive=True)
    assert "language servers may be stale" in r["note"] and seen == [[("pkg/a.py", 3)]]


@pytest.mark.lsp
def test_no_walk_without_a_manager_and_no_failure_from_one(lsp_server, monkeypatch):
    server, ws = lsp_server()
    tl.touch(ws / "pkg" / "a.py")
    with monkeypatch.context() as broken:
        broken.setattr(server.cap.lsp, "_extensions", None)  # the walk's first file test raises
        r = fs(server, "delete", ws / "pkg", recursive=True)  # no manager yet: nothing is walked
        assert "lsp" not in r
        assert server.cap.lsp.existing() is None and not (ws / "pkg").exists()
        m = server.cap.lsp.manager()
        tl.touch(ws / "pkg" / "a.py")
        r = fs(server, "delete", ws / "pkg", recursive=True)
        assert r["lsp"]["status"] == "error" and "TypeError" in r["lsp"]["message"] and not (ws / "pkg").exists()
    monkeypatch.setattr(m, "files_changed", lambda changes: 1 / 0)
    r = fs(server, "move", tl.touch(ws / "a.py"), destination=str(ws / "b.py"))
    assert r["lsp"]["status"] == "error" and (ws / "b.py").exists()


def servers(server):
    return [(s["root"], s["state"]) for s in server.call("lsp", {"action": "status"})["servers"]]


@pytest.mark.lsp
@pytest.mark.parametrize("action, args", [("delete", {"recursive": True}), ("move", {"destination": "moved"})])
def test_a_folder_a_server_is_rooted_in_can_be_deleted_or_moved(lsp_server, action, args):
    server, ws = lsp_server()
    started(server, tl.touch(ws / "pkg" / "a.py"))
    assert servers(server) == [(str((ws / "pkg").resolve()), "ready")]  # a file with no markers: its top folder
    if "destination" in args:
        args = {"destination": str(ws / args["destination"])}
    r = fs(server, action, ws / "pkg", **args)
    # Windows can't remove or rename a running process's working folder: the server is stopped first.
    assert not (ws / "pkg").exists(), r
    assert [state for _, state in servers(server)] == ["stopped"]


@pytest.mark.lsp
def test_a_folder_delete_right_after_lsp_stop_waits_for_that_server_to_exit(lsp_server, tmp_path):
    server, ws = lsp_server(tl.lint_spec(tmp_path, extra={"delays": {"shutdown": 1.5}}))  # slow to exit
    started(server, tl.touch(ws / "pkg" / "a.py"))
    server.call("lsp", {"action": "stop", "root": str(ws / "pkg")})  # stop doesn't wait for the exit
    r = fs(server, "delete", ws / "pkg", recursive=True)
    assert not (ws / "pkg").exists(), r


@pytest.mark.lsp
def test_a_folder_delete_stops_a_server_rooted_below_it(lsp_server, tmp_path):
    server, ws = lsp_server(tl.lint_spec(tmp_path, extra={"root_markers": ["marker.cfg"]}))
    tl.touch(ws / "pkg" / "inner" / "marker.cfg", "")
    started(server, tl.touch(ws / "pkg" / "inner" / "a.py"))
    assert servers(server) == [(str((ws / "pkg" / "inner").resolve()), "ready")]
    r = fs(server, "delete", ws / "pkg", recursive=True)
    assert not (ws / "pkg").exists(), r
    assert [state for _, state in servers(server)] == ["stopped"]


@pytest.mark.lsp
def test_a_folder_delete_leaves_a_server_in_a_sibling_with_the_same_prefix_running(lsp_server):
    server, ws = lsp_server()
    started(server, tl.touch(ws / "pkg" / "a.py"))
    started(server, tl.touch(ws / "pkg2" / "b.py"))
    fs(server, "delete", ws / "pkg", recursive=True)
    assert dict(servers(server)) == {str((ws / "pkg").resolve()): "stopped", str((ws / "pkg2").resolve()): "ready"}


@pytest.mark.lsp
def test_deleting_a_subfolder_of_a_server_root_leaves_the_server_running(lsp_server):
    server, ws = lsp_server()
    started(server, tl.touch(ws / "pkg" / "a.py"))
    tl.touch(ws / "pkg" / "sub" / "b.py")
    fs(server, "delete", ws / "pkg" / "sub", recursive=True)
    fs(server, "write", ws / "pkg" / "c.py", content="y = 2\n")
    assert servers(server) == [(str((ws / "pkg").resolve()), "ready")]


@pytest.mark.lsp
def test_a_refused_folder_delete_leaves_its_server_running(lsp_server):
    server, ws = lsp_server()
    started(server, tl.touch(ws / "pkg" / "a.py"))
    with pytest.raises(RuntimeFault):
        fs(server, "delete", ws / "pkg")  # not recursive, and the folder is not empty
    assert (ws / "pkg" / "a.py").exists()
    assert servers(server) == [(str((ws / "pkg").resolve()), "ready")]


# --- checkpoint restore and undo tell the servers too (D5) ---

@pytest.mark.lsp
def test_undo_and_restore_tell_the_servers_what_they_wrote_and_sync_open_files(lsp_server, tmp_path, monkeypatch):
    server, ws = lsp_server()
    a = tl.touch(ws / "a.py", "x = 1\n")
    started(server, a)  # a is open
    seen = spy(server, ws, monkeypatch)
    edit(server, "write", a, new="x = E1\n")
    made = edit(server, "write", ws / "b.py", new="y = 1\n")
    seen.clear()
    r = fs(server, "undo", a)
    assert seen == [[("a.py", 2)]] and "lsp" not in r
    tl.wait_until(lambda: [e for e in tl.logged(tmp_path, "textDocument/didChange")
                           if e["params"]["contentChanges"][0]["text"] == "x = 1\n"])  # the open a was synced
    r = server.call("filesystem", {"action": "restore", "checkpoint": made["checkpoint"]})
    assert seen[1:] == [[("b.py", 3)]] and "lsp" not in r and not (ws / "b.py").exists()
    r = fs(server, "undo", ws / "b.py")  # undoes the restore: b is back
    assert seen[2:] == [[("b.py", 1)]] and (ws / "b.py").exists()


@pytest.mark.lsp
def test_a_restore_never_fails_on_the_servers(lsp_server, monkeypatch):
    server, ws = lsp_server()
    a = tl.touch(ws / "a.py")
    m = server.cap.lsp.manager()
    edit(server, "write", a, new="x = 2\n")
    monkeypatch.setattr(m, "files_changed", lambda changes: 1 / 0)
    r = fs(server, "undo", a)
    assert r["restored"][0]["result"] == "written" and a.read_text() == "x = 1\n"


# --- install: the lsp extra into LocalForge's own venv is enough for Python (D10) ---

def test_a_server_in_localforges_own_scripts_folder_wins_over_path(tmp_path, monkeypatch):
    scripts, on_path = tmp_path / "scripts", tmp_path / "bin"
    name = "basedpyright-langserver" + (".exe" if os.name == "nt" else "")
    for folder in (scripts, on_path):
        tl.touch(folder / name, "")
        (folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(on_path))
    monkeypatch.setattr(lsp.sysconfig, "get_path", lambda key: str(scripts) if key == "scripts" else None)
    argv, reason = lsp.resolve_command(lsp.default_specs()["python"])
    assert reason is None and Path(argv[0]).parent == scripts and argv[1:] == ["--stdio"]


def test_install_hints_name_the_lsp_extra_and_the_tsserver_key(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(lsp.sysconfig, "get_path", lambda key: str(tmp_path))
    _, reason = lsp.resolve_command(lsp.default_specs()["python"])
    assert "pip install basedpyright" in reason and "localforge-mcp[lsp]" in reason
    _, reason = lsp.resolve_command(lsp.default_specs()["typescript"])
    assert "typescript-language-server" in reason and "lsp_tsserver" in reason
    _, reason = lsp.resolve_tsserver(tmp_path)
    assert "lsp_tsserver" in reason
