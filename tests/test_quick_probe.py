"""scripts/quick_probe.py: the MCP server the Quick limits check talks to."""
import base64
import importlib.util
import json
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "scripts" / "quick_probe.py"
_spec = importlib.util.spec_from_file_location("quick_probe", PATH)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def counted_by_quick(result):
    """What Quick counts for a result, as measured in December 2026: its text's code points, or, for a result it
    shows as an error (isError, or a JSON text with a top-level success false), 58 + len(json.dumps(text))."""
    text = result["content"][0]["text"]
    try:
        failed = json.loads(text).get("success") is False
    except (ValueError, AttributeError):
        failed = False
    return 58 + len(json.dumps(text)) if result.get("isError") or failed else len(text)


class Quick:
    """Talks to a Probe in-process, as Quick does over stdio: every message goes through JSON."""

    def __init__(self):
        self.sent, self.cond, self.ids = [], threading.Condition(), 0
        self.probe = probe.Probe(self._receive)

    def _receive(self, message):
        with self.cond:
            self.sent.append(json.loads(json.dumps(message)))
            self.cond.notify_all()

    def send(self, method, params=None, notify=False):
        message = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        if not notify:
            self.ids += 1
            message["id"] = self.ids
        self.probe.handle(json.loads(json.dumps(message)))
        return message.get("id")

    def answer(self, request_id, seconds=10):
        with self.cond:
            assert self.cond.wait_for(lambda: any(m.get("id") == request_id for m in self.sent), seconds), request_id
            return next(m for m in self.sent if m.get("id") == request_id)

    def call(self, name, arguments=None, meta=None):
        params = {"name": name, "arguments": arguments or {}, **({"_meta": meta} if meta else {})}
        return self.answer(self.send("tools/call", params))["result"]

    def info(self):
        return json.loads(self.call("info")["content"][0]["text"])


@pytest.mark.parametrize("chars", [400, 19_999, 20_000, 20_001, 54_321])
@pytest.mark.parametrize("error", ["no", "flag", "success_false"])
@pytest.mark.parametrize("kind", ["text", "mixed"])
def test_a_reply_has_the_size_asked_as_quick_counts_it(kind, error, chars):
    result = Quick().call("reply", {"chars": chars, "kind": kind, "error": error})
    assert counted_by_quick(result) == chars
    assert result.get("isError", False) is (error == "flag")


@pytest.mark.parametrize("error", ["no", "flag", "success_false"])
def test_a_reply_starts_and_ends_with_its_label(error):
    text = Quick().call("reply", {"chars": 3000, "error": error, "label": "edge.1"})["content"][0]["text"]
    if error == "success_false":
        value = json.loads(text)
        begin, end = value["probe"], value["end"]
        assert text.endswith('"end":"PROBE-END edge.1"}')
    else:
        begin, end = text.split("\n")[0], text.split("\n")[-1]
    assert begin.startswith("PROBE-BEGIN edge.1 ") and end == "PROBE-END edge.1"


@pytest.mark.parametrize("error", ["no", "flag", "success_false"])
def test_the_begin_line_counts_the_whole_text_every_way(error):
    text = Quick().call("reply", {"chars": 20_001, "kind": "mixed", "error": error})["content"][0]["text"]
    begin = json.loads(text)["probe"] if error == "success_false" else text.split("\n")[0]
    seen = {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", begin)}
    assert seen == {"asked": 20_001, "codepoints": len(text), "utf16": len(text.encode("utf-16-le")) // 2,
                    "utf8": len(text.encode("utf-8")), "error_count": 58 + len(json.dumps(text))}
    # Mixed text tells the counts apart: an emoji is 1 code point, 2 UTF-16 units, 4 bytes and 12 escaped.
    assert seen["codepoints"] < seen["utf16"] < seen["utf8"] < seen["error_count"]


@pytest.mark.parametrize("error", ["flag", "success_false"])
def test_an_error_reply_holds_far_fewer_code_points_than_quick_counts(error):
    # So a Quick that counted errors by code points would show it: this reply would then arrive whole.
    text = Quick().call("reply", {"chars": 20_001, "kind": "mixed", "error": error})["content"][0]["text"]
    assert len(text) < 12_000


@pytest.mark.parametrize("tool, arguments, words", [
    ("reply", {"chars": 10}, "at least"), ("reply", {"chars": 3000, "kind": "emoji"}, "kind"),
    ("reply", {"chars": 3000, "error": "maybe"}, "error"), ("reply", {"chars": 3000, "label": "two words"}, "label"),
    ("reply", {"chars": "many"}, "chars"), ("reply", {}, "chars"), ("reply", {"chars": 2.5}, "chars"),
    ("reply", {"chars": True}, "chars"), ("reply", {"chars": 10 ** 400}, "chars"), ("wait", {"seconds": -1}, "seconds"),
    ("wait", {"seconds": "soon"}, "seconds"), ("wait", {"seconds": 10 ** 400}, "seconds"),
    ("image", {"bytes": 10}, "bytes"), ("image", {}, "bytes")])
def test_a_bad_request_is_refused_with_a_reason(tool, arguments, words):
    result = Quick().call(tool, arguments)
    assert result["isError"] and words in result["content"][0]["text"]


def test_a_number_sent_as_text_still_counts():
    # Quick can send a schema's number as text.
    assert counted_by_quick(Quick().call("reply", {"chars": "2500"})) == 2500


@pytest.mark.parametrize("error", ["no", "flag", "success_false"])
def test_the_smallest_reply_with_the_longest_label_is_exact(error):
    label = "L" * 40
    refused = Quick().call("reply", {"chars": 1, "error": error, "label": label})
    found = re.search(r"at least (\d+)", refused["content"][0]["text"])
    assert found, refused
    least = int(found.group(1))
    assert counted_by_quick(Quick().call("reply", {"chars": least, "error": error, "label": label})) == least
    assert Quick().call("reply", {"chars": least - 1, "error": error, "label": label})["isError"]


@pytest.mark.parametrize("kind, error", [("text", "no"), ("mixed", "no"), ("mixed", "flag")])
def test_the_largest_reply_is_exact(kind, error):
    assert counted_by_quick(Quick().call("reply", {"chars": 2_000_000, "kind": kind, "error": error})) == 2_000_000


def test_every_failure_still_gets_a_reply(monkeypatch, capsys):
    # A call left without a reply would hold Quick until its time limit.
    def broken(*args):
        raise RuntimeError("boom")
    monkeypatch.setattr(probe, "make_text", broken)
    quick = Quick()
    failed = quick.call("reply", {"chars": 3000})
    assert failed["isError"] and "RuntimeError: boom" in failed["content"][0]["text"]
    # A probe bug shows on stderr too; a refused request doesn't.
    assert "RuntimeError: boom" in capsys.readouterr().err
    quick.call("reply", {"chars": "many"})
    assert capsys.readouterr().err == ""
    odd = quick.call(["reply"])
    assert odd["isError"] and "no tool named" in odd["content"][0]["text"]


def png_chunks(data):
    """A PNG's chunks as (kind, body), each checked against its CRC."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, at = [], 8
    while at < len(data):
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        body = data[at + 8:at + 8 + length]
        assert struct.unpack(">I", data[at + 8 + length:at + 12 + length])[0] == zlib.crc32(kind + body)
        chunks.append((kind, body))
        at += 12 + length
    assert chunks[0][0] == b"IHDR" and chunks[-1][0] == b"IEND"
    return chunks


@pytest.mark.parametrize("size", [300, 4_096, 1_500_000, 1_950_000])
def test_an_image_is_a_valid_incompressible_png_of_the_exact_size(size):
    line, block = Quick().call("image", {"bytes": size, "label": "img"})["content"]
    data = base64.b64decode(block["data"])
    assert block["type"] == "image" and block["mimeType"] == "image/png" and len(data) == size
    chunks = png_chunks(data)
    width, height = struct.unpack(">II", chunks[0][1][:8])
    rows = zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"))
    assert len(rows) == height * (1 + 3 * width)
    # Random pixels: a relay that compresses can't carry it in fewer bytes.
    assert len(zlib.compress(rows, 6)) > 0.95 * len(rows)
    assert line["text"].startswith("PROBE-IMAGE img ") and f"png_bytes={size} " in line["text"]
    assert f"base64_chars={len(block['data'])} " in line["text"]


def test_every_small_image_size_comes_out_exact():
    # Sizes step through every way the padding can land: none, too little for a chunk, a short or long one.
    for size in range(300, 5000, 7):
        data, width, height = probe.make_png(size)
        assert len(data) == size, size
        assert struct.unpack(">II", png_chunks(data)[0][1][:8]) == (width, height)


def test_a_wait_reports_progress_only_to_a_request_with_a_token(monkeypatch):
    monkeypatch.setattr(probe, "PROGRESS_SECONDS", 0.2)
    quick = Quick()
    waited = quick.call("wait", {"seconds": 0.7, "label": "w"}, meta={"progressToken": "t1"})
    assert waited["content"][0]["text"].startswith("PROBE-WAITED w ")
    quick.call("wait", {"seconds": 0.5})
    progress = [m["params"] for m in quick.sent if m.get("method") == "notifications/progress"]
    assert progress and all(p["progressToken"] == "t1" for p in progress)
    waits = [c for c in quick.info()["calls"] if c["tool"] == "wait"]
    assert [(c["progress_token"], c["progress_sent"]) for c in waits] == [(True, len(progress)), (False, 0)]
    assert all(c["replied"] and c["seconds"] >= 0.5 for c in waits)


def test_a_cancelled_wait_gets_no_reply_and_info_shows_the_cancel():
    quick = Quick()
    request = quick.send("tools/call", {"name": "wait", "arguments": {"seconds": 30, "label": "c"}})
    quick.send("notifications/cancelled", {"requestId": request, "reason": "test"}, notify=True)
    deadline = time.monotonic() + 5
    while True:
        record = next(c for c in quick.info()["calls"] if c["id"] == request)
        if record["ended"] or time.monotonic() > deadline:
            break
        time.sleep(0.05)
    assert record["cancelled"] and record["ended"] and record["replied"] is None and record["seconds"] < 5
    assert not any(m.get("id") == request for m in quick.sent)
    assert quick.info()["other_notifications"] == {"notifications/cancelled": 1}


def test_info_shows_the_client_quick_connected_with_and_the_baseline():
    from agent_runtime.server import PROTOCOL as LOCALFORGE_PROTOCOL
    quick = Quick()
    answer = quick.answer(quick.send("initialize", {"protocolVersion": "2099-01-01", "capabilities": {"roots": {}},
                                                    "clientInfo": {"name": "aws-quick-desktop", "version": "9.9"}}))
    # LocalForge's version, whatever Quick asks: Quick then treats the probe as it treats LocalForge.
    assert answer["result"]["protocolVersion"] == LOCALFORGE_PROTOCOL and "tools" in answer["result"]["capabilities"]
    quick.send("notifications/initialized", notify=True)
    seen = quick.info()
    assert seen["client"] == {"name": "aws-quick-desktop", "version": "9.9", "protocol": "2099-01-01",
                              "capabilities": {"roots": {}}}
    assert seen["initialized"] and seen["baseline"]["reply_cut"]["value"] == 20_000


def test_info_stays_under_quicks_cut_however_many_calls_it_saw(monkeypatch):
    monkeypatch.setattr(probe, "INFO_CHARS", 6000)
    quick = Quick()
    for _ in range(probe.KEEP_CALLS):
        quick.call("reply", {"chars": 2000, "kind": "mixed"})
    text = quick.call("info")["content"][0]["text"]
    calls = json.loads(text)["calls"]
    assert len(text) <= 6000 and 0 < len(calls) < probe.KEEP_CALLS
    # The ones kept are the newest, up to the info call itself.
    ids = [c["id"] for c in calls]
    assert ids == list(range(quick.ids - len(ids) + 1, quick.ids + 1))


def test_other_requests_get_their_mcp_answers():
    quick = Quick()
    assert quick.answer(quick.send("ping"))["result"] == {}
    assert quick.answer(quick.send("resources/list"))["error"]["code"] == -32601
    tools = quick.answer(quick.send("tools/list"))["result"]["tools"]
    assert {tool["name"] for tool in tools} == {"info", "reply", "wait", "image"}
    unknown = quick.call("nope")
    assert unknown["isError"] and "nope" in unknown["content"][0]["text"]


def test_the_server_speaks_newline_delimited_json_over_stdio():
    proc = subprocess.Popen([sys.executable, "-u", str(PATH)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()
    try:
        for message in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "reply", "arguments": {"chars": 5000, "kind": "mixed"}}}):
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            proc.stdin.flush()
        replies = {}
        while len(replies) < 2:
            message = json.loads(lines.get(timeout=20))
            replies[message["id"]] = message
        assert replies[1]["result"]["serverInfo"]["name"] == "quick-probe"
        assert len(replies[2]["result"]["content"][0]["text"]) == 5000
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def run_probe(requests, grace=None):
    """Send requests to a real probe process, close its stdin, and return (replies by id, exit code, seconds)."""
    command = [sys.executable, "-u", str(PATH)]
    if grace is not None:  # the same server with another EOF_GRACE_SECONDS
        command = [sys.executable, "-u", "-c", "import importlib.util, sys; spec = importlib.util.spec_from_file_location("
                   "'qp', sys.argv[1]); qp = importlib.util.module_from_spec(spec); spec.loader.exec_module(qp); "
                   "qp.EOF_GRACE_SECONDS = float(sys.argv[2]); qp.main()", str(PATH), str(grace)]
    started = time.monotonic()
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        out, _ = proc.communicate("".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"), timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    return {m["id"]: m for m in map(json.loads, out.splitlines())}, proc.returncode, time.monotonic() - started


def test_calls_sent_before_stdin_ends_still_get_their_replies():
    replies, code, _ = run_probe([
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "reply", "arguments": {"chars": 3000}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "image", "arguments": {"bytes": 3_000_000}}}])
    assert sorted(replies) == [1, 2] and code == 0
    assert len(base64.b64decode(replies[2]["result"]["content"][1]["data"])) == 3_000_000


def test_the_end_of_stdin_waits_for_calls_only_a_while():
    # The short call still gets its reply after stdin ends; the long one is given up after the grace.
    replies, code, seconds = run_probe([
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "wait", "arguments": {"seconds": 30}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "wait", "arguments": {"seconds": 0.3}}}],
        grace=1)
    assert sorted(replies) == [2] and code == 0 and seconds < 10


def test_a_lone_surrogate_in_a_request_still_gets_its_reply():
    # JSON can carry one (\ud800), and replies echo what a request named: they must still reach Quick, info too.
    replies, code, _ = run_probe([
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "\ud800", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "info", "arguments": {"note": "\ud800"}}}])
    assert sorted(replies) == [1, 2] and code == 0
    assert replies[1]["result"]["isError"] and json.loads(replies[2]["result"]["content"][0]["text"])["calls"]
