"""The mcp tool: other MCP servers' tools behind this one LocalForge tool.

Servers come from their own JSON file (mcp_servers_file). Each starts on first
use, speaks MCP over stdio or Streamable HTTP, and stops when idle or when
LocalForge exits. Tool lists are cached in memory and on disk, keyed by a hash
of the server's entry, so search needs no start once a list is known.
"""
from __future__ import annotations
import base64
import difflib
import hashlib
import itertools
import json
import math
import os
import queue
import re
import reprlib
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from . import __version__
from .capabilities import IMAGE_KEY, IMAGE_MAX_BYTES, _shrink_image
from .errors import RuntimeFault
from .job import adopt as job_adopt
from .job import track as job_track
from .processes import ProcessManager
from .security import _env_denied, find_program

ACTIONS = ("servers", "search", "describe", "call", "add", "remove", "stop")
CLIENT_PROTOCOL = "2025-06-18"
KNOWN_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
MAX_CALL_SECONDS = 280
# search waits this long for servers it had to start to list their tools.
SEARCH_START_SECONDS = 20
LIST_SECONDS = 30
# A server that failed to start is not started again by search for this long (call and describe do retry).
RETRY_SECONDS = 60
STDERR_LINES = 200
REAP_SECONDS = 0.25
FIELDS = {"type", "command", "args", "env", "cwd", "url", "headers", "description", "enabled", "per_session",
          "timeout_seconds", "startup_timeout_seconds", "idle_seconds"}
_VARIABLE = re.compile(r"\$\{([^}]+)\}")
# cmd.exe runs a .cmd/.bat shim and reads these in its arguments as its own syntax.
_CMD_SPECIAL = re.compile(r'[&|<>^%"\r\n]')
_NONE = object()


def _line(text, limit=300):
    """text on one line, cut to limit characters."""
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _trim(text, limit):
    if not isinstance(text, str):
        return None
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _bad(name, message):
    return RuntimeFault("invalid_config", f"mcp server {name}: {message}")


def _strings(name, key, value, kind):
    ok = (isinstance(value, list) and all(isinstance(item, str) for item in value) if kind is list else
          isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()))
    if not ok:
        raise _bad(name, f"{key} must be {'a list of strings' if kind is list else 'an object of strings'}")
    return value


def _number(name, key, value, default, low, high, zero=False):
    if value is None:
        return default
    # not low <= value <= high, so NaN fails too: every comparison with it is False.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high or (
            value == low and not zero):
        raise _bad(name, f"{key} must be a number of seconds, {'0 to' if zero else 'above ' + str(low) + ', up to'} "
                         f"{high}")
    return value


def entry(name, raw):
    """A server entry checked and filled with defaults; ${NAME} is expanded only at start."""
    if not isinstance(name, str) or not name.strip():
        raise RuntimeFault("invalid_config", "mcp server names must be non-empty strings")
    if not isinstance(raw, dict):
        raise _bad(name, "the entry must be an object")
    unknown = sorted(set(raw) - FIELDS)
    if unknown:
        raise _bad(name, f"unknown field(s) {', '.join(unknown)}; known: {', '.join(sorted(FIELDS))}")
    kind = raw.get("type")
    if kind is None:
        kind = "http" if "url" in raw and "command" not in raw else "stdio"
    if not isinstance(kind, str):
        raise _bad(name, "type must be stdio or http, as a string")
    kind = {"streamable-http": "http", "streamableHttp": "http"}.get(kind, kind)
    if kind == "sse":
        raise _bad(name, "the old SSE transport (type sse) is not supported; use the server's Streamable HTTP "
                         "URL (often ending in /mcp) with type http")
    if kind not in ("stdio", "http"):
        raise _bad(name, f"type must be stdio or http, not {kind!r}")
    spec = {"type": kind}
    if kind == "stdio":
        if not isinstance(raw.get("command"), str) or not raw["command"].strip():
            raise _bad(name, "a stdio server needs command, e.g. \"npx\"")
        spec["command"] = raw["command"]
        spec["args"] = _strings(name, "args", raw.get("args", []), list)
        spec["env"] = _strings(name, "env", raw.get("env", {}), dict)
        if raw.get("cwd") is not None and not isinstance(raw["cwd"], str):
            raise _bad(name, "cwd must be a folder path")
        spec["cwd"] = raw.get("cwd")
    else:
        url = raw.get("url")
        if not isinstance(url, str) or not re.match(r"https?://", url):
            raise _bad(name, "an http server needs url, starting with https:// or http://")
        spec["url"] = url
        spec["headers"] = _strings(name, "headers", raw.get("headers", {}), dict)
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise _bad(name, "description must be a string")
    spec["description"] = _line(description, 200)
    for key, default in (("enabled", True), ("per_session", False)):
        value = raw.get(key, default)
        if not isinstance(value, bool):
            raise _bad(name, f"{key} must be true or false")
        spec[key] = value
    spec["timeout_seconds"] = _number(name, "timeout_seconds", raw.get("timeout_seconds"), 120, 0, MAX_CALL_SECONDS)
    spec["startup_timeout_seconds"] = _number(name, "startup_timeout_seconds", raw.get("startup_timeout_seconds"),
                                              60, 0, MAX_CALL_SECONDS)
    spec["idle_seconds"] = _number(name, "idle_seconds", raw.get("idle_seconds"), 600, 0, 10 ** 9, zero=True)
    return spec


def key_of(spec):
    """Hash of what makes a server what it is (not its description), for the cache and for reloads."""
    if spec is None:
        return None
    body = {k: v for k, v in spec.items() if k != "description"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def expand(name, spec):
    """spec with ${NAME} in args, env, cwd, url and headers taken from LocalForge's environment."""
    missing = []

    def sub(text):
        def one(match):
            if match.group(1) in os.environ:
                return os.environ[match.group(1)]
            missing.append(match.group(1))
            return match.group(0)
        return _VARIABLE.sub(one, text) if isinstance(text, str) else text

    live = dict(spec)
    for key in ("cwd", "url"):
        live[key] = sub(spec.get(key))
    live["args"] = [sub(item) for item in spec.get("args", [])]
    for key in ("env", "headers"):
        live[key] = {k: sub(v) for k, v in spec.get(key, {}).items()}
    if missing:
        raise _bad(name, f"names unset environment variable(s): {', '.join(sorted(set(missing)))}")
    return live


def masked(raw):
    """An entry as add shows it: env and header values hidden, except ${NAME} references."""
    shown = dict(raw)
    for key in ("env", "headers"):
        if isinstance(shown.get(key), dict):
            shown[key] = {k: v if isinstance(v, str) and "${" in v else "***" for k, v in shown[key].items()}
    return shown


def _summary(specs, names, most=20, room=1500):
    """The servers the mcp tool description lists: the first ones, up to most of them in about room characters."""
    parts, size = [], 0
    for name in names:
        spec = specs.get(name)
        text = f"{name}: {spec['description']}" if spec and spec["description"] else name
        if spec is None or not spec["enabled"]:
            text += " (disabled)" if spec else " (invalid)"
        if len(parts) == most or size + len(text) > room:
            break
        parts.append(text)
        size += len(text) + 2
    if len(parts) < len(names):
        parts.append(f"… {len(names) - len(parts)} more, see `servers`")
    return "; ".join(parts) or "none yet (add one with action add)"


def _script(name):
    """A .cmd or .bat shim for name on PATH (npx is npx.cmd on Windows), or None."""
    if os.name != "nt":
        return None
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(folder):
            continue
        for ext in (".cmd", ".bat"):
            candidate = os.path.join(folder, name + ext)
            if os.path.isfile(candidate):
                return candidate
    return None


def program_for(name, command, args):
    """The program a stdio entry runs: found as execute finds one, plus .cmd shims on Windows."""
    if os.path.isabs(command) or "/" in command or "\\" in command:
        found = command
    else:
        found = find_program(command) or _script(command)
        if not found:
            raise RuntimeFault("command_not_found", f"mcp server {name}: program not found on PATH: {command}")
    if os.name == "nt" and found.lower().endswith((".cmd", ".bat")):
        bad = next((item for item in args if _CMD_SPECIAL.search(item)), None)
        if bad is not None:
            raise _bad(name, f"{Path(found).name} runs through cmd.exe, which reads & | < > ^ % and quotes in "
                             f"its arguments as commands ({bad!r}); point command at the program itself "
                             "(e.g. node.exe and the script)")
    return found


class Failure(Exception):
    """A request that got no result. kind: timeout, cancelled, server_exited, start_failed, server_error,
    transport or auth."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind, self.message = kind, message


class _Slot:
    __slots__ = ("event", "reply")

    def __init__(self):
        self.event, self.reply = threading.Event(), None


class Connection:
    """JSON-RPC to one server: requests by id, answers to the server's own requests."""

    pid = None

    def __init__(self, name):
        self.name = name
        self._ids = itertools.count(1)
        self._pending = {}
        self._lock = threading.Lock()
        self.dead = None  # why the connection is gone, once it is
        self.dropped_message = None  # (when, text) of the last message route() couldn't use, and why
        self.instructions = None
        self.protocol = None
        self.on_list_changed = None
        self.on_exit = None

    def request(self, method, params, timeout, cancel=None):
        request_id = next(self._ids)
        slot = _Slot()
        with self._lock:
            if self.dead:
                raise Failure("server_exited", self.dead)
            self._pending[request_id] = slot
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        deadline = time.monotonic() + timeout
        try:
            self._send(message)
            while not slot.event.wait(max(0.0, min(0.1, deadline - time.monotonic()))):
                self._check()
                if self.dead:
                    raise Failure("server_exited", self.dead)
                if cancel is not None and cancel.is_set():
                    raise Failure("cancelled", f"{method} was cancelled")
                if time.monotonic() >= deadline:
                    raise Failure("timeout", f"{self.name} did not answer {method} in {timeout:g} s")
        except BaseException as e:
            with self._lock:
                self._pending.pop(request_id, None)
            # MCP: never cancel initialize; a program stop (any BaseException) cancels too.
            if not slot.event.is_set() and method != "initialize" and not self.dead:
                try:
                    self.notify("notifications/cancelled", {
                        "requestId": request_id, "reason": e.message if isinstance(e, Failure) else "stopped"})
                except Exception:
                    pass
            raise
        with self._lock:
            self._pending.pop(request_id, None)
        reply = slot.reply
        if isinstance(reply.get("_failure"), Failure):
            raise reply["_failure"]
        if "error" in reply:
            error = reply["error"] if isinstance(reply["error"], dict) else {}
            raise Failure("server_error", f"{error.get('message')} (JSON-RPC error {error.get('code')})")
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def open(self, timeout):
        result = self.request("initialize", {"protocolVersion": CLIENT_PROTOCOL, "capabilities": {},
                                             "clientInfo": {"name": "localforge-hub", "version": __version__}},
                              timeout)
        version = result.get("protocolVersion")
        if version not in KNOWN_PROTOCOLS:
            raise Failure("start_failed", f"{self.name} speaks MCP {version!r}, which LocalForge does not know")
        self.protocol = version
        self.instructions = result.get("instructions") if isinstance(result.get("instructions"), str) else None
        self.notify("notifications/initialized")

    def list_tools(self, timeout=LIST_SECONDS):
        tools, cursor = [], None
        for _ in range(100):
            result = self.request("tools/list", {"cursor": cursor} if cursor else None, timeout)
            tools += [tool for tool in result.get("tools") or []
                      if isinstance(tool, dict) and isinstance(tool.get("name"), str)]
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def _check(self):
        """Called while a request waits (Stdio: a server that exited without closing stdout)."""

    def route(self, message):
        """One message from the server: a reply to us, a request to answer, or a notification."""
        try:
            self._route(message)
        except Exception as e:
            # A malformed one (an id of [1], say) is dropped: it must not stop the reader. servers shows the last.
            self.dropped_message = (time.perf_counter(),
                                    _line(f"{reprlib.repr(message)}: {type(e).__name__}: {e}", 300))

    def _route(self, message):
        if not isinstance(message, dict):
            return
        method = message.get("method")
        if isinstance(method, str):
            if "id" in message:
                self._answer(message)
            elif method == "notifications/tools/list_changed" and self.on_list_changed:
                threading.Thread(target=self.on_list_changed, daemon=True).start()
            return
        with self._lock:
            slot = self._pending.get(message.get("id"))
        if slot is not None:
            slot.reply = message
            slot.event.set()

    def _answer(self, message):
        # LocalForge declares no client capabilities: no roots, sampling or elicitation.
        if message["method"] == "ping":
            reply = {"result": {}}
        else:
            reply = {"error": {"code": -32601, "message": f"Method not found: {message['method']}"}}
        try:
            self._send({"jsonrpc": "2.0", "id": message["id"], **reply})
        except Failure:
            pass

    def _die(self, why):
        with self._lock:
            if self.dead:
                return
            self.dead = why
        if self.on_exit:
            self.on_exit(why)

    def _fail(self, request_id, failure):
        with self._lock:
            slot = self._pending.get(request_id)
            if slot is None or slot.event.is_set():
                return  # answered already
            slot.reply = {"_failure": failure}
            slot.event.set()

    def notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)


class Stdio(Connection):
    def __init__(self, name, argv, cwd, env, processes, kill_children):
        super().__init__(name)
        self.stderr = deque(maxlen=STDERR_LINES)
        self.noise = deque(maxlen=5)  # stdout lines that weren't JSON, for a failed start's error
        # One writer thread: a server that stops reading stdin blocks no caller, and close() still ends it.
        # Requests given up on while queued (a server not reading): their cancels stay unsent too.
        self._outbox, self._writer, self._unsent = queue.SimpleQueue(), None, set()
        self.processes, self.job = processes, None
        self._exited_at = None
        self.proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, **ProcessManager._creation())
        try:
            writer = threading.Thread(target=self._write, daemon=True)
            writer.start()
            self._writer = writer
            if kill_children:
                job_adopt(self.proc.pid)
            self.job = job_track(self.proc.pid)
            self.pid = self.proc.pid
            self._drainer = threading.Thread(target=self._drain, daemon=True)
            self._drainer.start()
            threading.Thread(target=self._read, name=f"localforge-hub-{name}", daemon=True).start()
        except BaseException:
            self.close()  # nothing else knows the process
            raise

    def _read(self):
        try:
            for raw in self.proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    self.noise.append(_line(line.decode("utf-8", "replace"), 200))
                    continue
                self.route(message)
        except (OSError, ValueError):
            pass
        finally:
            try:
                code = self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = None
            # Its last stderr lines say why it exited.
            self._drainer.join(1)
            self._die(f"the server exited (exit code {code})" + self.tail())

    def _check(self):
        # The server exited, but something it started (a browser, say) still holds stdout, so the reader sees
        # no end: 2 s after the exit, the connection counts as gone.
        if self.proc.poll() is None:
            return
        if self._exited_at is None:
            self._exited_at = time.monotonic()
        elif time.monotonic() - self._exited_at > 2:
            self._die(f"the server exited (exit code {self.proc.returncode})" + self.tail())

    def _drain(self):
        try:
            for raw in self.proc.stderr:
                self.stderr.append(raw.decode("utf-8", "replace").rstrip()[:500])
        except (OSError, ValueError):
            pass

    def tail(self):
        """The end of stderr, and stdout lines that weren't JSON, for an error message."""
        parts = []
        if self.stderr:
            parts.append("stderr: " + " | ".join(list(self.stderr)[-5:]))
        if self.noise:
            parts.append("stdout (not JSON): " + " | ".join(self.noise))
        return ("; " + "; ".join(parts)) if parts else ""

    def _send(self, message):
        data = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._outbox.put((message, data))

    def _write(self):
        unsent = self._unsent
        while True:
            message, data = self._outbox.get()
            try:
                if message is None:
                    self.proc.stdin.close()
                    return
                if message.get("method") == "notifications/cancelled":
                    if message["params"]["requestId"] in unsent:
                        unsent.discard(message["params"]["requestId"])
                        continue
                elif "method" in message and "id" in message:
                    with self._lock:
                        given_up = message["id"] not in self._pending
                    if given_up:
                        # No cancel is ever queued for initialize, so nothing would clear its id.
                        if message["method"] != "initialize":
                            unsent.add(message["id"])
                        continue
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as e:
                self._die(f"cannot write to {self.name}: {e}" + self.tail())
                return

    def close(self):
        with self._lock:
            self.dead = self.dead or "stopped"
        # The writer closes stdin once what is queued is out; a server that doesn't read gets 2 s in all.
        self._outbox.put((None, None))
        deadline = time.monotonic() + 2
        if self._writer is not None:
            self._writer.join(2)
        try:
            self.proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        # The same tree stop process stop uses: a browser the server started goes too.
        self.processes.terminate(self.proc, self.job)


class _Expired(Exception):
    """HTTP 404 for a request that carried a session id: the session ended."""


class Http(Connection):
    """Streamable HTTP: each message is a POST; a request's reply is JSON or an SSE stream.
    shortcut: no GET stream, so a remote server's list_changed only shows after a restart; add it if one needs it."""

    def __init__(self, name, live):
        super().__init__(name)
        self.url, self.headers = live["url"], live["headers"]
        self.session_id = None
        self._renew = threading.Lock()
        # A system proxy must not swallow a server on this machine.
        local = urllib.parse.urlsplit(self.url).hostname in ("127.0.0.1", "localhost", "::1")
        self._opener = urllib.request.build_opener(*([urllib.request.ProxyHandler({})] if local else []))

    def _headers(self):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.headers}
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _send(self, message):
        if "method" in message and "id" in message:
            threading.Thread(target=self._exchange, args=(message,), daemon=True).start()
            return
        # Notifications, and answers to the server's requests, go out at once, in order.
        try:
            self._post(message, 15)
        except _Expired:
            raise Failure("transport", f"{self.name} ended the session")

    def _exchange(self, message):
        try:
            sent_with = self.session_id
            try:
                self._post(message, MAX_CALL_SECONDS + 10)
            except _Expired:
                if message["method"] == "initialize":
                    raise Failure("transport", f"{self.name} answered initialize with HTTP 404")
                # The server forgot the session (a restart, say): one new one, then the same request again.
                with self._renew:
                    if self.session_id == sent_with:
                        self.session_id = None
                        self.open(LIST_SECONDS)
                self._post(message, MAX_CALL_SECONDS + 10)
            # An SSE stream that ended, or an empty 202: nothing else will answer it.
            self._fail(message["id"], Failure("transport", f"{self.name} closed the {message['method']} request "
                                                           "without a reply"))
        except _Expired:
            self._fail(message["id"], Failure("transport", f"{self.name} ended the session again"))
        except Failure as e:
            self._fail(message["id"], e)
        except Exception as e:
            self._fail(message["id"], Failure("transport", f"{self.name}: {type(e).__name__}: {e}"))

    def _post(self, message, timeout):
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(self.url, data=body, headers=self._headers(), method="POST")
        try:
            response = self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as e:
            detail = _line(e.read(300).decode("utf-8", "replace"), 200)
            e.close()
            if e.code == 404 and self.session_id:
                raise _Expired()
            if e.code in (401, 403):
                raise Failure("auth", f"{self.name} answered HTTP {e.code}: the server needs a token: set "
                                      "headers, for example Authorization: Bearer ${NAME}")
            raise Failure("transport", f"{self.name} answered HTTP {e.code}" + (f": {detail}" if detail else ""))
        except (urllib.error.URLError, OSError) as e:
            raise Failure("transport", f"cannot reach {self.name} at {self.url}: {getattr(e, 'reason', e)}")
        with response:
            session = response.headers.get("Mcp-Session-Id")
            if session:
                self.session_id = session
            if response.headers.get_content_type() == "text/event-stream":
                self._events(response, message.get("id"))
                return
            data = response.read()
        if data.strip():
            try:
                parsed = json.loads(data)
            except ValueError:
                raise Failure("transport", f"{self.name} sent a reply that is not JSON: {_line(data[:200])}")
            for item in parsed if isinstance(parsed, list) else [parsed]:
                self.route(item)

    def _events(self, response, wanted):
        """Read an SSE stream until the reply to request wanted; what comes before it is routed too."""
        data = []
        # The blank line at the end ends a last event the server sent without one.
        for raw in itertools.chain(response, [b""]):
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:][1:] if line[5:].startswith(" ") else line[5:])
            elif not line and data:
                try:
                    message = json.loads("\n".join(data))
                except ValueError:
                    message = None
                data = []
                self.route(message)
                if isinstance(message, dict) and "method" not in message and message.get("id") == wanted:
                    return

    def close(self):
        with self._lock:
            self.dead = self.dead or "stopped"
        if self.session_id:
            headers = {**self.headers, "Mcp-Session-Id": self.session_id}
            if self.protocol:
                headers["MCP-Protocol-Version"] = self.protocol
            try:
                request = urllib.request.Request(self.url, headers=headers, method="DELETE")
                self._opener.open(request, timeout=5).close()
            except Exception:
                pass  # a server may not support DELETE (405), or be gone


class _Instance:
    """One running (or starting, or failed) copy of a server, for one session."""

    def __init__(self, name, session, spec):
        self.name, self.session, self.spec, self.key = name, session, spec, key_of(spec)
        self.state, self.error, self.conn = "starting", None, None
        self.ready = threading.Event()
        self.last_used = time.monotonic()
        self.failed_at = None
        self.busy = 0


class Hub:
    def __init__(self, cfg, policy, processes, images, coerce):
        self.cfg, self.policy, self.processes, self.images, self.coerce = cfg, policy, processes, images, coerce
        if cfg.mcp_servers_file:
            self.path = Path(cfg.mcp_servers_file)
        else:
            base = Path(cfg.config_path).parent if cfg.config_path else Path(cfg.workspace_root)
            self.path = base / "localforge.mcp.json"
        self.cache_path = Path(cfg.state_file).with_name(".localforge-mcp-cache.json") if cfg.state_file else None
        self._lock = threading.RLock()
        self._cache_lock = threading.Lock()
        self.instances = {}
        self.specs, self.problems, self.names = {}, {}, []
        self.file_error = None
        self.read_error, self._misses = None, 0
        self._stamp = _NONE
        self._reaper = None
        self._stoppers = set()  # threads stopping the instances a call replaced
        self._unstopped = set()  # instances a call replaced, until a stop of one works: close_all stops them
        self._closed = False  # close_all ran: it waits for no later stopper
        self.cache = self._load_cache()
        self.reload()
        # Fixed until restart: Quick reads tool descriptions once.
        self.summary = _summary(self.specs, self.names)

    # Config

    def reload(self):
        """Re-read the servers file when it changed; stop servers whose entry changed or vanished."""
        try:
            info = os.stat(self.path)
            stamp = (info.st_mtime_ns, info.st_size)
        except FileNotFoundError:
            stamp = None
        except OSError as e:
            return self._unreadable(e)
        with self._lock:
            if stamp == self._stamp:
                self.read_error, self._misses = None, 0
                return
            specs, problems, names, servers = {}, {}, [], {}
            if stamp is not None:
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8-sig"))
                    servers = data.get("mcpServers", data.get("servers", {})) if isinstance(data, dict) else None
                    if not isinstance(servers, dict):
                        raise ValueError('expected {"mcpServers": {"name": {...}}}')
                except OSError as e:
                    return self._unreadable(e)
                except (ValueError, RecursionError) as e:
                    # Half saved, say: refused until fixed, but what runs keeps running.
                    self._stamp, self.file_error = stamp, f"the servers file {self.path} can't be used: {e}"
                    self.read_error, self._misses = None, 0
                    return
            self._stamp, self.file_error, self.read_error, self._misses = stamp, None, None, 0
            for name, raw in servers.items():
                names.append(name)
                try:
                    specs[name] = entry(name, raw)
                except Exception as e:  # one bad entry must not stop LocalForge from starting
                    problems[name] = (e.message if isinstance(e, RuntimeFault) else
                                      f"mcp server {name}: {type(e).__name__}: {e}")
            self.specs, self.problems, self.names = specs, problems, names
            stale = [inst for inst in self.instances.values()
                     if key_of(specs.get(inst.name)) != inst.key or not specs[inst.name]["enabled"]]
        for inst in stale:
            self._stop(inst)

    def _unreadable(self, error):
        """Held by an editor's replace or a virus scan, say: the last config and stamp stay, so the next call looks
        again. read_error says so when there is no config to keep, or after 3 calls in a row."""
        with self._lock:
            self._misses += 1
            if self._misses >= 3 or not isinstance(self._stamp, tuple):
                self.read_error = f"the servers file {self.path} can't be read: {_line(error, 200)}"

    def _config(self):
        """specs, problems and names from one reload: a parallel reload replaces all three."""
        with self._lock:
            return self.specs, self.problems, self.names

    def _spec(self, name):
        if not isinstance(name, str) or not name:
            raise RuntimeFault("invalid_arguments", "server is required: a server name from action servers")
        specs, problems, names = self._config()
        if name in problems:
            raise RuntimeFault("invalid_config", problems[name])
        if name not in specs:
            known = ", ".join(names) or "none"
            unread = f" ({self.read_error})" if self.read_error else ""
            raise RuntimeFault("unknown_server", f"Unknown mcp server: {name}. Known servers: {known}{unread}. "
                                                 f"Add one with action add, or edit {self.path}.")
        spec = specs[name]
        if not spec["enabled"]:
            raise RuntimeFault("server_disabled", f"mcp server {name} is disabled (enabled: false in {self.path})")
        return spec

    # Tool-list cache

    def _load_cache(self):
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8")) if self.cache_path else {}
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _store(self, inst, tools, instructions):
        with self._cache_lock:
            self.cache[inst.key] = {"tools": tools, "instructions": instructions, "at": time.time()}
            if not self.cache_path:
                return
            # Entries no configured server has any more go.
            keep = {key_of(spec) for spec in self.specs.values()} | {inst.key}
            data = {key: value for key, value in self.cache.items() if key in keep}
            temp = self.cache_path.with_name(self.cache_path.name + ".tmp")
            try:
                temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(temp, self.cache_path)
            except OSError:
                pass  # the cache in memory still works

    # Lifecycle

    def _instance(self, name, session="default", retry=True, hold=False):
        """The server's instance for session, started if it isn't running; checks run here, the start in a thread.
        hold counts a call in busy under the same lock, so the idle reaper can't stop the instance in between."""
        with self._lock:
            # The entry under the lock too: a reload then either ran before or sees this instance in its stale scan.
            spec = self._spec(name)
            session = session if spec["per_session"] else "default"
            inst = self.instances.get((name, session))
            # One whose entry a reload changed is being stopped by that reload: start one from the new entry.
            if inst is not None and inst.key == key_of(spec) and (inst.state in ("starting", "running") or not retry):
                inst.last_used = time.monotonic()
                inst.busy += hold
                return inst
            replaced = inst
            live = expand(name, spec)
            if spec["type"] == "http":
                if self.cfg.network == "disabled":
                    raise RuntimeFault("network_denied", f"mcp server {name} is an http server, and network is "
                                                         "disabled in the LocalForge config")
                plan = (live,)
            else:
                argv = [program_for(name, live["command"], live["args"]), *live["args"]]
                cwd = live["cwd"] or self.cfg.workspace_root
                if not Path(cwd).is_dir():
                    raise _bad(name, f"cwd is not a folder: {cwd}")
                # The same mode and network checks execute makes.
                self.policy.authorize_command(argv, cwd, False)
                env = {k: v for k, v in os.environ.items() if not _env_denied(self.cfg, k)}
                env.update({k: str(v) for k, v in self.cfg.extra_environment.items()
                            if not _env_denied(self.cfg, k)})
                env.update(live["env"])
                plan = (argv, cwd, env)
            inst = _Instance(name, session, spec)
            inst.busy += hold
            if replaced is not None:
                # In the same hold that takes it out of instances, so close_all never misses it, and
                # after every check that can raise, which leave it in instances.
                self._unstopped.add(replaced)
            self.instances[(name, session)] = inst
            if self._reaper is None:
                self._reaper = threading.Thread(target=self._reap, name="localforge-hub-idle", daemon=True)
                self._reaper.start()
        if replaced is not None:
            # Out of instances now, so the reaper would never stop it: close_all stops it or waits for this.
            stopper = threading.Thread(target=self._stop_replaced, args=(replaced,), name="localforge-hub-stop", daemon=True)
            # Added and started under one lock, so close_all never finds it unstarted.
            with self._lock:
                if self._closed:  # close_all is done: nothing else would stop it
                    stopper = None
                else:
                    self._stoppers.add(stopper)
                    try:
                        stopper.start()
                    except Exception:
                        self._stoppers.discard(stopper)
                        stopper = None
            if stopper is None:
                try:
                    self._stop_once(replaced)
                except Exception:
                    pass  # best effort: the new instance must still start; close_all tries it again
        try:
            threading.Thread(target=self._start, args=(inst, plan), daemon=True).start()
        except Exception as e:
            # No thread: nothing would ever mark it failed or ready, so the next call could not replace it.
            self._failed(inst, f"{type(e).__name__}: {e}")
            with self._lock:
                inst.busy -= hold  # the caller gets the error, not the instance, so it never releases it
            inst.ready.set()
            raise
        return inst

    def _start(self, inst, plan):
        try:
            # Stopped already (by a reload, stop or close_all): no process at all.
            if inst.state == "stopped":
                return
            if inst.spec["type"] == "http":
                conn = Http(inst.name, plan[0])
            else:
                conn = Stdio(inst.name, *plan, self.processes, self.cfg.kill_children_on_exit)
            conn.on_exit = lambda why: self._failed(inst, why)
            with self._lock:
                inst.conn = conn
            # A stop (a reload, the idle reaper, close_all) while the process began found no connection to close.
            if inst.state == "stopped":
                conn.close()
                return
            try:
                conn.open(inst.spec["startup_timeout_seconds"])
                tools = conn.list_tools()
            except Failure as e:
                raise Failure(e.kind, e.message + (conn.tail() if hasattr(conn, "tail") and
                                                   e.kind != "server_exited" else ""))
            self._store(inst, tools, conn.instructions)
            conn.on_list_changed = lambda: self._refresh(inst)
            with self._lock:
                if inst.state == "starting":
                    inst.state = "running"
        except Failure as e:
            self._failed(inst, e.message)
        except Exception as e:  # Popen's OSError, say
            self._failed(inst, f"{type(e).__name__}: {e}")
        finally:
            inst.ready.set()

    def _refresh(self, inst):
        try:
            self._store(inst, inst.conn.list_tools(), inst.conn.instructions)
        except Failure:
            pass

    def _failed(self, inst, why):
        with self._lock:
            if inst.state == "stopped":
                return
            inst.state, inst.error, inst.failed_at = "failed", _line(why, 500), time.monotonic()
        if inst.conn is not None:
            threading.Thread(target=inst.conn.close, daemon=True).start()

    def _stop(self, inst, idle=False):
        with self._lock:
            # The reaper looks again under the lock: a call may have picked the instance up since it chose it.
            if idle and (inst.busy or time.monotonic() - inst.last_used <= inst.spec["idle_seconds"]):
                return
            if self.instances.get((inst.name, inst.session)) is inst:
                del self.instances[(inst.name, inst.session)]
            inst.state = "stopped"
        if inst.conn is not None:
            inst.conn.close()

    def _stop_once(self, inst):
        """Stop an instance a call replaced; it leaves _unstopped only once a stop of it worked."""
        self._stop(inst)
        with self._lock:
            self._unstopped.discard(inst)

    def _stop_replaced(self, inst):
        try:
            self._stop_once(inst)
        finally:
            with self._lock:
                self._stoppers.discard(threading.current_thread())

    def _reap(self):
        while True:
            time.sleep(REAP_SECONDS)
            now = time.monotonic()
            with self._lock:
                idle = [inst for inst in self.instances.values()
                        if inst.state == "running" and not inst.busy and inst.spec["idle_seconds"]
                        and now - inst.last_used > inst.spec["idle_seconds"]]
            for inst in idle:
                self._stop(inst, idle=True)

    def close_all(self):
        with self._lock:
            self._closed = True
            every, stoppers = list(self.instances.values()), list(self._stoppers)
            unstopped = list(self._unstopped)
        for inst in every:
            try:
                self._stop(inst)
            except Exception:
                pass
        for inst in unstopped:
            try:
                self._stop_once(inst)
            except Exception:
                pass
        # A server a call replaced is being stopped in a thread: it must be gone when LocalForge is.
        deadline = time.monotonic() + 3
        for stopper in stoppers:
            try:
                stopper.join(max(0.0, deadline - time.monotonic()))
            except RuntimeError:  # never started: nothing to wait for
                pass

    def _ready(self, inst, timeout, cancel=None):
        deadline = time.monotonic() + timeout
        while not inst.ready.wait(0.1):
            if cancel is not None and cancel.is_set():
                raise Failure("cancelled", "the call was cancelled while the server started")
            if time.monotonic() >= deadline:
                raise Failure("timeout", f"{inst.name} is still starting after {timeout:g} s; try again shortly")
        if inst.state != "running":
            raise Failure("start_failed", inst.error or f"{inst.name} is {inst.state}")
        return inst.conn

    def _tools(self, name, cancel=None):
        spec = self._spec(name)
        cached = self.cache.get(key_of(spec))
        if cached is None:
            inst = self._instance(name)
            try:
                self._ready(inst, spec["startup_timeout_seconds"] + LIST_SECONDS, cancel)
            except Failure as e:
                raise RuntimeFault(e.kind, f"mcp server {name} could not list its tools: {e.message}")
            # Its own key: a reload in between may have started it from a newer entry.
            cached = self.cache[inst.key]
        return cached["tools"]

    @staticmethod
    def _find(name, tools, tool):
        if not isinstance(tool, str) or not tool:
            raise RuntimeFault("invalid_arguments", "tool is required: a tool name from action search")
        found = next((item for item in tools if item["name"] == tool), None)
        if found is None:
            names = [item["name"] for item in tools]
            hint = difflib.get_close_matches(tool, names, n=3, cutoff=0.5)
            raise RuntimeFault("unknown_tool", f"mcp server {name} has no tool {tool}."
                                               + (f" Did you mean {', '.join(hint)}?" if hint else "")
                                               + f" Its tools: {', '.join(names[:40]) or 'none'}.")
        return found

    # Actions

    def run(self, action, server=None, tool=None, arguments=None, query=None, limit=None, timeout_seconds=None,
            session=None, name=None, cancel=None):
        if action not in ACTIONS:
            raise RuntimeFault("invalid_action", f"Unknown mcp action: {action}. Actions: {', '.join(ACTIONS)}")
        if session is not None and not isinstance(session, str):
            raise RuntimeFault("invalid_arguments", "session must be a string")
        self.reload()
        if action == "servers":
            return self.servers()
        if self.file_error:
            raise RuntimeFault("invalid_config", self.file_error)
        if action == "search":
            return self.search(query or "", server, limit, cancel)
        if action == "describe":
            return {"server": server, **self._find(server, self._tools(server, cancel), tool)}
        if action == "call":
            return self.call(server, tool, arguments, timeout_seconds, session or "default", cancel)
        if action == "add":
            return self.add(name, server)
        if action == "remove":
            return self.remove(name)
        return self.stop(server, session)

    # The servers file

    def _read_file(self):
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            raise RuntimeFault("invalid_config", f"the servers file {self.path} can't be used: {e}")
        if not isinstance(data, dict):
            raise RuntimeFault("invalid_config", f"the servers file {self.path} must hold a JSON object")
        return data

    def _write_file(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, self.path)

    def add(self, name, server):
        if isinstance(server, str):
            try:
                server = json.loads(server)
            except ValueError:
                server = None
        if not isinstance(server, dict):
            raise RuntimeFault("invalid_arguments", "add needs name and server: the entry object, e.g. "
                                                    '{"command": "npx", "args": ["-y", "some-mcp-server"]}')
        self.policy.authorize_path("write")
        # Checked first, so a bad entry (or an unset ${NAME}) never reaches the file.
        expand(name, entry(name, server))
        with self._lock:
            data = self._read_file()
            section = "servers" if "servers" in data and "mcpServers" not in data else "mcpServers"
            if not isinstance(data.setdefault(section, {}), dict):
                raise RuntimeFault("invalid_config", f"{section} in {self.path} must be an object")
            data[section][name] = server
            self._write_file(data)
        self.reload()
        return {"name": name, "file": str(self.path), "entry": masked(server)}

    def remove(self, name):
        if not isinstance(name, str) or not name:
            raise RuntimeFault("invalid_arguments", "remove needs name: the server's name")
        self.policy.authorize_path("write")
        with self._lock:
            data = self._read_file()
            section = next((key for key in ("mcpServers", "servers")
                            if isinstance(data.get(key), dict) and name in data[key]), None)
            if section is None:
                raise RuntimeFault("unknown_server", f"Unknown mcp server: {name}. Known servers: "
                                                     f"{', '.join(self.names) or 'none'}.")
            del data[section][name]
            self._write_file(data)
        self.reload()
        return {"removed": name, "file": str(self.path)}

    def stop(self, server, session=None):
        if server not in self.names:
            self._spec(server)  # the unknown-server message
        with self._lock:
            chosen = [inst for (owner, owned), inst in self.instances.items()
                      if owner == server and (session is None or owned == session)]
        for inst in chosen:
            self._stop(inst)
        return {"server": server, "stopped": sorted(inst.session for inst in chosen)}

    def servers(self):
        specs, problems, names = self._config()
        rows = []
        for name in names:
            row = {"name": name}
            spec = specs.get(name)
            if spec is None:
                row.update(state="failed", last_error=problems[name])
                rows.append(row)
                continue
            with self._lock:
                insts = [inst for (owner, _), inst in self.instances.items() if owner == name]
            states = [inst.state for inst in insts]
            state = next((s for s in ("running", "starting", "failed") if s in states), "stopped")
            row.update(type=spec["type"], description=spec["description"], enabled=spec["enabled"],
                       per_session=spec["per_session"], state=state)
            pids = [inst.conn.pid for inst in insts if inst.state == "running" and inst.conn and inst.conn.pid]
            if spec["per_session"] and insts:
                row["sessions"] = sorted(inst.session for inst in insts if inst.state in ("running", "starting"))
            if pids:
                row["pid"] = pids[0] if len(pids) == 1 else pids
            errors = [inst for inst in insts if inst.error]
            if errors:
                row["last_error"] = max(errors, key=lambda inst: inst.failed_at or 0).error
            dropped = [inst.conn.dropped_message for inst in insts if inst.conn and inst.conn.dropped_message]
            if dropped:
                row["dropped_message"] = max(dropped)[1]
            cached = self.cache.get(key_of(spec))
            if cached:
                row["tools"] = len(cached["tools"])
                row["listed_at"] = datetime.fromtimestamp(cached["at"], timezone.utc).isoformat(timespec="seconds")
                if cached.get("instructions"):
                    row["instructions"] = _trim(cached["instructions"], 500)
            rows.append(row)
        return {"file": str(self.path), **({"error": self.file_error} if self.file_error else {}),
                **({"read_error": self.read_error} if self.read_error else {}), "servers": rows}

    def search(self, query, server=None, limit=None, cancel=None):
        if not isinstance(query, str):
            raise RuntimeFault("invalid_arguments", "query must be a string")
        limit = max(1, min(int(limit or 10), 50))
        # The entries as they are now: a reload while this waits for starts must not change them under it.
        if server is not None:
            targets = [(server, self._spec(server))]
        else:
            specs, _, names = self._config()
            targets = [(name, specs[name]) for name in names if name in specs and specs[name]["enabled"]]
        pending, started = [], []
        for name, spec in targets:
            if key_of(spec) in self.cache:
                continue
            inst = self.instances.get((name, "default"))
            recent = inst is not None and inst.state == "failed" and time.monotonic() - inst.failed_at < RETRY_SECONDS
            try:
                started.append((key_of(spec), self._instance(name, retry=not recent)))
            except RuntimeFault as e:
                pending.append({"server": name, "state": "failed", "error": e.message})
        deadline = time.monotonic() + SEARCH_START_SECONDS
        for _, inst in started:
            # All were started at once, so they share one wait.
            while not inst.ready.wait(max(0.0, min(0.1, deadline - time.monotonic()))):
                if time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
                    break
        # The entry's key, not the instance's: a reload in between may have started it from another entry.
        for key, inst in started:
            if key not in self.cache:
                pending.append({"server": inst.name, "state": inst.state,
                                **({"error": inst.error} if inst.error else {})})
        words = [word for word in re.split(r"[^a-z0-9]+", query.lower()) if word]
        phrase = query.strip().lower()
        scored = []
        for order, (name, spec) in enumerate(targets):
            cached = self.cache.get(key_of(spec))
            for position, tool in enumerate(cached["tools"] if cached else []):
                tool_name = tool["name"].lower()
                other = " ".join(str(tool.get(key) or "") for key in ("description", "title")).lower()
                if tool.get("annotations"):
                    other += " " + json.dumps(tool["annotations"]).lower()
                score = 1000 if phrase in (tool_name, f"{name.lower()}.{tool_name}") else 0
                for word in words:
                    score += 3 * (word in tool_name) + 2 * (word in name.lower()) + (word in other)
                if score or not words:
                    scored.append((-score, order, position, name, tool, cached))
        scored.sort(key=lambda item: item[:3])
        chosen = scored[:limit]
        hits, instructions = [], {}
        for _, _, _, name, tool, cached in chosen:
            hit = {"server": name, "tool": tool["name"]}
            if tool.get("title"):
                hit["title"] = tool["title"]
            hit["description"] = _trim(tool.get("description") or "", 300)
            if len(chosen) <= 10:
                hit["inputSchema"] = tool.get("inputSchema") or {}
            hits.append(hit)
            if cached.get("instructions") and name not in instructions:
                instructions[name] = _trim(cached["instructions"], 2000)
        reply = {"hits": hits, "instructions": instructions}
        if len(scored) > limit:
            reply["more"] = len(scored) - limit
        if pending:
            reply["pending"] = pending
        return reply

    def call(self, server, tool, arguments, timeout_seconds, session, cancel):
        spec = self._spec(server)
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise RuntimeFault("invalid_arguments", "arguments must be an object (or a JSON string of one)")
        if timeout_seconds is not None and (isinstance(timeout_seconds, bool) or
                                            not isinstance(timeout_seconds, (int, float)) or
                                            not 0 < timeout_seconds < math.inf):  # NaN and inf fail too
            raise RuntimeFault("invalid_arguments", "timeout_seconds must be a positive number")
        limit = float(min(timeout_seconds or spec["timeout_seconds"], MAX_CALL_SECONDS))
        deadline = time.monotonic() + limit
        inst = self._instance(server, session, hold=True)
        try:
            conn = self._ready(inst, limit, cancel)
            definition = self._find(server, self.cache[inst.key]["tools"], tool)
            errors = []
            properties = (definition.get("inputSchema") or {}).get("properties")
            if isinstance(properties, dict):
                arguments = self.coerce(properties, arguments, "arguments.", errors)
            if errors:
                raise RuntimeFault("invalid_arguments", "Invalid argument value(s): " + "; ".join(errors) + ".")
            result = conn.request("tools/call", {"name": tool, "arguments": arguments},
                                  max(0.0, deadline - time.monotonic()), cancel)
        except Failure as e:
            return {"success": False, "error_type": e.kind, "error": e.message}
        finally:
            with self._lock:
                inst.busy -= 1
                inst.last_used = time.monotonic()
        return self._result(result)

    def _result(self, result):
        out = {"success": not result.get("isError")}
        texts, resources, images, notes = [], [], [], []
        for block in result.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text", "")))
            elif kind == "image":
                images.append(block)
            elif kind == "audio":
                notes.append("An audio block was left out: the hub passes no audio.")
            else:
                resources.append(block)
        parsed = _NONE
        if len(texts) == 1:
            try:
                parsed = json.loads(texts[0])
            except (ValueError, RecursionError):
                pass
            # Only an object or array: a lone 1.10, NaN or true would come back as another number or a bool.
            if not isinstance(parsed, (dict, list)):
                parsed = _NONE
        # One copy only: every byte the model reads costs tokens.
        if "structuredContent" in result:
            out["structuredContent"] = result["structuredContent"]
            if parsed is not _NONE and parsed == result["structuredContent"]:
                texts = []
        elif parsed is not _NONE:
            out["value"] = parsed
            texts = []
        if texts:
            out["content"] = texts
        if resources:
            out["resources"] = resources
        if images:
            self._images(out, images, notes)
        if notes:
            out["note"] = " ".join(notes)
        return out

    def _images(self, out, images, notes):
        """Images under IMAGE_KEY, for the reply's own image blocks; ones over IMAGE_MAX_BYTES shrunk as
        filesystem read shrinks them."""
        if getattr(self.images, "dropped", False):
            # batch or program: Server.call drops the key with a note, so nothing is decoded or shrunk.
            out[IMAGE_KEY] = None
            return
        kept, total, dropped = [], 0, 0
        for block in images:
            data, mime = block.get("data"), block.get("mimeType")
            if not isinstance(data, str) or not isinstance(mime, str):
                continue
            if dropped:
                dropped += 1
                continue
            resized = None
            if len(data) * 3 // 4 > IMAGE_MAX_BYTES:
                try:
                    shrunk = _shrink_image(base64.b64decode(data))
                except ValueError as e:
                    shrunk = f"Its data is not base64 ({e})."
                if isinstance(shrunk, str):
                    notes.append(f"An image over the {IMAGE_MAX_BYTES}-byte limit was left out. {shrunk}")
                    continue
                raw, mime, resized = shrunk
                data = base64.b64encode(raw).decode("ascii")
            # All of them together, too: Quick's device relay drops a bigger reply.
            if total + len(data) * 3 // 4 > IMAGE_MAX_BYTES:
                dropped += 1
                continue
            total += len(data) * 3 // 4
            if resized:
                out.setdefault("resized", []).append(resized)
                notes.append(f"An image over the {IMAGE_MAX_BYTES}-byte limit came back re-encoded and scaled "
                              "down (first frame only).")
            kept.append({"data": data, "mimeType": mime})
        if dropped:
            notes.append(f"{dropped} more image(s) left out: one reply carries at most {IMAGE_MAX_BYTES} "
                         "bytes of images.")
        if kept:
            out["images"] = len(kept)
            out[IMAGE_KEY] = kept
