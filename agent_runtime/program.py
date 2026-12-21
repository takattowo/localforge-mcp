"""The program tool: a Python program that calls this server's tools in-process.

A program is plain synchronous Python, run on its own thread. Its tools are
lf.<tool>(**arguments), each a plain Server.call: the same checks, results and
call log as a direct call, and the same processes, cwd and todos. Only what the
program returns (and prints) goes back.
"""
from __future__ import annotations
import ast
import builtins
import ctypes
import io
import json
import keyword
import pickle
import threading
import time
import traceback
import types

from .errors import RuntimeFault
from . import fit

FILENAME = "<program>"
# Functions and classes a program defines get this __module__.
MODULE = "__program__"
INPUT_CHARS = 160
# What keep() holds, as pickled bytes, across every session.
KEEP_BYTES = 50_000_000
# Names a kept value can't take: they would hide what every program has.
TAKEN = frozenset(("lf", "keep", "forget", "print", "LocalForgeError", "__builtins__", "__program__", *dir(builtins)))
# How long a stopped program gets to end before the reply goes without it.
GRACE_SECONDS = 1.0
CANCELLED = ("Cancelled", "The run was cancelled.")
# A bigger reply is saved to the spill folder; the model gets its path, a preview and the calls that fit. A direct
# call's room (max_reply_chars, counted as JSON characters) takes its place.
REPLY_BYTES = 30_000
# A spilled reply's preview: enough to see the start, the rest is in the file.
PREVIEW_BYTES = 4_000
# A spilled reply shows this many call rows from each end; the file has them all.
END_CALLS = 5
# Printed text kept per program; later prints are dropped.
# shortcut: logs are held in memory until the reply; stream them to a file if programs need to print more.
LOG_CHARS = 5_000_000


class LocalForgeError(Exception):
    """A tool call LocalForge refused: .type is its code (relative_path, ...), .message its text."""

    def __init__(self, type, message, data=None):
        super().__init__(f"{type}: {message}")
        self.type, self.message, self.data = type, message, data


class ProgramStop(BaseException):
    """Raised in a program its run stopped (time limit, call limit, cancel).

    Not an Exception, so a program's except Exception lets it through.
    """


def _json(value, default=None):
    # The separators the server replies with, so sizes match what the model gets.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=default)


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _compile(code):
    # The program becomes the body of a function, so a top-level return works and line numbers stay the program's.
    wrapper = ast.parse("def __program__():\n    pass", FILENAME)
    wrapper.body[0].body = ast.parse(code, FILENAME).body or wrapper.body[0].body
    return compile(wrapper, FILENAME, "exec")


class Kept:
    """keep() values per session, as pickled copies, in memory only.

    Past KEEP_BYTES, across every session, the least recently kept go first.
    """

    def __init__(self):
        self.values = {}  # (session, name) -> pickled bytes, least recently kept first
        self.lock = threading.Lock()

    def names(self, session):
        with self.lock:
            return [name for owner, name in self.values if owner == session]

    def items(self, session):
        with self.lock:
            return [(name, data) for (owner, name), data in self.values.items() if owner == session]

    def keep(self, session, entries):
        size = sum(map(len, entries.values()))
        if size > KEEP_BYTES:
            raise ValueError(f"keep: {size} bytes is over the {KEEP_BYTES}-byte cap")
        with self.lock:
            for name, data in entries.items():
                self.values.pop((session, name), None)
                self.values[(session, name)] = data
            total = sum(map(len, self.values.values()))
            while total > KEEP_BYTES:
                total -= len(self.values.pop(next(iter(self.values))))

    def forget(self, session, name=None):
        with self.lock:
            for key in [key for key in self.values if key[0] == session and name in (None, key[1])]:
                del self.values[key]


class _Defined(Exception):
    pass


class _Finder(pickle.Pickler):
    # Pickle saves functions and classes by reference, and one the program defined has no real module, so it
    # can't be kept; this pass only finds one, to say so.
    def persistent_id(self, item):
        if isinstance(item, (types.FunctionType, type)) and getattr(item, "__module__", None) == MODULE:
            raise _Defined()
        return None


def _pickled(name, value):
    try:
        return pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
    except Exception as e:
        try:
            _Finder(io.BytesIO(), pickle.HIGHEST_PROTOCOL).dump(value)
        except _Defined:
            raise TypeError(f'keep: "{name}" holds a function or class this program defined; '
                            "define it again in the next program") from None
        except Exception:
            pass
        raise TypeError(f"keep: \"{name}\" can't be pickled: {e}") from None


def _failure(error):
    kind = "ToolFailure" if isinstance(error, LocalForgeError) else "ExecutionFailure"
    lines = [frame.lineno for frame in traceback.extract_tb(error.__traceback__) if frame.filename == FILENAME]
    try:
        text = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
    except Exception:  # a broken __str__
        text = type(error).__name__
    return kind, text + (f" (line {lines[-1]})" if lines else "")


class _Run:
    def __init__(self, server, session, max_calls=0):
        self.server = server
        self.session = session
        self.max_calls = max_calls
        self.rows = []
        self.out = []
        self.printed = 0
        self.warnings = []
        self.lock = threading.Lock()
        self.deadline = 0.0
        self.timeout = ""
        self.cancel = None
        self.stopped = None  # (kind, message) once the run is stopped
        self.in_calls = 0
        self.thread = None
        self.finished = False

    def call(self, name, arguments):
        try:
            shown = _json(arguments, str)
        except ValueError:  # a cyclic argument
            shown = "[unserializable]"
        row = {"tool": name, "status": "running", "input": _clip(shown, INPUT_CHARS)}
        with self.lock:
            if self.stopped is None:
                if len(self.rows) >= self.max_calls:
                    self.stopped = ("ToolCallLimitExceeded", f"The program made more than {self.max_calls} tool calls.")
                elif time.monotonic() >= self.deadline:
                    self.stopped = ("TimeoutExceeded", self.timeout)
                elif self.cancel is not None and self.cancel.is_set():
                    self.stopped = CANCELLED
            # A thread the program left running gets no calls after it returned.
            if self.stopped or self.finished:
                raise ProgramStop()
            self.rows.append(row)
            self.in_calls += 1
        try:
            value = self.server.call(name, arguments, from_program=True)
        except RuntimeFault as e:
            row["status"] = "error"
            error = LocalForgeError(e.code, e.message, e.data)
        except Exception as e:
            row["status"] = "error"
            error = LocalForgeError("invalid_arguments" if isinstance(e, TypeError) else "internal_error", str(e))
        else:
            error = None
            row["status"] = "error" if isinstance(value, dict) and value.get("success") is False else "completed"
        finally:
            with self.lock:
                self.in_calls -= 1
        if self.stopped:
            # The run stopped while this call ran: the program goes no further.
            raise ProgramStop()
        if error is not None:
            raise error
        return value

    def stop(self, kind, message):
        """Stop the run: lf.* calls raise ProgramStop from now on, and a program outside one gets it raised in."""
        with self.lock:
            if self.stopped is None:
                self.stopped = (kind, message)
            # Never inside a LocalForge call, where an exception could leave its state half changed; and only into
            # the live program thread, since a later thread can get its id.
            if not self.in_calls and not self.finished and self.thread.is_alive():
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self.thread.ident),
                                                           ctypes.py_object(ProgramStop))

    def reap(self):
        # Until it ends, a program that caught ProgramStop, or sat in a blocking call, gets it again.
        while self.thread.is_alive():
            self.stop(*self.stopped)
            self.thread.join(1.0)

    def print(self, *args, sep=" ", end="\n", file=None, flush=False):
        # The server's stdout carries JSON-RPC, so the program's own print goes to logs.
        if file is not None:
            builtins.print(*args, sep=sep, end=end, file=file, flush=flush)
            return
        text = (" " if sep is None else sep).join(map(str, args)) + ("\n" if end is None else end)
        with self.lock:
            if self.printed + len(text) > LOG_CHARS:
                if self.printed <= LOG_CHARS:
                    self.printed = LOG_CHARS + 1
                    self.warnings.append(f"logs: over {LOG_CHARS} characters, later prints dropped")
                return
            self.printed += len(text)
            self.out.append(text)

    def keep(self, *args, **values):
        if args:
            raise TypeError("keep takes names: keep(name=value)")
        entries = {}
        for name, value in values.items():
            if not name.isidentifier() or keyword.iskeyword(name) or name in TAKEN:
                raise ValueError(f"keep: \"{name}\" can't be a variable: not an identifier, a keyword, or a name "
                                 "every program has; pick another")
            entries[name] = _pickled(name, value)
        self._store(lambda: self.server.kept.keep(self.session, entries))

    def forget(self, *names):
        if not all(isinstance(name, str) for name in names):
            raise TypeError("forget takes kept names, or nothing for all")
        kept = self.server.kept
        self._store(lambda: [kept.forget(self.session, name) for name in names] if names else kept.forget(self.session))

    def _store(self, change):
        # Like a tool call: no stop is raised in while the shared store changes, which could leave it half changed.
        with self.lock:
            if self.stopped or self.finished:
                raise ProgramStop()
            self.in_calls += 1
        try:
            change()
        finally:
            with self.lock:
                self.in_calls -= 1

    def tool(self, name):
        def call(*args, **arguments):
            if args:
                raise TypeError(f"lf.{name} takes keyword arguments: lf.{name}(**arguments)")
            return self.call(name, arguments)
        call.__name__ = name
        return call

    def reply(self, failure=None, value=None):
        with self.lock:
            rows = [dict(row, status="interrupted") if row["status"] == "running" else dict(row) for row in self.rows]
            text = "".join(self.out)
        logs = text.split("\n")
        if text.endswith("\n") or not text:
            logs.pop()
        body = {"ok": failure is None}
        if failure:
            body["error"] = {"kind": failure[0], "message": failure[1]}
        else:
            body["value"] = value
        if logs:
            body["logs"] = logs
        if self.warnings:
            body["warnings"] = self.warnings
        kept = self.server.kept.names(self.session)
        if kept:
            body["kept"] = kept
        if failure is None:
            # A completed call only as a count: the program already had its result. A failed run keeps every
            # row, since it has no value to show which side effects happened.
            completed = {}
            for row in rows:
                if row["status"] == "completed":
                    completed[row["tool"]] = completed.get(row["tool"], 0) + 1
            if completed:
                body["completed"] = completed
            rows = [row for row in rows if row["status"] != "completed"]
        body["calls"] = rows
        return _fit(body, self.server)


def _size(body):
    # surrogatepass: a lone surrogate (Windows file names) has no UTF-8 encoding.
    return len(_json(body).encode("utf-8", "surrogatepass"))


def _with_calls(head, rows, total=None, limit=REPLY_BYTES, measure=_size, **tail):
    """head with as many call rows, from the start, as fit limit; calls_omitted counts the rest of total."""
    total = len(rows) if total is None else total

    def part(count):
        out = dict(head, calls=rows[:count])
        if count < total:
            out["calls_omitted"] = total - count
        out.update(tail)
        return out

    low, high = 0, len(rows)
    while low < high:
        middle = (low + high + 1) // 2
        if measure(part(middle)) <= limit:
            low = middle
        else:
            high = middle - 1
    return part(low)


def _fit(body, server):
    """body if it fits: REPLY_BYTES bytes, or a direct call's room in characters. Else the whole reply is saved and
    comes back as its path and a preview."""
    room = server.cap._room()
    limit, measure = (REPLY_BYTES, _size) if room is None else (room, fit.size)
    text = _json(body)
    size = len(text.encode("utf-8", "surrogatepass"))
    if measure(body) <= limit:
        return body
    head = {"ok": body["ok"]}
    error = body.get("error")
    try:
        path = server.cap.spill("program-result", text, ".json")
    except OSError as e:
        unit = "bytes" if room is None else "characters"
        path, error = None, {"kind": "InternalError",
                             "message": f"The reply is {measure(body)} {unit}, over {limit}, and could not be saved: {e}"}
        head["ok"] = False
    if error:
        # An error message gets at most an eighth of the cap.
        head["error"] = {"kind": error["kind"], "message": _clip(error["message"], limit // 8)}
    if "kept" in body:
        # shortcut: kept names are never cut, so hundreds of long ones could still go over the cap.
        head["kept"] = body["kept"]
    if path is None:
        return _with_calls(head, body["calls"], limit=limit, measure=measure)
    head["spilled"] = {"path": path, "bytes": size}
    if "completed" in body:
        head["completed"] = body["completed"]
    rows = body["calls"]
    if len(rows) > 2 * END_CALLS:
        rows = rows[:END_CALLS] + rows[-END_CALLS:]
    reply = _with_calls(head, rows, len(body["calls"]), limit=limit, measure=measure, preview="")
    # The longest start of the whole reply that fits PREVIEW_BYTES and the cap.
    low, high = 0, min(len(text), PREVIEW_BYTES)
    while low < high:
        middle = (low + high + 1) // 2
        if (len(text[:middle].encode("utf-8", "surrogatepass")) <= PREVIEW_BYTES
                and measure(dict(reply, preview=text[:middle])) <= limit):
            low = middle
        else:
            high = middle - 1
    reply["preview"] = text[:low]
    return reply


def _plain(value, run):
    """value as JSON data: sets become lists, anything else str() with a warning."""
    shown = set()

    def default(item):
        if isinstance(item, (set, frozenset)):
            return list(item)
        shown.add(type(item).__name__)
        return str(item)

    plain = json.loads(_json(value, default))
    if shown:
        run.warnings.append(f"value: {', '.join(sorted(shown))} sent as str()")
    return plain


def run(server, code, timeout_seconds=None, session="default", cancel=None):
    cfg = server.cfg
    if not isinstance(code, str):
        raise RuntimeFault("invalid_arguments", "program code must be a string")
    if timeout_seconds is not None and (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))):
        raise RuntimeFault("invalid_arguments", "timeout_seconds must be a number")
    if not isinstance(session, str):
        raise RuntimeFault("invalid_arguments", "session must be a string")
    asked = timeout_seconds if timeout_seconds and timeout_seconds > 0 else cfg.program_timeout_seconds
    limit = min(float(asked), float(cfg.program_max_timeout_seconds))
    state = _Run(server, session, int(cfg.program_max_calls))
    state.timeout = f"The program ran over its {limit:g} s time limit."
    state.cancel = cancel
    try:
        compiled = _compile(code)
    except (SyntaxError, ValueError) as e:  # ValueError: a null byte, before Python 3.12
        where = f" (line {e.lineno})" if getattr(e, "lineno", None) else ""
        return state.reply(("ParseError", f"{type(e).__name__}: {getattr(e, 'msg', e)}{where}"))
    lf = types.SimpleNamespace(**{name: state.tool(name) for name in server.schemas if name != "program"})
    namespace = {"__name__": MODULE, "__builtins__": builtins, "lf": lf, "keep": state.keep, "forget": state.forget,
                 "print": state.print, "LocalForgeError": LocalForgeError}
    exec(compiled, namespace)
    main = namespace.pop("__program__")
    kept = server.kept.items(session)
    outcome = {}

    # Everything that can run the program's own code (unpickling, the program, str() of what it returns) runs on its
    # thread, under its limits.
    def target():
        try:
            # Kept values are bound when the program starts: a keep() or forget() shows from the next program on.
            for name, data in kept:
                try:
                    namespace[name] = pickle.loads(data)
                except Exception as e:
                    state.warnings.append(f'kept "{name}" could not be loaded: {e}')
            value = main()
            try:
                outcome["value"] = _plain(value, state)
            except (TypeError, ValueError) as e:
                outcome["failure"] = ("InvalidDataValue", f"the return value can't be sent as JSON: {e}")
        except ProgramStop:
            pass
        except BaseException as e:
            outcome["failure"] = _failure(e)
        finally:
            # The thread ends only after this, so stop() never raises into an ended thread (or one with its id).
            while not state.finished:
                try:
                    with state.lock:
                        state.finished = True
                        # A stop raised in just as the program ended must not go off later, in this thread.
                        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(threading.get_ident()), None)
                except ProgramStop:
                    pass

    state.deadline = time.monotonic() + limit
    state.thread = threading.Thread(target=target, name="localforge-program", daemon=True)
    state.thread.start()
    while state.thread.is_alive():
        if cancel is not None and cancel.is_set():
            state.stop(*CANCELLED)
        elif time.monotonic() >= state.deadline:
            state.stop("TimeoutExceeded", state.timeout)
        if state.stopped:
            state.thread.join(GRACE_SECONDS)
            if state.thread.is_alive():
                threading.Thread(target=state.reap, name="localforge-program-reaper", daemon=True).start()
            break
        state.thread.join(0.05)
    if state.stopped:
        return state.reply(state.stopped)
    if "failure" in outcome:
        return state.reply(outcome["failure"])
    return state.reply(value=outcome.get("value"))
