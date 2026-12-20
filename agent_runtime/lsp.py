"""Language-server (LSP) client: server specs, command resolution, positions and a stdio JSON-RPC client.

LspManager runs one LspClient per (language, root): lazy start, idle stop, crash restart,
document sync and the query operations.
"""
import bisect
import difflib
import hashlib
import itertools
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sysconfig
import threading
import time
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .job import adopt as job_adopt
from .job import track as job_track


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
    diag_settle: float = 0.5  # a pull sent this long after a change is fresh, refresh or not
    query_timeout: float = 5
    idle_timeout: float = 600
    install_hint: str = ""
    opt_in: bool = False  # off unless the repo turns it on


def default_specs():
    return {
        "python": ServerSpec(
            language="python", argv=["basedpyright-langserver", "--stdio"], extensions=[".py", ".pyi"],
            root_markers=["pyproject.toml", "setup.cfg", "setup.py", "requirements.txt", ".git"],
            diag_settle=1.0, install_hint="pip install basedpyright, or pip install localforge-mcp[lsp] "
                                          "(pip install -e .[lsp] in a clone) into LocalForge's own venv"),
        "typescript": ServerSpec(
            language="typescript", argv=["typescript-language-server", "--stdio"],
            extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"],
            root_markers=["tsconfig.json", "jsconfig.json", "package.json", ".git"],
            ready_timeout=60, edit_wait=2, idle_timeout=300,
            install_hint="npm i -g typescript-language-server, plus TypeScript 5.x in the project "
                         "or a TypeScript 5 tsserver.js in the lsp_tsserver config key"),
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
        # LocalForge's own scripts folder first: pip install localforge-mcp[lsp] into its venv is enough.
        found = shutil.which(spec.argv[0], path=sysconfig.get_path("scripts")) or shutil.which(spec.argv[0])
        if not found:
            hint = f"; install it: {spec.install_hint}" if spec.install_hint else ""
            return None, f"{spec.argv[0]} not found on PATH{hint}"
    args = list(spec.argv[1:])
    if os.name == "nt" and found.lower().endswith((".cmd", ".bat")):
        if _CMD_SPECIAL.search(found) or (" " in found and re.search(r"[()@]", found)):
            return None, (f"{found} runs through cmd.exe, which misreads & | < > ^ % and quotes in its path, and "
                          f"( ) @ in a path with spaces; point the override at the program itself")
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
    return None, ("no tsserver.js found: install TypeScript 5.x in the project, or set the lsp_tsserver config key "
                  "to a TypeScript 5 tsserver.js")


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
    return subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=20,
                          check=False).stdout


# global.json may hold // and /* */ comments; strings are matched first so they stay whole.
_JSON_COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)


def check_dotnet_sdk(root, run=_default_run):
    """(the SDK version global.json selects, None) or (None, reason). run(argv) returns stdout."""
    pin = roll = None
    for folder in _up(root):
        gj = folder / "global.json"
        if gj.is_file():
            try:
                text = _JSON_COMMENT.sub(lambda m: m.group(0) if m.group(0)[0] == '"' else " ",
                                         gj.read_text(encoding="utf-8-sig"))
                sdk = json.loads(text).get("sdk") or {}
            except (OSError, ValueError, AttributeError) as e:
                return None, f"cannot read {gj}: {e}"
            if not isinstance(sdk, dict):
                return None, f"{gj}: sdk is not an object"
            pin, roll = sdk.get("version"), sdk.get("rollForward")
            if not isinstance(pin, (str, type(None))) or not isinstance(roll, (str, type(None))):
                return None, f"{gj}: sdk.version and sdk.rollForward must be strings"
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
    want, roll = _sdk_key(pin), roll or "patch"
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


def uri_to_path(uri):
    """A file URI's path with its case kept (drive letter upper-cased), or None for other schemes."""
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return None
    path = unquote(parts.path)
    if os.name == "nt":
        if re.match(r"/[A-Za-z]:", path):
            path = path[1].upper() + path[2:]
        if parts.netloc and parts.netloc.lower() != "localhost":
            path = f"//{parts.netloc}{path}"
    return os.path.normpath(path)


def uri_key(uri):
    """A file URI as a comparable path: servers answer with file:///d%3A/... for file:///D:/..."""
    path = uri_to_path(uri)
    return uri if path is None else os.path.normcase(path)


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


class FramingError(ValueError):
    """The stream lost its framing: nothing after it can be trusted."""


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
                raise FramingError(f"bad Content-Length {value[:40]!r}") from None
    body = bytearray()
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            return None
        body += chunk
    return json.loads(body.decode("utf-8"))


# --- the client ---

LOG_LINES = 200
MAX_QUEUED = 1000  # outgoing messages; more means the server stopped reading its input


class LspError(Exception):
    """kind: timeout, dead (the server is gone), error (it answered with an error; code holds its code), or busy
    (the manager gave up waiting for a lock)."""

    def __init__(self, kind, message, code=None):
        super().__init__(message)
        self.kind, self.message, self.code = kind, message, code


def _encode(message):
    """encode_message, with a value JSON or UTF-8 can't carry as an LspError for the caller alone."""
    try:
        return encode_message(message)
    except (TypeError, ValueError) as e:  # UnicodeEncodeError is a ValueError
        raise LspError("error", f"cannot encode {message.get('method')}: {e}") from None


class _Slot:
    __slots__ = ("event", "reply")

    def __init__(self):
        self.event, self.reply = threading.Event(), None


def _close_quietly(pipes):
    for pipe in pipes:
        try:
            pipe.close()
        except (OSError, ValueError):
            pass


def _reap(proc):
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        pass
    # Off-thread: closing a pipe that a blocked reader holds waits for that read to end.
    pipes = [p for p in (proc.stdin, proc.stdout, proc.stderr) if p is not None]
    threading.Thread(target=_close_quietly, args=(pipes,), daemon=True).start()


def default_spawn(argv, cwd, env):
    """(proc, kill_tree): the server in its own process group, and a stop for it and all it started."""
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(argv, cwd=cwd, env=env, creationflags=flags, **pipes)
        job_adopt(proc.pid)  # dies with LocalForge, however that ends
        job = job_track(proc.pid)  # reaches tsserver and MSBuild hosts even after their parent exited

        def kill_tree():
            # Both: taskkill /T follows parent links but only while the root lives; the job also reaches
            # orphans, but misses what a launcher .exe started before job_track ran.
            if proc.poll() is None:
                try:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.SubprocessError):
                    pass
            if job is not None:
                job.terminate()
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

    def __init__(self, argv, root, *, spawn=default_spawn, settings=None, initialization_options=None,
                 clock=time.monotonic):
        self.argv, self.root = list(argv), Path(root)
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
        self.diagnostics_refreshed = 0  # bumped on every workspace/diagnostic/refresh
        self.diagnostics_refreshed_at = 0.0  # self.clock() at the last one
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
        with self._lock:  # close() takes it too: a close before the spawn means no spawn
            if self._closed:
                raise LspError("dead", "closed before it started")
            try:
                proc, kill_tree = self.spawn(self.argv, str(self.root), None)
            except Exception as e:  # noqa: BLE001 - OSError, or ValueError for a bad argument
                self._die(f"cannot start {self.argv[0]}: {e}")
                raise LspError("dead", self.dead) from None
            self.kill_tree = kill_tree  # before proc: a closer that sees proc calls kill_tree
            self.proc = proc
        self._stderr_thread = threading.Thread(target=self._drain, daemon=True)
        self._stderr_thread.start()
        threading.Thread(target=self._write, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def request(self, method, params=None, timeout=5):
        slot = _Slot()
        with self._lock:
            request_id = next(self._ids)
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        data = _encode(message)
        with self._lock:
            if self.dead:
                raise LspError("dead", self.dead)
            self._pending[request_id] = slot
        self._put(data, request_id)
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
                cancel = {"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": request_id}}
                self._outbox.put((encode_message(cancel), None, request_id))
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
        self._put(_encode(message))

    def _put(self, data, request_id=None):
        if self._outbox.qsize() >= MAX_QUEUED:
            self._die("the server stopped reading its input" + self.tail())
            raise LspError("dead", self.dead)
        self._outbox.put((data, request_id, None))

    def _write(self):
        """Writes queued (bytes, request id, id a cancel is for); skips requests given up on while queued."""
        unsent = set()  # those requests: their cancels stay unsent too
        while True:
            item = self._outbox.get()
            if item is None:
                try:
                    self.proc.stdin.close()
                except (OSError, ValueError):
                    pass
                return
            data, request_id, cancels = item
            if cancels in unsent:
                unsent.discard(cancels)
                continue
            if request_id is not None:
                with self._lock:
                    given_up = request_id not in self._pending
                if given_up:
                    unsent.add(request_id)
                    continue
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except Exception as e:  # noqa: BLE001 - any failure here means the pipe is unusable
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
        except FramingError as e:
            self._die(f"bad framing from the server: {e}" + self.tail())
            self.kill_tree()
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
                    try:
                        data = encode_message({"jsonrpc": "2.0", "id": message["id"], **self._answer(method, message)})
                    except Exception:  # noqa: BLE001 - malformed params: answer, or the server waits forever
                        data = encode_message({"jsonrpc": "2.0", "id": message["id"],
                                               "error": {"code": -32602, "message": "Invalid params"}})
                    self._outbox.put((data, None, None))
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
        if not isinstance(params, dict):
            raise ValueError("params is not an object")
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
        if method.startswith("workspace/") and method.endswith("/refresh"):
            if method == "workspace/diagnostic/refresh":  # pulled diagnostics are stale: pull again
                with self._lock:
                    self.diagnostics_refreshed += 1
                    self.diagnostics_refreshed_at = self.clock()
                    self.changed.notify_all()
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
                key, version = uri_key(params["uri"]), params.get("version")
                old = self.diagnostics.get(key)
                if old and None not in (version, old["version"]) and version < old["version"]:
                    return  # a late push for an older version must not hide the newer set
                self.diagnostics_seq += 1
                self.diagnostics[key] = {
                    "uri": params["uri"], "version": version,
                    "diagnostics": params.get("diagnostics") or [], "seq": self.diagnostics_seq}
                self.changed.notify_all()
        elif method == "$/progress":
            value = params.get("value") or {}
            kind = value.get("kind")
            if kind not in ("begin", "report", "end"):
                return  # partial results, not work-done progress
            with self._lock:
                token = str(params.get("token"))
                if kind != "begin" and token not in self.progress:
                    return  # only begin makes a token
                if kind == "begin":
                    # Servers make a token per task: forget finished ones but the newest.
                    for old in [t for t, e in self.progress.items() if e["done"] and t != self._last_progress]:
                        del self.progress[old]
                    self.progress[token] = {"title": value.get("title") or "", "message": "", "percentage": None}
                entry = self.progress.setdefault(token, {"title": "", "message": "", "percentage": None})
                for key in ("message", "percentage"):
                    if value.get(key) is not None:
                        entry[key] = value[key]
                entry["done"] = kind == "end" or (kind == "report" and entry.get("done", False))
                self._last_progress = token
                self.changed.notify_all()
        elif method in ("window/logMessage", "window/showMessage"):
            kind = {1: "error", 2: "warning", 3: "info", 4: "log"}.get(params.get("type"), "log")
            self.logs.append(f"{kind}: {params.get('message')}"[:500])
            with self._lock:
                self.changed.notify_all()

    def close_document(self, uri):
        """didClose, and forget the file's pushed diagnostics."""
        self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        with self.changed:  # the reader thread writes diagnostics under this lock
            self.diagnostics.pop(uri_key(uri), None)

    def check_exited(self):
        """Mark the client dead when its process exited though EOF never came; returns dead."""
        code = self.proc.poll() if self.proc is not None else None
        if not self.dead and code is not None:
            # shortcut: a child can keep the pipes open after the root exits, so EOF never comes; an op
            # already waiting then times out instead of failing at once.
            self._die(f"the server exited (exit code {code})" + self.tail())
        return self.dead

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
        with self._lock:
            done, self._closed = self._closed or self.proc is None, True
        if done:
            return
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


# --- the server manager: one client per (language, root), started on first use ---

LANGUAGE_IDS = {".py": "python", ".pyi": "python", ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
                ".tsx": "typescriptreact", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
                ".jsx": "javascriptreact", ".cs": "csharp"}


class LspInputError(ValueError):
    """A request refused before any server is asked: bad position, missing file, nothing to pick a server."""


MAX_LOCATIONS = 100
MAX_NEW_ERRORS = 20
CRASH_EPISODE = 600  # seconds after an episode's first death; a death past it starts a new episode
MAX_FILE_BYTES = 5_000_000  # bigger files are refused: servers refuse them too, and the encode holds the lock


def _shaped(shape, *args):
    """shape(*args) on a server reply; a reply of the wrong shape is LspError error "unexpected reply"."""
    try:
        return shape(*args)
    except LspInputError:
        raise
    except (TypeError, AttributeError, KeyError, IndexError, ValueError) as e:
        raise LspError("error", f"unexpected reply: {type(e).__name__}: {e}") from None


def _split_lines(text):
    return re.split(r"\r\n|\r|\n", text)  # LSP's line ends; str.splitlines also splits on \f, \x1c and more


def _check_size(path, text):
    """LspInputError when text is over MAX_FILE_BYTES in UTF-8 (encoded only when it might be)."""
    if len(text) * 4 <= MAX_FILE_BYTES:  # 4 bytes per character at most
        return
    size = len(text.encode("utf-8", "surrogatepass"))
    if size > MAX_FILE_BYTES:
        raise LspInputError(f"{path} is too big for the language server: {size / 1e6:.1f} MB")


def _position(text, line, symbol=None, column=None, occurrence=1):
    """The LSP position of 1-based line and a symbol on it or a 1-based column, else LspInputError."""
    lines = _split_lines(text)
    if not isinstance(line, int) or not 1 <= line <= len(lines):
        raise LspInputError(f"line {line} is out of range: the file has {len(lines)} lines")
    line_text = lines[line - 1]
    shown = repr(line_text.strip()[:120])
    if symbol:
        index = find_symbol(line_text, symbol, occurrence)
        if index is None:
            nth = f" (occurrence {occurrence})" if occurrence != 1 else ""
            raise LspInputError(f"{symbol!r}{nth} is not on line {line}: {shown}")
    elif column is not None:
        if not isinstance(column, int) or not 1 <= column <= len(line_text) + 1:
            raise LspInputError(f"column {column} is out of range on line {line}: {shown}")
        index = column - 1
    else:
        raise LspInputError("give a symbol on the line or a column")
    return {"line": line - 1, "character": utf16_column(line_text, index)}


def _line_reader():
    """line(path, n) -> the 0-based line n of path from disk or None; each file is read once."""
    cache = {}

    def line(path, n):
        if path not in cache:
            try:
                cache[path] = _split_lines(Path(path).read_bytes().decode("utf-8-sig", "replace"))
            except OSError:
                cache[path] = None
        lines = cache[path]
        return lines[n] if lines is not None and 0 <= n < len(lines) else None
    return line


def _place(uri, position, line_of):
    """{path, line, column, preview}: 1-based, column in characters, preview the target line from disk."""
    path = uri_to_path(uri)
    line, character = position.get("line", 0), position.get("character", 0)
    text = line_of(path, line) if path else None
    if text is None:
        return {"path": path or uri, "line": line + 1, "column": character + 1, "preview": None}
    return {"path": path, "line": line + 1, "column": char_index(text, character) + 1,
            "preview": text.strip()[:200]}


def _locations(result, line_of):
    """Location, Location[] or LocationLink[] as places: deduplicated and sorted on the raw position, at most
    MAX_LOCATIONS; only the kept ones are placed, since each place reads its file."""
    items = result if isinstance(result, list) else [result] if result else []
    raw = {}
    for item in items:
        uri = item.get("targetUri") or item.get("uri")
        where = item.get("targetSelectionRange") or item.get("targetRange") or item.get("range") or {}
        start = where.get("start") or {}
        if uri:  # uri_key folds case on Windows, so one file is one key
            raw.setdefault((uri_key(uri), start.get("line", 0), start.get("character", 0)), (uri, start))
    places = [_place(uri, start, line_of) for uri, start in (raw[k] for k in sorted(raw)[:MAX_LOCATIONS])]
    return {"locations": places, "total": len(raw), "truncated": len(raw) > MAX_LOCATIONS}


SYMBOL_KINDS = ("file module namespace package class method property field constructor enum interface function "
                "variable constant string number boolean array object key null enum_member struct event operator "
                "type_parameter").split()


def _kind(number):
    return SYMBOL_KINDS[number - 1] if isinstance(number, int) and 1 <= number <= len(SYMBOL_KINDS) else str(number)


def _hover_text(contents):
    """MarkupContent, MarkedString or a list of them as plain text, code fences dropped, at most 2000 chars."""
    parts = contents if isinstance(contents, list) else [contents]
    texts = [p if isinstance(p, str) else (p or {}).get("value") or "" for p in parts]
    text = "\n\n".join(t.strip() for t in texts if t.strip())
    return re.sub(r"^[ \t]*```.*(\n|$)", "", text, flags=re.M).strip()[:2000]


def _flatten(symbols, depth=0, out=None):
    """DocumentSymbol trees (depth first) or SymbolInformation lists as one list, lines 1-based."""
    out = [] if out is None else out
    for sym in symbols or []:
        where = sym.get("range") or (sym.get("location") or {}).get("range") or {}
        out.append({"depth": depth, "name": sym.get("name"), "kind": _kind(sym.get("kind")),
                    "detail": sym.get("detail") or sym.get("containerName") or "",
                    "line": (where.get("start") or {}).get("line", 0) + 1,
                    "end_line": (where.get("end") or {}).get("line", 0) + 1})
        _flatten(sym.get("children"), depth + 1, out)
    return out


SEVERITIES = ("error", "warning", "information", "hint")
MAX_KEPT = 200  # non-error diagnostics a record keeps; every error stays, check_edit needs them


def _severity(d):
    severity = d.get("severity")  # LSP leaves a missing one to the client: an error, as editors do
    return SEVERITIES[severity - 1] if severity in (1, 2, 3, 4) else "error"


def _kept(items):
    """A record's items, counts and total: every error and the MAX_KEPT most severe others, counted before the cut."""
    counts = Counter(_severity(d) for d in items)
    rest = sorted((d for d in items if _severity(d) != "error"), key=lambda d: SEVERITIES.index(_severity(d)))
    return {"items": [d for d in items if _severity(d) == "error"] + rest[:MAX_KEPT],
            "counts": {k: counts[k] for k in SEVERITIES}, "total": len(items)}


def _diag_entries(items, text):
    """LSP diagnostics as entries, 1-based, columns in characters of text (what the server saw); errors first."""
    lines = _split_lines(text or "")
    out = []
    for d in items or []:
        where = d.get("range") or {}
        start, end = where.get("start") or {}, where.get("end") or {}
        n = start.get("line", 0)
        line_text = lines[n] if 0 <= n < len(lines) else ""
        out.append({"severity": _severity(d),
                    "line": n + 1, "column": char_index(line_text, start.get("character", 0)) + 1,
                    "end_line": end.get("line", n) + 1, "message": str(d.get("message", ""))[:500],
                    "code": d.get("code"), "source": d.get("source")})
    out.sort(key=lambda e: (e["severity"] != "error", e["line"], e["column"]))
    return out


MAX_DIFF_LINES = 1_000  # a changed middle longer on either side skips check_edit's drifted-message pairing
MAX_DIFF_COST = 100_000  # old middle x new middle lines: a bigger product skips it too (autojunk bounds repeats, not size)
PREFETCH_WORKERS = 2  # prefetch threads per manager; each can pull for up to ready_timeout
IGNORED_PARTS = {".git", "node_modules", ".venv", "venv", "__pycache__", "site-packages"}  # never prefetched


def _line_map(old_lines, new_lines):
    """{old line: new line}, 1-based, for the lines difflib finds unchanged between the two texts.
    The common prefix and suffix map as they are; only the middle between them is diffed."""
    n = min(len(old_lines), len(new_lines))
    pre = 0
    while pre < n and old_lines[pre] == new_lines[pre]:
        pre += 1
    suf = 0
    while suf < n - pre and old_lines[-1 - suf] == new_lines[-1 - suf]:
        suf += 1
    old_mid, new_mid = old_lines[pre:len(old_lines) - suf], new_lines[pre:len(new_lines) - suf]
    if len(old_mid) > MAX_DIFF_LINES or len(new_mid) > MAX_DIFF_LINES:
        return {}  # shortcut: no pairing past 1,000 changed lines (difflib is cubic at worst); window it if needed
    if len(old_mid) * len(new_mid) > MAX_DIFF_COST:
        return {}  # autojunk only looks at the new middle: an old one of 1,000 lines against 199 ran unjunked, 1.2 s
    out = {k + 1: k + 1 for k in range(pre)}
    out.update((len(old_lines) - k, len(new_lines) - k) for k in range(suf))
    # autojunk: lines in over 1% of a 200+ line new middle (braces, blank lines) seed no match, so repeated lines
    # can't go cubic (1,000 lines of "}": 21 s without it); the two caps bound the rest, the worst measured case ~0.3 s
    for tag, i1, i2, j1, _ in difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=True).get_opcodes():
        if tag == "equal":
            out.update((pre + i1 + k + 1, pre + j1 + k + 1) for k in range(i2 - i1))
    # a junked line (`}`, `return None`) with every neighbour changed matches nothing: pair it by index when equal
    # and the map stays monotonic: the nearest mapped old line above lands above it, the one below lands below it.
    # That also keeps a new line another old line took out of the pairing.
    olds = sorted(out)
    for i in range(pre, min(len(old_lines) - suf, len(new_lines))):
        lineno = i + 1
        if lineno in out or old_lines[i] != new_lines[i]:
            continue
        k = bisect.bisect_left(olds, lineno)
        if (k and out[olds[k - 1]] >= lineno) or (k < len(olds) and out[olds[k]] <= lineno):
            continue
        out[lineno] = lineno
        olds.insert(k, lineno)
    return out


def _key(path):
    return uri_key(path_to_uri(path))


def _digest(text):
    return hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()


def _disk_differs(doc):
    """True when the disk no longer holds doc's open text: changed, gone or too big."""
    try:
        path = Path(uri_to_path(doc["uri"]))
        if path.stat().st_size > MAX_FILE_BYTES:
            return True
        return _digest(path.read_bytes().decode("utf-8-sig", "replace")) != doc["hash"]
    except (OSError, TypeError):
        return True


def _inside(path, root):
    path, root = _key(path), _key(root)
    return path == root or path.startswith(root.rstrip("\\/") + os.sep)


def _has_marker(folder, marker):
    if any(c in marker for c in "*?["):
        return any(folder.glob(marker))
    return (folder / marker).exists()


class _Server:
    """The manager's record of one (language, root) server."""

    def __init__(self, spec, root):
        self.spec, self.language, self.root = spec, spec.language, root
        self.client = None
        self.state = "stopped"  # stopped, starting, running (ready or loading), unavailable, failed
        self.reason = None
        self.crashes = 0
        self.crashed_at = 0  # when the current crash episode's first death was noticed
        self.launches = 0  # bumped per launch: a launch thread whose number is old gives up
        self.started_at = self.last_used = 0
        self.stderr = []  # stderr tail kept from a client that is gone
        self.docs = OrderedDict()  # uri_key -> {uri, version, hash, text, last_used}, least recent first
        self.floor = OrderedDict()  # uri_key -> last version sent before a close: a reopen goes above it
        # Bumped by every change other files may see (a didChange, a didOpen of memory text, files_changed);
        # marks are the last one's {at, refreshed, seq, epoch}, as each doc keeps its own last change's.
        self.epoch, self.marks = 0, {"at": 0.0, "refreshed": 0, "seq": 0, "epoch": 0}
        # check_edits on one server run one at a time: another check's change would look like this one's
        self.check_lock = threading.Lock()


class _DocLock:
    """One file's re-entrant lock, with the number of threads holding or waiting for it."""

    def __init__(self):
        self.lock, self.users = threading.RLock(), 0


class LspManager:
    """Language servers for files under workspace_roots, started lazily and stopped when idle.
    Ops never wait for a server that is still starting unless given wait seconds."""

    def __init__(self, workspace_roots, *, specs=None, overrides=None, tsserver=None, opt_in=None,
                 spawn=default_spawn, run=_default_run, clock=time.monotonic, max_open=200):
        self.roots = [Path(r).resolve() for r in workspace_roots]
        self.specs = default_specs() if specs is None else specs
        self.overrides, self.tsserver = overrides or {}, tsserver
        self.opt_in = {lang: [Path(p).resolve() for p in paths] for lang, paths in (opt_in or {}).items()}
        self.spawn, self.run, self.clock, self.max_open = spawn, run, clock, max_open
        self._servers = {}  # (language, root key) -> _Server
        self._lock = threading.RLock()
        self._closers = []  # threads running client.close()
        self._doc_locks = {}  # uri_key -> _DocLock while held or awaited: one file's ops run one at a time
        self._prefetching = set()  # uri_keys with a prefetch worker running
        self._closed = threading.Event()
        idle = min((s.idle_timeout for s in self.specs.values()), default=600)
        threading.Thread(target=self._reaper, args=(min(30, max(0.5, idle / 2)),), daemon=True).start()

    def route(self, path):
        """(spec, root) for a file, or (None, reason)."""
        path = Path(path).resolve()
        ext = path.suffix.lower()
        spec = next((s for s in self.specs.values() if ext in [e.lower() for e in s.extensions]), None)
        if spec is None:
            return None, f"no language server for {ext or path.name}"
        enclosing = max((r for r in self.roots if _inside(path, r)), key=lambda r: len(r.parts), default=None)
        if enclosing is None:  # outside every workspace root: the nearest marker up to the drive root
            for folder in [path.parent, *path.parent.parents]:
                if any(_has_marker(folder, m) for m in spec.root_markers):
                    return spec, folder
            return spec, path.parent
        child = None
        for folder in [path.parent, *path.parent.parents]:
            if any(_has_marker(folder, m) for m in spec.root_markers):
                return spec, folder
            if _key(folder) == _key(enclosing):
                break
            child = folder
        # No marker up to the read root: use the root's top folder that holds the file, so a root holding
        # several repos (workspace_root set to their parent) never becomes one server over all of them.
        return spec, child or enclosing

    def ensure(self, path, wait=0):
        """Start the file's server if needed: ok once it is ready, else a starting or unavailable result."""
        s, _, early = self._acquire(path, wait)
        return early or {"status": "ok", "language": s.language, "root": str(s.root), "state": "ready"}

    def _acquire(self, path, wait=0, target=None):
        """(server, client, None) once path's (or target's (spec, root)) server is ready, else
        (None, None, a result). Ops talk only to that client: a restart may replace s.client."""
        spec, root = target or self.route(path)
        if spec is None:
            return None, None, {"status": "unavailable", "language": None, "root": None, "state": "unavailable",
                                "reason": root}
        base = {"language": spec.language, "root": str(root)}
        if spec.opt_in and not any(_inside(root, p) for p in self.opt_in.get(spec.language, [])):
            return None, None, {"status": "unavailable", **base, "state": "unavailable",
                                "reason": f"{spec.language} is opt-in: add this repo to the lsp opt_in list for it"}
        with self._lock:
            if self._closed.is_set():
                return None, None, {"status": "unavailable", **base, "state": "unavailable",
                                    "reason": "the language servers are shut down"}
            s = self._servers.setdefault((spec.language, _key(root)), _Server(spec, root))
            self._check_crash(s)
            if s.state == "stopped":
                try:
                    argv, init, reason = self._resolve(s)  # milliseconds: a missing server is unavailable at once
                except Exception as e:  # noqa: BLE001 - e.g. an unreadable root: this call only, the next resolves again
                    return None, None, {"status": "unavailable", **base, "state": "unavailable",
                                        "reason": f"{type(e).__name__}: {e}", "stderr": s.stderr}
                if reason:
                    s.state, s.reason = "unavailable", reason
                else:
                    s.state, s.reason = "starting", None
                    s.launches += 1
                    threading.Thread(target=self._launch, args=(s, s.launches, argv, init), daemon=True).start()
        if wait:
            self._wait_ready(s, wait)
        with self._lock:  # one hold with the state check, so a reap can't slip in between
            state = self._state(s)
            s.last_used = self.clock()  # any use, ready or not, keeps the reaper off
            client = s.client
        if state == "ready":
            return s, client, None
        if state in ("unavailable", "failed"):
            return None, None, {"status": "unavailable", **base, "state": state, "reason": s.reason,
                                "stderr": s.stderr}
        return None, None, {"status": "starting", **base, "state": state,
                            "progress": client.progress_text() if client else ""}

    def _resolve(self, s):
        """(argv, initialization options, None) for s's server, or (None, None, reason). Cheap: no dotnet.
        A reason sticks until restart(); an exception is the caller's, for one call."""
        argv, reason = resolve_command(s.spec, self.overrides)
        init = json.loads(json.dumps(s.spec.initialization_options))  # a copy per server
        if argv and s.language == "typescript":
            ts, reason = resolve_tsserver(s.root, self.tsserver)
            init.setdefault("tsserver", {})["path"] = ts
        return argv, init, reason

    def _launch(self, s, launch, argv, init):
        """On its own thread: csharp's SDK check (it runs dotnet, seconds), then start the client with what
        _resolve gave. A check error leaves s unavailable, a start error failed, each with a reason."""
        spec, root, reason = s.spec, s.root, None
        try:
            if spec.language == "csharp":
                _, reason = check_dotnet_sdk(root, self.run)
                solution = None if reason else find_solution(root)
                if solution:
                    argv = argv + ["--solution", str(solution)]
        except Exception as e:  # noqa: BLE001 - e.g. an unreadable root: the server must not stay starting
            reason = f"{type(e).__name__}: {e}"
        with self._lock:
            if s.state != "starting" or s.launches != launch or self._closed.is_set():
                return  # stopped or shut down meanwhile
            if reason:
                s.state, s.reason = "unavailable", reason
                return
            client = LspClient(argv, root, spawn=self.spawn, settings=spec.settings,
                               initialization_options=init, clock=self.clock)
            s.client, s.started_at = client, self.clock()
            s.last_used = s.started_at
        self._boot(s, client)

    def _boot(self, s, client):
        try:
            client.start(s.spec.startup_timeout)
        except Exception as e:  # noqa: BLE001 - LspError, or a bad reply such as a non-dict initialize result
            why = e.message if isinstance(e, LspError) else f"{type(e).__name__}: {e}"
            with self._lock:
                if s.client is client:
                    s.client, s.state = None, "failed"
                    s.reason, s.stderr = f"start failed: {why}", list(client.stderr)[-5:]
            self._close_later(client, _key(s.root))  # start() closes only on an LspError
            return
        with self._lock:
            if s.client is client:
                s.state = "running"
                return
        self._close_later(client, _key(s.root))  # stopped while it started

    def _close_later(self, client, key):
        """client.close() on its own thread (it can take ~5 s), tagged with its server's root key; close_all and
        stop_under wait for it."""
        closer = threading.Thread(target=client.close, daemon=True)
        closer.root_key = key
        closer.start()
        with self._lock:
            self._closers = [t for t in self._closers if t.is_alive()] + [closer]

    def _state(self, s):
        """ready, or loading while a progress token is open (until ready_timeout after the start)."""
        with self._lock:
            self._check_crash(s)
            if s.state != "running":
                return s.state
            if s.client.progress_active() and self.clock() - s.started_at < s.spec.ready_timeout:
                return "loading"
            return "ready"

    def _wait_ready(self, s, wait):
        deadline = self.clock() + min(wait, s.spec.ready_timeout)
        while True:
            state = self._state(s)
            if state not in ("starting", "loading") or self.clock() >= deadline:
                return state
            s.last_used = self.clock()  # a waiting caller is a use
            time.sleep(0.05)

    def _check_crash(self, s):
        """Under the lock: a running client that died restarts once; a second death is failed until restart()."""
        client = s.client
        if client is None or s.state != "running":
            return
        if not client.check_exited():
            return
        now = self.clock()
        if s.crashes and now - s.crashed_at >= CRASH_EPISODE:  # the episode's first death was long ago
            s.crashes = 0
        if not s.crashes:
            s.crashed_at = now  # an episode starts at its first death, as noticed
        s.crashes += 1
        self._detach(s, "failed" if s.crashes > 1 else "stopped")
        s.stderr = list(client.stderr)[-5:]
        if s.crashes > 1:
            s.reason = f"crashed twice: {client.dead}"

    def _detach(self, s, state):
        """Under the lock: forget s's client and close it in the background (close can take ~5 s)."""
        client, s.client, s.state = s.client, None, state
        s.docs.clear()
        s.floor.clear()  # a new client may start at version 1 again
        if client is not None:
            self._close_later(client, _key(s.root))

    def _reaper(self, every):
        while not self._closed.wait(every):
            self.reap()

    def reap(self):
        """Stop servers idle past their spec's idle_timeout (by self.clock)."""
        now = self.clock()
        with self._lock:
            for s in self._servers.values():
                if s.client is not None and s.state == "running" and now - s.last_used > s.spec.idle_timeout:
                    self._detach(s, "stopped")
                    s.crashes = 0  # a clean stop ends the crash episode

    def _matching(self, language, root):
        key = _key(root) if root else None
        return [s for (lang, k), s in self._servers.items() if language in (None, lang) and key in (None, k)]

    def stop(self, language=None, root=None):
        with self._lock:
            for s in self._matching(language, root):
                if s.client is not None or s.state == "starting":  # a launch in flight sees stopped and gives up
                    self._detach(s, "stopped")
                    s.crashes = 0

    def restart(self, language=None, root=None):
        """Stop the matching servers and clear failed and unavailable; they start again on next use."""
        with self._lock:
            for s in self._matching(language, root):
                self._detach(s, "stopped")
                s.crashes, s.reason, s.stderr = 0, None, []

    def close_all(self, timeout=5):
        """Stop everything, waiting at most timeout seconds in total for the servers to go."""
        self._closed.set()
        self.stop()
        self._join(list(self._closers), timeout)

    def stop_under(self, folder, timeout=5):
        """Stop the servers rooted at folder or inside it, waiting at most timeout seconds in total for them to go:
        Windows can't remove or rename a running process's working folder. A server still booting with no client
        yet (for example during the C# SDK check) is not waited for and can still hold the folder: the delete or
        move then fails as before, and a retry works."""
        key = _key(folder)
        inside = key.rstrip("\\/") + os.sep
        with self._lock:
            for (_, k), s in self._servers.items():
                if (k == key or k.startswith(inside)) and (s.client is not None or s.state == "starting"):
                    self._detach(s, "stopped")
                    s.crashes = 0
            # Every closer there, not only this call's: one from lsp stop, the reaper or a crash may still run.
            closers = [t for t in self._closers if t.root_key == key or t.root_key.startswith(inside)]
        self._join(closers, timeout)

    @staticmethod
    def _join(closers, timeout):
        deadline = time.monotonic() + timeout
        for closer in closers:
            closer.join(max(0, deadline - time.monotonic()))

    def status(self):
        with self._lock:
            servers = list(self._servers.values())
        out = []
        for s in servers:
            state = self._state(s)
            client = s.client
            out.append({
                "language": s.language, "root": str(s.root), "state": state,
                "pid": client.proc.pid if client and client.proc else None,
                "uptime_s": round(self.clock() - s.started_at, 1) if client else None,
                "open_docs": len(s.docs), "progress": client.progress_text() if client else "",
                "reason": s.reason if state in ("unavailable", "failed") else None,
                "stderr": list(client.stderr)[-5:] if client else s.stderr,
                "pull_diagnostics": bool(client and client.pull_diagnostics)})
        return out

    # --- documents ---

    def sync(self, path, wait=0):
        """Bring the server's copy of path up to date with the disk; the result carries its version."""
        self._read(path)  # bad input is refused before any server is asked; the push rereads under the lock
        return self._run(path, wait, lambda s, client: {"version": self._push(s, client, path, self._read(path), True)})

    def set_text(self, path, text, wait=0):
        """Push text as path's content without reading or writing the disk; a later sync rereads the disk."""
        return self._run(path, wait, lambda s, client: {"version": self._push(s, client, path, text, False)})

    def document(self, path):
        """A copy of path's open-document record {uri, version, hash, text, last_used}, or None."""
        key = _key(path)
        with self._lock:
            for s in self._servers.values():
                if key in s.docs:
                    return dict(s.docs[key])
        return None

    def client_for(self, path):
        """The running LspClient serving path, or None; part C reads diagnostics through it."""
        spec, root = self.route(path)
        if spec is None:
            return None
        with self._lock:
            s = self._servers.get((spec.language, _key(root)))
            return s.client if s is not None and s.state == "running" and not s.client.dead else None

    def served(self, path):
        """True when path's server would answer a check: starting, running, or stopped (a check starts it again), or
        not made yet but one would start: path has a spec, opt-in allows it and its command (for typescript, its
        tsserver too) resolves. False for one unavailable or failed, or after close_all. Never starts one."""
        spec, root = self.route(path)
        if spec is None:
            return False
        with self._lock:
            if self._closed.is_set():
                return False
            s = self._servers.get((spec.language, _key(root)))
            if s is not None:
                return s.state in ("starting", "running", "stopped")
        if spec.opt_in and not any(_inside(root, p) for p in self.opt_in.get(spec.language, [])):
            return False
        try:
            return self._resolve(_Server(spec, root))[2] is None  # not stored: no entry, nothing started
        except Exception:  # noqa: BLE001 - as _acquire: an unreadable root is no server for this call
            return False

    def files_changed(self, changes):
        """Tell running servers about files changed on disk: [(path, kind)], kind 1 created, 2 changed, 3 deleted.
        A deleted file open on a server is closed there first."""
        with self._lock:
            running = [(s, s.client) for s in self._servers.values() if s.client and s.state == "running"]
        for s, client in running:
            events = [{"uri": path_to_uri(p), "type": kind} for p, kind in changes if _inside(p, s.root)]
            if not events:
                continue
            for p, kind in changes:  # a deleted open doc: other files must stop resolving it
                if kind == 3 and _inside(p, s.root):
                    try:
                        with self._hold(p, self.clock() + 2 * s.spec.edit_wait + 1), self._lock:
                            if s.client is client and _key(p) in s.docs:
                                self._close(s, client, _key(p), gone=True)
                    except LspError:
                        pass  # busy or dead: the next op on it fails to read it and closes it
            with self._lock:  # a change other files may see, as a didChange is
                if s.client is not client:
                    continue  # restarted meanwhile: the new server reads the disk
                for e in events:  # the disk no longer holds an open doc's text: closing it changes what others see
                    doc = s.docs.get(uri_key(e["uri"]))
                    if doc is not None and e["type"] in (1, 2):
                        doc["on_disk"] = False
                # an open file's content is ours, not the disk's (LSP): only a closed one changes what others see
                closed = any(uri_key(e["uri"]) not in s.docs for e in events)
                mark = {"at": self.clock(), "refreshed": client.diagnostics_refreshed,
                        "seq": client.diagnostics_seq, "epoch": s.epoch}
                try:
                    client.notify("workspace/didChangeWatchedFiles", {"changes": events})
                except LspError:
                    continue  # a dead client restarts on its next use
                if closed:
                    self._bump(s, mark)

    def _read(self, path):
        """path's text as servers see it (UTF-8, BOM stripped); when unreadable or too big, close it where open
        and refuse: the server must not keep text the disk no longer holds."""
        try:
            size = Path(path).stat().st_size
            if size <= MAX_FILE_BYTES:
                return Path(path).read_bytes().decode("utf-8-sig", "replace")
            refused = LspInputError(f"{path} is too big for the language server: {size / 1e6:.1f} MB")
        except OSError as e:
            refused = LspInputError(f"cannot read {path}: {e.strerror or e}")
        try:
            with self._hold(path, self.clock() + 1):
                key = _key(path)
                with self._lock:
                    for s in self._servers.values():
                        if key in s.docs and s.client is not None:
                            try:
                                self._close(s, s.client, key, gone=True)
                            except LspError:
                                pass
        except LspError:
            pass  # another call holds it: a later op closes it
        raise refused

    def _close(self, s, client, key, gone=False):
        """Under the lock: close key on client, keeping its last version so a reopen goes above it
        (a late push from this session must not hide the new one's). Closing a file that is gone, or text
        the disk doesn't hold (also when changed outside LocalForge), changes what other files see: that moves
        the epoch."""
        doc = s.docs.pop(key)
        s.floor[key] = doc["version"]
        s.floor.move_to_end(key)
        while len(s.floor) > 4 * self.max_open:
            s.floor.popitem(last=False)
        mark = {"at": self.clock(), "refreshed": client.diagnostics_refreshed, "seq": client.diagnostics_seq,
                "epoch": s.epoch}
        client.close_document(doc["uri"])
        # shortcut: reads the file under the lock (5 MB at most); LRU and delete closes are rare.
        if gone or not doc.get("on_disk") or _disk_differs(doc):
            self._bump(s, mark)

    def _check_client(self, s, client):
        """Under the lock: client must still be s's running client, else LspError dead."""
        if s.client is not client or s.state != "running":
            raise LspError("dead", "the server restarted" if s.client else "the server stopped")

    def _push(self, s, client, path, text, save, on_disk=None):
        """Open or update path on the acquired client with text (didSave too when save); returns the version.
        on_disk (default: save) says whether the disk holds text: closing a doc whose text it lacks moves the epoch."""
        on_disk = save if on_disk is None else on_disk
        uri = path_to_uri(path)
        key = uri_key(uri)
        digest = _digest(text)
        _check_size(path, text)  # outside the lock: a 5 MB encode takes a while
        with self._lock:
            self._check_client(s, client)
            doc = s.docs.get(key)
            # read before notifying: diagnostics for the new version may come back at once
            mark = {"at": self.clock(), "refreshed": client.diagnostics_refreshed, "seq": client.diagnostics_seq,
                    "epoch": s.epoch}
            if doc is None:
                language_id = LANGUAGE_IDS.get(Path(path).suffix.lower(), s.language)
                version = s.floor.get(key, 0) + 1
                client.notify("textDocument/didOpen", {"textDocument": {
                    "uri": uri, "languageId": language_id, "version": version, "text": text}})
                s.floor.pop(key, None)  # only once sent: after an encode error the reopen still goes above it
                if not on_disk:  # memory text: other files may see it instead of the disk's
                    mark = self._bump(s, mark)
                doc = s.docs[key] = {"uri": uri, "version": version, "hash": digest, "text": text, "marks": mark}
                while len(s.docs) > self.max_open:
                    old = next((k for k in s.docs if k != key and k not in self._doc_locks), None)
                    if old is None:
                        break  # all held: closed by a later push
                    self._close(s, client, old)
            elif doc["hash"] != digest:  # send first: after an encode error the record stays as it was
                version = doc["version"] + 1
                client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": version},
                                                         "contentChanges": [{"text": text}]})
                doc.update(version=version, hash=digest, text=text, marks=self._bump(s, mark))
                if save:
                    client.notify("textDocument/didSave", {"textDocument": {"uri": uri}})
            doc["last_used"], doc["on_disk"] = self.clock(), on_disk
            s.docs.move_to_end(key)
            return doc["version"]

    def _bump(self, s, mark):
        """Under the lock: a change other files may see moves s.epoch on; returns mark, now the server's too."""
        s.epoch += 1
        s.marks = {**mark, "epoch": s.epoch}
        return s.marks

    def _run(self, path, wait, work, target=None, hold=None):
        """Get path's (or target's) ready server, then work(server, client) -> result fields inside hold(server),
        by default path's document lock given up after 2 x edit_wait + 1 s; errors become a status."""
        s, client, early = self._acquire(path, wait, target)
        if early:
            return early
        hold = hold or (lambda s: self._hold(path, self.clock() + 2 * s.spec.edit_wait + 1))
        result = {"status": "ok", "language": s.language, "root": str(s.root)}
        try:
            with hold(s):
                result.update(work(s, client))
        except LspInputError:
            raise
        except LspError as e:
            if e.kind == "dead":  # restart once, or failed: see _check_crash
                _, _, early = self._acquire(path, 0, target)
                return early or {**result, "status": "error", "message": e.message}
            result.update(status="error" if e.kind == "error" else "timeout", message=e.message)
            if e.kind == "busy":
                result["busy"] = True
        with self._lock:
            s.last_used = self.clock()
        return result

    def _request(self, s, client, method, params, deadline):
        """method on the acquired client by deadline (one per op); ContentModified is retried once after 0.1 s."""
        for attempt in (1, 2):
            with self._lock:
                self._check_client(s, client)
            try:
                return client.request(method, params, max(0.05, deadline - self.clock()))
            except LspError as e:
                if attempt == 2 or e.kind != "error" or e.code != -32801:
                    raise
                if deadline - self.clock() < 0.15:  # the 0.1 s pause plus a 0.05 s request would pass it
                    raise
            time.sleep(0.1)

    def _query(self, path, wait, method, params_of, shape):
        """Sync path, send method with params_of(text) plus its textDocument, return shape(reply) as result fields."""
        def work(s, client):
            deadline = self.clock() + s.spec.query_timeout
            text = self._read(path)
            params = {"textDocument": {"uri": path_to_uri(path)}, **params_of(text)}
            self._push(s, client, path, text, True)
            return _shaped(shape, self._request(s, client, method, params, deadline))
        params_of(self._read(path))  # bad input is refused before any server is asked
        return self._run(path, wait, work)

    def _at(self, method, path, line, symbol, column, occurrence, wait, shape=None, **extra):
        """method at a position; shape(reply) makes the result fields, locations by default."""
        shape = shape or (lambda reply: _locations(reply, _line_reader()))
        return self._query(path, wait, method,
                           lambda text: {"position": _position(text, line, symbol, column, occurrence), **extra}, shape)

    # --- diagnostics ---

    def _take(self, lock, deadline):
        """Acquire lock by deadline (self.clock): False at once, True after a wait, None when it ran out."""
        if lock.acquire(blocking=False):
            return False
        while self.clock() < deadline:  # short polls, so the deadline is on the manager clock
            if lock.acquire(timeout=min(0.05, max(0.001, deadline - self.clock()))):
                return True
        return None

    @contextmanager
    def _hold(self, path, deadline):
        """path's document lock (nothing without a path), yielding whether it had to wait; held or awaited
        files are never LRU-closed. A waiter gives up at deadline (self.clock) with LspError busy."""
        if path is None:
            yield False
            return
        key = _key(path)
        with self._lock:
            entry = self._doc_locks.setdefault(key, _DocLock())
            entry.users += 1
        try:
            waited = self._take(entry.lock, deadline)
            if waited is None:
                raise LspError("busy", "busy: another call holds this file")
            try:
                yield waited
            finally:
                entry.lock.release()
        finally:
            with self._lock:
                entry.users -= 1
                if not entry.users:
                    del self._doc_locks[key]

    def _fresh_diag(self, s, client, path, deadline):
        """Diagnostics of path's open version by deadline: (diag record or None, fresh); kept as doc["diag"]."""
        key = _key(path)
        with self._lock:
            self._check_client(s, client)
        # The pull registration can come well after the start (basedpyright: ~1.5 s after ready), so wait
        # for it or for a first push; a push server pushes for every open file, so this ends at once.
        client.wait_for(lambda: client.pull_diagnostics or key in client.diagnostics, max(0, deadline - self.clock()))
        if client.dead:
            raise LspError("dead", client.dead)
        with self._lock:
            doc = s.docs.get(key)
            if doc is None:
                raise LspError("dead", "the document was closed")
            # fresh from the later of doc's own last change and the server's (another file's, files_changed)
            own = doc["marks"]
            want = {"version": doc["version"], "text": doc["text"], "epoch": s.epoch, "own": own,
                    "mark": s.marks if s.epoch > own["epoch"] else own}
        get = self._pull_fresh if client.pull_diagnostics else self._push_fresh
        diag, fresh = get(s, client, doc, want, deadline)
        if client.dead:
            raise LspError("dead", client.dead)
        with self._lock:
            self._check_client(s, client)  # replaced while it waited: the record is the new client's
            if diag and s.docs.get(key) is doc and doc["version"] == diag["version"]:  # still that version
                doc["diag"] = diag
        return diag, fresh

    def _pull_fresh(self, s, client, doc, want, deadline):
        """Pull until fresh: sent after a refresh that came at least guard after the mark, or diag_settle after it."""
        mark, diag = want["mark"], doc.get("diag")
        # shortcut: a refresh sooner than guard after the change is taken to belong to the change before
        guard = min(0.25, s.spec.diag_settle / 2)
        while True:
            if self.clock() >= deadline:  # never a pull past it: check_edit stays within 2 x edit_wait
                return diag, False
            with client.changed:
                seen, seen_at = client.diagnostics_refreshed, client.diagnostics_refreshed_at
            fresh = (seen > mark["refreshed"] and seen_at >= mark["at"] + guard
                     or self.clock() >= mark["at"] + s.spec.diag_settle)
            prev = (diag or {}).get("result_id")
            params = {"textDocument": {"uri": doc["uri"]}, **({"previousResultId": prev} if prev else {})}
            try:
                reply = client.request("textDocument/diagnostic", params, deadline - self.clock()) or {}
            except LspError as e:
                if e.kind == "error" and e.code in (-32801, -32802):  # ContentModified, ServerCancelled: not yet
                    if deadline - self.clock() < 0.15:  # the 0.1 s pause plus another pull would pass it
                        return diag, False
                    time.sleep(0.1)
                    continue
                if e.kind != "timeout":
                    raise
                return diag, False

            def shape(reply):
                unchanged = reply.get("kind") == "unchanged"
                kept = ({k: diag[k] for k in ("items", "counts", "total")} if unchanged and diag
                        else _kept(reply.get("items") or []))
                return kept, (reply.get("resultId") or prev) if unchanged else reply.get("resultId")
            kept, rid = _shaped(shape, reply)
            diag = {"version": want["version"], "text": want["text"], "epoch": want["epoch"], **kept,
                    "fresh": fresh, "at": self.clock(), "result_id": rid}
            if fresh:
                return diag, True
            until = min(deadline, mark["at"] + s.spec.diag_settle, self.clock() + 1.0)
            client.wait_for(lambda: client.diagnostics_refreshed > seen, max(0, until - self.clock()))
            if client.dead or self.clock() >= deadline:
                return diag, False

    def _push_fresh(self, s, client, doc, want, deadline):
        """The last push for the wanted version after the mark; pushes are collected for 0.5 s after the first."""
        key, version, mark, diag = uri_key(doc["uri"]), want["version"], want["mark"], doc.get("diag")
        own, settle = want["own"], s.spec.diag_settle
        record = {"version": version, "text": want["text"], "epoch": want["epoch"]}

        def final():  # pure: runs under the client lock
            e = client.diagnostics.get(key)
            if not e or e["version"] not in (None, version):
                return None
            if e["seq"] > mark["seq"]:
                if e["version"] is None and self.clock() < mark["at"] + settle:
                    return None  # without a version it may be an old set replayed: only once the change settled
                return e if e["diagnostics"] or not client.progress_active() else None  # [] while busy: not yet
            # Another file changed last. Push servers publish again only the files a change affects, so once
            # that has settled, this file's set from after its own change still holds.
            return e if mark is not own and e["seq"] > own["seq"] and self.clock() >= mark["at"] + settle else None
        best = client.wait_for(final, max(0, deadline - self.clock()))
        if not best:
            with client.changed:  # the reader thread writes diagnostics under this lock
                e = client.diagnostics.get(key)
            if e and e["version"] == version:  # not fresh, but for this version: its columns fit the text
                return {**record, **_shaped(_kept, e["diagnostics"]), "fresh": False, "at": self.clock()}, False
            return diag, False  # the last record, with the text it was for; None when nothing is known
        first = not (diag and diag["fresh"] and diag["version"] == version and diag["epoch"] == want["epoch"])
        if first and best["seq"] > mark["seq"]:  # the first look at this version and epoch, with a new push
            end, seen = min(deadline, self.clock() + 0.5), best["seq"]
            while self.clock() < end:
                e = client.wait_for(lambda: (client.diagnostics.get(key) or {}).get("seq", 0) > seen
                                    and client.diagnostics[key], end - self.clock())
                if not e:
                    break
                seen = e["seq"]
                if e["version"] in (None, version):
                    best = e
        return {**record, **_shaped(_kept, best["diagnostics"]), "fresh": True, "at": self.clock()}, True

    def diagnostics(self, path, wait=0, max_results=50):
        """path's diagnostics after a sync from disk, waiting up to max(wait, edit_wait) for a fresh set, the
        start included; without one, status timeout and stale with the last known set (known false: none)."""
        started = self.clock()
        key = _key(path)

        def work(s, client):
            budget = max(wait, s.spec.edit_wait)
            deadline = started + budget  # one deadline, start included
            with self._hold(path, self.clock() + 2 * s.spec.edit_wait + 1):  # only the push, as _prefetch does
                self._push(s, client, path, self._read(path), True)
            while True:  # unlocked, so a set_text or check_edit may replace the text meanwhile: fetch again
                diag, fresh = self._fresh_diag(s, client, path, deadline)
                with self._lock:
                    doc = s.docs.get(key)
                    moved = fresh and not (doc and (doc["version"], doc["text"]) == (diag["version"], diag["text"]))
                if not moved or doc is None or self.clock() >= deadline:
                    break
            rec = diag or {}
            entries = _shaped(_diag_entries, rec.get("items"), rec.get("text"))[:max_results]  # the text it was for
            total = rec.get("total", 0)  # counts and total are from before the record's cut
            result = {"diagnostics": entries, "total": total, "truncated": len(entries) < total,
                      "counts": dict(rec.get("counts") or dict.fromkeys(SEVERITIES, 0))}
            if moved:
                result.update(status="timeout", stale=True, message="the file changed while diagnostics waited")
            elif not fresh and diag is None:
                result.update(status="timeout", known=False, message=f"no diagnostics within {budget:g} s")
            elif not fresh:
                result.update(status="timeout", stale=True,
                              message=f"no fresh diagnostics within {budget:g} s: these are the last known")
            return result
        self._read(path)  # a missing file is refused before any server is asked
        return self._run(path, wait, work, hold=lambda s: nullcontext())  # the wait for a fresh set holds no lock

    def check_edit(self, path, old_text, new_text):
        """The errors new_text brings over old_text in path, which already holds new_text on disk.
        Never waits for a start: starting or unavailable at once. Else ok, pending (no fresh set while the
        server shows progress), timeout or error by started + 2 x edit_wait, the waits for the server's check
        lock and path's lock included (busy true when they left it under one edit_wait). path stays open with
        new_text; a new_text too big for the server leaves path as it was."""
        started, key, held = self.clock(), _key(path), {}

        @contextmanager
        def hold(s):  # the server's check lock, then path's: every wait comes out of the one deadline
            deadline = held["deadline"] = started + 2 * s.spec.edit_wait
            waited = self._take(s.check_lock, deadline)
            if waited is None:
                raise LspError("busy", "busy: another edit check runs on this server")
            try:
                with self._hold(path, deadline):
                    held["short"] = deadline - self.clock() < s.spec.edit_wait  # the waits took that much
                    yield
            finally:
                s.check_lock.release()

        def check(s, client):
            wait, deadline = s.spec.edit_wait, held["deadline"]
            _check_size(path, new_text)  # before old_text goes out: an oversize edit leaves the doc alone
            with self._lock:
                doc = s.docs.get(key) or {}
                before = doc.get("diag")
                fresh = bool(doc.get("hash") == _digest(old_text) and before and before["fresh"]
                             and before["version"] == doc["version"] and before["epoch"] == s.epoch)
            if not fresh:  # with old_text open already (only the epoch moved), this is one fetch, no push
                try:
                    self._push(s, client, path, old_text, False)
                    before, fresh = self._fresh_diag(s, client, path, min(self.clock() + wait, deadline))
                except BaseException:
                    try:  # the document must still end with new_text
                        self._push(s, client, path, new_text, False, on_disk=True)
                    except LspError:
                        pass  # the first error is the one to report
                    raise
            # no didSave though it equals the disk now: basedpyright re-checks on save, ~250 ms per check
            self._push(s, client, path, new_text, False, on_disk=True)
            if fresh:
                after, fresh = self._fresh_diag(s, client, path, deadline)
            ms = round((self.clock() - started) * 1000)
            if not fresh:
                busy = client.progress_active()
                out = {"status": "pending" if busy else "timeout", "ms": ms,
                       "message": ("the server is still working" if busy else "no fresh diagnostics")
                       + f" within {2 * wait:g} s; new errors unknown"}
                if held["short"]:  # the time went on waiting for another call
                    out.update(status="timeout", busy=True)
                return out
            # shortcut: only path's own errors count, not the ones the edit causes in other files.
            olds = [e for e in _shaped(_diag_entries, before["items"], before["text"]) if e["severity"] == "error"]
            errors = [e for e in _shaped(_diag_entries, after["items"], after["text"]) if e["severity"] == "error"]
            base = Counter((e["code"], e["message"]) for e in olds)
            left = []
            for e in errors:  # by code and message: a line shift never makes an error new
                if base[e["code"], e["message"]]:
                    base[e["code"], e["message"]] -= 1
                else:
                    left.append(e)
            # The rest pair up by code and source when difflib finds the old error's line unchanged at exactly
            # the new error's line: the same error, its message changed by an edit elsewhere (a type it names).
            # Only worth a diff when both sides have errors left over. +base: a Counter with only zero counts is
            # truthy, unary + drops them.
            moved = _line_map(_split_lines(before["text"]), _split_lines(after["text"])) if left and +base else {}
            loose, fixed = Counter(), 0
            for e in olds:
                if base[e["code"], e["message"]]:
                    base[e["code"], e["message"]] -= 1
                    if e["line"] in moved:
                        loose[e["code"], e["source"], moved[e["line"]]] += 1
                    else:
                        fixed += 1
            new = []
            for e in left:
                if loose[e["code"], e["source"], e["line"]]:
                    loose[e["code"], e["source"], e["line"]] -= 1
                else:
                    new.append({k: e[k] for k in ("line", "column", "end_line", "message", "code", "source")})
            return {"new_errors": new[:MAX_NEW_ERRORS], "new_count": len(new),
                    "fixed_count": fixed + sum(loose.values()), "error_count": len(errors), "ms": ms}

        def work(s, client):
            try:
                return check(s, client)
            except LspInputError as e:  # text too big for the server: the edit itself still stands
                return {"status": "error", "message": str(e)}
        return self._run(path, 0, work, hold=hold)

    def prefetch(self, path):
        """Warm path's diagnostics in the background when a ready server already serves it, so the next
        check_edit has a cached baseline. Never starts a server and never blocks; True when it started.
        One worker per file and PREFETCH_WORKERS per manager at most; ignored folders under the enclosing workspace
        root (else the server's root) are skipped, so a package root inside node_modules doesn't hide them."""
        spec, root = self.route(path)
        if spec is None:
            return False
        base = max((r for r in self.roots if _inside(path, r)), key=lambda r: len(r.parts), default=root)
        if IGNORED_PARTS.intersection(p.lower() for p in Path(path).resolve().relative_to(base).parts):
            return False
        key = _key(path)
        with self._lock:
            s = self._servers.get((spec.language, _key(root)))
            client = s.client if s is not None and not self._closed.is_set() else None
            if (client is None or self._state(s) != "ready" or key in self._prefetching
                    or len(self._prefetching) >= PREFETCH_WORKERS):
                return False
            self._prefetching.add(key)
        try:
            threading.Thread(target=self._prefetch, args=(s, client, path, key), daemon=True).start()
        except RuntimeError:  # no thread to be had: free the file for a later prefetch
            with self._lock:
                self._prefetching.discard(key)
            return False
        return True

    def _prefetch(self, s, client, path, key):
        try:
            with self._hold(path, self.clock() + 2 * s.spec.edit_wait + 1):  # only the push: a slow pull must not make checks busy
                self._push(s, client, path, self._read(path), True)
            self._fresh_diag(s, client, path, self.clock() + s.spec.ready_timeout)  # stored if still current
        except Exception:  # noqa: BLE001 - a warm-up only: the next real call reports any problem
            pass
        finally:
            with self._lock:
                self._prefetching.discard(key)

    def definition(self, path, line, *, symbol=None, column=None, occurrence=1, wait=0):
        return self._at("textDocument/definition", path, line, symbol, column, occurrence, wait)

    def implementations(self, path, line, *, symbol=None, column=None, occurrence=1, wait=0):
        return self._at("textDocument/implementation", path, line, symbol, column, occurrence, wait)

    def references(self, path, line, *, symbol=None, column=None, occurrence=1, include_declaration=False, wait=0):
        return self._at("textDocument/references", path, line, symbol, column, occurrence, wait,
                        context={"includeDeclaration": include_declaration})

    def hover(self, path, line, *, symbol=None, column=None, occurrence=1, wait=0):
        return self._at("textDocument/hover", path, line, symbol, column, occurrence, wait,
                        lambda reply: {"text": _hover_text((reply or {}).get("contents"))})

    def symbols(self, path, wait=0, max_results=200):
        def shape(reply):
            found = _flatten(reply)
            return {"symbols": found[:max_results], "total": len(found), "truncated": len(found) > max_results}
        return self._query(path, wait, "textDocument/documentSymbol", lambda text: {}, shape)

    def workspace_symbols(self, query, *, path=None, root=None, language=None, wait=0):
        """workspace/symbol on path's server, or on language's server for root."""
        if path is None:
            if root is None or language not in self.specs:
                raise LspInputError("workspace_symbols needs a file path, or a root and a language: "
                                    + ", ".join(self.specs))
            want = Path(root).resolve()
            with self._lock:  # a running server at or below root, the most recently used
                below = [s for (lang, _), s in self._servers.items()
                         if lang == language and s.state == "running" and _inside(s.root, want)]
            pick = max(below, key=lambda s: s.last_used, default=None)
            target = (self.specs[language], pick.root if pick else want)
        else:
            target = None
            self._read(path)  # a missing file is refused before any server is asked

        def work(s, client):
            deadline = self.clock() + s.spec.query_timeout
            if path is not None:  # tsserver only searches projects with an open file
                self._push(s, client, path, self._read(path), True)

            def shape(syms):
                line_of, found = _line_reader(), []
                for sym in syms[:MAX_LOCATIONS]:  # server order is its ranking; only kept ones read their file
                    where = sym.get("location") or {}
                    # shortcut: a WorkspaceSymbol without a range shows line 1; resolve it if that matters.
                    found.append({"name": sym.get("name"), "kind": _kind(sym.get("kind")),
                                  "container": sym.get("containerName") or "",
                                  **_place(where.get("uri", ""), (where.get("range") or {}).get("start") or {}, line_of)})
                return {"symbols": found, "total": len(syms), "truncated": len(syms) > MAX_LOCATIONS}
            return _shaped(shape, self._request(s, client, "workspace/symbol", {"query": query}, deadline) or [])
        return self._run(path, wait, work, target)

    def calls(self, path, line, *, symbol=None, column=None, occurrence=1, direction="incoming", wait=0):
        """Callers (incoming) or callees (outgoing) of the item at a position, through the call hierarchy."""
        if direction not in ("incoming", "outgoing"):
            raise LspInputError(f"direction must be incoming or outgoing, not {direction!r}")
        _position(self._read(path), line, symbol, column, occurrence)  # refused before any server is asked

        def work(s, client):
            deadline = self.clock() + s.spec.query_timeout
            text = self._read(path)
            position = _position(text, line, symbol, column, occurrence)
            self._push(s, client, path, text, True)
            item = _shaped(lambda items: items[0] if items else None, self._request(
                s, client, "textDocument/prepareCallHierarchy",
                {"textDocument": {"uri": path_to_uri(path)}, "position": position}, deadline))
            if not item:
                return {"item": None, "calls": [], "total": 0, "truncated": False}
            here = uri_to_path(path_to_uri(path))

            def shape(calls):
                line_of, found = _line_reader(), []
                for call in calls[:MAX_LOCATIONS]:
                    other = call.get("from" if direction == "incoming" else "to") or {}
                    where = other.get("selectionRange") or other.get("range") or {}
                    place = _place(other.get("uri", ""), where.get("start") or {}, line_of)
                    found.append({"name": other.get("name"), "kind": _kind(other.get("kind")), **place,
                                  # call lines are in the caller: the entry for incoming, the queried file for outgoing
                                  "call_path": place["path"] if direction == "incoming" else here,
                                  "call_lines": sorted({r["start"]["line"] + 1 for r in call.get("fromRanges") or []})})
                return {"item": item.get("name"), "calls": found, "total": len(calls),
                        "truncated": len(calls) > MAX_LOCATIONS}
            return _shaped(shape, self._request(s, client, f"callHierarchy/{direction}Calls", {"item": item},
                                                deadline) or [])
        return self._run(path, wait, work)
