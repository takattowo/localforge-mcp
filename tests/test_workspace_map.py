"""workspace map: the repo map (agent_runtime/repomap.py) wired into the server."""
import json
import os
import shutil
import subprocess
import threading
import time

import pytest
from agent_runtime import capabilities, repomap
from agent_runtime.config import Config
from agent_runtime.errors import RuntimeFault
from test_runtime import _fsmonitor_hook, _git_repo, make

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


def test_map_defaults_to_the_cwd_while_require_absolute_paths_is_off(tmp_path):
    repo = _repo(tmp_path / "repo")
    server = make(tmp_path, require_absolute_paths=False)
    server.call("workspace", {"action": "set_cwd", "path": str(repo)})
    assert server.call("workspace", {"action": "map"})["root"] == str(repo.resolve())


def test_map_needs_an_absolute_path_while_require_absolute_paths_is_on(tmp_path):
    repo = _repo(tmp_path / "repo")
    server = make(tmp_path, require_absolute_paths=True)
    server.call("workspace", {"action": "set_cwd", "path": str(tmp_path)})
    for arguments in ({}, {"path": "repo"}):
        with pytest.raises(RuntimeFault, match="workspace map needs an absolute path ") as caught:
            server.call("workspace", {"action": "map", **arguments})
        assert caught.value.code == "relative_path"
    assert _map(server, repo)["root"] == str(repo.resolve())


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


@pytest.mark.parametrize("arguments, message", [
    ({"focus": 5}, "focus must be a string or a list of strings"),
    ({"focus": [1]}, "focus must be a string or a list of strings"),
    ({"budget_tokens": True}, "budget_tokens must be an integer"),
])
def test_map_refuses_a_focus_or_budget_of_the_wrong_type(tmp_path, arguments, message):
    repo = _repo(tmp_path / "repo")
    with pytest.raises(RuntimeFault, match=message) as caught:
        _map(make(tmp_path), repo, **arguments)
    assert caught.value.code == "invalid_arguments"


def test_an_absolute_focus_path_ranks_first(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / "lonely.py").write_text("def lonely_helper():\n    pass\n")
    result = _map(make(tmp_path), repo, focus=[str(repo / "lonely.py")])
    assert result["files"][0]["path"] == "lonely.py"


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
    # The call's own listing and lock wait come off the budget, so a loaded PC needs room: 300 s, not 3.
    _map(make(tmp_path, repo_map_time_budget_seconds=300), repo)
    assert 250 < seen["time_budget_seconds"] <= 300


def test_listing_the_files_counts_against_the_time_budget(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    server = make(tmp_path, repo_map_time_budget_seconds=3)
    seen, real_build, real_files = {}, repomap.build_map, server.cap._repo_map_files

    def slow_listing(root):
        time.sleep(1.5)
        return real_files(root)

    def spy(root, **kwargs):
        seen.update(kwargs)
        return real_build(root, **kwargs)

    monkeypatch.setattr(server.cap, "_repo_map_files", slow_listing)
    monkeypatch.setattr(repomap, "build_map", spy)
    _map(server, repo)
    assert 1 <= seen["time_budget_seconds"] <= 1.6


def test_a_listing_that_used_the_whole_time_budget_says_so(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    server = make(tmp_path, repo_map_time_budget_seconds=1)
    real_files = server.cap._repo_map_files

    def slow_listing(root):
        time.sleep(1.2)
        return real_files(root)

    monkeypatch.setattr(server.cap, "_repo_map_files", slow_listing)
    assert "listing the files used the time budget" in _map(server, repo)["notes"]
    fast = make(tmp_path, repo_map_time_budget_seconds=20)
    assert "listing the files used the time budget" not in _map(fast, repo)["notes"]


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


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git unavailable")


def _ignored_repo(root):
    """A git repo with one committed file and one .gitignore'd source file."""
    root.mkdir()
    _git_repo(root, ["one"])
    (root / ".gitignore").write_text("generated.py\nhook.sh\n")
    (root / "kept.py").write_text("def kept_function():\n    pass\n")
    (root / "generated.py").write_text("def generated_function():\n    pass\n")
    return root


@needs_git
def test_map_lists_files_through_git_without_running_its_hooks(tmp_path):
    repo = _ignored_repo(tmp_path / "repo")
    marker = _fsmonitor_hook(repo)
    text = _map(make(tmp_path), repo)["text"]
    assert "kept_function" in text and "generated_function" not in text
    assert not marker.exists()


@needs_git
@pytest.mark.parametrize("mode", ["READ_ONLY", "WORKSPACE"])
def test_map_walks_the_folder_where_the_mode_forbids_git(tmp_path, mode):
    repo = _ignored_repo(tmp_path / "repo")
    marker = _fsmonitor_hook(repo)
    text = _map(make(tmp_path, mode=mode), repo)["text"]
    # A walk does not read .gitignore.
    assert "kept_function" in text and "generated_function" in text
    assert not marker.exists()


@needs_git
def test_a_folder_git_ignores_is_not_mapped_and_says_so(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git_repo(repo, ["one"])
    (repo / ".gitignore").write_text("build/\n")
    (repo / "build").mkdir()
    (repo / "build" / "out.py").write_text("def built_function():\n    pass\n")
    result = _map(make(tmp_path), repo / "build")
    assert result["files_total"] == 0 and "built_function" not in result["text"]
    assert "this folder is ignored by git; nothing to map" in result["notes"]


def _ignored_build(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git_repo(repo, ["one"])
    (repo / ".gitignore").write_text("build/\n")
    (repo / "build").mkdir()
    (repo / "build" / "out.py").write_text("def built_function():\n    pass\n")
    return repo / "build"


@needs_git
def test_the_ignored_folder_check_walks_no_more_than_repo_map_max_files(tmp_path, monkeypatch):
    build = _ignored_build(tmp_path)

    def endless(root):
        for n in range(5):
            yield f"n{n}.txt"
        raise AssertionError("walked past repo_map_max_files")
    monkeypatch.setattr(repomap, "iter_files", endless)
    result = _map(make(tmp_path, repo_map_max_files=5), build)
    # No source file among the first 5, so no note.
    assert "this folder is ignored by git; nothing to map" not in result["notes"]


@needs_git
def test_no_ignored_note_when_check_ignore_fails(tmp_path, monkeypatch):
    build = _ignored_build(tmp_path)
    server = make(tmp_path)
    real = server.cap._repo_map_git

    def failing(root, *args):
        if args[:1] == ("check-ignore",):
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: not a git repository")
        return real(root, *args)
    monkeypatch.setattr(server.cap, "_repo_map_git", failing)
    result = _map(server, build)
    assert result["files_total"] == 0
    assert "this folder is ignored by git; nothing to map" not in result["notes"]


@needs_git
def test_a_folder_git_does_not_ignore_gets_no_ignored_note_when_its_files_are_ignored(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git_repo(repo, ["one"])
    (repo / ".gitignore").write_text("*.py\n")
    (repo / "gen").mkdir()
    (repo / "gen" / "out.py").write_text("def built_function():\n    pass\n")
    result = _map(make(tmp_path), repo / "gen")
    assert result["files_total"] == 0
    assert "this folder is ignored by git; nothing to map" not in result["notes"]


def test_map_leaves_out_files_the_read_policy_refuses(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / "secret").mkdir()
    (repo / "secret" / "keys.py").write_text("def hidden_function():\n    pass\n")
    (repo / "token.py").write_text("def hidden_token():\n    pass\n")
    result = _map(make(tmp_path, denied_paths=[str(repo / "secret"), str(repo / "token.py")]), repo)
    assert "hidden_" not in result["text"] and result["files_total"] == 2
    assert "left out 2 files the read policy refuses" in result["notes"]


@needs_git
def test_files_the_map_would_skip_never_reach_the_read_policy(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_repo(repo, ["one"])  # no .gitignore: git lists node_modules
    (repo / "app.py").write_text("def start_app():\n    pass\n")
    (repo / "vendor").mkdir()
    (repo / "vendor" / "lib.js").write_text("function vendored() {}\n")
    for i in range(30):
        package = repo / "node_modules" / f"pkg{i}"
        package.mkdir(parents=True)
        for j in range(2):
            (package / f"m{j}.js").write_text("function f() {}\n")
    server = make(tmp_path)
    asked, real = [], server.cap.paths.resolve

    def spy(value, **kwargs):
        asked.append(str(value))
        return real(value, **kwargs)

    monkeypatch.setattr(server.cap.paths, "resolve", spy)
    result = _map(server, repo)
    assert result["files_total"] == 1 and "start_app" in result["text"]
    assert "1 vendored files left out" in result["notes"]
    assert [path for path in asked if "node_modules" in path or "vendor" in path] == []


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_map_does_not_follow_a_junction_out_of_the_read_roots(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "far.py").write_text("def far_function():\n    pass\n")
    repo = _repo(tmp_path / "roots" / "repo")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(repo / "link"), str(outside)], check=True, capture_output=True)
    result = _map(make(tmp_path / "roots"), repo)
    assert "far_function" not in result["text"]


def _junction(link, target):
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("cannot make a directory junction here")


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_map_lists_each_file_once_past_a_junction_loop_inside_the_root(tmp_path):
    repo = _repo(tmp_path / "repo")
    _junction(repo / "loop", repo)
    result = _map(make(tmp_path), repo)
    assert sorted(f["path"] for f in result["files"]) == ["app.py", "core/engine.py"]
    assert result["files_total"] == 2


@needs_git
@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_a_git_listing_past_a_junction_loop_leaves_out_the_linked_paths(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git_repo(repo, ["one"])
    _junction(repo / "loop", repo)
    result = _map(make(tmp_path), repo)
    assert sorted(f["path"] for f in result["files"]) == ["app.py", "core/engine.py"]
    # An untracked link is skipped unwalked and silently, as the walk mode does.
    assert not any(note.endswith(" files reached through links") for note in result["notes"])


def _paths(result):
    return sorted(f["path"] for f in result["files"])


@needs_git
def test_a_git_listing_leaves_out_files_the_read_policy_refuses(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / "secret").mkdir()
    (repo / "secret" / "keys.py").write_text("def hidden_function():\n    pass\n")
    (repo / "token.py").write_text("def hidden_token():\n    pass\n")
    _git_repo(repo, ["one"])("add", "-A")
    result = _map(make(tmp_path, denied_paths=[str(repo / "secret"), str(repo / "token.py")]), repo)
    assert "hidden_" not in result["text"] and _paths(result) == ["app.py", "core/engine.py"]
    assert "left out 2 files the read policy refuses" in result["notes"]


@needs_git
@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_a_git_listing_does_not_follow_junctions(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "far.py").write_text("def far_function():\n    pass\n")
    repo = _repo(tmp_path / "roots" / "repo")
    _git_repo(repo, ["one"])("add", "-A")
    _junction(repo / "link", outside)
    _junction(repo / "loop", repo)
    result = _map(make(tmp_path / "roots"), repo)
    assert "far_function" not in result["text"] and _paths(result) == ["app.py", "core/engine.py"]


@needs_git
@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_a_git_listing_does_not_walk_a_junction_loop_in_an_untracked_folder(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    _git_repo(repo, ["one"])("add", "-A")
    (repo / "new" / "deep").mkdir(parents=True)
    (repo / "new" / "fresh.py").write_text("def fresh_function():\n    pass\n")
    (repo / "new" / "gen.py").write_text("def generated_function():\n    pass\n")
    (repo / ".gitignore").write_text("gen.py\n")
    _junction(repo / "new" / "deep" / "loop", repo / "new")
    server = make(tmp_path)
    seen, real = [], server.cap._repo_map_git

    def spy(root, *args, **kwargs):
        out = real(root, *args, **kwargs)
        if out is not None:
            seen.extend(name for name in out.stdout.decode("utf-8", "replace").split("\0") if name)
        return out
    monkeypatch.setattr(server.cap, "_repo_map_git", spy)
    result = _map(server, repo)
    # The ignored file in the untracked folder stays out, and git never walks the loop in it.
    assert _paths(result) == ["app.py", "core/engine.py", "new/fresh.py"], result
    assert not [name for name in seen if "loop" in name], seen


@needs_git
def test_a_git_listing_that_times_out_falls_back_to_a_walk(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    _git_repo(repo, ["one"])
    real = subprocess.run

    def stuck_git(args, *rest, **kwargs):
        if "ls-files" in args:
            raise subprocess.TimeoutExpired(args, 10)
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "run", stuck_git)
    assert _paths(_map(make(tmp_path), repo)) == ["app.py", "core/engine.py"]


def _tracked(tmp_path):
    """A repo with f.txt, app.py and core/engine.py in git's index."""
    repo = _repo(tmp_path / "repo")
    _git_repo(repo, ["one"])("add", "-A")
    return repo


@needs_git
def test_untracked_folders_stop_at_repo_map_max_files_and_say_so(tmp_path):
    repo = _tracked(tmp_path)
    (repo / "new").mkdir()
    for n in range(5):
        (repo / "new" / f"m{n}.py").write_text(f"def made_{n}():\n    pass\n")
    result = _map(make(tmp_path, repo_map_max_files=4), repo)
    assert "untracked folders may be listed in part (file cap or time limit)" in result["notes"]
    assert [p for p in _paths(result) if p.startswith("new/")] == ["new/m0.py"]  # 3 tracked + 1 = the cap
    assert "untracked folders may be listed in part (file cap or time limit)" not in _map(make(tmp_path), repo)["notes"]


class _Clock:
    """Stands in for a module's time: everything forwards to time, but monotonic is a clock moved by hand."""

    def __init__(self):
        self.now = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        return self.now


@needs_git
def test_the_untracked_walk_gets_half_the_time_budget_from_the_start_of_the_listing(tmp_path, monkeypatch):
    repo = _tracked(tmp_path)
    (repo / "new").mkdir()
    (repo / "new" / "m.py").write_text("def made():\n    pass\n")
    server, clock = make(tmp_path, repo_map_time_budget_seconds=4), _Clock()
    monkeypatch.setattr(capabilities, "time", clock)
    real = server.cap._repo_map_git

    def slow(root, *args, **kwargs):
        done = real(root, *args, **kwargs)
        if args[:1] == ("ls-files",):
            clock.now += 3  # past half the budget: the walk has no time left
        return done
    monkeypatch.setattr(server.cap, "_repo_map_git", slow)
    result = _map(server, repo)
    assert _paths(result) == ["app.py", "core/engine.py"]
    assert "untracked folders may be listed in part (file cap or time limit)" in result["notes"]


@needs_git
def test_an_untracked_nested_repo_is_left_out(tmp_path):
    repo = _tracked(tmp_path)
    (repo / "nested").mkdir()
    _git_repo(repo / "nested", [])
    (repo / "nested" / "n.py").write_text("def nested_function():\n    pass\n")
    assert _paths(_map(make(tmp_path), repo)) == ["app.py", "core/engine.py"]


@needs_git
def test_a_repo_nested_deeper_in_an_untracked_folder_is_left_out(tmp_path):
    repo = _tracked(tmp_path)
    (repo / "scratch" / "clone").mkdir(parents=True)
    _git_repo(repo / "scratch" / "clone", [])
    (repo / "scratch" / "clone" / "x.py").write_text("def cloned_function():\n    pass\n")
    (repo / "scratch" / "s.py").write_text("def scratch_function():\n    pass\n")
    assert _paths(_map(make(tmp_path), repo)) == ["app.py", "core/engine.py", "scratch/s.py"]


@needs_git
@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_an_untracked_junction_is_not_walked(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "far.py").write_text("def far_function():\n    pass\n")
    repo = _tracked(tmp_path)
    _junction(repo / "junc", outside)
    (repo / "newdir").mkdir()
    (repo / "newdir" / "fresh.py").write_text("def fresh_function():\n    pass\n")
    walked, real = [], repomap.iter_files

    def spy(root, *args, **kwargs):
        walked.append(os.path.normcase(os.path.normpath(root)))
        return real(root, *args, **kwargs)
    monkeypatch.setattr(repomap, "iter_files", spy)
    result = _map(make(tmp_path), repo)
    assert walked == [os.path.normcase(str(repo / "newdir"))]
    assert _paths(result) == ["app.py", "core/engine.py", "newdir/fresh.py"]
    assert not [note for note in result["notes"] if "links" in note]


@needs_git
def test_a_failing_check_ignore_falls_back_to_the_walk(tmp_path, monkeypatch):
    repo = _tracked(tmp_path)
    (repo / ".gitignore").write_text("gen.py\n")
    (repo / "new").mkdir()
    (repo / "new" / "gen.py").write_text("def generated_function():\n    pass\n")
    server = make(tmp_path)
    real = server.cap._repo_map_git

    def failing(root, *args, **kwargs):
        if args[:1] == ("check-ignore",):
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: not a git repository")
        return real(root, *args, **kwargs)
    monkeypatch.setattr(server.cap, "_repo_map_git", failing)
    # The walk does not read .gitignore, so the ignored file is back.
    assert "new/gen.py" in _paths(_map(server, repo))


@needs_git
def test_an_untracked_name_that_is_not_utf8_is_left_out(tmp_path, monkeypatch):
    repo = _tracked(tmp_path)
    (repo / "new").mkdir()
    (repo / "new" / "ok.py").write_text("def ok_function():\n    pass\n")
    real = repomap.iter_files

    def odd(root, on_entry=None, **kwargs):
        yield from real(root, on_entry, **kwargs)
        yield "bad\udc80.py"  # a lone surrogate, as os.walk gives for some NTFS names
    monkeypatch.setattr(repomap, "iter_files", odd)
    assert _paths(_map(make(tmp_path), repo)) == ["app.py", "core/engine.py", "new/ok.py"]


def _parsed(server, repo, calls):
    return [_map(server, repo)["files_parsed"] for _ in range(calls)]


def test_parsed_files_are_cached_per_server(tmp_path):
    repo = _repo(tmp_path / "repo")
    assert _parsed(make(tmp_path), repo, 2) == [2, 0]
    assert _parsed(make(tmp_path), repo, 1) == [2]


def test_the_cache_is_cleared_past_repo_map_cache_files(tmp_path):
    repo = _repo(tmp_path / "repo")
    # Two entries: over a cap of 1, so each call starts empty; a cap of 2 keeps them; 0 turns the cache off.
    assert _parsed(make(tmp_path, repo_map_cache_files=1), repo, 3) == [2, 2, 2]
    assert _parsed(make(tmp_path, repo_map_cache_files=2), repo, 3) == [2, 0, 0]
    assert _parsed(make(tmp_path, repo_map_cache_files=0), repo, 2) == [2, 2]


def test_a_cap_below_one_repo_leaves_the_cache_within_it(tmp_path):
    server = make(tmp_path, repo_map_cache_files=1)
    _map(server, _repo(tmp_path / "repo"))
    assert len(server.cap._repomap_cache) <= 1


def test_maps_of_two_repos_run_at_the_same_time(tmp_path, monkeypatch):
    one, two = _repo(tmp_path / "one"), _repo(tmp_path / "two")
    both, real = threading.Barrier(2, timeout=5), repomap.build_map

    def meet(root, **kwargs):
        both.wait()  # broken when the maps run one at a time
        return real(root, **kwargs)

    monkeypatch.setattr(repomap, "build_map", meet)
    calls = [{"tool": "workspace", "arguments": {"action": "map", "path": str(repo)}} for repo in (one, two)]
    results = make(tmp_path).call("batch", {"calls": calls})["results"]
    assert all("result" in r for r in results), results


def test_parallel_maps_of_one_repo_parse_it_once(tmp_path):
    repo = _many(tmp_path / "many", files=40)
    call = {"tool": "workspace", "arguments": {"action": "map", "path": str(repo)}}
    results = make(tmp_path).call("batch", {"calls": [call] * 4})["results"]
    assert sum(r["result"]["files_parsed"] for r in results) == 40
