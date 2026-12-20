"""Outline reads: a plain read of a text file over read_outline_bytes returns its outline and first lines."""
import base64
import json
import re

import pytest
from agent_runtime import capabilities, repomap
from agent_runtime.config import Config
from agent_runtime.errors import RuntimeFault
from test_runtime import make

PY = ("class Alpha:\n    def one(self):\n        pass\n\n    def two(self, x):\n        pass\n\n\n"
      "def top(a, b=1):\n    return a\n")
PAD = "# pad\n"
BYTE_MODE_KEYS = ["path", "content", "offset", "bytes_returned", "size", "truncated"]
OUTLINE_KEYS = ["path", "size", "total_lines", "outline", "content", "line_start", "line_end", "truncated",
                "next_line", "note"]
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def read(server, name, images=False, **arguments):
    return server.call("filesystem", {"action": "read", "path": name, **arguments}, images=images)


def json_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def put(tmp_path, name, text, encoding="utf-8"):
    raw = text.encode(encoding)
    (tmp_path / name).write_bytes(raw)
    return raw


def big_py(tmp_path, name="m.py"):
    return put(tmp_path, name, PY + PAD * 4000)


def log_lines(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


# --- the trigger and the reply ------------------------------------------------

def test_a_plain_read_of_a_big_file_returns_its_outline_and_first_lines(tmp_path):
    raw = big_py(tmp_path)
    result = read(make(tmp_path), "m.py")
    assert list(result) == OUTLINE_KEYS
    assert result["path"].endswith("m.py")
    assert (result["size"], result["total_lines"]) == (len(raw), 4010)
    assert result["outline"] == "1│class Alpha:\n2│    def one(self):\n5│    def two(self, x):\n9│def top(a, b=…):"
    lines = result["content"].split("\n")
    assert lines[0] == "1\tclass Alpha:" and lines[8] == "9\tdef top(a, b=1):"
    # With an outline the head is short: 200 lines is the cap here, not the characters.
    assert len(lines) == 200
    assert (result["line_start"], result["line_end"], result["truncated"], result["next_line"]) == (1, 200, True, 201)
    note = result["note"]
    assert str(len(raw)) in note and "4010" in note and "18000" in note
    assert "line_start" in note and "next_line" in note and "full" in note


def test_a_file_at_or_under_the_threshold_is_read_as_before(tmp_path):
    server = make(tmp_path)
    put(tmp_path, "s.py", PY)
    small = read(server, "s.py")
    assert list(small) == BYTE_MODE_KEYS and small["content"] == PY and small["truncated"] is False
    put(tmp_path, "edge.txt", "x\n" * 9000)
    assert list(read(server, "edge.txt")) == BYTE_MODE_KEYS
    put(tmp_path, "edge.txt", "x\n" * 9000 + "y")
    assert "total_lines" in read(server, "edge.txt")


# --- outline content -------------------------------------------------------------

def test_a_csharp_outline_comes_from_the_line_patterns(tmp_path):
    put(tmp_path, "a.cs", "namespace N\n{\n    public class Foo\n    {\n        public int Bar(string x)\n"
                          "        {\n            return 1;\n        }\n    }\n}\n" + "// pad\n" * 3000)
    assert read(make(tmp_path), "a.cs")["outline"] == "3│public class Foo\n5│    public int Bar(string x)"


def test_a_typescript_outline_comes_from_the_line_patterns(tmp_path):
    put(tmp_path, "a.ts", "export class Foo {\n  bar(x: number): string {\n    return \"\";\n  }\n}\n"
                          "export function top(a: string) {\n}\n" + "// pad\n" * 3000)
    assert read(make(tmp_path), "a.ts")["outline"] == (
        "1│export class Foo {\n2│    bar(x: number): string {\n6│export function top(a: string) {")


def test_a_markdown_outline_lists_headings_outside_fenced_blocks(tmp_path):
    put(tmp_path, "a.md", "# Title\n\n```\n# not a heading\n```\n\n## Section\ntext\n### Sub\n~~~\n## also not\n~~~\n"
                          + "pad\n" * 5000)
    assert read(make(tmp_path), "a.md")["outline"] == "1│# Title\n7│    ## Section\n9│        ### Sub"


def test_markdown_fences_close_only_on_the_same_character_and_enough_of_it(tmp_path):
    pad = "pad\n" * 5000
    put(tmp_path, "a.md", "# Title\n````\n# in a\n```\n# in b\n```python\n# in c\n````\n## After\n" + pad)
    put(tmp_path, "b.md", "# Top\n```\n# x\n~~~\n# y\n```\n## After\n" + pad)
    put(tmp_path, "c.md", "# Top\n``` a`b\n# still a heading\n" + pad)
    server = make(tmp_path)
    assert read(server, "a.md")["outline"] == "1│# Title\n9│    ## After"
    assert read(server, "b.md")["outline"] == "1│# Top\n7│    ## After"
    assert read(server, "c.md")["outline"] == "1│# Top\n3│# still a heading"


def test_markdown_front_matter_is_not_scanned_for_headings(tmp_path):
    pad = "pad\n" * 5000
    put(tmp_path, "a.md", "---\n# comment\ntitle: x\n---\n# Real\n" + pad)
    put(tmp_path, "b.md", "---\n# comment\n...\n# Real\n" + pad)
    server = make(tmp_path)
    assert read(server, "a.md")["outline"] == "5│# Real"
    assert read(server, "b.md")["outline"] == "4│# Real"


def test_minified_is_judged_per_character_so_wide_encodings_get_an_outline(tmp_path):
    assert repomap.is_minified(10_001, 0) and not repomap.is_minified(10_000, 0)
    assert not repomap.is_minified(20_000, 39) and repomap.is_minified(20_001, 39)
    text = "".join(f"def f{i}(a, b): return 1  # " + "x" * 110 + "\n" for i in range(90))
    raw = put(tmp_path, "w.py", text, "utf-32")
    # By bytes this file counts as minified, by characters it does not.
    assert len(raw) > repomap.MINIFIED_LINE * (raw.count(b"\n") + 1) and len(text) < repomap.MINIFIED_LINE * 91
    assert read(make(tmp_path), "w.py", encoding="utf-32")["outline"].startswith("1│def f0(a, b):")
    put(tmp_path, "min.js", "function a(){" + "var b=1;" * 8000 + "}\n")
    assert "outline" not in read(make(tmp_path), "min.js")


@pytest.mark.parametrize("name", ["a.json", "a.log", "a.txt"])
def test_other_file_types_have_no_outline_and_a_bigger_head(tmp_path, name):
    put(tmp_path, name, "".join(f'{{"key": {i}, "value": "{"v" * 60}"}}\n' for i in range(1000)))
    result = read(make(tmp_path), name)
    assert "outline" not in result and list(result) == [k for k in OUTLINE_KEYS if k != "outline"]
    assert 3000 < len(result["content"]) <= 6000
    assert len(result["content"].split("\n")) < 200


def test_no_outline_for_a_failed_parse_a_minified_file_or_one_over_the_repo_map_cap(tmp_path):
    put(tmp_path, "bad.py", "def (:\n" + PAD * 4000)
    put(tmp_path, "min.js", "function a(){" + "var b=1;" * 8000 + "}\n")
    big_py(tmp_path)
    for server, name in ((make(tmp_path), "bad.py"), (make(tmp_path), "min.js"),
                         (make(tmp_path, repo_map_max_file_bytes=20_000), "m.py")):
        result = read(server, name)
        assert "outline" not in result and "total_lines" in result, name


def test_a_long_outline_is_cut_with_a_line_saying_how_many_are_left(tmp_path):
    put(tmp_path, "g.py", "".join(f"def function_number_{i}(a, b):\n    return a\n" for i in range(5000)))
    result = read(make(tmp_path), "g.py")
    rows = result["outline"].split("\n")
    assert 5500 <= len(result["outline"]) <= 6100
    left = re.fullmatch(r"… \+(\d+) more: lsp symbols, search or a line range shows the rest", rows[-1])
    assert left and len(rows) - 1 + int(left.group(1)) == 5000
    assert rows[0] == "1│def function_number_0(a, b):" and result["total_lines"] == 10000
    assert json_size(result) < 12_000


# --- what the reply says it left out -----------------------------------------------

def test_truncated_also_counts_a_cut_line_and_next_line_needs_lines_left(tmp_path):
    put(tmp_path, "one.txt", "x" * 20_011)
    one = read(make(tmp_path), "one.txt")
    assert (one["total_lines"], one["truncated"]) == (1, True) and "next_line" not in one
    assert "A line was cut" in one["note"] and "needs full: true" in one["note"]
    put(tmp_path, "two.txt", ("y" * 3000 + "\n") * 2)
    two = read(make(tmp_path, read_outline_bytes=1000), "two.txt")
    assert two["truncated"] is True
    # A file whose head shows every line, none cut, is not truncated.
    put(tmp_path, "small.txt", "line of text\n" * 100)
    small = read(make(tmp_path, read_outline_bytes=1000), "small.txt")
    assert (small["total_lines"], small["truncated"]) == (100, False) and "next_line" not in small
    put(tmp_path, "twenty.txt", ("x" * 74 + "\n") * 20)
    twenty = read(make(tmp_path, read_outline_bytes=1000), "twenty.txt")
    assert (twenty["total_lines"], twenty["truncated"]) == (20, False) and "next_line" not in twenty


def test_a_line_the_read_budget_cuts_counts_too(tmp_path):
    # At the smallest max_read_chars the head's only line is cut by the budget (LINE_CUT), not by the
    # 2000-character line cap, and the reply is still whole JSON.
    put(tmp_path, "one.txt", "x" * 20_011)
    one = read(make(tmp_path, max_read_chars=64), "one.txt")
    assert one["content"].endswith(capabilities.LINE_CUT) and 0 < len(one["content"]) <= 64
    assert (one["total_lines"], one["truncated"]) == (1, True) and "next_line" not in one
    assert json.loads(json.dumps(one)) == one


def test_a_file_too_long_to_count_has_no_total_and_says_how_to_read_its_end(tmp_path, monkeypatch):
    monkeypatch.setattr(capabilities, "OUTLINE_COUNT_CHARS", 10_000)
    put(tmp_path, "big.log", "a log line of some length\n" * 3000)
    result = read(make(tmp_path), "big.log")
    assert result["total_lines"] is None and result["truncated"] is True and result["next_line"] > 1
    assert "None" not in result["note"] and "too big to count" in result["note"] and "line_start" in result["note"]
    assert "-K" in result["note"]


def test_the_head_honours_max_read_chars_with_and_without_an_outline(tmp_path):
    big_py(tmp_path)
    put(tmp_path, "t.txt", "some text here\n" * 4000)
    server = make(tmp_path, max_read_chars=1000)
    for name in ("m.py", "t.txt"):
        result = read(server, name)
        assert 0 < len(result["content"]) <= 1000, name


# --- reads that stay as they were -------------------------------------------------

def test_full_line_ranges_offsets_and_max_bytes_read_as_before(tmp_path):
    raw = big_py(tmp_path)
    server = make(tmp_path)
    today = read(server, "m.py", max_bytes=1_000_000)
    assert list(today) == BYTE_MODE_KEYS and today["content"] == raw.decode() and today["truncated"] is False
    assert read(server, "m.py", full=True) == today
    lines = read(server, "m.py", line_start=5, line_end=6)
    assert lines["content"] == "5\t    def two(self, x):\n6\t        pass" and "outline" not in lines
    assert read(server, "m.py", line_start=5, line_end=6, full=True) == lines
    assert read(server, "m.py", offset=5)["offset"] == 5 and read(server, "m.py", offset=5)["content"] == raw[5:].decode()
    assert read(server, "m.py", offset=5, full=True)["content"] == raw[5:].decode()
    assert read(server, "m.py", max_bytes=100)["bytes_returned"] == 100
    assert list(read(server, "m.py", offset=0)) == OUTLINE_KEYS
    assert list(read(server, "m.py", full=False)) == OUTLINE_KEYS


def test_full_is_a_documented_boolean_argument(tmp_path):
    server = make(tmp_path)
    assert server.schemas["filesystem"]["properties"]["full"]["type"] == "boolean"
    assert "byte mode" in server.schemas["filesystem"]["properties"]["full"]["description"]
    assert "outline" in server.descriptions["filesystem"] and "full" in server.descriptions["filesystem"]


def test_folders_images_and_binary_files_keep_their_own_replies(tmp_path):
    server = make(tmp_path)
    (tmp_path / "d").mkdir()
    assert "entries" in read(server, "d")
    big_py(tmp_path)
    assert "outline" in read(server, "m.py")
    (tmp_path / "i.png").write_bytes(PNG + b"\0" * 30000)
    assert read(server, "i.png", images=True)["mime_type"] == "image/png"
    (tmp_path / "b.bin").write_bytes(b"\0" * 30000)
    with pytest.raises(RuntimeFault) as refused:
        read(server, "b.bin")
    assert refused.value.code == "binary_file"


def test_encodings_and_byte_order_marks_are_respected(tmp_path):
    text = PY + PAD * 4000
    for name, encoding, codec in (("u8.py", "utf-8", "utf-8-sig"), ("u16.py", "utf-16", "utf-16")):
        raw = put(tmp_path, name, text, codec)
        result = read(make(tmp_path), name, encoding=encoding)
        assert result["size"] == len(raw) and result["total_lines"] == 4010, name
        assert result["content"].startswith("1\tclass Alpha:\n2\t"), name
        assert result["outline"].startswith("1│class Alpha:\n2│"), name


@pytest.mark.parametrize("name, encoding, codec, eol", [
    ("u32.py", "utf-32", "utf-32", "\n"), ("u16le.py", "utf-16", "utf-16-le", "\n"), ("crlf.py", "utf-8", "utf-8", "\r\n")])
def test_outline_line_numbers_match_the_numbered_head(tmp_path, name, encoding, codec, eol):
    text = (PY + PAD * 4000).replace("\n", eol)
    put(tmp_path, name, text, codec)
    result = read(make(tmp_path), name, encoding=encoding)
    head = dict(line.split("\t", 1) for line in result["content"].split("\n"))
    rows = [row.split("│", 1) for row in result["outline"].split("\n")]
    assert [number for number, _ in rows] == ["1", "2", "5", "9"]
    for number, signature in rows:
        assert head[number].strip().startswith(signature.strip().split("(")[0])


# --- config ----------------------------------------------------------------------------

def test_read_outline_bytes_zero_turns_outline_reads_off(tmp_path):
    raw = big_py(tmp_path)
    result = read(make(tmp_path, read_outline_bytes=0), "m.py")
    assert list(result) == BYTE_MODE_KEYS and result["content"] == raw.decode()


def test_read_outline_bytes_is_validated(tmp_path):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path)}))
    assert Config.load(str(path)).read_outline_bytes == 18_000
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "read_outline_bytes": 0}))
    assert Config.load(str(path)).read_outline_bytes == 0
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "read_outline_bytes": -1}))
    with pytest.raises(ValueError, match="read_outline_bytes"):
        Config.load(str(path))


# --- programs and batches ---------------------------------------------------------------

def test_a_program_reads_the_whole_file_also_through_batch(tmp_path):
    raw = big_py(tmp_path)
    server = make(tmp_path)
    path = str(tmp_path / "m.py")
    code = f"""
one = lf.filesystem(action="read", path={path!r})
calls = [{{"tool": "filesystem", "arguments": {{"action": "read", "path": {path!r}}}}}] * 8
many = [r["result"] for r in lf.batch(calls=calls)["results"]]
return [sorted(one), len(one["content"])], [(sorted(r), len(r["content"])) for r in many]
"""
    one, many = server.call("program", {"code": code})["value"]
    assert one == [sorted(BYTE_MODE_KEYS), len(raw)]
    assert many == [[sorted(BYTE_MODE_KEYS), len(raw)]] * 8
    # Once the program is done, a direct read gets an outline again.
    assert "outline" in read(server, "m.py")


def test_a_batch_an_agent_calls_gets_outlines_also_in_parallel(tmp_path):
    big_py(tmp_path)
    server = make(tmp_path)
    calls = [{"tool": "filesystem", "arguments": {"action": "read", "path": "m.py"}}] * 8
    for sequential in (False, True):
        results = server.call("batch", {"calls": calls, "sequential": sequential}, images=True)["results"]
        assert [list(r["result"]) for r in results] == [OUTLINE_KEYS] * 8


# --- reply size ---------------------------------------------------------------------------

def test_a_generated_file_with_5000_functions_gets_a_small_reply(tmp_path):
    put(tmp_path, "g.py", "".join(f"def f{i}(a, b):\n    return a + {i}\n\n\n" for i in range(5000)))
    result = read(make(tmp_path), "g.py")
    assert result["total_lines"] == 20000 and json_size(result) < 12_000


def test_a_5_mb_log_gets_a_small_reply_with_the_right_line_count(tmp_path):
    text = "".join(f"2026-01-01 12:00:00 INFO request {i} handled in {i % 97} ms\n" for i in range(100_000))
    raw = put(tmp_path, "big.log", text)
    assert len(raw) > 5_000_000
    result = read(make(tmp_path), "big.log")
    assert result["total_lines"] == 100_000 and result["size"] == len(raw)
    assert "outline" not in result and json_size(result) < 12_000
    put(tmp_path, "nonl.log", text + "last line without a newline")
    assert read(make(tmp_path), "nonl.log")["total_lines"] == 100_001


def test_a_file_whose_characters_all_escape_still_gets_a_reply_under_the_limit(tmp_path):
    put(tmp_path, "q.txt", ('"' * 100 + "\n") * 400)
    put(tmp_path, "w.txt", ("\\\"\t" * 100 + "\n") * 400)
    for name in ("q.txt", "w.txt"):
        result = read(make(tmp_path), name)
        assert json_size(result) < 12_000 and result["content"].startswith("1\t")
        assert result["truncated"] is True and result["next_line"] == result["line_end"] + 1


# --- bookkeeping ----------------------------------------------------------------------------

def test_an_outline_read_counts_as_a_read_and_prefetches(tmp_path, monkeypatch):
    big_py(tmp_path)
    server = make(tmp_path)
    prefetched = []
    monkeypatch.setattr(server.cap.lsp, "prefetch", prefetched.append)
    assert "outline" in read(server, "m.py")
    assert len(prefetched) == 1 and prefetched[0].name == "m.py"
    edit = server.call("filesystem", {"action": "replace_text", "path": "m.py", "old_text": "class Alpha",
                                      "new_text": "class Beta"})
    assert "changed_since_read" not in edit


# --- the call log ----------------------------------------------------------------------------

def test_the_call_log_marks_nested_image_outline_and_full_calls(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    big_py(tmp_path)
    (tmp_path / "i.png").write_bytes(PNG)
    read_m = {"tool": "filesystem", "arguments": {"action": "read", "path": "m.py"}}
    server.call("filesystem", {"action": "read", "path": "m.py"}, images=True)
    server.call("filesystem", {"action": "read", "path": "m.py", "full": True}, images=True)
    server.call("filesystem", {"action": "read", "path": "i.png"}, images=True)
    server.call("batch", {"calls": [read_m, {"tool": "filesystem", "arguments": {"action": "read", "path": "i.png"}}],
                           "sequential": True}, images=True)
    server.call("program", {"code": "lf.filesystem(action='read', path='m.py')\nreturn 1"}, images=True)
    lines = log_lines(log)
    outline, full, image, batch_outline, batch_image, batch, program_read, program = lines
    assert list(outline) == ["at", "tool", "action", "outline", "result", "ms", "chars"]
    assert list(full) == ["at", "tool", "action", "full", "result", "ms", "chars"] and full["full"] is True
    assert list(image) == ["at", "tool", "action", "image", "result", "ms", "chars"] and image["image"] is True
    assert list(batch_outline) == ["at", "tool", "action", "nested", "outline", "result", "ms", "chars"]
    assert batch_outline["nested"] is True and batch_outline["outline"] is True
    # A batch's image is dropped from its result, so the nested call logs no image.
    assert "image" not in batch_image and batch_image["nested"] is True
    assert (batch["tool"], "nested" in batch, "outline" in batch, "image" in batch) == ("batch", False, False, False)
    assert program_read["nested"] is True and "outline" not in program_read
    assert (program["tool"], "nested" in program) == ("program", False)


def test_a_sequential_batch_line_never_picks_up_a_nested_read(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    big_py(tmp_path)
    read_m = {"tool": "filesystem", "arguments": {"action": "read", "path": "m.py"}}
    server.call("batch", {"calls": [read_m, read_m], "sequential": True})
    server.call("filesystem", {"action": "stat", "path": "m.py"})
    first, second, batch, stat = log_lines(log)
    assert first["nested"] is True and first["outline"] is True and second["outline"] is True
    assert "outline" not in batch and "nested" not in batch
    # The flag does not leak into the next direct call either.
    assert "outline" not in stat and "nested" not in stat


@pytest.mark.parametrize("value, logged", [(True, True), ("true", True), ("TRUE", True), (" true ", True),
                                           (False, False), ("false", False)])
def test_the_call_log_marks_full_by_the_rule_that_reads_it(tmp_path, value, logged):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    big_py(tmp_path)
    server.call("filesystem", {"action": "read", "path": "m.py", "full": value})
    (entry,) = log_lines(log)
    assert ("full" in entry) is logged


def test_a_programs_batch_and_its_inner_reads_log_nested(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    big_py(tmp_path)
    code = ("one = {'tool': 'filesystem', 'arguments': {'action': 'read', 'path': 'm.py'}}\n"
            "lf.batch(calls=[one, one])\nreturn 1")
    server.call("program", {"code": code})
    *inner, batch, program = log_lines(log)
    assert len(inner) == 2 and all(line["nested"] is True and "outline" not in line for line in inner)
    assert batch["tool"] == "batch" and batch["nested"] is True
    assert program["tool"] == "program" and "nested" not in program


def test_a_call_made_for_a_program_is_logged_nested(tmp_path):
    log = tmp_path.parent / (tmp_path.name + "-calls") / "calls.jsonl"
    server = make(tmp_path, call_log=str(log))
    big_py(tmp_path)
    assert "outline" not in server.call("filesystem", {"action": "read", "path": "m.py"}, from_program=True)
    (entry,) = log_lines(log)
    assert entry["nested"] is True and "outline" not in entry
