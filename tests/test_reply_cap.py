"""The reply cap: every direct tools/call reply fits max_reply_chars, and cut output says how to get the rest."""
import codecs
import json
import re
import sys
import time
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


def respond(server, name, arguments):
    """A direct tools/call reply through respond, which also builds error replies: (value, text, isError)."""
    reply = server.respond(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": name, "arguments": arguments}}))
    text = reply["result"]["content"][0]["text"]
    return json.loads(text), text, reply["result"].get("isError", False)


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
        assert value.get("next_line", end + 1) > start, value  # else following next_line never ends
        start = value.get("next_line", end + 1)
    return lines


def follow(server, path, start=1):
    """Every (number, text) line of path from start on, following next_line through direct reads."""
    shown = []
    while start is not None:
        value, _ = call(server, "filesystem", {"action": "read", "path": str(path), "line_start": start})
        assert value["content"] and value.get("next_line", sys.maxsize) > start, value
        shown += [(int(number), text) for number, text in
                  (line.split("\t", 1) for line in value["content"].split("\n"))]
        start = value.get("next_line")
    return shown


def same_or_cut(text, line):
    """text is line, or a start of it marked with the line's whole length."""
    found = re.fullmatch(r"(.*)\.\.\.\[line cut: (\d+) chars\]", text, re.S)
    return text == line or bool(found and line.startswith(found.group(1)) and int(found.group(2)) == len(line))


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
    assert make(tmp_path, max_reply_chars=19500.0).cfg.max_reply_chars == 19_500  # as a JSON config can give it
    for bad in (1, 1999, -5, 2000.5, True):
        with pytest.raises(ValueError, match="max_reply_chars"):
            make(tmp_path, max_reply_chars=bad)


def test_a_relay_limit_under_the_cap_minimum_is_refused_while_the_cap_is_on(tmp_path):
    # 4 bytes a character: a room of MIN_REPLY_CHARS characters can take 8000 bytes.
    with pytest.raises(ValueError, match=r"max_result_bytes .*8000.*max_reply_chars 0"):
        make(tmp_path, max_result_bytes=7999)
    assert make(tmp_path, max_result_bytes=1024, max_reply_chars=0).cfg.max_result_bytes == 1024
    assert make(tmp_path, max_result_bytes=8000)._reply_room() == 8000


def test_the_program_description_names_the_limit_its_reply_is_held_to(tmp_path):
    def described(server):
        return next(tool["description"] for tool in server.tools() if tool["name"] == "program")
    assert "Over 19500 characters: spilled" in described(make(tmp_path))
    assert "Over 30000 bytes: spilled" in described(make(tmp_path, max_reply_chars=0))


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


def test_an_error_reply_over_the_cap_keeps_its_shape_with_its_message_cut_and_saved_whole(tmp_path):
    server = make(tmp_path)
    (tmp_path / "p.txt").write_text("hello\n")
    patch = "--- a/p.txt\n+++ b/p.txt\n@@ -1,1 +1,1 @@\n-" + "q" * 30_000 + "\n+x\n"
    for arguments in ({"action": "apply_patch", "patch": patch}, {"action": "é" * 30_000, "path": "p.txt"},
                      {"action": "read", "path": "y" * 30_000}):
        value, text, is_error = respond(server, "filesystem", arguments)
        assert is_error and len(text) <= CAP and set(value) == {"code", "message"}
        head, path, _ = rest_of(value["message"])
        assert len(raw(path)) > 30_000 and raw(path).startswith(head)
    value, text, is_error = respond(server, "filesystem", {"action": "read", "path": "missing-é.txt"})
    assert is_error and text == json.dumps(value, ensure_ascii=False)  # a small one as it was, é unescaped


def test_an_error_reply_is_held_to_the_relay_limit_in_bytes_too_with_the_cap_on_or_off(tmp_path):
    # A long action, not a long path: before Python 3.13, Windows path calls (os.stat) refuse a path over 32,767
    # characters with ValueError, before any error reply is built.
    (tmp_path / "p.txt").write_text("hello\n")
    server = make(tmp_path, max_result_bytes=30_000)
    value, text, is_error = respond(server, "filesystem", {"action": "\U0001F600" * 30_000, "path": "p.txt"})
    assert is_error and len(text) <= CAP and len(text.encode()) <= 30_000 and set(value) == {"code", "message"}
    head, path, _ = rest_of(value["message"])
    assert raw(path).startswith(head) and "\U0001F600" * 30_000 in raw(path)
    server = make(tmp_path, max_reply_chars=0)
    value, text, is_error = respond(server, "filesystem", {"action": "y" * 400_000, "path": "p.txt"})
    assert is_error and len(text.encode()) <= 200_000 and set(value) == {"code", "message"}
    head, path, _ = rest_of(value["message"])
    assert raw(path).startswith(head) and "y" * 400_000 in raw(path)


def test_an_error_reply_whose_compact_json_fits_is_sent_whole(tmp_path, monkeypatch):
    from agent_runtime.errors import RuntimeFault
    server = make(tmp_path)
    # As Quick counts an error, 3 characters over with spaces after : and ,.
    message = "m" * (CAP - shown_as_error('{"code":"x","message":""}'))

    def fails(arguments):
        raise RuntimeFault("x", message)
    monkeypatch.setattr(server, "_todo", fails)
    value, text, is_error = respond(server, "todo", {"action": "get"})
    assert is_error and value == {"code": "x", "message": message} and shown_as_error(text) == CAP


def test_an_error_whose_data_cannot_be_cut_keeps_its_code_and_names_where_it_is_whole(tmp_path, monkeypatch):
    from agent_runtime.errors import RuntimeFault
    server = make(tmp_path)

    def fails(arguments):
        raise RuntimeFault("not_found", "no such todo", {"path": "p" * 30_000})  # a kept key: never cut
    monkeypatch.setattr(server, "_todo", fails)
    value, text, is_error = respond(server, "todo", {"action": "get"})
    assert is_error and len(text) <= CAP and set(value) == {"code", "message"} and value["code"] == "not_found"
    found = re.fullmatch(r"no such todo\.\.\.\[cut: the whole error is in (.+)\]", value["message"])
    assert found, value["message"]
    assert json.loads(Path(found.group(1)).read_text(encoding="utf-8")) == {
        "code": "not_found", "message": "no such todo", "data": {"path": "p" * 30_000}}


def shown_as_error(text):
    """The characters Quick counts for a reply it shows as an error: its whole result envelope, escaped again."""
    return len(json.dumps({"content": [{"type": "text", "text": text}], "isError": True}))


FAILED_OUTPUT = {
    "quotes_6000": '"' * 6000,
    "quotes_20000": '"' * 20_000,
    "japanese_12000": "日本語" * 4000,
    "emoji_6000": "\U0001F600" * 6000,
    "pytest_failures": "".join(f'FAILED tests/test_x.py::t{n} - assert "a" == "b"\n' for n in range(3000)),
}


@pytest.mark.parametrize("name,limit", [*((name, None) for name in FAILED_OUTPUT), ("emoji_6000", 8000),
                                        ("japanese_12000", 8000)])
def test_a_failing_command_fits_the_cap_as_quick_counts_an_error_and_saves_its_output_whole(tmp_path, name, limit):
    server, output = make(tmp_path, **({"max_result_bytes": limit} if limit else {})), FAILED_OUTPUT[name]
    room = min(CAP, limit or CAP)
    (tmp_path / "out.txt").write_bytes(output.encode())
    script = "import sys; sys.stdout.buffer.write(open('out.txt', 'rb').read()); sys.exit({})"
    value, text, _ = respond(server, "execute", {"command": [sys.executable, "-c", script.format(1)],
                                                 "cwd": str(tmp_path)})
    assert shown_as_error(text) <= room and len(text.encode()) <= (limit or 200_000)
    assert "counted as Quick shows an error" in value["note"]
    if "preview" in value:  # fit's last resort, at the smallest relay limit: the start of the reply, saved whole
        assert limit and value["preview"].startswith('{"success":false,')
        value = json.loads(raw(value["result_path"]))
    assert value["success"] is False and (value["stdout"] == output or raw(value["stdout_path"]) == output)
    if limit is None:
        # The same output from a command that succeeds is not shown as an error: the tool's own page, as before.
        value, text, is_error = respond(server, "execute", {"command": [sys.executable, "-c", script.format(0)],
                                                            "cwd": str(tmp_path)})
        assert value["success"] is True and not is_error and len(text) <= CAP and "note" not in value
        assert value["stdout"] == output or raw(value["stdout_path"]) == output


@pytest.mark.parametrize("name,limit", [("emoji_6000", None), ("japanese_12000", None), ("emoji_6000", 8000)])
def test_a_failing_command_with_dense_output_keeps_a_near_full_page_in_its_own_shape(tmp_path, name, limit):
    # The retries shrink the room by the whole reply's density, and the part they cut is denser than the rest.
    server, output = make(tmp_path, **({"max_result_bytes": limit} if limit else {})), FAILED_OUTPUT[name]
    room = min(CAP, limit or CAP)
    (tmp_path / "out.txt").write_bytes(output.encode())
    script = "import sys; sys.stdout.buffer.write(open('out.txt', 'rb').read()); sys.exit(1)"
    value, text, _ = respond(server, "execute", {"command": [sys.executable, "-c", script], "cwd": str(tmp_path)})
    assert "preview" not in value and value["success"] is False and raw(value["stdout_path"]) == output
    assert room * (0.9 if limit is None else 0.6) <= shown_as_error(text) <= room, shown_as_error(text)


def test_a_failing_git_command_fits_the_cap_as_quick_counts_an_error(tmp_path):
    from test_runtime import _git_repo
    _git_repo(tmp_path, ["one"])
    (tmp_path / "f.txt").write_bytes("".join(f'"q" 日本 \\ {n}   \n' for n in range(1500)).encode())
    server = make(tmp_path)
    value, text, _ = respond(server, "git", {"action": "run", "args": ["diff", "--check"], "cwd": str(tmp_path)})
    assert value["success"] is False and shown_as_error(text) <= CAP and len(text.encode()) <= 200_000
    whole = raw(value["stdout_path"]) if value.get("stdout_path") else value["stdout"]
    assert whole.count("trailing whitespace") == 1500 and "counted as Quick shows an error" in value["note"]


@pytest.mark.parametrize("path", ['"' * 6000, ("日本語" * 1334)[:4000]], ids=["quotes", "japanese"])
def test_a_fault_reply_fits_the_cap_as_quick_counts_an_error(tmp_path, path):
    server = make(tmp_path)
    value, text, is_error = respond(server, "filesystem", {"action": "read", "path": path})
    assert is_error and set(value) == {"code", "message"} and shown_as_error(text) <= CAP
    assert len(text.encode()) <= 200_000


def test_a_failing_program_fits_the_cap_as_quick_counts_an_error(tmp_path):
    server = make(tmp_path)
    value, text, is_error = respond(server, "program", {"code": "print('\"' * 9000)\nraise ValueError('boom')"})
    assert is_error and value["ok"] is False and shown_as_error(text) <= CAP
    assert "counted as Quick shows an error" in value["note"]


def test_an_error_reply_still_over_after_every_try_keeps_its_code_and_where_it_is_whole(tmp_path, monkeypatch):
    import agent_runtime.server as module
    from agent_runtime.errors import RuntimeFault

    def stuck(value, room, spill, text=None, saved=None, lead=None, entries=None):
        return value, text, True  # a cut that never gets under the room
    monkeypatch.setattr(module, "fit_reply", stuck)
    server = make(tmp_path)

    def fails(arguments):
        raise RuntimeFault("not_found", '"' * 30_000)
    monkeypatch.setattr(server, "_todo", fails)
    value, text, is_error = respond(server, "todo", {"action": "get"})
    assert is_error and shown_as_error(text) <= CAP and value["code"] == "not_found"
    found = re.fullmatch(r"\.\.\.\[cut: the whole error is in (.+)\]", value["message"])
    assert found and json.loads(raw(found.group(1))) == {"code": "not_found", "message": '"' * 30_000}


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


def test_the_call_log_line_puts_cut_and_sent_before_the_error_and_marks_the_relay_preview_too(tmp_path):
    log = tmp_path / "calls.jsonl"
    server = make(tmp_path, call_log=str(log), call_log_errors=True, max_reply_chars=0, max_result_bytes=5000)
    script = "import sys; sys.stdout.write('v' * 30000); sys.exit(3)"
    _, text = call(server, "execute", {"command": [sys.executable, "-c", script]})
    line = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert list(line)[-4:] == ["chars", "cut", "sent", "error"] and line["sent"] == len(text)


def test_the_call_log_line_is_written_when_fitting_the_reply_fails(tmp_path, monkeypatch):
    log = tmp_path / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))

    def broken(*args):
        raise RuntimeError("fit broke")
    monkeypatch.setattr(server, "_fit_result", broken)
    reply = server.respond(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": "todo", "arguments": {"action": "get"}}}))
    assert reply is not None and reply["error"]["code"] == -32603
    assert [json.loads(line)["tool"] for line in log.read_text(encoding="utf-8").splitlines()] == ["todo"]


def test_a_part_cut_again_for_the_byte_limit_is_saved_once(tmp_path):
    server = make(tmp_path, max_result_bytes=30_000)
    server.call("todo", {"action": "add", "title": "日本語" * 7000})
    value, text = call(server, "todo", {"action": "get"})
    assert len(text.encode()) <= 30_000
    _, path, _ = rest_of(value["todos"][0]["title"])
    assert raw(path) == "日本語" * 7000 and len(list(Path(path).parent.glob("lf-*"))) == 1


def test_the_byte_limit_holds_when_characters_take_several_bytes(tmp_path):
    server = make(tmp_path, max_result_bytes=8000)
    for _ in range(3000):
        server.call("todo", {"action": "add", "title": "\U0001F600" * 99})  # 4 bytes each
    value, text = call(server, "todo", {"action": "get"})
    assert len(text.encode()) <= 8000
    assert len(json.loads(Path(value["result_path"]).read_text(encoding="utf-8"))["todos"]) == 3000


def test_the_relay_preview_after_every_fit_try_names_the_whole_reply_the_fit_saved(tmp_path, monkeypatch):
    import agent_runtime.server as module
    real = module.fit_reply

    def stuck(value, room, spill, text=None, saved=None, lead=None, entries=None):
        real(value, room, spill, text, saved, lead, entries)  # saves the whole reply, as cutting many small items does
        return value, text, True  # and yet hands back a reply still over the bytes
    monkeypatch.setattr(module, "fit_reply", stuck)
    server = make(tmp_path, max_result_bytes=8000)
    for n in range(300):
        server.call("todo", {"action": "add", "title": f"t{n} " + "x" * 40})
    value, text = call(server, "todo", {"action": "get"})
    assert value["result_too_large"] and len(text.encode()) <= 8000
    assert list(Path(server.cap.spill_dir).glob("lf-*")) == [Path(value["result_path"])]
    assert len(json.loads(Path(value["result_path"]).read_text(encoding="utf-8"))["todos"]) == 300


@pytest.mark.parametrize("char", ["日本語", "\U0001F600"])
def test_multibyte_pages_at_the_smallest_relay_limit_fit_its_bytes_and_read_on_to_the_exact_end(tmp_path, char):
    limit = 8000
    server = make(tmp_path, max_result_bytes=limit)
    lines = [f"{n} " + char * (90 // len(char)) for n in range(1, 401)]
    body = "\n".join(lines) + "\n"
    (tmp_path / "a.txt").write_bytes(body.encode())

    def read(arguments):
        value, text = call(server, "filesystem", {"action": "read", "path": "a.txt", **arguments})
        assert len(text) <= limit and len(text.encode()) <= limit and "result_too_large" not in value, value
        return value
    shown, start = [], 1
    while start is not None:
        value = read({"line_start": start})
        assert value["content"] and value.get("next_line", sys.maxsize) > start, value
        shown, start = shown + numbered(value["content"]), value.get("next_line")
    assert shown == lines
    got, offset = "", 0
    while offset is not None:
        value = read({"full": True, "offset": offset})
        content = value["content"]
        if "...[cut: " in content:  # the final fit cut the page: it is saved whole
            head, path, _ = rest_of(content)
            content = raw(path)
            assert content.startswith(head)
        got, offset = got + content, value.get("next_offset")
    assert got == body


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


def test_a_batch_entry_of_many_small_items_takes_only_its_share(tmp_path):
    # A todo or process list is many small parts. Cut biggest parts first across the whole reply, the reads beside
    # it came back as a few lines while the list stayed whole; each entry now gets its share of the room.
    server = make(tmp_path)
    for n in range(400):
        server.call("todo", {"action": "add", "title": f"todo {n} " + "t" * 40})
    body = "".join(f"line {n} " + "x" * 60 + "\n" for n in range(1, 301))
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text(body)
    value, _ = call(server, "batch", {"calls": [{"tool": "todo", "arguments": {"action": "get"}}] + [
        {"tool": "filesystem", "arguments": {"action": "read", "path": str(tmp_path / name), "line_start": 1,
                                             "line_end": 80}} for name in ("a.txt", "b.txt")]})
    assert [entry["index"] for entry in value["results"]] == [0, 1, 2]
    for entry in value["results"][1:]:
        assert numbered(entry["result"]["content"]) == [f"line {n} " + "x" * 60 for n in range(1, 81)]
    todos = value["results"][0]["result"]["todos"]
    assert todos[-1].startswith("...[cut: showing ") and len(todos) > 10
    assert "results[0]" in value["note"] and "results[1]" not in value["note"]


def test_a_paged_search_cut_to_its_share_beside_a_read_keeps_its_count_and_cursor(tmp_path):
    # Cutting its matches left it a little over its share (the cut's own keys): that used to cut its list of files
    # too, so match_count and next_offset counted matches it no longer showed.
    server = make(tmp_path)
    for n in range(60):
        (tmp_path / f"f{n:02}.txt").write_text(("needle " + "y" * 60 + "\n") * 2)
    (tmp_path / "big.txt").write_text("".join(f"line {n} " + "x" * 120 + "\n" for n in range(1, 401)))
    value, _ = call(server, "batch", {"calls": [
        {"tool": "search", "arguments": {"query": "needle", "path": str(tmp_path), "glob": ["f*.txt"], "offset": 5,
                                         "max_results": 500}},
        {"tool": "filesystem", "arguments": {"action": "read", "path": str(tmp_path / "big.txt"), "line_start": 1,
                                             "line_end": 200}}]})
    found = value["results"][0]["result"]
    assert found["truncated"] and all(isinstance(entry, dict) for entry in found["results"])
    shown = sum(len(entry["matches"]) for entry in found["results"])
    assert found["match_count"] == shown and found["next_offset"] == 5 + shown


def test_cut_parts_across_batch_entries_save_a_bounded_number_of_files(tmp_path):
    server = make(tmp_path)
    for n in range(3):
        server.call("todo", {"action": "add", "title": f"{n} " + "t" * 3000})
    value, _ = call(server, "batch", {"calls": [{"tool": "todo", "arguments": {"action": "get"}}] * 16})
    assert [entry["index"] for entry in value["results"]] == list(range(16))
    files = list(Path(server.cap.spill_dir).glob("lf-*"))
    assert 16 < len(files) <= 33  # cut parts were saved, at most 32 and the whole reply
    whole = json.loads(Path(value["result_path"]).read_text(encoding="utf-8"))
    assert [len(entry["result"]["todos"]) for entry in whole["results"]] == [3] * 16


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


def test_many_cut_parts_save_a_bounded_number_of_files_and_fit_quickly(tmp_path):
    server = make(tmp_path)
    for n in range(500):
        server.call("todo", {"action": "add", "title": f"{n} " + "t" * 1000})
    started = time.perf_counter()
    value, text = call(server, "todo", {"action": "get"})
    assert time.perf_counter() - started < 10
    assert len(list(Path(server.cap.spill_dir).glob("lf-*"))) <= 33
    whole = json.loads(Path(value["result_path"]).read_text(encoding="utf-8"))
    assert [todo["title"] for todo in whole["todos"]] == [f"{n} " + "t" * 1000 for n in range(500)]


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


def test_byte_reads_at_an_offset_in_a_batch_say_where_the_file_goes_on_after_the_page(tmp_path):
    server = make(tmp_path, max_file_read_bytes=100_000)
    body = "".join(f"{n}: {'z' * 60}\n" for n in range(1, 5300))
    (tmp_path / "a.txt").write_bytes(body.encode())
    value, _ = call(server, "batch", {"calls": [
        {"tool": "filesystem", "arguments": {"action": "read", "path": "a.txt", "full": True, "offset": 50}}] * 2})
    for entry in value["results"]:
        got = entry["result"]
        head, path, _ = rest_of(got["content"])
        assert raw(path) == body[50:100_050] and body[50:].startswith(head)
        assert got["next_offset"] == 100_050 and "filesystem read offset 100050 (next_offset)" in got["content"]
        whole, offset = raw(path), got["next_offset"]
        while offset is not None:
            page, _ = call(server, "filesystem", {"action": "read", "path": "a.txt", "full": True, "offset": offset})
            whole, offset = whole + page["content"], page.get("next_offset")
        assert whole == body[50:]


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


@pytest.mark.parametrize("room", [2000, 3000, 5000])
@pytest.mark.parametrize("dense", ['"', "\\", "\x01"])
def test_a_dense_line_over_a_small_cap_is_cut_to_fit_and_the_read_goes_on(tmp_path, room, dense):
    server = make(tmp_path, max_reply_chars=room)
    lines = [dense * 2500] + [f'{n}: "x" \\ {dense * (n % 7)}' for n in range(2, 40)] + [dense * 3000, "end"]
    (tmp_path / "a.txt").write_bytes(("\n".join(lines) + "\n").encode())
    shown = follow(server, tmp_path / "a.txt")
    assert [number for number, _ in shown] == list(range(1, len(lines) + 1))
    assert all(same_or_cut(text, lines[number - 1]) for number, text in shown)
    assert shown[0][1].startswith(dense) and shown[-1][1] == "end"


def test_line_reads_in_a_batch_whose_first_line_passes_its_share_keep_that_line_cut_and_go_on(tmp_path):
    server = make(tmp_path)
    dense = ['"', "\\", "\x01"]
    for n in range(16):
        (tmp_path / f"f{n}.txt").write_bytes((dense[n % 3] * 2500 + "\nline two\nline three\n").encode())
    value, _ = call(server, "batch", {"calls": [{"tool": "filesystem", "arguments": {
        "action": "read", "path": f"f{n}.txt", "line_start": 1, "line_end": 3}} for n in range(16)]})
    for n, entry in enumerate(value["results"]):
        got = entry["result"]
        number, text = got["content"].split("\n")[0].split("\t", 1)
        assert number == "1" and text.startswith(dense[n % 3]) and same_or_cut(text, dense[n % 3] * 2500)
        assert got["next_line"] == got["line_end"] + 1 > 1
        assert [text for _, text in follow(server, tmp_path / f"f{n}.txt", got["next_line"])] == \
            ["line two", "line three"][got["line_end"] - 1:]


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


@pytest.mark.parametrize("text,encoding,max_bytes", [
    *[("日本語" * 10, "utf-8", n) for n in (1, 2, 3)],
    *[("é" * 10 + "\U0001F600" * 5, "utf-8", n) for n in (1, 2, 3)],
    ("a\U0001F600b" * 5, "utf-16", 2)])  # a surrogate pair: 4 bytes
def test_a_byte_page_holds_at_least_one_whole_character_and_next_offset_reads_on_exactly(tmp_path, text, encoding,
                                                                                         max_bytes):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(text.encode(encoding))
    got, offset = "", 0
    while offset is not None:
        value, _ = call(server, "filesystem", {"action": "read", "path": "a.txt", "max_bytes": max_bytes,
                                               "offset": offset, "encoding": encoding})
        content = value["content"]
        bom = len(codecs.BOM_UTF16) if encoding == "utf-16" and offset == 0 else 0
        assert "\ufffd" not in content, value
        assert value["bytes_returned"] == bom + len(content.encode("utf-16-le" if encoding == "utf-16" else encoding))
        assert value["bytes_returned"] <= max_bytes or len(content) == 1, value  # past max_bytes: one character
        got, offset = got + content, value.get("next_offset")
    assert got == text


@pytest.mark.parametrize("data,encoding", [(b"\xe3" * 40, "utf-8"), (b"\xe3\x81" * 20, "utf-8"),
                                           (codecs.BOM_UTF16_LE + b"\x00\xd8" * 20, "utf-16")],
                         ids=["lead_bytes", "cut_sequences", "utf16_high_surrogates"])
@pytest.mark.parametrize("max_bytes", [1, 2, 3, 4])
def test_byte_pages_of_invalid_bytes_take_at_most_3_past_max_bytes_and_read_on_to_the_end(tmp_path, data, encoding,
                                                                                           max_bytes):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(data)
    total, offset = 0, 0
    while offset is not None:
        value, _ = call(server, "filesystem", {"action": "read", "path": "a.txt", "max_bytes": max_bytes,
                                               "offset": offset, "encoding": encoding})
        assert 1 <= value["bytes_returned"] <= max_bytes + 3, value
        assert value["truncated"] == (offset + value["bytes_returned"] < len(data)), value
        total, offset = total + value["bytes_returned"], value.get("next_offset")
        assert offset is None or offset == value["offset"] + value["bytes_returned"], value
    assert total == len(data)


def test_a_negative_max_bytes_is_refused_and_0_and_1_read_as_before(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("x" * 60)
    for bad in (-1, -2, -5):
        value, _, is_error = respond(server, "filesystem", {"action": "read", "path": "a.txt", "max_bytes": bad})
        assert is_error and value["code"] == "invalid_arguments" and "max_bytes" in value["message"], value
    value, _ = call(server, "filesystem", {"action": "read", "path": "a.txt", "max_bytes": 0})
    assert value["content"] == "x" * 60 and value["truncated"] is False and "next_offset" not in value
    value, _ = call(server, "filesystem", {"action": "read", "path": "a.txt", "max_bytes": 1})
    assert value["content"] == "x" and value["truncated"] is True and value["next_offset"] == 1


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


@pytest.mark.parametrize("paragraph,breaks", [('abcd"' * 600, True), ('"' * 3000, False)])
def test_a_quote_dense_document_read_fills_most_of_the_cap_and_reads_everything_once(tmp_path, paragraph, breaks):
    from test_documents import make_docx, wp
    server = make(tmp_path)
    docx = make_docx(tmp_path, "".join(wp(f"para {n} " + paragraph, before=breaks and n > 0) for n in range(30)))
    texts, sizes, pages, offset = [], [], "1-", None
    while pages:
        value, sent = call(server, "filesystem", {"action": "read", "path": docx, "pages": pages,
                                                  **({"offset": offset} if offset else {})})
        assert not value.get("note", "").startswith("Cut to fit")
        texts.append(value["content"])
        sizes.append(len(sent))
        pages = None
        if "next_page" in value:
            offset = value.get("next_offset")
            pages = str(value["next_page"]) if offset else f"{value['next_page']}-"
    text = re.sub(r"--- page \d+[^\n]*---\n", "", "".join(texts))  # a page read on from a char has its marker again
    assert re.findall(r"para (\d+) ", text) == [str(n) for n in range(30)]
    assert text.count('"') == 30 * paragraph.count('"') and min(sizes[:-1]) > CAP * 3 // 4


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


def test_next_offset_is_there_whenever_more_remains_past_a_page(tmp_path):
    server = make(tmp_path)
    (tmp_path / "d").mkdir()
    names = sorted(f"f{n:02}.txt" for n in range(30))
    for name in names:
        (tmp_path / "d" / name).write_text("x")
    body = "".join(f'{n}: 日本語 "é"\n' for n in range(400))
    (tmp_path / "a.txt").write_bytes(body.encode())
    for n in range(12):
        server.call("filesystem", {"action": "write", "path": "c.txt", "content": str(n)})
    whole = server.call("filesystem", {"action": "checkpoints", "path": "c.txt", "limit": 1000})["checkpoints"]
    for read in (lambda arguments: call(server, "filesystem", arguments)[0],
                 lambda arguments: server.call("filesystem", arguments)):  # a direct call, and a nested one
        for action in ("list", "read"):  # a read of a folder lists it
            seen, offset = [], 0
            while offset is not None:
                value = read({"action": action, "path": "d", "limit": 7, "offset": offset})
                seen, offset = seen + [entry["name"] for entry in value["entries"]], value.get("next_offset")
            assert seen == names
        got, offset = "", 0
        while offset is not None:
            value = read({"action": "read", "path": "a.txt", "max_bytes": 1001, "offset": offset})
            got, offset = got + value["content"], value.get("next_offset")
        assert got == body
        seen, offset = [], 0
        while offset is not None:
            value = read({"action": "checkpoints", "path": "c.txt", "limit": 5, "offset": offset})
            seen, offset = seen + value["checkpoints"], value.get("next_offset")
            assert "count the whole store" in value["note"]
        assert seen == whole and len(whole) > 5


def make_haystack(tmp_path, files=30, per_file=50):
    for n in range(files):
        (tmp_path / f"f{n:02}.txt").write_text("".join(f'needle {n} {k} "{"p" * 40}"\n' for k in range(per_file)))
    return sorted((f"f{n:02}.txt", k + 1) for n in range(files) for k in range(per_file))


def test_a_multi_search_entry_cut_to_its_share_of_the_cap_says_so(tmp_path):
    server = make(tmp_path)
    make_haystack(tmp_path)
    search = {"query": "needle", "path": ".", "max_results": 1500}
    value, _ = call(server, "multi_search", {"searches": [search, search]})
    for entry in value["results"]:
        assert entry["truncated"] and entry["note"].startswith("This entry's share of one reply (19500 characters")


def test_a_direct_tail_read_under_the_cap_keeps_the_last_lines_that_fit_and_names_the_cap(tmp_path):
    server = make(tmp_path)
    lines = [f'{n}: "{"t" * 200}"' for n in range(1, 601)]
    (tmp_path / "a.txt").write_bytes(("\n".join(lines) + "\n").encode())
    value, _ = call(server, "filesystem", {"action": "read", "path": "a.txt", "line_start": -600})
    shown = numbered(value["content"])
    assert value["truncated"] and 10 < len(shown) < 600 and shown == lines[-len(shown):]
    assert value["line_end"] == 600 and "max_reply_chars" in value["note"]


def test_a_direct_program_reply_that_cannot_be_saved_says_its_size_in_characters(tmp_path):
    (tmp_path / "file").write_text("x")
    server = make(tmp_path, spill_dir=str(tmp_path / "file"))
    value, _ = call(server, "program", {"code": "return 'é' * 25000"})
    assert value["ok"] is False and re.search(r"The reply is \d+ characters, over 19500,", value["error"]["message"])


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


def long_line_haystack(tmp_path, lines=40, every=4, width=2500):
    """A file whose matching lines are long: its folder and the numbers of the lines that match."""
    (tmp_path / "s").mkdir()
    rows = [("needle " if n % every == 0 else "") + "w" * width for n in range(lines)]
    (tmp_path / "s" / "long.txt").write_text("\n".join(rows) + "\n")
    return tmp_path / "s", [n + 1 for n in range(lines) if n % every == 0]


@pytest.mark.parametrize("room, context", [(2000, 0), (CAP, 5)])
def test_a_search_whose_first_match_does_not_fit_cuts_that_match_and_pages_on(tmp_path, room, context):
    server = make(tmp_path, max_reply_chars=room)
    folder, wanted = long_line_haystack(tmp_path)
    seen, offset = [], 0
    while offset is not None:
        value, _ = call(server, "search", {"query": "needle", "path": str(folder), "context_lines": context,
                                           "offset": offset, "max_results": 200})
        matches = [match for entry in value["results"] for match in entry["matches"]]
        assert matches and value.get("next_offset", sys.maxsize) > offset, value  # else paging never ends
        assert all(same_or_cut(match["text"], "needle " + "w" * 2500) for match in matches)
        seen += [match["line"] for match in matches]
        offset = value.get("next_offset")
    assert seen == wanted


def test_a_search_in_a_batch_whose_first_match_passes_its_share_keeps_that_match_cut(tmp_path):
    server = make(tmp_path)
    folder, wanted = long_line_haystack(tmp_path)
    search = {"query": "needle", "path": str(folder), "context_lines": 5}
    value, _ = call(server, "batch", {"calls": [{"tool": "search", "arguments": search}] * 4})
    for entry in value["results"]:
        matches = [match for group in entry["result"]["results"] for match in group["matches"]]
        assert matches and matches[0]["line"] == wanted[0]
        assert all(same_or_cut(match["text"], "needle " + "w" * 2500) for match in matches)


def test_a_paged_search_cut_by_the_final_fit_keeps_its_cursor_and_reads_every_match_once(tmp_path):
    server = make(tmp_path, max_result_bytes=8000)  # pages sized in characters, cut again for the bytes
    folder = tmp_path / "s"
    folder.mkdir()
    for n in range(3):
        (folder / f"f{n}.txt").write_bytes("".join(f"needle {n} {k} " + "日本語" * 40 + "\U0001F600" * 20 + "\n"
                                                   for k in range(20)).encode())
    every = [(f"f{n}.txt", k + 1) for n in range(3) for k in range(20)]
    seen, offset, cut = [], 5, 0
    while offset is not None:
        value, text = call(server, "search", {"query": "needle", "path": str(folder), "offset": offset,
                                              "max_results": 200})
        assert len(text.encode()) <= 8000 and value["offset"] == offset  # each page says where it starts
        cut += value.get("note", "").startswith("Cut to fit")
        matches = [(Path(entry["path"]).name, match["line"]) for entry in value["results"] for match in entry["matches"]]
        assert matches and value.get("next_offset", sys.maxsize) > offset, value
        seen, offset = seen + matches, value.get("next_offset")
    assert cut and seen == every[5:]


@pytest.mark.parametrize("kind", ["list", "files", "counts", "checkpoints"])
def test_a_paged_list_cut_to_its_first_items_by_the_final_fit_goes_on_after_them(tmp_path, kind):
    server = make(tmp_path, max_result_bytes=8000)  # pages sized in characters, cut again for the bytes
    folder = tmp_path / "d"
    folder.mkdir()
    names = [f"{n:03}-" + "日本語" * 24 + ".txt" for n in range(120)]
    for name in names:
        if kind == "checkpoints":
            server.call("filesystem", {"action": "write", "path": str(folder / name), "content": "x"})
        else:
            (folder / name).write_bytes(b"x")
    if kind == "checkpoints":
        names = [entry["id"] for entry in server.call("filesystem", {"action": "checkpoints", "limit": 1000})["checkpoints"]]
    tool, key, arguments = {
        "list": ("filesystem", "entries", {"action": "list", "path": str(folder), "limit": 1000}),
        "files": ("search", "results", {"path": str(folder), "files_only": True, "max_results": 1000}),
        "counts": ("search", "counts", {"query": "x", "path": str(folder), "count": True, "max_results": 1000}),
        "checkpoints": ("filesystem", "checkpoints", {"action": "checkpoints", "limit": 1000})}[kind]
    seen, offset, cut = [], 0, 0
    while offset is not None:
        value, text = call(server, tool, {**arguments, "offset": offset})
        assert len(text.encode()) <= 8000 and value.get("next_offset", sys.maxsize) > offset, value
        assert value["offset"] == offset  # each page says where it starts
        cut += value.get("note", "").startswith("Cut to fit")
        items = [item for item in value[key] if isinstance(item, dict)]  # the last may be the cut marker
        seen += [item["id"] if kind == "checkpoints" else Path(item["path"]).name for item in items]
        offset = value.get("next_offset")
    assert cut and seen == names


@pytest.mark.parametrize("body,max_bytes", [("".join(f"line {n}\n" for n in range(300)).encode(), 100),
                                            ("\U0001F600日".encode(), 1)])  # a page that takes every byte it needs
def test_a_byte_read_goes_on_when_the_file_says_it_is_smaller_than_it_is(tmp_path, monkeypatch, body, max_bytes):
    # Some files hold more than their size says (procfs, FUSE, a share's cached size): what the read found counts too.
    (tmp_path / "a.txt").write_bytes(body)
    real = Path.stat

    class Smaller:  # the file's own stat, but saying it holds nothing
        def __init__(self, st):
            self.st = st

        def __getattr__(self, name):
            return 0 if name == "st_size" else getattr(self.st, name)
    monkeypatch.setattr(Path, "stat", lambda self, *args, **kwargs: Smaller(real(self, *args, **kwargs))
                        if self.name == "a.txt" else real(self, *args, **kwargs))
    server, whole, offset = make(tmp_path), b"", 0
    while offset is not None:
        value, _ = call(server, "filesystem", {"action": "read", "path": str(tmp_path / "a.txt"),
                                               "max_bytes": max_bytes, "offset": offset})
        whole, offset = whole + value["content"].encode(), value.get("next_offset")
    assert whole == body


def test_a_page_whose_nested_list_the_fit_cuts_to_its_first_items_goes_on_after_them(tmp_path):
    # One file's matches, a list inside the page's list, cut to the first items: next_offset passes none left out.
    from agent_runtime import fit
    page = {"offset": 40, "next_offset": 240, "results": [{"path": "p", "matches": [{"line": n} for n in range(200)]}]}
    out, text, cut = fit.fit(page, 2000, lambda data, suffix: str(tmp_path / "whole.json"))
    kept = [match for match in out["results"][0]["matches"] if isinstance(match, dict)]
    assert cut and len(text) <= 2000 and kept and out["next_offset"] == 40 + len(kept)


def test_a_list_cut_in_data_a_program_or_mcp_server_returned_gets_no_cursor(tmp_path):
    # Only LocalForge's own pages get a cursor: what a program or an mcp server returned keeps the keys it had.
    from agent_runtime import fit
    rows = [{"n": n} for n in range(3000)]
    for reply in ({"ok": True, "value": {"offset": 5, "results": rows}},
                  {"success": True, "value": {"offset": 5, "results": rows, "next_offset": "tok"}},
                  {"success": True, "structuredContent": {"offset": 5, "entries": rows}}):
        out, text, cut = fit.fit(reply, 2000, lambda data, suffix: str(tmp_path / "whole.json"))
        key = "value" if "value" in reply else "structuredContent"
        assert cut and len(text) <= 2000 and out[key].get("next_offset") == reply[key].get("next_offset")


def test_a_byte_read_past_what_the_file_holds_ends_even_when_its_size_says_more(tmp_path, monkeypatch):
    # A size over what the file holds (it shrank, or a share's cached size): an empty page is the last one.
    (tmp_path / "a.txt").write_bytes(b"x" * 10)
    real = Path.stat

    class Bigger:  # the file's own stat, but saying it holds more
        def __init__(self, st):
            self.st = st

        def __getattr__(self, name):
            return 1000 if name == "st_size" else getattr(self.st, name)
    monkeypatch.setattr(Path, "stat", lambda self, *args, **kwargs: Bigger(real(self, *args, **kwargs))
                        if self.name == "a.txt" else real(self, *args, **kwargs))
    value, _ = call(make(tmp_path), "filesystem", {"action": "read", "path": str(tmp_path / "a.txt"), "offset": 10})
    assert value["content"] == "" and not value["truncated"] and "next_offset" not in value


def test_a_failing_program_keeps_is_error_whatever_shape_its_reply_is_cut_to(tmp_path, monkeypatch):
    # fit's last resort ({note, result_path, preview}) has no ok: the flag comes from the program's own reply.
    preview = {"note": "Cut to fit one reply", "result_path": None, "preview": "{"}
    monkeypatch.setattr("agent_runtime.server.fit_reply", lambda value, room, spill, text=None, saved=None, lead=None, entries=None:
                        (preview, json.dumps(preview), True))
    value, _, is_error = respond(make(tmp_path), "program", {"code": "raise ValueError('boom')"})
    assert value == preview and is_error


def test_a_paged_search_in_a_batch_cut_to_its_share_keeps_a_cursor_where_its_matches_end(tmp_path):
    server = make(tmp_path)
    every = make_haystack(tmp_path)
    search = {"query": "needle", "path": ".", "offset": 3, "max_results": 1000}
    value, _ = call(server, "batch", {"calls": [{"tool": "search", "arguments": search}] * 2})
    for entry in value["results"]:
        shown = [(group["path"], match["line"]) for group in entry["result"]["results"] for match in group["matches"]]
        assert 0 < len(shown) < 1000 and shown == every[3:3 + len(shown)]
        assert entry["result"]["next_offset"] == 3 + len(shown), entry["result"].get("note")


def test_multi_search_entries_whose_first_match_passes_their_share_keep_it_cut_and_a_paged_one_reads_on(tmp_path):
    server = make(tmp_path)
    folder, wanted = long_line_haystack(tmp_path, lines=16, width=30_000)
    whole = "needle " + "w" * 30_000
    paged = {"query": "needle", "path": str(folder), "context_lines": 3, "offset": 0, "max_results": 200}
    spread = {"query": "needle", "path": str(folder), "context_lines": 3}
    seen, offset = [], 0
    while offset is not None:
        value, _ = call(server, "multi_search", {"searches": [{**paged, "offset": offset}, *[spread] * 4]})
        for entry in value["results"]:
            matches = [match for group in entry["results"] for match in group["matches"]]
            assert matches and matches[0]["text"] != whole and all(same_or_cut(m["text"], whole) for m in matches)
        assert all(entry["results"][0]["matches"][0]["line"] == wanted[0] for entry in value["results"][1:])
        first = value["results"][0]
        seen += [match["line"] for group in first["results"] for match in group["matches"]]
        assert first.get("next_offset", sys.maxsize) > offset, first
        offset = first.get("next_offset")
    assert seen == wanted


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


def test_a_direct_process_wait_matching_a_huge_line_still_returns_the_tail_lines(tmp_path):
    server = make(tmp_path)
    script = "print('MATCH ' + 'm' * 300000)\nfor n in range(5): print('after', n)"
    server.call("process", {"action": "start", "process_id": "h", "command": [sys.executable, "-c", script]})
    server.call("process", {"action": "wait", "process_id": "h", "wait_ms": 20000})
    value, _ = call(server, "process", {"action": "wait", "process_id": "h", "pattern": "MATCH", "wait_ms": 5000})
    assert value["reason"] == "matched" and value["matched"].startswith("MATCH mmm")
    assert value["matched"].endswith("...[line cut: 300006 chars]")
    assert value["tail"].split("\n")[-5:] == [f"after {n}" for n in range(5)]


MIXED_SCRIPT = r'''import sys
for n in range(3000):
    stream = sys.stdout if n % 3 else sys.stderr
    stream.buffer.write(('line %d "q" \u00e9 \\ %s\n' % (n, 'x' * 40)).encode('utf-8'))
    stream.flush()
'''
MIXED_WHOLE = {name: "".join(f'line {n} "q" é \\ ' + "x" * 40 + "\n" for n in range(3000) if bool(n % 3) == out)
               for name, out in (("stdout", True), ("stderr", False))}


def test_direct_process_reads_in_every_mode_page_to_the_exact_streams(tmp_path):
    server = make(tmp_path)
    server.call("process", {"action": "start", "process_id": "m", "command": [sys.executable, "-c", MIXED_SCRIPT]})
    server.call("process", {"action": "wait", "process_id": "m", "wait_ms": 20000})
    for extra in ({}, {"format": "chunks"}, {"grep": "line"}, {"max_lines": 5000}):
        got, after, pages = {"stdout": "", "stderr": ""}, 0, 0
        while True:
            value, _ = call(server, "process", {"action": "read", "process_id": "m", "after": after, **extra})
            for line in value.get("lines", []):
                got[line["stream"]] += line["text"] + "\n"
            for chunk in value.get("chunks", []):
                got[chunk["stream"]] += chunk["text"]
            if "lines" not in value and "chunks" not in value:
                got["stdout"], got["stderr"] = got["stdout"] + value["stdout"], got["stderr"] + value["stderr"]
            pages += 1
            if value["next_after"] == after:
                break
            after = value["next_after"]
        assert got == MIXED_WHOLE and pages > 3, extra


def test_a_failing_or_timed_out_direct_program_with_many_calls_fits_the_cap(tmp_path):
    server = make(tmp_path)
    failing = "for n in range(300):\n    lf.todo(action='get')\nraise ValueError('e' * 40000)"
    value, _ = call(server, "program", {"code": failing})
    assert value["ok"] is False and "ValueError" in value["error"]["message"] and value["calls_omitted"]
    slow = "import time\nwhile True:\n    lf.todo(action='get')\n    time.sleep(0.05)"
    value, _ = call(server, "program", {"code": slow, "timeout_seconds": 1})
    assert value["ok"] is False and value["error"]["kind"] == "TimeoutExceeded"


def test_process_reads_and_waits_inside_a_program_or_a_batch_come_back_whole(tmp_path):
    log = tmp_path / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    server.call("process", {"action": "start", "process_id": "p", "command": [sys.executable, "-c", OUT_SCRIPT]})
    server.call("process", {"action": "start", "process_id": "q",
                            "command": [sys.executable, "-c", "for n in range(2000): print('w' * 100)"]})
    for name in ("p", "q"):
        server.call("process", {"action": "wait", "process_id": name, "wait_ms": 20000})
    code = ("read = lf.process(action='read', process_id='p')\n"
            "wait = lf.process(action='wait', process_id='q', tail_lines=1000)\n"
            "return [len(read['stdout']), len(wait['tail'])]")
    value, _ = call(server, "program", {"code": code})
    assert value["ok"] and min(value["value"]) > CAP
    call(server, "batch", {"calls": [{"tool": "process", "arguments": {"action": "read", "process_id": "p"}},
                                     {"tool": "process", "arguments": {"action": "wait", "process_id": "q",
                                                                       "tail_lines": 1000}}]})
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    nested = [line for line in lines if line.get("nested") and line["tool"] == "process"]
    assert len(nested) == 4 and all(line["chars"] > CAP and "cut" not in line for line in nested)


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


def test_nested_calls_come_back_whole_and_only_the_batch_reply_is_cut(tmp_path):
    log = tmp_path / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    (tmp_path / "a.txt").write_bytes("".join(f"{n} {'r' * 60}\n" for n in range(3000)).encode())
    read = {"tool": "filesystem", "arguments": {"action": "read", "path": "a.txt", "line_start": 1, "line_end": 3000}}
    call(server, "batch", {"calls": [read, read]})
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    nested = [line for line in lines if line.get("nested")]
    batch = next(line for line in lines if line["tool"] == "batch")
    assert len(nested) == 2 and all(line["chars"] > 50_000 and "cut" not in line for line in nested)
    assert batch["cut"] and batch["sent"] <= CAP and batch["chars"] > 100_000


def test_a_minified_file_pages_by_bytes_to_its_exact_end(tmp_path):
    server = make(tmp_path)
    body = "".join(f'{{"k{n}":"v\\\\{n}"}},' for n in range(20000))  # one 300K line of quotes and backslashes
    (tmp_path / "min.json").write_bytes(body.encode())
    got, offset = "", 0
    while offset is not None:
        value, _ = call(server, "filesystem", {"action": "read", "path": "min.json", "full": True, "offset": offset})
        got += value["content"]
        offset = value.get("next_offset")
    assert got == body


def test_a_plain_read_of_a_file_of_exactly_read_outline_bytes_fits_and_pages(tmp_path):
    server = make(tmp_path)
    body = '"\\' * 9000
    (tmp_path / "q.txt").write_bytes(body.encode())
    assert (tmp_path / "q.txt").stat().st_size == server.cfg.read_outline_bytes
    value, _ = call(server, "filesystem", {"action": "read", "path": "q.txt"})
    got = value["content"]
    while "next_offset" in value:
        value, _ = call(server, "filesystem", {"action": "read", "path": "q.txt", "offset": value["next_offset"]})
        got += value["content"]
    assert got == body


def test_a_cap_near_the_minimum_still_fits_every_reply_and_reads_page_through(tmp_path):
    server = make(tmp_path, max_reply_chars=2000)
    lines = [f'{n}: "x" \\ C:\\dir' for n in range(1, 401)]
    (tmp_path / "a.txt").write_bytes(("\n".join(lines) + "\n").encode())
    server.call("todo", {"action": "add", "title": "t" * 5000})
    for name, arguments in [("filesystem", {"action": "read", "path": "a.txt", "full": True}),
                            ("search", {"query": "x", "path": ".", "max_results": 400}),
                            ("execute", {"command": [sys.executable, "-c", OUT_SCRIPT]}),
                            ("todo", {"action": "get"}),
                            ("batch", {"calls": [{"tool": "filesystem", "arguments": {"action": "read", "path": "a.txt",
                                                                                     "line_start": 1, "line_end": 400}}] * 3})]:
        call(server, name, arguments)
    assert read_lines(server, tmp_path / "a.txt", 1, 400) == lines


def test_cuts_still_fit_when_nothing_can_be_saved(tmp_path):
    (tmp_path / "file").write_text("x")
    server = make(tmp_path, spill_dir=str(tmp_path / "file"))
    assert server.cap.spill_dir is None
    server.call("todo", {"action": "add", "title": "s" * 40_000})
    value, _ = call(server, "todo", {"action": "get"})
    assert value["todos"][0]["title"].endswith("characters shown; saving the whole text failed]")
    assert "whole in the file" not in value["note"] and "(saving it whole failed)" in value["note"]
    value, _ = call(server, "execute", {"command": [sys.executable, "-c", OUT_SCRIPT]})
    assert value["stdout_truncated"] and "stdout_path" not in value
    server.call("todo", {"action": "clear"})
    for n in range(3000):
        server.call("todo", {"action": "add", "title": f"t{n}"})
    value, text = call(server, "todo", {"action": "get"})
    assert value["result_path"] is None and "is in result_path" not in text
    assert "saving the whole reply failed" in value["note"] and value["todos"][-1].endswith("saving the whole reply failed]")
    from agent_runtime import fit

    def broken(text, suffix):
        raise OSError("no room")
    out, _, _ = fit.fit(["x" * 30_000], CAP, broken)
    assert out["result_path"] is None and out["note"].endswith("saving the whole reply failed.")


def test_a_part_name_too_long_to_list_leaves_no_empty_list_in_the_note():
    from agent_runtime import fit
    out, _, _ = fit.fit({"k" * 700: "x" * 30_000, "b": "y" * 30_000}, CAP, lambda text, suffix: "saved.txt")
    assert out["note"] == "Cut to fit one reply (19500 characters at most): 2 more."


def test_a_lone_search_match_over_the_room_is_cut_in_place_and_the_page_keeps_its_next_offset():
    from agent_runtime import fit
    before, after = [f"{n}\t" + "b" * 400 for n in (4, 5, 6)], [f"{n}\t" + "a" * 400 for n in (8, 9, 10)]
    for text in ("m" * 30_000, "m" * 100):
        match = {"line": 7, "text": text, "before": before, "after": after}
        page = {"match_count": 1, "results": [{"path": "p", "matches": [match]}], "next_offset": 42, "truncated": True}
        out, sent, cut = fit.fit(page, 2000, lambda text, suffix: "saved.txt")
        got = out["results"][0]["matches"][0]
        assert cut and len(sent) <= 2000 and got["line"] == 7 and out["match_count"] == 1
        assert out["next_offset"] == 42 and "results (a match's lines cut to fit)" in out["note"]
        # Its context lines go first, the farthest from the match first, then its text is cut as a long line is.
        assert got["before"] == before[len(before) - len(got["before"]):] and got["after"] == after[:len(got["after"])]
        if len(text) > 2000:
            assert got["before"] == got["after"] == [] and same_or_cut(got["text"], text) and got["text"] != text
        else:
            assert got["text"] == text and 0 < len(got["before"]) + len(got["after"]) < 6


def test_fitting_a_megabyte_read_or_a_big_multi_search_takes_well_under_a_second(tmp_path):
    server = make(tmp_path)
    body = "".join(f'{n} "q" \\ {"é" * 60}\n' for n in range(14000))
    big = {"path": "x", "content": body, "offset": 0, "bytes_returned": len(body.encode()), "size": 1, "truncated": False}
    found = {"results": [{"index": i, "label": None, "match_count": 110, "truncated": False, "results": [
        {"path": f"f{i}.txt", "matches": [{"line": n, "text": "m" * 60} for n in range(110)]}]} for i in range(10)]}
    for value in (big, found):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        started = time.perf_counter()
        _, sent = server._fit_result("filesystem", value, text)
        assert time.perf_counter() - started < 0.5 and len(sent) <= CAP
    (tmp_path / "m.txt").write_bytes(body.encode())
    started = time.perf_counter()
    call(server, "filesystem", {"action": "read", "path": "m.txt", "full": True})
    assert time.perf_counter() - started < 1


def test_a_cut_keeps_the_reply_s_own_note_and_a_lower_bound_on_the_total(tmp_path):
    from agent_runtime import fit
    saved = []

    def spill(text, suffix):
        saved.append(text)
        return str(tmp_path / f"s{len(saved)}{suffix}")
    many = {"note": "own note", "items": [{"n": n} for n in range(3000)]}
    out, sent, cut = fit.fit(many, CAP, spill)
    assert cut and len(sent) <= CAP and out["note"].endswith(" own note") and json.loads(saved[-1]) == many
    found = {"results": [{"path": "a.txt", "matches": [{"line": n, "text": "m" * 80} for n in range(500)]}],
             "match_count": 500, "truncated": True, "total_matches_at_least": 5000}
    out, sent, cut = fit.fit(found, CAP, spill)
    assert cut and len(sent) <= CAP and out["total_matches_at_least"] == 5000 and "total_matches" not in out


def test_every_tool_s_direct_reply_to_a_big_input_fits_the_cap(tmp_path):
    from test_documents import make_docx, wp
    from test_runtime import _git_repo
    fake = {"command": sys.executable, "args": ["-u", str(Path(__file__).with_name("fake_mcp_server.py"))]}
    (tmp_path / "hub.json").write_text(json.dumps({"mcpServers": {"fake": fake}}))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_repo(repo, ["".join(f'subject {n} {k} "q"' for k in range(500)) for n in range(3)])
    server = make(tmp_path, mcp_servers_file=str(tmp_path / "hub.json"), call_log=str(tmp_path / "calls.jsonl"))
    try:
        slash = "\\"
        body = "".join(f'{n}: "{slash * 10}" ' + "z" * 80 + "\n" for n in range(1200))
        for k in range(5):
            (repo / f"big{k}.txt").write_text(body)
        for name in ("AGENTS.md", "CLAUDE.md"):
            (repo / name).write_text('"rule" ' * 1100)
        for n in range(60):
            (repo / f"m{n:02}.py").write_text("".join(f"def f_{n}_{k}(a, b):\n    return a\n\n" for k in range(40)))
        docx = make_docx(repo, "".join(wp(f'para {n} "q" ' + "w" * 1500, before=n > 0) for n in range(30)))
        patch = "".join(f"--- /dev/null\n+++ b/new{n}.txt\n@@ -0,0 +1,200 @@\n" + "".join(f"+{k} {'y' * 40}\n" for k in range(200))
                        for n in range(10))
        server.call("todo", {"action": "add", "title": body})
        server.call("process", {"action": "start", "process_id": "p", "command": [sys.executable, "-c", OUT_SCRIPT]})
        server.call("process", {"action": "wait", "process_id": "p", "wait_ms": 30000})
        server.call("workspace", {"action": "set_cwd", "path": str(repo)})
        big, search = str(repo / "big0.txt"), {"query": "z", "path": str(repo), "max_results": 5000}
        calls = [
            ("workspace", {"action": "get"}),
            ("workspace", {"action": "map", "path": str(repo), "budget_tokens": 8000}),
            ("filesystem", {"action": "read", "path": big}),
            ("filesystem", {"action": "read", "path": big, "full": True}),
            ("filesystem", {"action": "read", "path": big, "line_start": 1, "line_end": 2000}),
            ("filesystem", {"action": "read", "path": big, "line_start": -2000}),
            ("filesystem", {"action": "read", "path": docx}),
            ("filesystem", {"action": "read", "path": str(repo)}),
            ("filesystem", {"action": "list", "path": str(repo), "limit": 1000}),
            ("filesystem", {"action": "write", "path": str(repo / "w.txt"), "content": body}),
            ("filesystem", {"action": "replace_text", "path": str(repo / "w.txt"), "old_text": "0: ",
                            "new_text": '"zero" ' * 60, "replace_all": True}),
            ("filesystem", {"action": "apply_patch", "patch": patch, "cwd": str(repo)}),
            ("filesystem", {"action": "checkpoints", "limit": 1000}),
            ("search", search),
            ("search", {**search, "context_lines": 5}),
            ("search", {**search, "files_only": True}),
            ("search", {**search, "count": True}),
            ("multi_search", {"searches": [search] * 4}),
            ("multi_search", {"searches": [search], "ranges": True, "range_text": True, "max_ranges": 500}),
            ("batch", {"calls": [{"tool": "filesystem", "arguments": {"action": "read", "path": big, "full": True}}] * 16}),
            ("batch", {"calls": [{"tool": "search", "arguments": search}] * 4 + [
                {"tool": "execute", "arguments": {"command": [sys.executable, "-c", OUT_SCRIPT]}}] * 4}),
            ("git", {"action": "log", "cwd": str(repo)}),
            ("git", {"action": "status", "cwd": str(repo), "include_untracked": True}),
            ("git", {"action": "diff", "cwd": str(repo), "include_untracked": True}),
            ("execute", {"command": [sys.executable, "-c", OUT_SCRIPT], "cwd": str(repo)}),
            ("process", {"action": "read", "process_id": "p"}),
            ("process", {"action": "read", "process_id": "p", "format": "chunks"}),
            ("process", {"action": "read", "process_id": "p", "max_lines": 100000}),
            ("process", {"action": "wait", "process_id": "p", "tail_lines": 1000}),
            ("process", {"action": "list"}),
            ("todo", {"action": "get"}),
            ("program", {"code": "return ['x' * 1000] * 100"}),
            ("mcp", {"action": "call", "server": "fake", "tool": "echo", "arguments": {"message": body}}),
            ("mcp", {"action": "search", "query": ""}),
        ]
        for request_id, (name, arguments) in enumerate(calls):
            call(server, name, arguments, request_id)
        logged = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        direct = [line for line in logged if not line.get("nested")][-len(calls):]
        assert all(line.get("sent", line.get("chars", 0)) <= CAP for line in direct)
        # Most tools fit their own page; batch and tools without one are cut by the final fit.
        cut = {(line["tool"], line.get("action")) for line in direct if line.get("cut")}
        assert ("batch", None) in cut and ("search", None) not in cut and ("execute", None) not in cut
    finally:
        server.cleanup()
