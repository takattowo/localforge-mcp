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
Unknown requests are answered with null.
"""
import json
import os
import sys
import threading
import time

_lock = threading.Lock()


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
    count = 0
    stdin = sys.stdin.buffer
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
        if method == "exit":
            if sc.get("ignore_exit"):
                continue
            os._exit(0)
        if method == "initialized":
            if sc.get("pull"):
                send(with_jsonrpc({"id": "reg-pull", "method": "client/registerCapability", "params": {
                    "registrations": [{"id": "pull-1", "method": "textDocument/diagnostic", "registerOptions": {
                        "identifier": "fake", "interFileDependencies": True, "workspaceDiagnostics": False}}]}}))
            for out in sc.get("after_initialized", []):
                send(with_jsonrpc(out))
            for raw in sc.get("raw", []):
                with _lock:
                    sys.stdout.buffer.write(raw.encode("utf-8"))
                    sys.stdout.buffer.flush()
        if "id" not in message:
            continue
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if method in sc.get("errors", {}):
            reply["error"] = sc["errors"][method]
        elif method == "initialize":
            reply["result"] = {"capabilities": sc.get("capabilities", {"textDocumentSync": 1}),
                               "serverInfo": {"name": "fake-lsp"}}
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
        if delay:
            timer = threading.Timer(delay, send, [reply])
            timer.daemon = True
            timer.start()
        else:
            send(reply)
    if sc.get("ignore_exit"):
        threading.Event().wait()


if __name__ == "__main__":
    main()
