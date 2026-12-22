"""Quick probe: a small stdio MCP server that measures how Quick handles a local MCP tool's results.

Quick counts and cuts a local tool's result in its cloud, after the reply has left the PC, so only the agent in the
chat can see what arrived. This server returns text results of exact sizes, waits and images, and records what Quick
sent it, for the check in "Checking Quick's limits" in README.md. Add it to Quick as its own local connection while
the check runs, then remove it. Standard library only.
"""
import base64
import json
import math
import os
import re
import struct
import sys
import threading
import time
import traceback
import zlib
from datetime import datetime, timezone

VERSION = "1"
PROTOCOL = "2025-06-18"  # the version LocalForge answers (agent_runtime/server.py); a test keeps them equal
# A wait whose request carried a progressToken sends notifications/progress this often, in seconds.
PROGRESS_SECONDS = 10
# info lists the newest calls, at most this many, and fewer when they would take it past INFO_CHARS.
KEEP_CALLS = 40
INFO_CHARS = 19_000
# Calls remembered for info and for cancels.
REMEMBER_CALLS = 200
# When stdin ends, the calls already sent get this many seconds to reply before the probe exits.
EOF_GRACE_SECONDS = 10
# Quick counts a result it shows as an error as its result envelope, escaped with json's defaults:
# 58 + len(json.dumps(text)).
ERROR_ENVELOPE = 58
MAX_CHARS, MAX_WAIT_SECONDS, MIN_PNG, MAX_PNG = 2_000_000, 3600, 300, 10_000_000
ERRORS = ("no", "flag", "success_false")
# One line of each kind of reply text: 100 code points. mixed makes code points, UTF-16 units, UTF-8 bytes and the
# error count differ (an emoji is 1, 2, 4 and 12 of them).
LINES = {"text": "a" * 99 + "\n", "mixed": "a" * 80 + "\u5b57" * 10 + "\U0001F600" * 5 + '"' * 4 + "\n"}
LABEL = re.compile(r"[A-Za-z0-9_.+-]{1,40}")
TEXT_CHUNK = 12 + len(b"Comment\0")

# What Quick did when LocalForge's limits were set. When the check finds a change, change LocalForge where
# "localforge" says, and these values, in one commit.
BASELINE = {
    "measured": "2026-12-22, Quick 1.2.4760",
    "reply_cut": {"value": 20000, "means": "a text result of up to this many characters arrives whole",
                  "localforge": "max_reply_chars, default 19500 (config.py)"},
    "preview_chars": {"value": 1000,
                      "means": "a longer one arrives as a preview of this many characters and a saved copy"},
    "count": {"value": "codepoints", "means": "characters are the text's code points, not UTF-16 units or bytes",
              "localforge": "fit.py counts code points"},
    "error_count": {"value": "58 + len(json.dumps(text))",
                    "means": "a result Quick shows as an error counts as its envelope, escaped again",
                    "localforge": "ERROR_ENVELOPE and _error_chars (server.py)"},
    "error_when": {"value": ["isError", "success false"],
                   "means": "isError, or a JSON text with a top-level \"success\": false",
                   "localforge": "the error flag where server.py fits a reply"},
    "counted_alone": {"value": True, "means": "each result gets the whole cut, also several in one turn",
                      "localforge": "every direct reply gets all of max_reply_chars"},
    "call_limit_s": {"value": 300, "error": "outpost invoke error (500)",
                     "means": "Quick ends a tool call after this many seconds, with an error holding that text, and "
                              "drops a later reply",
                     "localforge": "MAX_WAIT_MS 270000 and CALL_SECONDS 280 (processes.py), MAX_CALL_SECONDS 280 "
                                   "(hub.py), program_max_timeout_seconds 280 (config.py), the 300 s in tool "
                                   "descriptions and docs"},
    "progress_token": {"value": False, "means": "Quick sends no progressToken, so progress can't keep a call alive",
                       "localforge": "progress notifications go only to a request with a token (server.py)"},
    "cancel_at_limit": {"value": False,
                        "means": "Quick sends no notifications/cancelled when it gives up, so the call runs on",
                        "localforge": "docs say a call Quick gave up on keeps running"},
    "image_ok_bytes": {"value": 1640000, "means": "the largest PNG seen to arrive, in bytes"},
    "image_fail_bytes": {"value": 1950000,
                         "error": "Tool completed, but its output could not be transferred. Check its state before "
                                  "retrying.",
                         "means": "the smallest PNG seen to fail, in bytes",
                         "localforge": "IMAGE_MAX_BYTES 1500000 (capabilities.py), the 1.5 MB in docs"},
}

_LABEL_SCHEMA = {"type": "string", "description": "This call's name in the result and in info: 1 to 40 letters, "
                                                  "digits, '.', '_', '+' or '-'."}
TOOLS = [
    {"name": "info",
     "description": "What Quick sent and what to expect. client: the name, version, protocol and capabilities Quick "
                    "connected with. baseline: what Quick did when LocalForge's limits were set, each with the "
                    "LocalForge setting that depends on it. calls: the newest calls with their arguments, whether "
                    "the request carried a progressToken, when Quick cancelled it, when the probe replied, how many "
                    "seconds it ran and the reply's sizes. other_notifications: notifications received, by method.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "reply",
     "description": "Return a text result of exactly `chars` characters as Quick counts it: the text's code points, "
                    "or, with error, 58 + len(json.dumps(text)), the way Quick counts a result it shows as an error. "
                    "The text starts with a PROBE-BEGIN line (its label, and the text counted every way: "
                    "codepoints, utf16, utf8, error_count) and ends with a PROBE-END line: a result that ends with "
                    "its PROBE-END line arrived whole, and Quick's preview of a cut one starts with the BEGIN line. "
                    "With error success_false the text is a JSON object whose probe field holds the BEGIN line and "
                    "whose last field, end, holds the END line.",
     "inputSchema": {"type": "object", "properties": {
         "chars": {"type": "integer", "description": "Characters Quick should count for the result: at least what "
                                                     "its BEGIN and END lines take (about 300; the error says), at "
                                                     "most 2000000."},
         "kind": {"type": "string", "enum": list(LINES),
                  "description": "text (default): lines of ASCII letters. mixed: lines with CJK characters, emoji "
                                 "and quotes too, so code points, UTF-16 units, UTF-8 bytes and the error count "
                                 "all differ."},
         "error": {"type": "string", "enum": list(ERRORS),
                   "description": "no (default): a plain result. flag: isError true. success_false: the text is a "
                                  "JSON object with a top-level \"success\": false, and no isError."},
         "label": _LABEL_SCHEMA}, "required": ["chars"]}},
    {"name": "wait",
     "description": "Reply after `seconds` seconds with a PROBE-WAITED line. A request that carries a progressToken "
                    "gets notifications/progress every 10 s meanwhile; a notifications/cancelled ends the wait with "
                    "no reply. info shows both.",
     "inputSchema": {"type": "object", "properties": {
         "seconds": {"type": "number", "description": "Seconds to wait, 0 to 3600."}, "label": _LABEL_SCHEMA},
         "required": ["seconds"]}},
    {"name": "image",
     "description": "Return a PNG of exactly `bytes` bytes as an MCP image block, after a PROBE-IMAGE line with its "
                    "sizes. Its pixels are random and stored uncompressed, so nothing on the way can shrink it.",
     "inputSchema": {"type": "object", "properties": {
         "bytes": {"type": "integer", "description": "Size of the PNG in bytes, 300 to 10000000."},
         "label": _LABEL_SCHEMA}, "required": ["bytes"]}},
]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _text_result(text):
    return {"content": [{"type": "text", "text": text}]}


def counts(text):
    """The text counted every way Quick might count it."""
    return {"codepoints": len(text), "utf16": len(text.encode("utf-16-le")) // 2, "utf8": len(text.encode("utf-8")),
            "error_count": ERROR_ENVELOPE + len(json.dumps(text))}


def quick_count(text, error):
    """Characters Quick counts for a result with this text, by the baseline."""
    return len(text) if error == "no" else ERROR_ENVELOPE + len(json.dumps(text))


def _cost(char, error):
    """What one character of the body adds to quick_count."""
    if error == "no":
        return 1
    if error == "success_false":
        char = json.dumps(char, ensure_ascii=False)[1:-1]  # as the text's JSON holds it
    return len(json.dumps(char)) - 2


def _compose(begin, body, end, error):
    if error == "success_false":
        return _json({"success": False, "probe": begin, "pad": body, "end": end})
    return f"{begin}\n{body}\n{end}"


def make_text(chars, kind="text", error="no", label=""):
    """A reply text quick_count counts as exactly chars, framed by its BEGIN and END lines."""
    label = label or f"{kind}-{error}-{chars}"
    # Fixed-width numbers: filling them in changes no count, as every digit counts 1 in each.
    begin = (f"PROBE-BEGIN {label} asked={{:07d}} mode={error} kind={kind} codepoints={{:07d}} utf16={{:07d}} "
             "utf8={:07d} error_count={:07d}")
    end, zero = f"PROBE-END {label}", begin.format(0, 0, 0, 0, 0)
    need = chars - quick_count(_compose(zero, "", end, error), error)
    if need < 0:
        raise ValueError(f"chars must be at least {chars - need} with this label")
    line = LINES[kind]
    cost = sum(_cost(c, error) for c in line)
    body = [line * (need // cost)]
    need %= cost
    for c in line:  # the start of one more line, while it fits
        if _cost(c, error) > need:
            break
        body.append(c)
        need -= _cost(c, error)
    body = "".join(body) + "a" * need  # "a" counts 1 every way
    seen = counts(_compose(zero, body, end, error))
    return _compose(begin.format(chars, seen["codepoints"], seen["utf16"], seen["utf8"], seen["error_count"]),
                    body, end, error)


def _png(width, height, comment, noise):
    row = 3 * width
    pixels = os.urandom(row * height) if noise else bytes(row * height)
    raw = b"".join(b"\0" + pixels[at:at + row] for at in range(0, row * height, row))
    chunks = [(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))]
    if comment is not None:
        chunks.append((b"tEXt", b"Comment\0" + comment))
    chunks += [(b"IDAT", zlib.compress(raw, 0)), (b"IEND", b"")]
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data)) for kind, data in chunks)


def make_png(size):
    """(data, width, height): a valid PNG of exactly size bytes. Its pixels are random and stored uncompressed
    (deflate level 0, whose length depends only on the input's), and a tEXt chunk makes up the last bytes."""
    width = max(1, math.isqrt(size // 3))
    row = 1 + 3 * width
    height = max(1, size // row)
    while height >= 1:
        pad = size - len(_png(width, height, None, False))
        if pad == 0 or pad >= TEXT_CHUNK:
            return _png(width, height, b"p" * (pad - TEXT_CHUNK) if pad else None, True), width, height
        height -= 1 if pad > 0 else (-pad // row) + 1
    raise ValueError(f"bytes must be at least {MIN_PNG}")


def _integer(arguments, name, low, high):
    value, problem = arguments.get(name), f"{name} must be a whole number from {low} to {high}"
    try:
        number = float(value)  # Quick can send a number as text
    except (TypeError, ValueError, OverflowError):
        raise ValueError(problem) from None
    if isinstance(value, bool) or not number.is_integer() or not low <= number <= high:
        raise ValueError(problem)
    return int(number)


def _number(arguments, name, low, high):
    value, problem = arguments.get(name), f"{name} must be a number from {low} to {high}"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(problem) from None
    if isinstance(value, bool) or not low <= number <= high:  # NaN fails too
        raise ValueError(problem)
    return number


def _choice(arguments, name, options, default):
    value = arguments.get(name, default)
    if value not in options:
        raise ValueError(f"{name} must be one of: {', '.join(options)}")
    return value


def _label(arguments, default):
    value = str(arguments.get("label") or default)
    if not LABEL.fullmatch(value):
        raise ValueError("label must be 1 to 40 letters, digits, '.', '_', '+' or '-'")
    return value


class Probe:
    """Answers Quick's JSON-RPC messages; send(message) writes one back."""

    def __init__(self, send):
        self._send, self._lock = send, threading.Lock()
        self._calls = {}  # json.dumps(request id): (record, cancel event), oldest first
        self._threads = []  # the calls' threads, for main to let them finish at the end of stdin
        self.client, self.initialized, self.others, self.started = None, False, {}, _now()

    def handle(self, message):
        """One message from Quick. A tools/call runs on a thread of its own, so a wait holds up nothing."""
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return  # a response or junk: the probe asks Quick nothing
        method, params = message["method"], message.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" not in message:
            with self._lock:
                self.others[method] = self.others.get(method, 0) + 1
            if method == "notifications/cancelled":
                self._cancel(params.get("requestId"))
            elif method == "notifications/initialized":
                self.initialized = True
            return
        request_id = message["id"]
        if method == "initialize":
            client = params.get("clientInfo")
            client = client if isinstance(client, dict) else {}
            asked = params.get("protocolVersion")
            self.client = {"name": client.get("name"), "version": client.get("version"), "protocol": asked,
                           "capabilities": params.get("capabilities")}
            # LocalForge's answer, whatever Quick asks, so Quick treats the probe as it treats LocalForge.
            self._answer(request_id, {"protocolVersion": PROTOCOL,
                                      "capabilities": {"tools": {}},
                                      "serverInfo": {"name": "quick-probe", "version": VERSION}})
        elif method == "ping":
            self._answer(request_id, {})
        elif method == "tools/list":
            self._answer(request_id, {"tools": TOOLS})
        elif method == "tools/call":
            self._start(request_id, params)
        else:
            self._send({"jsonrpc": "2.0", "id": request_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"}})

    def _answer(self, request_id, result):
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _start(self, request_id, params):
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        record = {"id": request_id, "tool": params.get("name"), "args": arguments, "arrived": _now(),
                  "progress_token": "progressToken" in meta, "meta": sorted(meta), "progress_sent": 0,
                  "cancelled": None, "replied": None, "ended": None, "seconds": None}
        cancel = threading.Event()
        thread = threading.Thread(target=self._run, args=(request_id, params.get("name"), arguments,
                                                          meta.get("progressToken"), record, cancel), daemon=True)
        with self._lock:
            self._calls[json.dumps(request_id)] = (record, cancel)
            while len(self._calls) > REMEMBER_CALLS:
                self._calls.pop(next(iter(self._calls)))
            self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()

    def running(self):
        """The calls' threads still running."""
        with self._lock:
            return [t for t in self._threads if t.is_alive()]

    def _cancel(self, request_id):
        with self._lock:
            entry = self._calls.get(json.dumps(request_id))
            if entry:
                entry[0]["cancelled"] = _now()
        if entry:
            entry[1].set()

    def _note(self, record, **values):
        with self._lock:
            record.update(values)

    def _run(self, request_id, name, arguments, token, record, cancel):
        started = time.monotonic()
        try:
            if not isinstance(name, str) or name not in TOOL_RUN:
                raise ValueError(f"no tool named {name!r}; the tools are {', '.join(TOOL_RUN)}")
            result = TOOL_RUN[name](self, arguments, token, record, cancel)
        except Exception as e:  # every call gets a reply: without one, Quick waits out its limit
            if not isinstance(e, ValueError):
                traceback.print_exc()  # a probe bug, not a refused request: say so on stderr
            problem = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
            self._note(record, refused=problem)
            result = {"content": [{"type": "text", "text": f"{name}: {problem}"}], "isError": True}
        if result is not None and not cancel.is_set():  # MCP: a cancelled request gets no reply
            self._answer(request_id, result)
            self._note(record, replied=_now())
        self._note(record, ended=_now(), seconds=round(time.monotonic() - started, 1))

    def _info(self, arguments, token, record, cancel):
        with self._lock:
            calls = [dict(entry[0]) for entry in self._calls.values()][-KEEP_CALLS:]
            others = dict(self.others)
        seen = {"probe": VERSION, "pid": os.getpid(), "started": self.started, "client": self.client,
                "initialized": self.initialized, "other_notifications": others, "baseline": BASELINE}
        while True:
            text = _json({**seen, "calls": calls})
            if len(text) <= INFO_CHARS or not calls:  # info itself must arrive whole
                return _text_result(text)
            calls = calls[1:]

    def _reply(self, arguments, token, record, cancel):
        chars = _integer(arguments, "chars", 1, MAX_CHARS)
        kind = _choice(arguments, "kind", tuple(LINES), "text")
        error = _choice(arguments, "error", ERRORS, "no")
        text = make_text(chars, kind, error, _label(arguments, f"{kind}-{error}-{chars}"))
        self._note(record, sizes=counts(text))
        if error == "flag":
            return {"content": [{"type": "text", "text": text}], "isError": True}
        return _text_result(text)

    def _wait(self, arguments, token, record, cancel):
        seconds = _number(arguments, "seconds", 0, MAX_WAIT_SECONDS)
        label, started, sent = _label(arguments, f"wait-{seconds:g}"), time.monotonic(), 0
        while (elapsed := time.monotonic() - started) < seconds:
            if cancel.is_set():
                return None
            if token is not None and elapsed >= (sent + 1) * PROGRESS_SECONDS:
                sent += 1
                self._send({"jsonrpc": "2.0", "method": "notifications/progress",
                            "params": {"progressToken": token, "progress": round(elapsed, 1), "total": seconds,
                                       "message": f"waited {elapsed:.0f} of {seconds:g} s"}})
                self._note(record, progress_sent=sent)
            elif cancel.wait(min(0.25, seconds - elapsed)):
                return None
        return _text_result(f"PROBE-WAITED {label} {seconds:g} s, progress notifications sent: {sent}")

    def _image(self, arguments, token, record, cancel):
        size = _integer(arguments, "bytes", MIN_PNG, MAX_PNG)
        label = _label(arguments, f"image-{size}")
        data, width, height = make_png(size)
        encoded = base64.b64encode(data).decode("ascii")
        self._note(record, sizes={"png_bytes": len(data), "base64_chars": len(encoded)})
        return {"content": [{"type": "text", "text": f"PROBE-IMAGE {label} png_bytes={len(data)} "
                                                     f"base64_chars={len(encoded)} width={width} height={height}"},
                            {"type": "image", "data": encoded, "mimeType": "image/png"}]}


TOOL_RUN = {"info": Probe._info, "reply": Probe._reply, "wait": Probe._wait, "image": Probe._image}


def main():
    lock, out = threading.Lock(), sys.stdout.buffer

    def send(message):
        # A lone surrogate, which JSON can carry in a request and a reply can echo, has no UTF-8: "?" stands in for it.
        data = _json(message).encode("utf-8", "replace") + b"\n"
        with lock:
            out.write(data)
            out.flush()

    probe = Probe(send)
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        probe.handle(message)
    deadline = time.monotonic() + EOF_GRACE_SECONDS
    for thread in probe.running():  # stdin ended: let the calls already sent reply, for a while
        thread.join(max(0.0, deadline - time.monotonic()))


if __name__ == "__main__":
    main()
