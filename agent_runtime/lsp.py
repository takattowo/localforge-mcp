"""Language-server (LSP) client: server specs, command resolution, positions and a stdio JSON-RPC client.

Part A of the lsp tool: transport and client only. The server manager, document sync and the
operations build on LspClient.
"""
import itertools
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit


@dataclass
class ServerSpec:
    language: str
    argv: list
    extensions: list = field(default_factory=list)
    root_markers: list = field(default_factory=list)  # file names or globs (*.sln)
    initialization_options: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)  # answers for workspace/configuration
    startup_timeout: float = 15  # initialize
    ready_timeout: float = 30  # first diagnostics for a file
    edit_wait: float = 3  # diagnostics after an edit
    query_timeout: float = 5
    idle_timeout: float = 600
    install_hint: str = ""
    opt_in: bool = False  # off unless the repo turns it on


def default_specs():
    return {
        "python": ServerSpec(
            language="python", argv=["basedpyright-langserver", "--stdio"], extensions=[".py", ".pyi"],
            root_markers=["pyproject.toml", "setup.cfg", "setup.py", "requirements.txt", ".git"],
            install_hint="pip install basedpyright"),
        "typescript": ServerSpec(
            language="typescript", argv=["typescript-language-server", "--stdio"],
            extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"],
            root_markers=["tsconfig.json", "jsconfig.json", "package.json", ".git"],
            ready_timeout=60, edit_wait=2, idle_timeout=300,
            install_hint="npm i -g typescript-language-server (and TypeScript 5.x in the project)"),
        "csharp": ServerSpec(
            language="csharp", argv=["csharp-ls"], extensions=[".cs"],
            root_markers=["*.sln", "*.slnx", "*.csproj"],
            ready_timeout=90, edit_wait=2, query_timeout=15, idle_timeout=300, opt_in=True,
            install_hint="dotnet tool install -g csharp-ls"),
    }


# cmd.exe runs a .cmd/.bat shim and reads these in its arguments as its own syntax.
_CMD_SPECIAL = re.compile(r'[&|<>^%"\r\n]')


def resolve_command(spec, overrides=None):
    """(argv, None) to launch spec's server, or (None, reason). overrides maps language to a program path."""
    override = (overrides or {}).get(spec.language)
    if override:
        if not Path(override).is_file():
            return None, f"{spec.language} server path not found: {override}"
        found = str(override)
    else:
        found = shutil.which(spec.argv[0])
        if not found:
            hint = f"; install it: {spec.install_hint}" if spec.install_hint else ""
            return None, f"{spec.argv[0]} not found on PATH{hint}"
    args = list(spec.argv[1:])
    if os.name == "nt" and found.lower().endswith((".cmd", ".bat")):
        bad = next((a for a in args if _CMD_SPECIAL.search(a)), None)
        if bad is not None:
            return None, (f"{Path(found).name} runs through cmd.exe, which reads & | < > ^ % and quotes in its "
                          f"arguments ({bad!r}); point the override at the program itself")
        return ["cmd.exe", "/c", found, *args], None
    return [found, *args], None


def _up(root):
    root = Path(root).resolve()
    return [root, *root.parents]


def resolve_tsserver(root, configured=None):
    """(tsserver.js path, None) for typescript-language-server's initializationOptions.tsserver.path,
    or (None, reason). The global TypeScript 7 has no tsserver.js, so it is never used."""
    for folder in _up(root):
        candidate = folder / "node_modules" / "typescript" / "lib" / "tsserver.js"
        if candidate.is_file():
            return str(candidate), None
    if configured and Path(configured).is_file():
        return str(configured), None
    return None, "no tsserver.js found: install TypeScript 5.x in the project or set a tsserver path"


def _sdk_key(text):
    """(major, minor, feature band, patch) of an SDK version; 10.0.204 is band 2, patch 4."""
    # shortcut: prerelease suffixes are ignored (allowPrerelease not read), fine until someone pins a preview SDK.
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", text.strip())
    if not m:
        return None
    major, minor, third = (int(g) for g in m.groups())
    return major, minor, third // 100, third % 100


# rollForward: how many leading parts must match the pin, and whether the highest match wins.
_ROLL = {"patch": (3, False), "feature": (2, False), "minor": (1, False), "major": (0, False),
         "latestPatch": (3, True), "latestFeature": (2, True), "latestMinor": (1, True), "latestMajor": (0, True)}


def _default_run(argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False).stdout


def check_dotnet_sdk(root, run=_default_run):
    """(the SDK version global.json selects, None) or (None, reason). run(argv) returns stdout."""
    pin = roll = None
    for folder in _up(root):
        gj = folder / "global.json"
        if gj.is_file():
            try:
                sdk = json.loads(gj.read_text(encoding="utf-8-sig")).get("sdk") or {}
            except (OSError, ValueError, AttributeError) as e:
                return None, f"cannot read {gj}: {e}"
            pin, roll = sdk.get("version"), sdk.get("rollForward")
            break
    try:
        out = run(["dotnet", "--list-sdks"]) or ""
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"dotnet not available: {e}"
    installed = {}
    for line in out.splitlines():
        if line.strip():
            key = _sdk_key(line.split()[0])
            if key:
                installed[key] = line.split()[0]
    if not installed:
        return None, "no .NET SDK installed (dotnet --list-sdks is empty)"
    names = ", ".join(installed[k] for k in sorted(installed))
    if not pin:
        return installed[max(installed)], None
    want, roll = _sdk_key(pin), roll or "latestPatch"
    if want is None:
        return None, f"global.json pins an unreadable SDK version {pin!r}"
    if roll == "disable":
        found = [k for k in installed if k == want]
    elif roll in _ROLL:
        scope, latest = _ROLL[roll]
        found = [k for k in installed if k >= want and k[:scope] == want[:scope]]
        if found and not latest:
            if roll == "patch" and want in found:
                found = [want]
            else:
                band = min(k[:3] for k in found)  # lowest band at or above, then its latest patch
                found = [k for k in found if k[:3] == band]
    else:
        return None, f"global.json has an unknown rollForward {roll!r}"
    if not found:
        return None, f"global.json pins SDK {pin} (rollForward {roll}) but installed SDKs are {names}"
    return installed[max(found)], None


def find_solution(root):
    """The .sln or .slnx at root, or None."""
    # shortcut: the first by name when there are several; let the repo pick one if that comes up.
    found = sorted(p for p in Path(root).iterdir() if p.is_file() and p.suffix.lower() in (".sln", ".slnx"))
    return found[0] if found else None


# --- URIs and positions ---

def path_to_uri(path):
    return Path(path).resolve().as_uri()


def uri_key(uri):
    """A file URI as a comparable path: servers answer with file:///d%3A/... for file:///D:/..."""
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return uri
    path = unquote(parts.path)
    if os.name == "nt":
        if re.match(r"/[A-Za-z]:", path):
            path = path[1:]
        if parts.netloc:
            path = f"//{parts.netloc}{path}"
    return os.path.normcase(os.path.normpath(path))


def utf16_column(line_text, char_index):
    """The LSP (UTF-16) column of a str index."""
    return len(line_text[:char_index].encode("utf-16-le")) // 2


def char_index(line_text, utf16_col):
    """The str index of an LSP (UTF-16) column; inside a surrogate pair, the char after it."""
    units = 0
    for i, ch in enumerate(line_text):
        if units >= utf16_col:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(line_text)


def find_symbol(line_text, symbol, occurrence=1):
    """The str index of the occurrence-th whole-word symbol in line_text, or None."""
    pattern = r"(?<![\w$])" + re.escape(symbol) + r"(?![\w$])"
    for n, m in enumerate(re.finditer(pattern, line_text), 1):
        if n == occurrence:
            return m.start()
    return None


# --- framing: Content-Length header, then a UTF-8 JSON body ---

def encode_message(message):
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


def read_message(stream):
    """The next message from a binary stream, or None at EOF. Short reads are fine."""
    length = None
    while True:
        line = stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            if length is not None:
                break
            continue  # a blank line with no header yet: keep looking
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            try:
                length = int(value)
            except ValueError:
                length = None
    body = bytearray()
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            return None
        body += chunk
    return json.loads(body.decode("utf-8"))


# --- the client ---

LOG_LINES = 200


class LspError(Exception):
    """kind: timeout, dead (the server is gone), or error (it answered with an error; code holds its code)."""

    def __init__(self, kind, message, code=None):
        super().__init__(message)
        self.kind, self.message, self.code = kind, message, code


class _Slot:
    __slots__ = ("event", "reply")

    def __init__(self):
        self.event, self.reply = threading.Event(), None


def _reap(proc):
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        pass


def default_spawn(argv, cwd, env):
    """(proc, kill_tree): the server in its own process group, and a stop for it and all it started."""
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(argv, cwd=cwd, env=env, creationflags=flags, **pipes)

        def kill_tree():
            # tsserver and MSBuild hosts outlive their parent: always the whole tree.
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                pass
            _reap(proc)
    else:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True, **pipes)

        def kill_tree():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            _reap(proc)
    return proc, kill_tree


class LspClient:
    """One language server over stdio. start() spawns and initializes it; request() and notify() talk to it;
    a reader thread answers its requests and keeps diagnostics, progress and logs; close() stops it."""

    def __init__(self, spec_argv, root, *, spawn=default_spawn, settings=None, initialization_options=None,
                 clock=time.monotonic):
        self.argv, self.root = list(spec_argv), Path(root)
        self.spawn, self.clock = spawn, clock
        self.settings = settings or {}
        self.initialization_options = initialization_options or {}
        self.proc = self.kill_tree = None
        self.dead = None  # why it stopped, once it has
        self.server_capabilities = {}
        self.pull_diagnostics = False
        self.registrations = {}  # registration id -> {"method", "registerOptions"}
        self.diagnostics = {}  # uri_key -> {"uri", "version", "diagnostics", "seq"}
        self.diagnostics_seq = 0  # bumped on every publishDiagnostics
        self.progress = {}  # token -> {"title", "message", "percentage", "done"}
        self.logs = deque(maxlen=LOG_LINES)  # window/logMessage and showMessage
        self.stderr = deque(maxlen=LOG_LINES)
        self.dropped = None  # the last message that could not be handled
        self._lock = threading.RLock()
        self.changed = threading.Condition(self._lock)  # notified on diagnostics, progress and death
        self._pending = {}
        self._ids = itertools.count(1)
        self._outbox = queue.SimpleQueue()
        self._initialized = self._closed = False
        self._last_progress = None  # token of the newest progress update
        self._stderr_thread = None

    def folders(self):
        return [{"uri": path_to_uri(self.root), "name": self.root.name or str(self.root)}]

    def connect(self):
        """Spawn the server and start the reader, writer and stderr threads; start() also initializes."""
        self.proc, self.kill_tree = self.spawn(self.argv, str(self.root), None)
        self._stderr_thread = threading.Thread(target=self._drain, daemon=True)
        self._stderr_thread.start()
        threading.Thread(target=self._write, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def request(self, method, params=None, timeout=5):
        slot = _Slot()
        with self._lock:
            if self.dead:
                raise LspError("dead", self.dead)
            request_id = next(self._ids)
            self._pending[request_id] = slot
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._outbox.put(message)
        deadline = self.clock() + timeout
        try:
            while not slot.event.wait(0.05):
                if self.clock() >= deadline:
                    raise LspError("timeout", f"no answer to {method} in {timeout:g} s")
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
            if not slot.event.is_set() and not self.dead:
                # The writer drops it if it is still queued, and this cancel with it.
                self._outbox.put({"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": request_id}})
        reply = slot.reply
        if "_dead" in reply:
            raise LspError("dead", reply["_dead"])
        error = reply.get("error")
        if error is not None:
            raise LspError("error", f"{method}: {error.get('message')}", error.get("code"))
        return reply.get("result")

    def notify(self, method, params=None):
        if self.dead:
            raise LspError("dead", self.dead)
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._outbox.put(message)

    def _write(self):
        unsent = set()  # requests given up on while queued: their cancels stay unsent too
        while True:
            message = self._outbox.get()
            if message is None:
                try:
                    self.proc.stdin.close()
                except (OSError, ValueError):
                    pass
                return
            method = message.get("method")
            if method == "$/cancelRequest" and message["params"]["id"] in unsent:
                unsent.discard(message["params"]["id"])
                continue
            if method is not None and "id" in message:
                with self._lock:
                    given_up = message["id"] not in self._pending
                if given_up:
                    unsent.add(message["id"])
                    continue
            try:
                self.proc.stdin.write(encode_message(message))
                self.proc.stdin.flush()
            except (OSError, ValueError) as e:
                self._die(f"cannot write to the server: {e}" + self.tail())
                return

    def _drain(self):
        try:
            for raw in self.proc.stderr:
                self.stderr.append(raw.decode("utf-8", "replace").rstrip()[:500])
        except (OSError, ValueError):
            pass

    def tail(self):
        """The last stderr lines, for an error message."""
        return ("; stderr: " + " | ".join(list(self.stderr)[-5:])) if self.stderr else ""

    def _die(self, why):
        with self._lock:
            if self.dead:
                return
            self.dead = why
            for slot in self._pending.values():
                if not slot.event.is_set():
                    slot.reply = {"_dead": why}
                    slot.event.set()
            self.changed.notify_all()

    def _read(self):
        try:
            while True:
                try:
                    message = read_message(self.proc.stdout)
                except (json.JSONDecodeError, UnicodeDecodeError) as e:  # the frame is consumed: go on
                    self.dropped = f"unreadable message: {e}"[:300]
                    continue
                if message is None:
                    break
                self._route(message)
        except (OSError, ValueError):  # a closed pipe
            pass
        finally:
            try:
                code = self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = None
            if self._stderr_thread is not None:
                self._stderr_thread.join(1)  # its last stderr lines say why it exited
            self._die(f"the server exited (exit code {code})" + self.tail())

    def _route(self, message):
        try:
            if not isinstance(message, dict):
                return
            method = message.get("method")
            if isinstance(method, str):
                if "id" in message:
                    self._outbox.put({"jsonrpc": "2.0", "id": message["id"], **self._answer(method, message)})
                else:
                    self._notification(method, message.get("params") or {})
                return
            with self._lock:
                slot = self._pending.get(message.get("id"))
            if slot is not None:
                slot.reply = message
                slot.event.set()
        except Exception as e:  # one bad message must not stop the reader
            self.dropped = f"{str(message)[:200]}: {type(e).__name__}: {e}"

    def _answer(self, method, message):
        params = message.get("params") or {}
        if method == "workspace/configuration":
            return {"result": [self._setting(item.get("section")) for item in params.get("items", [])]}
        if method == "client/registerCapability":
            with self._lock:
                for reg in params.get("registrations", []):
                    self.registrations[reg["id"]] = {"method": reg["method"],
                                                     "registerOptions": reg.get("registerOptions")}
                    if reg["method"] == "textDocument/diagnostic":
                        self.pull_diagnostics = True
                self.changed.notify_all()
            return {"result": None}
        if method == "client/unregisterCapability":
            # shortcut: pull mode stays on once a server asked for it; no server seen drops it.
            with self._lock:
                for reg in params.get("unregisterations", []):  # sic: the spec's spelling
                    self.registrations.pop(reg.get("id"), None)
            return {"result": None}
        if method in ("window/workDoneProgress/create", "window/showMessageRequest"):
            return {"result": None}
        if method == "workspace/workspaceFolders":
            return {"result": self.folders()}
        return {"error": {"code": -32601, "message": f"Method not found: {method}"}}

    def _setting(self, section):
        """settings at a dotted section (python.analysis), the whole of it with none, else None."""
        if not section:
            return self.settings or None
        if section in self.settings:
            return self.settings[section]
        value = self.settings
        for part in section.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value

    def _notification(self, method, params):
        if method == "textDocument/publishDiagnostics":
            with self._lock:
                self.diagnostics_seq += 1
                self.diagnostics[uri_key(params["uri"])] = {
                    "uri": params["uri"], "version": params.get("version"),
                    "diagnostics": params.get("diagnostics") or [], "seq": self.diagnostics_seq}
                self.changed.notify_all()
        elif method == "$/progress":
            value = params.get("value") or {}
            kind = value.get("kind")
            if kind not in ("begin", "report", "end"):
                return  # partial results, not work-done progress
            with self._lock:
                token = str(params.get("token"))
                if kind == "begin":
                    # Servers make a token per task: forget finished ones but the newest.
                    for old in [t for t, e in self.progress.items() if e["done"] and t != self._last_progress]:
                        del self.progress[old]
                    self.progress[token] = {"title": value.get("title") or "", "message": "", "percentage": None}
                entry = self.progress.setdefault(token, {"title": "", "message": "", "percentage": None})
                for key in ("message", "percentage"):
                    if value.get(key) is not None:
                        entry[key] = value[key]
                entry["done"] = kind == "end"
                self._last_progress = token
                self.changed.notify_all()
        elif method in ("window/logMessage", "window/showMessage"):
            kind = {1: "error", 2: "warning", 3: "info", 4: "log"}.get(params.get("type"), "log")
            self.logs.append(f"{kind}: {params.get('message')}"[:500])
            with self._lock:
                self.changed.notify_all()

    def progress_active(self):
        with self._lock:
            return any(not entry["done"] for entry in self.progress.values())

    def progress_text(self):
        """'title: message' of the work in progress, else of the last progress seen; '' with none."""
        with self._lock:
            active = [e for e in self.progress.values() if not e["done"]]
            if not active and self._last_progress in self.progress:
                active = [self.progress[self._last_progress]]
            return "; ".join(": ".join(p for p in (e["title"], e["message"]) if p) for e in active)

    def wait_for(self, predicate, timeout):
        """predicate() once it is true, or its last value after timeout (by self.clock); wakes on changes."""
        deadline = self.clock() + timeout
        with self._lock:
            while True:
                value = predicate()
                if value or self.dead or self.clock() >= deadline:
                    return value
                self.changed.wait(0.05)

    def _initialize_params(self):
        return {
            "processId": os.getpid(),
            "clientInfo": {"name": "localforge"},
            "rootUri": path_to_uri(self.root),
            "rootPath": str(self.root),
            "workspaceFolders": self.folders(),
            "initializationOptions": self.initialization_options,
            "capabilities": {
                "general": {"positionEncodings": ["utf-16"]},
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": False},
                    "publishDiagnostics": {"versionSupport": True},
                    "diagnostic": {"dynamicRegistration": True},
                    "definition": {}, "references": {}, "implementation": {}, "callHierarchy": {},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                },
                "window": {"workDoneProgress": True},
                "workspace": {"configuration": True, "workspaceFolders": True, "symbol": {}},
            },
        }

    def start(self, timeout=15):
        """Spawn, initialize and send initialized; returns the server capabilities. Raises LspError."""
        self.connect()
        try:
            result = self.request("initialize", self._initialize_params(), timeout) or {}
        except LspError:
            self.close()
            raise
        self._initialized = True
        self.server_capabilities = result.get("capabilities") or {}
        if self.server_capabilities.get("diagnosticProvider"):
            self.pull_diagnostics = True
        self.notify("initialized", {})
        return self.server_capabilities

    def close(self):
        """shutdown (2 s), exit, up to 2 s to go, then the process tree. Never hangs."""
        if self.proc is None or self._closed:
            return
        self._closed = True
        if self._initialized and not self.dead:
            try:
                self.request("shutdown", None, 2)
            except LspError:
                pass
            try:
                self.notify("exit")
            except LspError:
                pass
        self._outbox.put(None)  # the writer closes stdin once the rest is out
        self._die("closed")
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        self.kill_tree()
