"""A scripted language server for tests: python fake_lsp_server.py scenario.json

Scenario keys (all optional):
  log: file that gets one JSON line per received message: {"method", "id", "params"},
       {"reply_to", "result", "error"} for the client's answers to our requests, {"crash": true}.
  stderr: lines written to stderr at start.
  start_delay: seconds to sleep before reading anything.
  capabilities: the initialize result's capabilities.
  pull: true sends client/registerCapability for textDocument/diagnostic (id "reg-pull") after initialized.
  after_initialized: messages sent after initialized. One with an "id" is a request to the client.
  raw: strings written to stdout as they are, after after_initialized (broken frames).
  send_on: {method: [messages]} sent when that method arrives, before its answer. In them, the strings
           "$uri" and "$version" become the received params.textDocument.uri / .version.
  responses: {method: result}; sequences: {method: [result, ...]} answered in order, the last repeats;
             an item {"$error": {code, message}} answers with that error.
  errors: {method: {"code", "message"}}.
  delays: {method: seconds} before answering (other messages go on meanwhile).
  crash_after: exit with code 3, unanswered, on receiving message number crash_after + 1.
  ignore_exit: true keeps running after exit and after stdin closes.
  pull_delay: seconds after initialized before the pull registration goes out.
  lint: diagnostics computed from the open text: each word E1, W1, I1, H1 (letter, digits) is an
        error, warning, information or hint with code that word and message "problem <word>".
        {"mode": "pull"|"push",
         "stale_pulls": N  the first N pulls after a change answer for the previous text,
         "refresh": true   send workspace/diagnostic/refresh after the last stale pull's answer,
         "stale_for": s    pulls in the first s seconds after a change answer for the previous text too,
         "late_refresh": s  send workspace/diagnostic/refresh s seconds after each change,
         "cross": true      each word X1 (X, digits) in another open text is an error on line 1 here,
         "rid_by_items": true  a pull's resultId follows its items instead of the version,
         "no_version": true  pushes carry no version,
         "quiet_changes": true  nothing is pushed for a didChange (push mode),
         "quote": true      each message ends with the text's first line in brackets, as a type it names,
         "stale_push": true  push the previous text's set (and version) after the current one,
         "empty_first": true  push [] for the new version first,
         "push_delay": s   the current set goes out s seconds after the change}
Unknown requests are answered with null.
"""
import hashlib
import json
import os
import re
import sys
import threading
import time

_lock = threading.Lock()
_LINT = re.compile(r"\b([EWIH])\d+\b")
_quote = False  # lint.quote


def lint(text):
    items = []
    first = (text or "").split("\n")[0]
    quoted = f" ({first})" if _quote else ""
    for n, line in enumerate((text or "").split("\n")):
        for m in _LINT.finditer(line):
            col = len(line[:m.start()].encode("utf-16-le")) // 2
            items.append({"range": {"start": {"line": n, "character": col},
                                    "end": {"line": n, "character": col + len(m.group(0))}},
                          "severity": "EWIH".index(m.group(1)) + 1, "code": m.group(0), "source": "fake",
                          "message": f"problem {m.group(0)}{quoted}"})
    return items


def publish(uri, version, items):
    send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
          "params": {"uri": uri, "version": version, "diagnostics": items}})


def read_message(f):
    length = None
    while True:
        line = f.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            if length is not None:
                break
            continue
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value)
    body = f.read(length)
    return json.loads(body.decode("utf-8")) if len(body) == length else None


def send(message):
    data = json.dumps(message, ensure_ascii=False).encode("utf-8")
    with _lock:
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        sys.stdout.buffer.flush()


def fill(value, doc):
    if value == "$uri":
        return doc.get("uri")
    if value == "$version":
        return doc.get("version")
    if isinstance(value, dict):
        return {k: fill(v, doc) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, doc) for v in value]
    return value


def with_jsonrpc(message):
    return {"jsonrpc": "2.0", **message}


def main():
    global _quote
    with open(sys.argv[1], encoding="utf-8") as f:
        sc = json.load(f)
    log_path = sc.get("log")

    def log(entry):
        if log_path:
            with _lock, open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")

    if len(sys.argv) > 2:  # extra arguments, such as --solution
        log({"argv": sys.argv[2:]})
    for line in sc.get("stderr", []):
        sys.stderr.write(line + "\n")
    sys.stderr.flush()
    time.sleep(sc.get("start_delay", 0))
    sequences = {k: list(v) for k, v in sc.get("sequences", {}).items()}
    linting = sc.get("lint") or {}
    _quote = bool(linting.get("quote"))
    docs = {}  # uri -> {text, version, prev_text, prev_version, stale}
    count = 0
    stdin = sys.stdin.buffer

    def tag(version):
        return None if linting.get("no_version") else version

    def cross(uri):  # as if this file imported a name another file broke
        return [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
                 "severity": 1, "code": word, "source": "fake", "message": f"problem {word} elsewhere"}
                for other, d in docs.items() if other != uri for word in re.findall(r"\bX\d+\b", d["text"] or "")]

    def changed(params):
        td = params["textDocument"]
        d = docs.get(td["uri"])
        if d is None or "text" in td:  # didOpen
            d = docs[td["uri"]] = {"text": td.get("text"), "version": td.get("version"),
                                   "prev_text": td.get("text"), "prev_version": td.get("version"), "stale": 0}
        else:
            d.update(prev_text=d["text"], prev_version=d["version"], text=params["contentChanges"][-1]["text"],
                     version=td.get("version"), stale=linting.get("stale_pulls", 0),
                     stale_until=time.monotonic() + linting.get("stale_for", 0))
            if "late_refresh" in linting:
                refresh = {"jsonrpc": "2.0", "id": f"late-{d['version']}", "method": "workspace/diagnostic/refresh"}
                timer = threading.Timer(linting["late_refresh"], send, [refresh])
                timer.daemon = True
                timer.start()
        if linting.get("mode") != "push":
            return
        if linting.get("quiet_changes") and "text" not in td:  # a didChange: nothing is published
            return
        if linting.get("empty_first"):
            publish(td["uri"], tag(d["version"]), [])
        args = (td["uri"], tag(d["version"]), lint(d["text"]))
        if linting.get("push_delay"):
            timer = threading.Timer(linting["push_delay"], publish, args)
            timer.daemon = True
            timer.start()
        else:
            publish(*args)
        if linting.get("stale_push"):  # a late push for the old version
            publish(td["uri"], tag(d["prev_version"]), lint(d["prev_text"]))
    while True:
        message = read_message(stdin)
        if message is None:
            break
        count += 1
        if "crash_after" in sc and count > sc["crash_after"]:
            log({"crash": True})
            os._exit(3)
        method = message.get("method")
        if method is None:
            log({"reply_to": message.get("id"), "result": message.get("result"), "error": message.get("error")})
            continue
        params = message.get("params")
        log({"method": method, "id": message.get("id"), "params": params})
        doc = (params.get("textDocument") or {}) if isinstance(params, dict) else {}
        for out in sc.get("send_on", {}).get(method, []):
            send(with_jsonrpc(fill(out, doc)))
        if linting and method in ("textDocument/didOpen", "textDocument/didChange"):
            changed(params)
        if linting.get("late_on_close") and method == "textDocument/didClose" and doc.get("uri") in docs:
            d = docs[doc["uri"]]  # a late set from the closed session, at its last version
            timer = threading.Timer(0.1, publish, (doc["uri"], d["version"], lint(d["text"])))
            timer.daemon = True
            timer.start()
        if method == "exit":
            if sc.get("ignore_exit"):
                continue
            os._exit(0)
        if method == "initialized":
            if sc.get("pull"):
                reg = with_jsonrpc({"id": "reg-pull", "method": "client/registerCapability", "params": {
                    "registrations": [{"id": "pull-1", "method": "textDocument/diagnostic", "registerOptions": {
                        "identifier": "fake", "interFileDependencies": True, "workspaceDiagnostics": False}}]}})
                if sc.get("pull_delay"):
                    timer = threading.Timer(sc["pull_delay"], send, [reg])
                    timer.daemon = True
                    timer.start()
                else:
                    send(reg)
            for out in sc.get("after_initialized", []):
                send(with_jsonrpc(out))
            for raw in sc.get("raw", []):
                with _lock:
                    sys.stdout.buffer.write(raw.encode("utf-8"))
                    sys.stdout.buffer.flush()
        if "id" not in message:
            continue
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        follow = []  # sent right after the reply
        if method in sc.get("errors", {}):
            reply["error"] = sc["errors"][method]
        elif method == "initialize":
            reply["result"] = {"capabilities": sc.get("capabilities", {"textDocumentSync": 1}),
                               "serverInfo": {"name": "fake-lsp"}}
        elif linting.get("pull_errors") and method == "textDocument/diagnostic":  # codes for the first pulls
            reply["error"] = {"code": linting["pull_errors"].pop(0), "message": "not now"}
        elif linting and method == "textDocument/diagnostic" and params["textDocument"]["uri"] in docs:
            d = docs[params["textDocument"]["uri"]]
            text, version = d["text"], d["version"]
            if d["stale"] > 0:
                d["stale"] -= 1
                text, version = d["prev_text"], d["prev_version"]
                if d["stale"] == 0 and linting.get("refresh"):
                    follow.append({"jsonrpc": "2.0", "id": f"refresh-{count}", "method": "workspace/diagnostic/refresh"})
            elif time.monotonic() < d.get("stale_until", 0):
                text, version = d["prev_text"], d["prev_version"]
            items = lint(text) + (cross(params["textDocument"]["uri"]) if linting.get("cross") else [])
            rid = ("i" + hashlib.sha1(json.dumps(items).encode()).hexdigest()[:8] if linting.get("rid_by_items")
                   else str(version))
            reply["result"] = ({"kind": "unchanged", "resultId": rid} if params.get("previousResultId") == rid
                               else {"kind": "full", "resultId": rid, "items": items})
        elif method in sequences:
            seq = sequences[method]
            item = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(item, dict) and "$error" in item:
                reply["error"] = item["$error"]
            else:
                reply["result"] = item
        else:
            reply["result"] = sc.get("responses", {}).get(method)
        delay = sc.get("delays", {}).get(method, 0)

        def answer(reply=reply, follow=follow):
            send(reply)
            for out in follow:
                send(out)
        if delay:
            timer = threading.Timer(delay, answer)
            timer.daemon = True
            timer.start()
        else:
            answer()
    if sc.get("ignore_exit"):
        threading.Event().wait()


if __name__ == "__main__":
    main()
