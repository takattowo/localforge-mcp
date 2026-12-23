"""A small stdio MCP server for the hub tests.

Writes one non-JSON line to stdout first, as some real servers do. Lists its
tools three to a page. FAKE_LOG, when set, names a file that gets one line per
message received: its method, then a request's id and tool name or a cancel's
params ("reply" for a reply to one of its own requests).
FAKE_LINGER keeps it running for 30 s after its stdin ends.
"""
import base64
import json
import os
import subprocess
import sys
import threading
import time

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
out_lock = threading.Lock()
replies = {}
replies_lock = threading.Condition()
extra_tools = []


def log(entry):
    path = os.environ.get("FAKE_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(entry + "\n")


def send(message):
    with out_lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def text(value):
    return {"content": [{"type": "text", "text": value}]}


def schema(**properties):
    return {"type": "object", "properties": properties}


TOOLS = [
    {"name": "echo", "description": "Echo the message back as text.",
     "inputSchema": schema(message={"type": "string"})},
    {"name": "add_numbers", "title": "Adder", "description": "Add two integers and return JSON.",
     "inputSchema": schema(a={"type": "integer"}, b={"type": "integer"}, loud={"type": "boolean"},
                           tags={"type": "array", "items": {"type": "string"}})},
    {"name": "screenshot", "description": "Take a screenshot of the page, as an image (count of them).",
     "inputSchema": schema(size={"type": "integer"}, count={"type": "integer"})},
    {"name": "fail", "description": "Always fails with isError.", "inputSchema": schema()},
    {"name": "slow", "description": "Sleep for seconds, then answer.",
     "inputSchema": schema(seconds={"type": "number"})},
    {"name": "crash", "description": "Exit at once without answering.", "inputSchema": schema()},
    {"name": "whoami", "description": "The server's process id.", "inputSchema": schema()},
    {"name": "ask_client", "description": "Send ping and roots/list to the client and return its answers.",
     "inputSchema": schema()},
    {"name": "grow", "description": "Add a tool named late and send tools/list_changed.", "inputSchema": schema()},
    {"name": "mixed", "description": "Return a resource link, an embedded resource and audio.",
     "inputSchema": schema()},
    {"name": "bad_id", "description": "Send a message with an id of [n] (1 by default) first, then answer.",
     "inputSchema": schema(n={"type": "integer"})},
    {"name": "orphan", "description": "Start a child that keeps stdout open, then exit without answering.",
     "inputSchema": schema()},
    {"name": "deaf", "description": "Stop reading stdin for seconds.",
     "inputSchema": schema(seconds={"type": "number"})},
]


def ask(method, request_id):
    send({"jsonrpc": "2.0", "id": request_id, "method": method})
    with replies_lock:
        replies_lock.wait_for(lambda: request_id in replies, timeout=10)
        return replies.pop(request_id, None)


def call(name, args):
    if name == "echo":
        return text(args.get("message", ""))
    if name == "add_numbers":
        if not isinstance(args.get("a"), int) or not isinstance(args.get("b"), int):
            return {"content": [{"type": "text", "text": f"not integers: {args!r}"}], "isError": True}
        return text(json.dumps({"sum": args["a"] + args["b"], "loud": args.get("loud"), "tags": args.get("tags")}))
    if name == "screenshot":
        size = int(args.get("size") or 0)
        data = PNG if not size else PNG + b"\0" * size
        image = {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": "image/png"}
        return {"content": [{"type": "text", "text": "took it"}] + [image] * int(args.get("count") or 1)}
    if name == "fail":
        if args.get("empty"):
            return {"content": [], "isError": True}
        broke = json.dumps({"why": "it broke"}) if args.get("json") else "it broke"
        return {"content": [{"type": "text", "text": broke}], "isError": True}
    if name == "slow":
        time.sleep(float(args.get("seconds", 1)))
        return text("done")
    if name == "crash":
        sys.stderr.write("fake server: crashing now\n")
        sys.stderr.flush()
        os._exit(3)
    if name == "whoami":
        return text(str(os.getpid()))
    if name == "ask_client":
        return text(json.dumps({"ping": ask("ping", "s1"), "roots": ask("roots/list", "s2"),
                                "sampling": ask("sampling/createMessage", "s3")}))
    if name == "grow":
        extra_tools.append({"name": "late", "description": "Added later.", "inputSchema": schema()})
        send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        return text("grown")
    if name == "mixed":
        return {"content": [{"type": "resource_link", "uri": "file:///x.txt", "name": "x"},
                            {"type": "resource", "resource": {"uri": "mem://a", "text": "hi"}},
                            {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"}],
                "structuredContent": {"n": 1}}
    if name == "bad_id":
        send({"jsonrpc": "2.0", "id": [args.get("n", 1)], "result": {}})
        return text("fine")
    if name == "orphan":
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"], stdout=sys.stdout)
        os._exit(0)
    if name == "deaf":
        return text("deaf")
    return None


def handle(message):
    method, request_id = message.get("method"), message.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "fake", "version": "1"},
            "instructions": os.environ.get("FAKE_INSTRUCTIONS", "Fake server: use echo to test.")}})
    elif method == "tools/list":
        tools = TOOLS + extra_tools
        start = int((message.get("params") or {}).get("cursor") or 0)
        page = {"tools": tools[start:start + 3]}
        if start + 3 < len(tools):
            page["nextCursor"] = str(start + 3)
        send({"jsonrpc": "2.0", "id": request_id, "result": page})
    elif method == "tools/call":
        params = message.get("params") or {}
        result = call(params.get("name"), params.get("arguments") or {})
        if result is None:
            send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Unknown tool"}})
        else:
            send({"jsonrpc": "2.0", "id": request_id, "result": result})
    elif request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}})


def main():
    if os.environ.get("FAKE_HANG_START"):
        time.sleep(60)
    print("fake server starting (not JSON)", flush=True)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        message = json.loads(raw)
        if "method" not in message:
            log("reply")
            with replies_lock:
                replies[message.get("id")] = message.get("result", message.get("error"))
                replies_lock.notify_all()
            continue
        params = message.get("params") or {}
        if message["method"] == "notifications/cancelled":
            log(message["method"] + " " + json.dumps(params, sort_keys=True))
        else:
            parts = (message["method"], message.get("id"), params.get("name"))
            log(" ".join(str(part) for part in parts if part is not None))
        threading.Thread(target=handle, args=(message,), daemon=True).start()
        if message["method"] == "tools/call" and params.get("name") == "deaf":
            time.sleep(float((params.get("arguments") or {}).get("seconds", 8)))
    if os.environ.get("FAKE_LINGER"):
        time.sleep(30)


if __name__ == "__main__":
    main()
