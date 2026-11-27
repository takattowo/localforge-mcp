"""The program tool: a Python program that calls this server's tools in-process.

A program is plain synchronous Python, run on its own thread. Its tools are
lf.<tool>(**arguments), each a plain Server.call: the same checks, results and
call log as a direct call, and the same processes, cwd and todos. Only what the
program returns (and prints) goes back.
"""
from __future__ import annotations
import ast
import builtins
import json
import threading
import traceback
import types

from .errors import RuntimeFault

FILENAME = "<program>"
# Functions and classes a program defines get this __module__.
MODULE = "__program__"
INPUT_CHARS = 160


class LocalForgeError(Exception):
    """A tool call LocalForge refused: .type is its code (relative_path, ...), .message its text."""

    def __init__(self, type, message, data=None):
        super().__init__(f"{type}: {message}")
        self.type, self.message, self.data = type, message, data


def _json(value, default=None):
    # The separators the server replies with, so sizes match what the model gets.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=default)


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _compile(code):
    # The program becomes the body of a function, so a top-level return works and line numbers stay the program's.
    wrapper = ast.parse("def __program__():\n    pass", FILENAME)
    wrapper.body[0].body = ast.parse(code, FILENAME).body or [ast.Pass()]
    return compile(wrapper, FILENAME, "exec")


def _failure(error):
    kind = "ToolFailure" if isinstance(error, LocalForgeError) else "ExecutionFailure"
    lines = [frame.lineno for frame in traceback.extract_tb(error.__traceback__) if frame.filename == FILENAME]
    text = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
    return kind, text + (f" (line {lines[-1]})" if lines else "")


class _Run:
    def __init__(self, server):
        self.server = server
        self.rows = []
        self.out = []
        self.warnings = []
        self.lock = threading.Lock()

    def call(self, name, arguments):
        try:
            shown = _json(arguments, str)
        except ValueError:  # a cyclic argument
            shown = "[unserializable]"
        row = {"tool": name, "status": "running", "input": _clip(shown, INPUT_CHARS)}
        with self.lock:
            self.rows.append(row)
        try:
            value = self.server.call(name, arguments)
        except RuntimeFault as e:
            row["status"] = "error"
            raise LocalForgeError(e.code, e.message, e.data) from None
        except Exception as e:
            row["status"] = "error"
            raise LocalForgeError("invalid_arguments" if isinstance(e, TypeError) else "internal_error", str(e)) from None
        row["status"] = "error" if isinstance(value, dict) and value.get("success") is False else "completed"
        return value

    def print(self, *args, sep=" ", end="\n", file=None, flush=False):
        # The server's stdout carries JSON-RPC, so the program's own print goes to logs.
        if file is not None:
            builtins.print(*args, sep=sep, end=end, file=file, flush=flush)
            return
        text = (" " if sep is None else sep).join(map(str, args)) + ("\n" if end is None else end)
        with self.lock:
            self.out.append(text)

    def tool(self, name):
        def call(*args, **arguments):
            if args:
                raise TypeError(f"lf.{name} takes keyword arguments: lf.{name}(**arguments)")
            return self.call(name, arguments)
        call.__name__ = name
        return call

    def reply(self, failure=None, value=None):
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
        return body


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


def run(server, code, timeout_seconds=None, session="default"):
    if not isinstance(code, str):
        raise RuntimeFault("invalid_arguments", "program code must be a string")
    state = _Run(server)
    try:
        compiled = _compile(code)
    except (SyntaxError, ValueError) as e:  # ValueError: a null byte, before Python 3.12
        where = f" (line {e.lineno})" if getattr(e, "lineno", None) else ""
        return state.reply(("ParseError", f"{type(e).__name__}: {getattr(e, 'msg', e)}{where}"))
    lf = types.SimpleNamespace(**{name: state.tool(name) for name in server.schemas if name != "program"})
    namespace = {"__name__": MODULE, "__builtins__": builtins, "lf": lf, "print": state.print,
                 "LocalForgeError": LocalForgeError}
    exec(compiled, namespace)
    main = namespace.pop("__program__")
    outcome = {}

    def target():
        try:
            outcome["value"] = main()
        except BaseException as e:
            outcome["error"] = e

    thread = threading.Thread(target=target, name="localforge-program", daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        return state.reply(_failure(outcome["error"]))
    try:
        value = _plain(outcome.get("value"), state)
    except (TypeError, ValueError) as e:
        return state.reply(("InvalidDataValue", f"the return value can't be sent as JSON: {e}"))
    return state.reply(value=value)
