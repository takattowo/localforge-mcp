"""workspace map: the repo map (agent_runtime/repomap.py) wired into the server."""
import json

import pytest
from agent_runtime import repomap
from agent_runtime.config import Config
from agent_runtime.errors import RuntimeFault
from test_runtime import make

REPO_MAP_KEYS = ("repo_map_time_budget_seconds", "repo_map_max_files", "repo_map_max_file_bytes")


def _load(tmp_path, **keys):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
    return Config.load(str(path))


def test_repo_map_config_keys_have_defaults(tmp_path):
    cfg = _load(tmp_path)
    assert (cfg.repo_map_time_budget_seconds, cfg.repo_map_max_files, cfg.repo_map_max_file_bytes,
            cfg.repo_map_cache_files) == (20, 20000, 1_000_000, 50000)
    cfg = _load(tmp_path, repo_map_time_budget_seconds=5, repo_map_max_files=7, repo_map_max_file_bytes=9,
                repo_map_cache_files=0)
    assert (cfg.repo_map_time_budget_seconds, cfg.repo_map_max_files, cfg.repo_map_max_file_bytes,
            cfg.repo_map_cache_files) == (5, 7, 9, 0)


@pytest.mark.parametrize("key", REPO_MAP_KEYS)
def test_repo_map_limits_must_be_positive(tmp_path, key):
    for bad in (0, -1):
        with pytest.raises(ValueError, match=key + " must be positive"):
            _load(tmp_path, **{key: bad})


def test_repo_map_cache_files_is_zero_or_positive(tmp_path):
    with pytest.raises(ValueError, match="repo_map_cache_files must be 0"):
        _load(tmp_path, repo_map_cache_files=-1)


def _repo(root):
    """Two Python files: app.py uses what core/engine.py defines."""
    (root / "core").mkdir(parents=True)
    (root / "core" / "engine.py").write_text("class Engine:\n    def run_engine(self):\n        return 1\n")
    (root / "app.py").write_text("from core.engine import Engine\n\n\ndef start_app():\n    Engine().run_engine()\n")
    return root


def _map(server, path, **arguments):
    return server.call("workspace", {"action": "map", "path": str(path), **arguments})


def test_map_outlines_a_folder_and_leaves_the_cwd(tmp_path):
    repo = _repo(tmp_path / "repo")
    server = make(tmp_path)
    before = server.call("workspace", {"action": "get"})["cwd"]
    result = _map(server, repo)
    assert next(iter(result)) == "text"
    assert "class Engine:" in result["text"] and "def start_app():" in result["text"]
    assert (result["files_total"], result["files_scanned"], result["truncated"], result["notes"]) == (2, 2, False, [])
    assert result["root"] == str(repo.resolve())
    assert server.call("workspace", {"action": "get"})["cwd"] == before


def test_map_defaults_to_the_cwd(tmp_path):
    repo = _repo(tmp_path / "repo")
    server = make(tmp_path)
    server.call("workspace", {"action": "set_cwd", "path": str(repo)})
    assert server.call("workspace", {"action": "map"})["root"] == str(repo.resolve())


def test_map_path_goes_through_the_read_policy(tmp_path):
    inside = tmp_path / "inside"
    inside.mkdir()
    (inside / "x.py").write_text("x = 1\n")
    server = make(inside)
    with pytest.raises(RuntimeFault) as caught:
        _map(server, tmp_path)
    assert caught.value.code == "path_outside_roots"
    with pytest.raises(RuntimeFault) as caught:
        _map(server, inside / "x.py")
    assert caught.value.code == "not_directory"


def _many(root, files=100, defs=20):
    root.mkdir()
    for i in range(files):
        body = "".join(f"def function_number_{i}_{j}():\n    return {j}\n" for j in range(defs))
        (root / f"module_{i:03}.py").write_text(body)
    return root


def test_budget_tokens_defaults_to_1000_and_is_clamped_to_100_through_8000(tmp_path):
    root = _many(tmp_path / "many")
    server = make(tmp_path)

    def text(budget=None):
        return _map(server, root, **({} if budget is None else {"budget_tokens": budget}))["text"]

    low = text(1)
    assert "def function_number_" in low and low == text(100)
    assert text() == text(1000) != low
    high = text(8000)
    assert high == text(100000) and len(high) > len(text(4000))


def test_focus_takes_one_path_or_a_list(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / "lonely.py").write_text("def lonely_helper():\n    pass\n")
    server = make(tmp_path)

    def first(**arguments):
        return _map(server, repo, **arguments)["files"][0]["path"]

    assert first() != "lonely.py"
    assert first(focus="lonely.py") == first(focus=["lonely.py"]) == "lonely.py"


def test_map_limits_come_from_the_config(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    assert "file cap: mapped 1 of 2 files" in _map(make(tmp_path, repo_map_max_files=1), repo)["notes"]
    notes = _map(make(tmp_path, repo_map_max_file_bytes=10), repo)["notes"]
    assert any("over the size limit (10 bytes)" in note for note in notes)
    seen, real = {}, repomap.build_map

    def spy(root, **kwargs):
        seen.update(kwargs)
        return real(root, **kwargs)

    monkeypatch.setattr(repomap, "build_map", spy)
    _map(make(tmp_path, repo_map_time_budget_seconds=3), repo)
    assert seen["time_budget_seconds"] == 3


def test_workspace_schema_and_description_name_map(tmp_path):
    server = make(tmp_path)
    workspace = {tool["name"]: tool for tool in server.tools()}["workspace"]
    properties = workspace["inputSchema"]["properties"]
    assert "map" in properties["action"]["enum"]
    assert properties["budget_tokens"]["type"] == "integer" and properties["focus"]["type"] == "array"
    assert "subfolder" in workspace["description"] and "Program.cs" in workspace["description"]
    with pytest.raises(RuntimeFault, match="budget_tokens"):
        server.call("workspace", {"action": "map", "path": str(tmp_path), "budget": 5})


def test_map_runs_in_batch_and_program(tmp_path):
    repo = _repo(tmp_path / "repo")
    server = make(tmp_path)
    direct = _map(server, repo)["text"]
    call = {"tool": "workspace", "arguments": {"action": "map", "path": str(repo)}}
    results = sorted(server.call("batch", {"calls": [call, call]})["results"], key=lambda r: r["index"])
    assert [r["result"]["text"] for r in results] == [direct, direct]
    reply = server.call("program", {"code": f"return lf.workspace(action='map', path={str(repo)!r})['text']"})
    assert reply["ok"] and reply["value"] == direct
