import os
import time
import pytest
from pathlib import Path
from agent_runtime.capabilities import Capabilities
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


@ENGINES
def test_multiline_matches_span_lines(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    # LF on purpose: a line break in the query matches LF only, as in ripgrep (CRLF needs \r?\n).
    (tmp_path / "a.txt").write_bytes(b"start\nfoo\nend\nx\nstart\nend\n")
    out = server.call("search", {"query": "start.*?end", "fixed_string": False, "multiline": True, "context_lines": 1})
    first, second = out["results"][0]["matches"]
    assert (first["line"], first["end_line"], first["text"]) == (1, 3, "start\nfoo\nend")
    assert first["before"] == [] and first["after"] == ["4\tx"]
    assert (second["line"], second["end_line"], second["text"]) == (5, 6, "start\nend")
    assert second["before"] == ["4\tx"] and second["after"] == []
    # A literal query may hold a line break too.
    literal = server.call("search", {"query": "foo\nend", "multiline": True})
    assert [(m["line"], m["end_line"]) for m in literal["results"][0]["matches"]] == [(2, 3)]
    # Without multiline a regex stays on one line.
    single = server.call("search", {"query": "start.*?end", "fixed_string": False})
    assert single["results"] == []
    # A long match is cut like a long line.
    (tmp_path / "a.txt").write_bytes(b"start\r\n" + b"y" * 3000 + b"\r\nend\r\n")
    long = server.call("search", {"query": "start.*end", "fixed_string": False, "multiline": True})
    assert len(long["results"][0]["matches"][0]["text"]) < 2100
    assert "\r" not in long["results"][0]["matches"][0]["text"]
    # Two matches sharing a line are one match, in count mode as in pages.
    (tmp_path / "a.txt").write_bytes(b"start\nfoo\nend start\nend\n")
    args = {"query": "start.*?end", "fixed_string": False, "multiline": True}
    assert server.call("search", args)["match_count"] == 1
    assert server.call("search", {**args, "count": True})["total"] == 1


@ENGINES
def test_multiline_caps_files_without_ripgrep_max_count(tmp_path, request, engine):
    # Quick's ripgrep 15.1.0 panics on --json -U with -m, and every match is lost.
    pick(request, engine)
    server = make(tmp_path)
    args = {"query": "start.*?end", "fixed_string": False, "multiline": True}
    (tmp_path / "a.txt").write_bytes(b"start\nfoo\nend start\nend\n")
    (tmp_path / "b.txt").write_bytes(b"start\nend\nx\nstart\nend\n")
    names = server.call("search", {**args, "files_only": True})
    assert sorted(Path(e["path"]).as_posix() for e in names["results"]) == ["a.txt", "b.txt"]
    assert "error" not in names and not any("more_in_file" in e for e in names["results"])
    (tmp_path / "b.txt").unlink()
    (tmp_path / "a.txt").write_bytes(b"start\nend start\nend start\nend\n")
    one = server.call("search", {**args, "max_per_file": 1})
    assert [(m["line"], m["end_line"]) for m in one["results"][0]["matches"]] == [(1, 4)]
    assert "error" not in one and "more_in_file" not in one["results"][0]


def test_ripgrep_crash_leaves_the_page_incomplete(tmp_path, monkeypatch):
    if not find_rg():
        pytest.skip("ripgrep unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\nhit\n")
    (tmp_path / "b.txt").write_text("hit\n")
    real = Capabilities._run_rg

    def crashed(self, command, cwd=None):
        # What a panic leaves: the output so far and a Windows abort code.
        result = real(self, command, cwd=cwd)
        result.returncode = 3221226505
        return result

    monkeypatch.setattr(Capabilities, "_run_rg", crashed)
    page = server.call("search", {"query": "hit", "offset": 0, "max_results": 1})
    assert page["incomplete"] is True and "3221226505" in page["error"] and "next_offset" not in page
    cut = server.call("search", {"query": "hit", "max_results": 1})
    assert cut["incomplete"] is True and "hint" not in cut
    names = server.call("search", {"files_only": True, "offset": 0, "max_results": 1})
    assert names["incomplete"] is True and "next_offset" not in names
    assert server.call("search", {"query": "hit", "count": True})["incomplete"] is True


def test_unreadable_files_keep_the_page_complete(tmp_path, monkeypatch):
    # Exit 2: some files could not be read. They are skipped the same way on every page, so paging holds.
    if not find_rg():
        pytest.skip("ripgrep unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\nhit\n")
    (tmp_path / "b.txt").write_text("hit\n")
    real = Capabilities._run_rg

    def unreadable(self, command, cwd=None):
        result = real(self, command, cwd=cwd)
        result.returncode, result.stderr = 2, "c.txt: Access is denied. (os error 5)\n"
        return result

    monkeypatch.setattr(Capabilities, "_run_rg", unreadable)
    page = server.call("search", {"query": "hit", "offset": 0, "max_results": 1})
    assert "incomplete" not in page and page["next_offset"] == 1 and "denied" in page["error"]
    cut = server.call("search", {"query": "hit", "max_results": 1})
    assert "incomplete" not in cut and "hint" in cut and "denied" in cut["error"]
    counts = server.call("search", {"query": "hit", "count": True, "offset": 0, "max_results": 1})
    assert "incomplete" not in counts and counts["next_offset"] == 1 and "denied" in counts["error"]
    names = server.call("search", {"files_only": True, "offset": 0, "max_results": 1})
    assert "incomplete" not in names and names["next_offset"] == 1 and "denied" in names["error"]


@ENGINES
def test_line_end_anchor_matches_on_crlf_files(tmp_path, request, engine):
    # Single-line mode: $ matches before a CRLF too, in both engines (ripgrep needs --crlf for that).
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"foo\r\nbar foo\r\nx\r\n")
    out = server.call("search", {"query": "foo$", "fixed_string": False, "context_lines": 1})
    assert [(m["line"], m["text"]) for m in out["results"][0]["matches"]] == [(1, "foo"), (2, "bar foo")], out
    assert out["results"][0]["matches"][1]["after"] == ["3\tx"]
    assert server.call("search", {"query": "foo$", "fixed_string": False, "count": True})["total"] == 2


@ENGINES
def test_max_per_file_flags_the_file_the_spread_limit_stops_in(tmp_path, request, engine, monkeypatch):
    # 6 x 7 + 3 = 45 kept before c.txt; the spread limit (10 x 5 = 50) stops after 5 of its 12.
    pick(request, engine)
    server = make(tmp_path)
    for n in range(1, 7):
        (tmp_path / f"a{n}.txt").write_text("hit\n" * 7)
    (tmp_path / "b.txt").write_text("hit\n" * 3)
    (tmp_path / "c.txt").write_text("hit\n" * 12)
    # The Python engine reads files in os.walk order: sorted here, so c.txt comes last on any filesystem.
    # (Not offset 0: that pages in path order, with no spread limit to stop at.)
    walk = os.walk

    def sorted_walk(top, *args, **kwargs):
        for folder, dirs, files in walk(top, *args, **kwargs):
            dirs.sort()
            yield folder, dirs, sorted(files)
    monkeypatch.setattr(os, "walk", sorted_walk)
    run_rg = Capabilities._run_rg  # ripgrep walks in parallel: sort its files too
    monkeypatch.setattr(Capabilities, "_run_rg",
                        lambda self, command, cwd=None: run_rg(self, [command[0], "--sort", "path", *command[1:]], cwd))
    out = server.call("search", {"query": "hit", "max_per_file": 7, "max_results": 10})
    flags = {e["path"]: e.get("more_in_file", False) for e in out["results"]}
    assert flags["c.txt"] is True and not any(flags[p] for p in flags if p != "c.txt"), flags


@ENGINES
def test_multiline_block_keeps_its_blank_last_line(tmp_path, request, engine):
    # Only the block's own line break goes: a match ending in an empty line ends on that line.
    pick(request, engine)
    server = make(tmp_path)
    args = {"fixed_string": False, "multiline": True, "context_lines": 1}
    (tmp_path / "a.txt").write_bytes(b"foo\n\nbar\n")
    one = server.call("search", {**args, "query": r"foo\s+"})["results"][0]["matches"][0]
    assert (one["line"], one["end_line"], one["text"], one["after"]) == (1, 2, "foo\n", ["3\tbar"])
    (tmp_path / "a.txt").write_bytes(b"foo\n\nfoo\n\nzz")
    two = server.call("search", {**args, "query": "foo\n\n"})["results"][0]["matches"]
    assert [(m["line"], m["end_line"], m["text"], m["after"]) for m in two] == [(1, 4, "foo\n\nfoo\n", ["5\tzz"])]


@ENGINES
def test_multiline_match_is_a_block_of_consecutive_lines(tmp_path, request, engine):
    # ripgrep reports matches on consecutive lines as one: the Python engine does too.
    pick(request, engine)
    server = make(tmp_path)
    args = {"query": "start.*?end", "fixed_string": False, "multiline": True}

    def blocks(**more):
        found = server.call("search", {**args, **more})["results"][0]
        return [(m["line"], m["end_line"]) for m in found["matches"]], found.get("more_in_file")

    (tmp_path / "a.txt").write_bytes(b"start\nend\nstart\nend\n")
    assert blocks() == ([(1, 4)], None) and blocks(max_per_file=1) == ([(1, 4)], None)
    assert server.call("search", {**args, "count": True})["total"] == 1
    # A line between them keeps them apart.
    (tmp_path / "a.txt").write_bytes(b"start\nend\nx\nstart\nend\n")
    assert blocks() == ([(1, 2), (4, 5)], None) and blocks(max_per_file=1) == ([(1, 2)], True)
    assert server.call("search", {**args, "count": True})["total"] == 2


@ENGINES
def test_multiline_offset_page_keeps_the_previous_block_as_before_context(tmp_path, request, engine):
    # The first block is off the page, but its last line is still the second block's context.
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"start\nend\nx\nstart\nend\ny\n")
    out = server.call("search", {"query": "start.*?end", "fixed_string": False, "multiline": True,
                                 "offset": 1, "context_lines": 2})
    (second,) = out["results"][0]["matches"]
    assert (second["line"], second["end_line"], second["before"], second["after"]) == (
        4, 5, ["2\tend", "3\tx"], ["6\ty"]), second


@ENGINES
def test_bad_glob_is_refused(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\n")
    for args in ({"query": "hit"}, {"files_only": True}, {"query": "hit", "count": True}):
        with pytest.raises(RuntimeFault) as bad:
            server.call("search", {**args, "glob": ["[a"]})
        assert bad.value.code == "invalid_arguments" and "glob" in bad.value.message, args


def test_ripgrep_that_stops_before_its_summary_marks_the_page_incomplete(tmp_path, monkeypatch):
    if not find_rg():
        pytest.skip("ripgrep unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\nhit\n")
    real = Capabilities._run_rg

    def stopped(self, command, cwd=None):
        result = real(self, command, cwd=cwd)
        result.returncode = 2
        result.stdout = "\n".join(line for line in result.stdout.splitlines() if '"summary"' not in line)
        return result
    monkeypatch.setattr(Capabilities, "_run_rg", stopped)
    out = server.call("search", {"query": "hit", "offset": 0, "max_results": 1})
    assert out["incomplete"] is True and "next_offset" not in out, out


def test_ranges_key_files_by_their_real_path(tmp_path):
    # require_absolute_paths is off here, so each entry's paths are relative to its own cwd.
    server = make(tmp_path)
    for name in ("one", "two"):
        (tmp_path / name / "src").mkdir(parents=True)
        (tmp_path / name / "src" / "a.py").write_text(f"alpha {name}\n")
    args = {"ranges": True, "range_text": True, "range_pad": 0}
    two = server.call("multi_search", {**args, "searches": [
        {"query": "alpha", "cwd": str(tmp_path / "one")}, {"query": "alpha", "cwd": str(tmp_path / "two")}]})
    assert sorted((Path(r["path"]).as_posix(), r["searches"], r["text"]) for r in two["ranges"]) == [
        ("src/a.py", [0], "1\talpha one"), ("src/a.py", [1], "1\talpha two")]
    # One file under two spellings is one range, spelled as the first entry that hit it.
    one = server.call("multi_search", {**args, "searches": [
        {"query": "alpha", "cwd": str(tmp_path / "one")}, {"query": "alpha", "cwd": str(tmp_path / "one" / "src")}]})
    assert [(Path(r["path"]).as_posix(), r["hits"], r["searches"]) for r in one["ranges"]] == [("src/a.py", 2, [0, 1])]


@ENGINES
def test_sort_mtime_breaks_ties_in_path_order(tmp_path, request, engine, monkeypatch):
    # Equal mtimes must not swap places between offset pages.
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "a").mkdir()
    stamp = time.time() - 100
    for name in ("b.txt", "a/z.txt", "c.txt"):
        (tmp_path / name).write_text("hit\n")
        os.utime(tmp_path / name, (stamp, stamp))
    # Both engines list the files in reverse path order, so only the tie-break can put them right.
    run_rg, walk = Capabilities._run_rg, os.walk

    def reversed_rg(self, command, cwd=None):
        result = run_rg(self, command, cwd=cwd)
        if "--files" in command:
            result.stdout = "\n".join(sorted(result.stdout.splitlines(), key=lambda p: Path(p).parts, reverse=True))
        return result

    def reversed_walk(top, *args, **kwargs):
        for folder, dirs, files in walk(top, *args, **kwargs):
            dirs.sort(reverse=True)
            yield folder, dirs, sorted(files, reverse=True)
    monkeypatch.setattr(Capabilities, "_run_rg", reversed_rg)
    monkeypatch.setattr(os, "walk", reversed_walk)
    out = server.call("search", {"files_only": True, "sort": "mtime"})
    assert [Path(e["path"]).as_posix() for e in out["results"]] == ["a/z.txt", "b.txt", "c.txt"]


def test_count_refuses_max_per_file(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as both:
        server.call("search", {"query": "hit", "count": True, "max_per_file": 1})
    assert both.value.code == "invalid_arguments" and "max_per_file" in both.value.message


def test_ranges_refuse_count_and_files_only_entries(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("alpha\n")
    out = server.call("multi_search", {"ranges": True, "searches": [
        {"query": "alpha"}, {"query": "alpha", "count": True}, {"query": "alpha", "files_only": True}]})
    assert [r["searches"] for r in out["ranges"]] == [[0]]
    for entry in out["results"][1:]:
        assert entry["error"]["code"] == "invalid_arguments" and "can't make ranges" in entry["error"]["message"]


def test_range_text_skips_a_range_that_does_not_fit(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("alpha beta " + "y" * 40 + "\n")
    (tmp_path / "b.txt").write_text("alpha\n")
    monkeypatch.setattr("agent_runtime.capabilities.RANGE_TEXT_CHARS", 30)
    args = {"searches": [{"query": "alpha"}, {"query": "beta"}], "ranges": True, "range_pad": 3}
    out = server.call("multi_search", {**args, "range_text": True})
    first, second = out["ranges"]
    # The first is over the budget; the smaller one after it still gets text, its end cut to the file's last line.
    assert Path(first["path"]).as_posix() == "a.txt" and "text" not in first and first["end"] == 4
    assert second["text"] == "1\talpha" and second["end"] == 1
    assert "1 of the ranges came back without text" in out["note"]
    # Without range_text, end stays where range_pad put it.
    assert [r["end"] for r in server.call("multi_search", args)["ranges"]] == [4, 4]


def test_range_text_budget_counts_the_line_number_prefix(tmp_path, monkeypatch):
    server = make(tmp_path)
    # Line 1 is 98 characters: 99 with its newline fits a 99 budget, but "1\t" makes its text 100.
    (tmp_path / "a.txt").write_text("hit" + "y" * 95 + "\nx\nhit\n")
    monkeypatch.setattr("agent_runtime.capabilities.RANGE_TEXT_CHARS", 99)
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True,
                                       "range_pad": 0, "range_gap": 0})
    texts = {r["start"]: r.get("text") for r in out["ranges"]}
    # The first range doesn't fit, so it must not use up the budget of the smaller one after it.
    assert texts == {1: None, 3: "3\thit"}, out
    assert "1 of the ranges came back without text" in out["note"]


def test_range_text_reads_each_file_once(tmp_path, monkeypatch):
    import agent_runtime.capabilities as capabilities
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("".join("hit\n" if n in (1, 20, 40) else f"x{n}\n" for n in range(1, 43)))
    (tmp_path / "b.txt").write_text("hit\n")
    read, reads = capabilities._file_lines, []
    monkeypatch.setattr(capabilities, "_file_lines", lambda path, *a: reads.append(Path(path).name) or read(path, *a))
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True,
                                       "range_pad": 1, "range_gap": 0})
    got = {(Path(r["path"]).as_posix(), r["start"], r["end"], r["text"]) for r in out["ranges"]}
    assert got == {("a.txt", 1, 2, "1\thit\n2\tx2"), ("a.txt", 19, 21, "19\tx19\n20\thit\n21\tx21"),
                   ("a.txt", 39, 41, "39\tx39\n40\thit\n41\tx41"), ("b.txt", 1, 1, "1\thit")}
    assert sorted(reads) == ["a.txt", "b.txt"]


def test_range_text_keeps_only_the_lines_its_ranges_need(tmp_path, monkeypatch):
    import agent_runtime.capabilities as capabilities
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("".join("hit\n" if n in (10, 99990) else f"x{n}\n" for n in range(1, 100001)))
    read, kept = capabilities._file_lines, []

    def counted(path, *args):
        lines = read(path, *args)
        kept.append(len(lines))
        return lines
    monkeypatch.setattr(capabilities, "_file_lines", counted)
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True,
                                       "range_pad": 2})
    assert sorted((r["start"], r["end"], r["text"]) for r in out["ranges"]) == [
        (8, 12, "8\tx8\n9\tx9\n10\thit\n11\tx11\n12\tx12"),
        (99988, 99992, "99988\tx99988\n99989\tx99989\n99990\thit\n99991\tx99991\n99992\tx99992")]
    assert kept and max(kept) <= 20, kept


def test_ranges_from_a_crashed_search_are_marked_incomplete(tmp_path, monkeypatch):
    if not find_rg():
        pytest.skip("ripgrep unavailable")
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\n")
    real = Capabilities._run_rg

    def crashed(self, command, cwd=None):
        result = real(self, command, cwd=cwd)
        result.returncode = 3221226505
        return result

    with monkeypatch.context() as m:
        m.setattr(Capabilities, "_run_rg", crashed)
        out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True})
        assert out["ranges"] and out["incomplete"] is True and out["results"][0]["incomplete"] is True, out
        # A crashed entry with no matches may have lost them all: still incomplete.
        none = server.call("multi_search", {"searches": [{"query": "zzz"}], "ranges": True})
        assert none["ranges"] == [] and none["incomplete"] is True, none
    assert "incomplete" not in server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True})


def test_range_text_leaves_out_a_file_gone_since_the_search(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\n")
    (tmp_path / "b.txt").write_text("hit\n")
    search = Capabilities.search

    def then_gone(self, **kwargs):
        out = search(self, **kwargs)
        (tmp_path / "b.txt").unlink()
        return out
    monkeypatch.setattr(Capabilities, "search", then_gone)
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True})
    texts = {Path(r["path"]).name: r.get("text") for r in out["ranges"]}
    assert texts == {"a.txt": "1\thit", "b.txt": None} and "1 of the ranges came back without text" in out["note"]


def test_range_text_drops_a_byte_order_mark_and_one_cr(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"\xef\xbb\xbfhit\r\r\nx\r\n")
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True,
                                       "range_pad": 1})
    assert out["ranges"][0]["text"] == "1\thit\r\n2\tx", out


def test_range_text_leaves_out_a_binary_file(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\n")
    (tmp_path / "b.txt").write_text("hit\n")
    search = Capabilities.search

    def then_binary(self, **kwargs):
        out = search(self, **kwargs)
        (tmp_path / "b.txt").write_bytes(b"hit\n\0\x01\x02\n")
        return out
    monkeypatch.setattr(Capabilities, "search", then_binary)
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True})
    texts = {Path(r["path"]).name: r.get("text") for r in out["ranges"]}
    assert texts == {"a.txt": "1\thit", "b.txt": None} and "1 of the ranges came back without text" in out["note"]


def test_ranges_resolve_paths_against_the_cwd_the_search_ran_in(tmp_path, monkeypatch):
    server = make(tmp_path, require_absolute_paths=False)
    (tmp_path / "a.txt").write_text("hit\n")
    (tmp_path / "other").mkdir()
    search = Capabilities.search

    def then_moved(self, **kwargs):
        out = search(self, **kwargs)
        server.call("workspace", {"action": "set_cwd", "path": str(tmp_path / "other")})  # a parallel set_cwd
        return out
    monkeypatch.setattr(Capabilities, "search", then_moved)
    server.call("workspace", {"action": "set_cwd", "path": str(tmp_path)})
    out = server.call("multi_search", {"searches": [{"query": "hit"}], "ranges": True, "range_text": True})
    assert [(Path(r["path"]).name, r.get("text")) for r in out["ranges"]] == [("a.txt", "1\thit")], out


@ENGINES
def test_multiline_pages_with_offset(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(b"start\nend\nx\nstart\nend\n")
    args = {"query": "start.*?end", "fixed_string": False, "multiline": True, "max_results": 3}
    page = server.call("search", {**args, "offset": 0})
    assert flat(page) == [("a.txt", 1), ("a.txt", 4), ("b.txt", 1)] and page["next_offset"] == 3
    last = server.call("search", {**args, "offset": 3})
    assert flat(last) == [("b.txt", 4)] and last["results"][0]["matches"][0]["end_line"] == 5
    assert "next_offset" not in last


def flat(out):
    return [(Path(entry["path"]).as_posix(), m["line"]) for entry in out["results"] for m in entry["matches"]]


@ENGINES
def test_offset_pages_through_matches_in_path_order(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "sub").mkdir()
    for name, hits in (("b.txt", 3), ("a.txt", 2), ("sub/c.txt", 1), ("z.txt", 1)):
        (tmp_path / name).write_text("hit\n" * hits)
    page = server.call("search", {"query": "hit", "offset": 0, "max_results": 3})
    assert flat(page) == [("a.txt", 1), ("a.txt", 2), ("b.txt", 1)]
    assert page["next_offset"] == 3 and page["truncated"] is True and "spread" not in page
    page = server.call("search", {"query": "hit", "offset": 3, "max_results": 3})
    assert flat(page) == [("b.txt", 2), ("b.txt", 3), ("sub/c.txt", 1)] and page["next_offset"] == 6
    last = server.call("search", {"query": "hit", "offset": 6, "max_results": 3})
    assert flat(last) == [("z.txt", 1)] and "next_offset" not in last and last["truncated"] is False
    # files_only and count skip files, not matches.
    names = server.call("search", {"files_only": True, "offset": 1, "max_results": 2})
    assert [Path(e["path"]).as_posix() for e in names["results"]] == ["b.txt", "sub/c.txt"] and names["next_offset"] == 3
    hit_files = server.call("search", {"query": "hit", "files_only": True, "offset": 2, "max_results": 5})
    assert [Path(e["path"]).as_posix() for e in hit_files["results"]] == ["sub/c.txt", "z.txt"]
    assert "next_offset" not in hit_files
    counts = server.call("search", {"query": "hit", "count": True, "offset": 1, "max_results": 2})
    assert [(Path(c["path"]).as_posix(), c["count"]) for c in counts["counts"]] == [("a.txt", 2), ("sub/c.txt", 1)]
    assert counts["next_offset"] == 3 and counts["total"] == 7
    # Without offset a cut page says how to get every match.
    cut = server.call("search", {"query": "hit", "max_results": 3})
    assert "spread" in cut and "pass offset 0" in cut["hint"].lower() and "every match in path order" in cut["hint"]
    assert "note" not in cut


def test_offset_must_not_be_negative(tmp_path):
    server = make(tmp_path)
    with pytest.raises(RuntimeFault) as negative:
        server.call("search", {"query": "hit", "offset": -1})
    assert negative.value.code == "invalid_arguments"


@ENGINES
def test_sort_mtime_lists_newest_files_first(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    for name, age in (("a.txt", 300), ("b.txt", 100), ("c.txt", 200)):
        (tmp_path / name).write_text("hit\n" if name != "c.txt" else "miss\n")
        os.utime(tmp_path / name, (time.time() - age, time.time() - age))

    def names(**args):
        return [Path(e["path"]).as_posix() for e in server.call("search", {"files_only": True, "sort": "mtime", **args})["results"]]

    assert names() == ["b.txt", "c.txt", "a.txt"]
    assert names(max_results=2) == ["b.txt", "c.txt"]
    page = server.call("search", {"files_only": True, "sort": "mtime", "offset": 1, "max_results": 1})
    assert [Path(e["path"]).as_posix() for e in page["results"]] == ["c.txt"] and page["next_offset"] == 2
    assert names(query="hit") == ["b.txt", "a.txt"]
    with pytest.raises(RuntimeFault) as content:
        server.call("search", {"query": "hit", "sort": "mtime"})
    assert content.value.code == "invalid_arguments" and "files_only" in content.value.message


@ENGINES
def test_max_per_file_caps_each_file(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\n" * 5)
    (tmp_path / "b.txt").write_text("hit\n")
    out = server.call("search", {"query": "hit", "max_per_file": 2, "context_lines": 1})
    a, b = sorted(out["results"], key=lambda e: e["path"])
    assert [m["line"] for m in a["matches"]] == [1, 2] and a["more_in_file"] is True
    assert a["matches"][1]["after"] == ["3\thit"]
    assert [m["line"] for m in b["matches"]] == [1] and "more_in_file" not in b
    assert out["match_count"] == 3 and out["truncated"] is False
    page = server.call("search", {"query": "hit", "max_per_file": 2, "offset": 1, "max_results": 1})
    assert flat(page) == [("a.txt", 2)] and page["next_offset"] == 2
    page = server.call("search", {"query": "hit", "max_per_file": 2, "offset": 2, "max_results": 1})
    assert flat(page) == [("b.txt", 1)] and "next_offset" not in page
    with pytest.raises(RuntimeFault) as zero:
        server.call("search", {"query": "hit", "max_per_file": 0})
    assert zero.value.code == "invalid_arguments"


@ENGINES
def test_multi_search_ranges_merge_and_rank_matches(tmp_path, request, engine, monkeypatch):
    pick(request, engine)
    server = make(tmp_path)
    lines = [f"line {n}" for n in range(1, 41)]
    lines[9], lines[11], lines[29] = "alpha", "beta", "alpha"
    (tmp_path / "a.txt").write_text("\n".join(lines) + "\n")
    (tmp_path / "b.txt").write_text("x\n" * 4 + "beta\n" + "x\n" * 5)
    searches = [{"query": "alpha", "label": "A"}, {"query": "beta"}, {"query": "y", "max_file_size_bytes": 0}]
    out = server.call("multi_search", {"searches": searches, "ranges": True})
    assert out["ranges"] == [
        {"path": "a.txt", "start": 7, "end": 15, "hits": 2, "searches": ["A", 1]},
        {"path": "a.txt", "start": 27, "end": 33, "hits": 1, "searches": ["A"]},
        {"path": "b.txt", "start": 2, "end": 8, "hits": 1, "searches": [1]}]
    assert out["total_ranges"] == 3
    # Entries keep their counts, not their matches; a failing one reports as before.
    assert out["results"][0] == {"index": 0, "label": "A", "match_count": 2}
    assert out["results"][1] == {"index": 1, "label": None, "match_count": 2}
    assert out["results"][2]["error"]["code"] == "invalid_arguments"
    wide = server.call("multi_search", {"searches": searches, "ranges": True, "range_gap": 15, "max_ranges": 1})
    assert wide["ranges"] == [{"path": "a.txt", "start": 7, "end": 33, "hits": 3, "searches": ["A", 1]}]
    assert wide["total_ranges"] == 2
    # Ranges with no line between them are one, even with range_gap 0.
    (tmp_path / "c.txt").write_text("x\n" * 9 + "gamma\n" + "x\n" * 6 + "gamma\n" + "x\n" * 5)
    touching = server.call("multi_search", {"searches": [{"query": "gamma", "glob": ["c.txt"]}], "ranges": True, "range_gap": 0})
    assert [(r["start"], r["end"]) for r in touching["ranges"]] == [(7, 20)]
    text = server.call("multi_search", {"searches": searches, "ranges": True, "range_text": True, "range_pad": 1})
    assert text["ranges"][0]["text"] == "9\tline 9\n10\talpha\n11\tline 11\n12\tbeta\n13\tline 13"
    # Past the text cap the rest come back without text, and a note says so.
    monkeypatch.setattr("agent_runtime.capabilities.RANGE_TEXT_CHARS", 60)
    capped = server.call("multi_search", {"searches": searches, "ranges": True, "range_text": True, "range_pad": 1})
    assert "text" in capped["ranges"][0] and all("text" not in r for r in capped["ranges"][1:])
    assert "range_text" in capped["note"]
    with pytest.raises(RuntimeFault) as bad:
        server.call("multi_search", {"searches": searches, "ranges": True, "max_ranges": 0})
    assert bad.value.code == "invalid_arguments"


def test_new_search_arguments_work_through_batch(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\nhit\n")
    out = server.call("batch", {"calls": [
        {"tool": "search", "arguments": {"query": "hit", "count": True}},
        {"tool": "search", "arguments": {"query": "hit", "offset": 1, "max_per_file": 2}},
        {"tool": "multi_search", "arguments": {"searches": [{"query": "hit"}], "ranges": True}}]})
    counts, page, ranges = (call["result"] for call in sorted(out["results"], key=lambda c: c["index"]))
    assert counts["total"] == 2 and flat(page) == [("a.txt", 2)]
    assert ranges["ranges"] == [{"path": "a.txt", "start": 1, "end": 5, "hits": 2, "searches": [0]}]


def test_new_search_arguments_work_through_program(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hit\nhit\n")
    body = server.call("program", {"code": "return lf.search(query='hit', count=True)['total']"})
    assert body["value"] == 2


@pytest.mark.parametrize("args, order", [
    ({"query": "hit", "offset": 0}, "the first ones in path order"),
    ({"files_only": True, "sort": "mtime"}, "the newest files"),
    ({"query": "hit", "count": True}, "the files with the most matches"),
    ({"query": "hit"}, "the first ones in file order"),
])
def test_over_the_cap_note_names_the_page_order(tmp_path, monkeypatch, args, order):
    server = make(tmp_path)
    # A cap of 2 stands in for 5000.
    monkeypatch.setattr("agent_runtime.capabilities.MAX_SEARCH_RESULTS", 2)
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text("hit\n")
    out = server.call("search", {**args, "max_results": 3})
    assert order in out["note"] and "over the cap of 2" in out["note"], out


@ENGINES
def test_max_per_file_cuts_a_file_the_same_on_every_page(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("hit\n" * 5)
    seen, offset = [], 0
    while offset is not None:
        page = server.call("search", {"query": "hit", "max_per_file": 2, "max_results": 1, "offset": offset})
        seen += [(e["path"], m["line"], e.get("more_in_file")) for e in page["results"] for m in e["matches"]]
        offset = page.get("next_offset")
    assert seen == [("a.txt", 1, True), ("a.txt", 2, True), ("b.txt", 1, True), ("b.txt", 2, True)]


@ENGINES
def test_max_per_file_on_multiline_keeps_context_line_by_line(tmp_path, request, engine):
    pick(request, engine)
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"start\nend\nx\nstart\nend\ny\n")
    out = server.call("search", {"query": "start.*?end", "fixed_string": False, "multiline": True,
                                 "max_per_file": 1, "context_lines": 2})
    entry = out["results"][0]
    assert entry.get("more_in_file") is True and len(entry["matches"]) == 1, out
    assert entry["matches"][0]["after"] == ["3\tx", "4\tstart"], out
