"""The reply cap: every direct tools/call reply fits max_reply_chars, and cut output says how to get the rest."""
import json
import re
import sys
from pathlib import Path

import pytest

from test_runtime import make

CAP = 19_500


def call(server, name, arguments, request_id=1):
    """A direct tools/call reply as (value, text), checked to fit the cap."""
    response = server.handle({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                              "params": {"name": name, "arguments": arguments}})
    text = response["result"]["content"][0]["text"]
    assert len(text) <= server.cfg.max_reply_chars or not server.cfg.max_reply_chars, len(text)
    return json.loads(text), text


def raw(path):
    return Path(path).read_bytes().decode("utf-8")


def rest_of(text):
    """The head before a cut marker, and the spill file and line it names."""
    head, marker = text.split("...[cut: ", 1)
    found = re.search(r"whole in (.+?), rest from line (\d+)", marker)
    return head, found.group(1), int(found.group(2))


def numbered(content):
    return [line.split("\t", 1)[1] for line in content.split("\n")] if content else []


def read_lines(server, path, start, end):
    """Lines start to end of path, following next_line through direct reads."""
    lines = []
    while start <= end:
        value, _ = call(server, "filesystem", {"action": "read", "path": str(path), "line_start": start, "line_end": end})
        lines += numbered(value["content"])
        start = value.get("next_line", end + 1)
    return lines


def search_all(server, arguments, page):
    """Every match of a search, paged with offset and max_results page through direct calls."""
    found, offset = [], 0
    while offset is not None:
        value, _ = call(server, "search", {**arguments, "offset": offset, "max_results": page})
        found += [(entry["path"], match["line"]) for entry in value["results"] for match in entry["matches"]]
        offset = value.get("next_offset")
    return found


def test_the_reply_cap_defaults_to_19500_and_refuses_a_tiny_one(tmp_path):
    assert make(tmp_path).cfg.max_reply_chars == 19_500
    assert make(tmp_path, max_reply_chars=0).cfg.max_reply_chars == 0
    assert make(tmp_path, max_reply_chars=2000).cfg.max_reply_chars == 2000
    for bad in (1, 1999, -5):
        with pytest.raises(ValueError, match="max_reply_chars"):
            make(tmp_path, max_reply_chars=bad)


def test_a_long_string_is_cut_to_the_cap_and_saved_whole_as_raw_text(tmp_path):
    server = make(tmp_path)
    # Quotes, backslashes and newlines take two JSON characters each.
    title = "".join(f'step {n}: "quoted" C:\\path\\{n}\n' for n in range(3000)).strip()
    server.call("todo", {"action": "add", "title": title})
    value, text = call(server, "todo", {"action": "get"})
    assert list(value)[0] == "note" and value["note"].startswith("Cut to fit one reply (19500 characters at most)")
    head, path, line = rest_of(value["todos"][0]["title"])
    assert raw(path) == title
    assert head + "".join(raw(path).splitlines(keepends=True)[line - 1:]) == title
    assert value["todos"][0]["id"] == 1 and value["todos"][0]["status"] == "pending"


def test_a_reply_under_the_cap_is_sent_as_it_is(tmp_path):
    server = make(tmp_path)
    server.call("todo", {"action": "add", "title": "x" * 19_000})
    value, text = call(server, "todo", {"action": "get"})
    assert "note" not in value and value["todos"][0]["title"] == "x" * 19_000


def test_the_cap_off_sends_what_the_relay_limit_lets_through(tmp_path):
    server = make(tmp_path, max_reply_chars=0)
    server.call("todo", {"action": "add", "title": "y" * 50_000})
    value, text = call(server, "todo", {"action": "get"})
    assert value["todos"][0]["title"] == "y" * 50_000


def test_the_call_log_line_says_when_the_reply_was_cut_and_how_much_was_sent(tmp_path):
    log = tmp_path / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    server.call("todo", {"action": "add", "title": "z" * 30_000})
    _, cut_text = call(server, "todo", {"action": "get"})
    server.call("todo", {"action": "clear"})
    call(server, "todo", {"action": "get"})
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    cut, whole = [line for line in lines if line["tool"] == "todo" and line["action"] == "get"]
    assert cut["cut"] is True and cut["sent"] == len(cut_text) and cut["chars"] > 30_000
    assert "cut" not in whole and "sent" not in whole


def test_a_batch_cuts_its_biggest_entries_and_keeps_small_ones_whole_without_running_any_again(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("hello")
    server.call("todo", {"action": "add", "title": "w" * 40_000})
    stat = server.call("filesystem", {"action": "stat", "path": "a.txt"})
    script = "import sys; open('runs.txt', 'a').write('ran\\n'); sys.stdout.write('v' * 30000)"
    value, _ = call(server, "batch", {"calls": [
        {"tool": "todo", "arguments": {"action": "get"}},
        {"tool": "filesystem", "arguments": {"action": "stat", "path": "a.txt"}},
        {"tool": "execute", "arguments": {"command": [sys.executable, "-c", script]}}]})
    assert value["note"].startswith("Cut to fit one reply (19500 characters at most): ")
    assert "results[0].result.todos[0].title" in value["note"] and "results[2].result.stdout" in value["note"]
    assert "results[1]" not in value["note"]
    assert {key: item for key, item in value["results"][1]["result"].items() if key != "modified"} == {
        key: item for key, item in stat.items() if key != "modified"}
    head, path, line = rest_of(value["results"][0]["result"]["todos"][0]["title"])
    assert raw(path) == "w" * 40_000 and head == "w" * len(head)
    executed = value["results"][2]["result"]
    assert Path(executed["stdout_path"]).read_text(encoding="utf-8") == "v" * 30_000
    assert (tmp_path / "runs.txt").read_text() == "ran\n"


def test_many_small_items_keep_the_first_ones_and_the_whole_reply_is_saved(tmp_path):
    server = make(tmp_path)
    for n in range(3000):
        server.call("todo", {"action": "add", "title": f"t{n}"})
    value, _ = call(server, "todo", {"action": "get"})
    shown = value["todos"]
    assert shown[-1].startswith("...[cut: showing ") and shown[-1].endswith(" of 3000 items; the whole reply is in result_path]")
    assert [todo["title"] for todo in shown[:-1]] == [f"t{n}" for n in range(len(shown) - 1)]
    saved = json.loads(Path(value["result_path"]).read_text(encoding="utf-8"))
    assert [todo["title"] for todo in saved["todos"]] == [f"t{n}" for n in range(3000)]
    assert "long lists to their first items" in value["note"]


def test_line_reads_in_a_batch_are_cut_at_a_line_end_and_next_line_reads_the_rest(tmp_path):
    server = make(tmp_path)
    lines = [f'{n}: "q" \\ {"y" * (n % 40)}' for n in range(1, 3001)]
    (tmp_path / "a.txt").write_bytes(("\n".join(lines) + "\n").encode())
    value, _ = call(server, "batch", {"calls": [
        {"tool": "filesystem", "arguments": {"action": "read", "path": "a.txt", "line_start": 1, "line_end": 2000}},
        {"tool": "filesystem", "arguments": {"action": "read", "path": "a.txt", "line_start": 1001, "line_end": 3000}}]})
    assert "results[0].result.content (next_line continues)" in value["note"]
    for entry, (start, end) in zip(value["results"], [(1, 2000), (1001, 3000)]):
        got = entry["result"]
        assert got["truncated"] and got["line_start"] == start and got["next_line"] == got["line_end"] + 1
        shown = numbered(got["content"])
        assert shown == lines[start - 1:got["line_end"]]
        assert shown + read_lines(server, tmp_path / "a.txt", got["next_line"], end) == lines[start - 1:end]


def test_byte_reads_in_a_batch_are_cut_at_a_line_end_and_say_where_the_rest_starts(tmp_path):
    server = make(tmp_path)
    body = "".join(f"{n}: {'z' * 50}\r\n" for n in range(1, 801))
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(body.encode())
    value, _ = call(server, "batch", {"calls": [
        {"tool": "filesystem", "arguments": {"action": "read", "path": name, "full": True}} for name in ("a.txt", "b.txt")]})
    for entry in value["results"]:
        got = entry["result"]
        head, path, line = rest_of(got["content"])
        assert got["truncated"] and "bytes_returned" not in got
        assert raw(path) == body and head.endswith("\r\n") and body.startswith(head)
        assert line == head.count("\n") + 1 and f"filesystem read line_start {line}]" in got["content"]
        rest = read_lines(server, tmp_path / "a.txt", line, 800)
        assert head + "".join(text + "\r\n" for text in rest) == body


def test_searches_in_a_batch_keep_the_matches_that_fit_and_say_how_to_page_them_all(tmp_path):
    server = make(tmp_path)
    for n in range(30):
        (tmp_path / f"f{n:02}.txt").write_text("".join(f"needle {n} {k} {'p' * 40}\n" for k in range(50)))
    search = {"query": "needle", "path": ".", "max_results": 1000}
    value, _ = call(server, "batch", {"calls": [{"tool": "search", "arguments": search}] * 2})
    every = [(f"f{n:02}.txt", k + 1) for n in range(30) for k in range(50)]
    for index, entry in enumerate(value["results"]):
        got = entry["result"]
        kept = got["match_count"]
        assert got["truncated"] and 0 < kept < 1000 and got["total_matches"] == 1500
        assert f"results[{index}].result.results ({kept} of 1000 matches; page with offset 0, then each next_offset, " \
               f"and max_results {kept})" in value["note"]
        assert sorted(search_all(server, {"query": "needle", "path": "."}, kept)) == every


def test_a_direct_line_read_stops_at_the_line_that_would_pass_the_cap_counting_json(tmp_path):
    server = make(tmp_path)
    slash = "\\"
    lines = [f'{n}: "{slash * 30}" C:{slash}dir{slash}{n}' for n in range(1, 2501)]
    (tmp_path / "a.txt").write_bytes(("\n".join(lines) + "\n").encode())
    value, text = call(server, "filesystem", {"action": "read", "path": "a.txt", "line_start": 1, "line_end": 2500})
    assert "note" not in value and value["truncated"] and value["next_line"] == value["line_end"] + 1
    assert len(text) > CAP - 1500  # a full page
    assert read_lines(server, tmp_path / "a.txt", 1, 2500) == lines


@pytest.mark.parametrize("encoding,newline", [("utf-8", "\n"), ("utf-8", "\r\n"), ("utf-16", "\n")])
def test_a_direct_byte_read_returns_what_fits_and_next_offset_reads_on_to_the_exact_end(tmp_path, encoding, newline):
    server = make(tmp_path)
    body = newline.join(f'{n}: "日本語" \\ {"é" * (n % 30)} \U0001F600' for n in range(1, 2001)) + newline
    (tmp_path / "a.txt").write_bytes(body.encode(encoding))
    pages, offset = [], 0
    while True:
        value, _ = call(server, "filesystem", {"action": "read", "path": "a.txt", "full": True, "offset": offset,
                                               "encoding": encoding})
        pages.append(value["content"])
        if "next_offset" not in value:
            break
        assert value["truncated"] and "next_offset" in value["note"] and not value["note"].startswith("Cut to fit")
        assert value["next_offset"] == offset + value["bytes_returned"]
        offset = value["next_offset"]
    assert "".join(pages) == body and len(pages) > 2
    assert all(page.endswith(newline) for page in pages)


def test_a_direct_document_read_lowers_max_chars_to_fit_and_next_page_reads_on(tmp_path):
    from test_documents import make_docx, wp
    server = make(tmp_path)
    docx = make_docx(tmp_path, "".join(wp(f'para {n} "q" \\ ' + "w" * 1500, before=n > 0) for n in range(40)))
    texts, pages, offset = [], "1-", None
    while pages:
        value, _ = call(server, "filesystem", {"action": "read", "path": docx, "pages": pages,
                                               **({"offset": offset} if offset else {})})
        assert not value.get("note", "").startswith("Cut to fit")
        texts.append(value["content"])
        pages = None
        if "next_page" in value:
            offset = value.get("next_offset")
            pages = str(value["next_page"]) if offset else f"{value['next_page']}-"
    text = "".join(texts)
    assert re.findall(r'para (\d+) "q"', text) == [str(n) for n in range(40)] and text.count("w") == 40 * 1500
    assert len(texts) > 2


def test_a_direct_list_holds_the_entries_that_fit_and_next_offset_lists_on(tmp_path):
    server = make(tmp_path)
    (tmp_path / "d").mkdir()
    names = sorted(f"file-{n:03}-{'n' * 60}.txt" for n in range(400))
    for name in names:
        (tmp_path / "d" / name).write_text("x")
    seen, offset = [], 0
    while offset is not None:
        value, _ = call(server, "filesystem", {"action": "list", "path": "d", "limit": 1000, "offset": offset})
        seen += [entry["name"] for entry in value["entries"]]
        offset = value.get("next_offset")
    assert seen == names


def test_direct_checkpoints_hold_the_entries_that_fit_and_offset_lists_on(tmp_path):
    server = make(tmp_path)
    for n in range(150):
        server.call("filesystem", {"action": "write", "path": f"c{n:03}-{'k' * 40}.txt", "content": "x"})
    whole = server.call("filesystem", {"action": "checkpoints", "limit": 1000})["checkpoints"]
    assert len(whole) == 150
    seen, offset = [], 0
    while offset is not None:
        value, _ = call(server, "filesystem", {"action": "checkpoints", "limit": 1000, "offset": offset})
        seen += value["checkpoints"]
        offset = value.get("next_offset")
        assert offset is None or "next_offset" in value["note"]
    assert seen == whole


def make_haystack(tmp_path, files=30, per_file=50):
    for n in range(files):
        (tmp_path / f"f{n:02}.txt").write_text("".join(f'needle {n} {k} "{"p" * 40}"\n' for k in range(per_file)))
    return sorted((f"f{n:02}.txt", k + 1) for n in range(files) for k in range(per_file))


@pytest.mark.parametrize("paged", [False, True])
def test_a_direct_search_holds_the_matches_that_fit_and_says_how_to_page_them_all(tmp_path, paged):
    server = make(tmp_path)
    every = make_haystack(tmp_path)
    value, _ = call(server, "search", {"query": "needle", "path": ".", "max_results": 1000,
                                       **({"offset": 0} if paged else {})})
    kept = value["match_count"]
    assert "Cut to fit" not in value.get("note", "") and value["truncated"] and 0 < kept < 1000
    assert re.search(rf"so this page has {kept} of the \d+ matches found", value["note"])
    if paged:
        assert value["next_offset"] == kept
    else:
        assert value["spread"] and f"with max_results {kept}" in value["hint"]
    assert sorted(search_all(server, {"query": "needle", "path": "."}, kept)) == every


def test_a_direct_search_of_files_or_counts_holds_the_files_that_fit(tmp_path):
    server = make(tmp_path)
    for n in range(600):
        (tmp_path / f"{'long-name-' * 4}{n:03}.txt").write_text("needle\n")
    for arguments in ({"files_only": True}, {"files_only": True, "query": "needle"}, {"count": True, "query": "needle"}):
        value, _ = call(server, "search", {"path": ".", "max_results": 1000, **arguments})
        listed = value.get("counts", value.get("results"))
        assert "Cut to fit" not in value.get("note", "") and value["truncated"] and 0 < len(listed) < 600
        assert f"with max_results {len(listed)}" in value["hint"]


def test_multi_search_entries_share_the_cap_and_small_ones_stay_whole(tmp_path):
    server = make(tmp_path)
    every = make_haystack(tmp_path)
    (tmp_path / "small.txt").write_text("haystack\n" * 5)
    small = server.call("search", {"query": "haystack", "path": "."})
    value, _ = call(server, "multi_search", {"searches": [
        {"query": "haystack", "path": "."}, {"query": "needle", "path": ".", "max_results": 1000},
        {"query": "needle", "path": ".", "max_results": 1000, "offset": 0}]})
    assert "Cut to fit" not in value.get("note", "")
    first, spread, paged = value["results"]
    assert {key: item for key, item in first.items() if key not in ("index", "label")} == small
    assert spread["truncated"] and f"with max_results {spread['match_count']}" in spread["hint"]
    assert paged["next_offset"] == paged["match_count"]
    assert sorted(search_all(server, {"query": "needle", "path": "."}, paged["match_count"])) == every


def test_multi_search_range_text_shrinks_to_what_fits(tmp_path):
    server = make(tmp_path)
    make_haystack(tmp_path, files=40, per_file=30)
    value, text = call(server, "multi_search", {"searches": [{"query": "needle", "path": ".", "max_results": 5000}],
                                                "ranges": True, "range_text": True, "max_ranges": 40, "range_pad": 2})
    assert "Cut to fit" not in value.get("note", "") and len(value["ranges"]) == 40
    with_text = [r for r in value["ranges"] if "text" in r]
    assert 0 < len(with_text) < 40 and f"{40 - len(with_text)} of the ranges came back without text" in value["note"]
    assert len(text) > CAP - 4000


OUT_SCRIPT = ("import sys\n"
              "sys.stdout.buffer.write(b''.join(b'out %d \"q\" \\\\\\n' % n for n in range(8000)))\n"
              "sys.stderr.buffer.write(b'err line\\n' * 3000)\n")
WHOLE_OUT = "".join(f'out {n} "q" \\\n' for n in range(8000))


def test_a_direct_execute_shares_the_cap_between_its_streams_and_saves_each_cut_one_whole(tmp_path):
    server = make(tmp_path)
    value, _ = call(server, "execute", {"command": [sys.executable, "-c", OUT_SCRIPT]})
    assert "note" not in value and value["stdout_truncated"] and value["stderr_truncated"]
    assert raw(value["stdout_path"]) == WHOLE_OUT and raw(value["stderr_path"]) == "err line\n" * 3000
    out, err = value["stdout"], value["stderr"]
    assert out.startswith("out 0 ") and out.endswith('out 7999 "q" \\\n') and err.endswith("err line\n")
    assert len(err) > 4000  # stderr keeps a fair share


def test_a_direct_git_command_fits_and_saves_its_output_whole(tmp_path):
    from test_runtime import _git_repo
    subjects = ["".join(f'subject {n} {k} "q" ' for k in range(600)).strip() for n in range(3)]
    _git_repo(tmp_path, subjects)
    server = make(tmp_path)
    value, _ = call(server, "git", {"action": "log", "cwd": str(tmp_path)})
    assert "note" not in value and value["stdout_truncated"]
    saved = raw(value["stdout_path"])
    assert all(subject in saved for subject in subjects) and value["stdout"].startswith(saved[:200])


def test_a_direct_process_read_pages_to_fit_and_next_after_reads_the_rest(tmp_path):
    server = make(tmp_path)
    server.call("process", {"action": "start", "process_id": "p", "command": [sys.executable, "-c", OUT_SCRIPT]})
    server.call("process", {"action": "wait", "process_id": "p", "wait_ms": 20000})
    seen, after, pages = "", 0, 0
    while True:
        value, _ = call(server, "process", {"action": "read", "process_id": "p", "after": after})
        seen += value["stdout"]
        pages += 1
        if value["next_after"] == after:
            break
        after = value["next_after"]
    assert seen == WHOLE_OUT and pages > 3


def test_a_direct_process_wait_keeps_the_last_tail_lines_that_fit(tmp_path):
    server = make(tmp_path)
    script = "import sys\nfor n in range(2000): print('line', n, '\"q\"', 'x' * 50, flush=False)"
    server.call("process", {"action": "start", "process_id": "w", "command": [sys.executable, "-c", script]})
    value, _ = call(server, "process", {"action": "wait", "process_id": "w", "wait_ms": 20000, "tail_lines": 1000})
    assert value["reason"] == "exited" and value["tail_truncated"] and "note" not in value
    lines = value["tail"].split("\n")
    assert 100 < len(lines) < 1000
    assert lines == [f'line {n} "q" ' + "x" * 50 for n in range(2000 - len(lines), 2000)]


def test_a_direct_workspace_map_lowers_its_budget_to_fit(tmp_path):
    server = make(tmp_path)
    for n in range(150):
        body = "".join(f"def handler_{n}_{k}(request, \"q\"=None):\n    return {k}\n\n" for k in range(20))
        (tmp_path / f"module_{n:03}.py").write_text(f"import module_{(n + 1) % 150:03}\n" + body.replace('"q"', "q"))
    value, _ = call(server, "workspace", {"action": "map", "path": str(tmp_path), "budget_tokens": 8000})
    assert "note" not in value and value["truncated"]
    assert any(note.startswith("One reply holds at most 19500 characters, so budget_tokens was lowered to ")
               for note in value["notes"])


def test_a_direct_program_reply_fits_the_cap_and_its_calls_get_whole_results(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes("".join(f"{n} {'r' * 60}\n" for n in range(3000)).encode())
    code = ("read = lf.filesystem(action='read', path='a.txt', line_start=1, line_end=3000)\n"
            "return {'read_chars': len(read['content']), 'big': 'b' * 25000}")
    value, _ = call(server, "program", {"code": code})
    assert value["ok"] and "note" not in value
    saved = json.loads(raw(value["spilled"]["path"]))
    assert saved["value"]["big"] == "b" * 25000 and saved["value"]["read_chars"] > 50_000
    assert value["preview"] and value["spilled"]["bytes"] > 25000
