import pytest
from agent_runtime.errors import RuntimeFault
from agent_runtime.security import find_rg
from test_runtime import make, no_rg  # noqa: F401 (no_rg is a fixture)

ENGINES = pytest.mark.parametrize("engine", ["ripgrep", "python"])


def pick(request, engine):
    # find_rg, not shutil.which: it also finds the ripgrep AWS Quick ships.
    if engine == "ripgrep" and not find_rg():
        pytest.skip("ripgrep unavailable")
    if engine == "python":
        request.getfixturevalue("no_rg")


@ENGINES
def test_count_lists_files_by_match_count(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\nmiss\nhit\n")
    (tmp_path / "b.txt").write_text("hit\nhit\nhit\n")
    (tmp_path / "c.txt").write_text("hit\n")
    (tmp_path / "d.txt").write_text("hit\n")
    (tmp_path / "none.txt").write_text("miss\n")
    out = server.call("search", {"query": "hit", "count": True})
    assert out["counts"] == [{"path": "b.txt", "count": 3}, {"path": "a.txt", "count": 2},
                             {"path": "c.txt", "count": 1}, {"path": "d.txt", "count": 1}]
    assert out["total"] == 7 and out["files"] == 4 and "results" not in out
    # max_results caps the files listed; total and files still count them all.
    cut = server.call("search", {"query": "hit", "count": True, "max_results": 2})
    assert [c["path"] for c in cut["counts"]] == ["b.txt", "a.txt"]
    assert cut["total"] == 7 and cut["files"] == 4 and cut["truncated"] is True
    one = server.call("search", {"query": "hit", "count": True, "path": "a.txt"})
    assert one["counts"] == [{"path": "a.txt", "count": 2}] and one["total"] == 2


def test_count_refuses_files_only(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as both:
        server.call("search", {"query": "hit", "count": True, "files_only": True})
    assert both.value.code == "invalid_arguments"
