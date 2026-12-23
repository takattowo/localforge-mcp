from __future__ import annotations
import argparse
import atexit
import copy
import difflib
import hmac
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from . import __version__
from .config import Config
from .errors import RuntimeFault
from .fit import fit as fit_reply
from .security import PathPolicy, Policy, READ_ACTIONS
from .processes import CALL_SECONDS, ProcessManager
from .capabilities import Capabilities, IMAGE_KEY, _clip
from .hub import ACTIONS as MCP_ACTIONS, Hub
from .lsp_bridge import ACTIONS as LSP_ACTIONS, LANGUAGES as LSP_LANGUAGES
from . import fit, program
from .state import StateStore
from .todos import TodoStore

PROTOCOL = "2025-06-18"
MAX_BATCH_CALLS = 16
# Tool names models know from other agents, for batch entries (the host
# checks top-level names itself); the result says which tool ran.
TOOL_ALIASES = {"bash": "execute", "shell": "execute", "sh": "execute", "powershell": "execute",
                "pwsh": "execute", "cmd": "execute", "grep": "search", "rg": "search", "ripgrep": "search"}
STDOUT_WRITE_TIMEOUT_SECONDS = 30
MAX_PENDING_REQUESTS = 128
# An image goes only in a tools/call reply's own content; batch and program results are JSON.
NESTED_IMAGE_NOTE = "Call {tool} directly to see the image(s): batch and program results carry no images."
# Sent in the initialize result; MCP clients may show it to the model.
INSTRUCTIONS = (
    "LocalForge rules: "
    "Call workspace get once at task start; follow project_instructions. "
    "Put independent reads/searches in ONE batch call (max 16, match results by index/label); "
    "fan out searches with multi_search. "
    "Edit files only with filesystem write/replace_text/multi_edit/apply_patch, "
    "never via execute, process, or any script. "
    "Long runs (builds, tests): process start, then process wait, not a long execute timeout. "
    "Stage explicit files only; git add -A/./--all is blocked."
)
SWITCH_OFF_INSTRUCTIONS = (
    "LocalForge rules: "
    "Call workspace get once at task start; follow project_instructions. "
    "Edit files only with filesystem write/replace_text/apply_patch, "
    "never via execute, process, or any script. "
    "Long runs (builds, tests): process start, then process wait, not a long execute timeout. "
    "Stage explicit files only; git add -A/./--all is blocked."
)

# Added to the instructions when require_absolute_paths is on.
ABSOLUTE_RULE = ("Name every location with an absolute path/cwd: absolute paths, or relative ones plus an absolute "
                 "cwd argument (filesystem, search, each multi_search entry, git, execute, process start; "
                 "workspace map and set_cwd take an absolute path); the "
                 "runtime cwd is shared by every chat. ")

def _location_fault(name, args, mode, where=None):
    """The relative_path fault for a call that leans on the runtime cwd, or None.

    One server serves every chat and task, and a set_cwd anywhere moves
    the cwd, so a relative path or a missing cwd could read or change
    another chat's repo. A call may name absolute paths, or pass an
    absolute cwd its relative paths resolve against. A call the mode
    forbids anyway is left to that check, so its error says why.
    """
    action = args.get("action")
    if name == "filesystem" and action in ("restore", "checkpoints", "undo") and args.get("path") is None:
        return None  # the checkpoints name their own absolute paths; undo then says it needs a path
    if name in ("filesystem", "search"):
        if name == "filesystem" and mode == "READ_ONLY" and action not in READ_ACTIONS:
            return None
        keys = ("cwd",) if args.get("cwd") is not None else (
            ("path", "destination") if name == "filesystem" and action in ("copy", "move") else ("path",))
    elif name == "workspace" and action in ("map", "set_cwd"):
        keys = ("path",)  # no cwd argument here
    elif name == "lsp":
        keys = tuple(key for key in ("path", "root") if args.get(key) is not None)  # no cwd argument here
    elif mode not in ("READ_ONLY", "WORKSPACE") and (name in ("git", "execute") or (name == "process" and action == "start")):
        keys = ("cwd",)
    else:
        return None
    for key in keys:
        value = args.get(key)
        if value is None and key == "destination":
            continue  # the action names its own missing argument
        # On Windows a rooted path without a drive (\x) follows the current drive, so it is not absolute either.
        if not isinstance(value, str) or not Path(value).is_absolute():
            where = where or (f"{name} {action}" if action else name)
            got = "none given" if value is None else f"got {value!r}"
            need = "an absolute cwd" if key == "cwd" else f"an absolute {key}" + (
                "" if name in ("workspace", "lsp") else ", or an absolute cwd")
            return RuntimeFault("relative_path",
                                f"{where} needs {need} ({got}): the runtime cwd is shared by every chat and "
                                "task, so a relative one could reach another repo")
    return None

def _guarded_write(emit, timeout):
    """Run emit() on a helper thread with a timeout.

    Returns True when emit() completed, False when it failed
    or is still blocked. A blocked helper stays blocked only
    until the pipe drains or breaks, so a client that stops
    reading cannot pin a worker thread forever.
    """
    done = threading.Event()
    ok = False

    def _run():
        nonlocal ok
        try:
            emit()
            ok = True
        except (BrokenPipeError, OSError, ValueError):
            ok = False
        finally:
            done.set()

    threading.Thread(target=_run, daemon=True).start()
    if not done.wait(timeout):
        return False
    return ok

def _progress_token(params):
    """The progressToken (a string or a finite number) in a tools/call request's params._meta, else None."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    if isinstance(token, float) and not math.isfinite(token):
        return None
    return token if isinstance(token, (str, int, float)) and not isinstance(token, bool) else None

class _Watched:
    __slots__ = ("token", "start", "cancel", "ticks")  # ticks: how many have been sent

    def __init__(self, token, cancel):
        self.token, self.start, self.cancel, self.ticks = token, time.monotonic(), cancel, 0

class _Progress:
    """notifications/progress every interval seconds, from one timer thread, for the stdio calls in
    flight that sent a progressToken. A call gets none once its cancel event is set or stop() returns."""

    def __init__(self, write, interval):
        self._write, self._interval = write, interval
        self._calls = {}  # key -> _Watched
        self._lock = threading.Lock()
        self._thread = None

    def start(self, token, cancel):
        """A key for stop(), or None when no timer thread could start (the call then gets no progress)."""
        key = object()
        with self._lock:
            self._calls[key] = _Watched(token, cancel)
            if self._thread is None:
                thread = threading.Thread(target=self._run, name="localforge-progress", daemon=True)
                try:
                    thread.start()
                except RuntimeError as e:  # no thread to spare
                    del self._calls[key]
                    print(f"localforge: progress timer did not start: {e!r}", file=sys.stderr)
                    return None
                self._thread = thread
        return key

    def stop(self, key):
        # Notifications are written under the lock, so none can follow the reply written after this.
        with self._lock:
            self._calls.pop(key, None)

    def close(self):
        """No more notifications at all: for the calls a shutdown dropped, whose stop() never comes."""
        with self._lock:
            self._calls.clear()

    def _run(self):
        try:
            self._loop()
        except Exception as e:
            print(f"localforge: progress timer stopped: {e!r}", file=sys.stderr)
        finally:
            # A dead timer must not stay registered, or no later call would start a new one.
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _loop(self):
        while True:
            with self._lock:
                if not self._calls:
                    self._thread = None
                    return
                now, wait = time.monotonic(), self._interval
                for call in self._calls.values():
                    ticks = int((now - call.start) // self._interval)
                    if ticks > call.ticks and not call.cancel.is_set():
                        call.ticks = ticks
                        seconds = round(ticks * self._interval, 3)
                        self._write({"jsonrpc": "2.0", "method": "notifications/progress",
                                     "params": {"progressToken": call.token, "progress": seconds,
                                                "message": f"running {seconds:g} s"}})
                    wait = min(wait, call.start + (ticks + 1) * self._interval - now)
            time.sleep(max(wait, 0.01))

def _bare_tool_name(name):
    """Strip a host prefix from a tool name.

    Hosts may expose tools under prefixed names such as
    "MyHost_localforge__search". Local tool names never
    contain "__", so the segment after the last "__" is the
    tool this server knows.
    """
    return name.split("__")[-1] if "__" in name else name

# Smallest per-string cut tried before long lists are trimmed instead.
PREVIEW_MIN_CUT = 256
PREVIEW_CUT_NOTE = "; full result in result_path]"
# A string only this much over the cut stays whole: the marker would
# make it longer, not shorter.
PREVIEW_MARKER_ROOM = 80
# Cursors and counts that describe the uncut result: following them
# from a cut preview would skip what was cut, so they are dropped.
PREVIEW_STALE_KEYS = ("next_line", "next_offset", "next_page", "next_after", "line_end", "bytes_returned")
# Quick shows a reply it takes for an error (isError, or a top-level success false) as its whole result envelope,
# escaped again with json's defaults, and counts that: ERROR_ENVELOPE + len(json.dumps(text)) characters, so one
# character of the text counts up to 12 (an emoji: two \u escapes).
ERROR_ENVELOPE = 58


def _error_chars(text):
    """Characters Quick counts for a reply text it shows as an error."""
    return ERROR_ENVELOPE + len(json.dumps(text))

def _safe_text(text):
    # Lone surrogates (Windows file names) cannot be sent as UTF-8.
    return text.encode("utf-8", "replace").decode("utf-8")

def _cut_text(text, limit):
    """Head of text up to limit characters, on a line boundary when possible."""
    text = _safe_text(text)
    if len(text) <= limit + PREVIEW_MARKER_ROOM:
        return text
    head = text[:limit]
    newline = head.rfind("\n")
    # Snap to a line end only when that keeps most of the head, so a
    # short first line cannot swallow a long one.
    if newline >= limit // 2:
        head = head[:newline + 1]
        total = text.count("\n") + (not text.endswith("\n"))
        shown = f"lines 1-{head.count(chr(10))} of {total}"
    else:
        shown = f"{len(head.encode('utf-8'))} of {len(text.encode('utf-8'))} bytes"
    return f"{head}...[cut: showing {shown}{PREVIEW_CUT_NOTE}"

def _keeps_whole(key):
    # Paths and ids are handles the agent passes back: never cut them.
    return isinstance(key, str) and (key == "cwd" or key.endswith("path") or key.endswith("_id"))

def _shrink(value, limit, items=None, dropped=None):
    """Copy of a JSON value with strings cut to limit and lists to items.

    Returns (copy, cut), cut telling whether anything inside was cut.
    In every dict whose subtree lost part of a string or list, the
    cursors that described the uncut value are dropped (their names
    added to the dropped set, when given), and truncated (or the
    child's own <key>_truncated) is set to true where the dict already
    has that key; no such key is added.
    """
    if isinstance(value, str):
        out = _cut_text(value, limit)
        return out, len(out) != len(_safe_text(value))
    if isinstance(value, dict):
        out, cut = {}, []
        for key, item in value.items():
            name = _safe_text(key) if isinstance(key, str) else key
            if isinstance(item, str) and _keeps_whole(key):
                out[name] = _safe_text(item)
                continue
            out[name], child_cut = _shrink(item, limit, items, dropped)
            if child_cut:
                cut.append(name)
        if cut:
            for key in PREVIEW_STALE_KEYS:
                if key in out:
                    del out[key]
                    if dropped is not None:
                        dropped.add(key)
            if "truncated" in out:
                out["truncated"] = True
            for key in cut:
                if f"{key}_truncated" in out:
                    out[f"{key}_truncated"] = True
        return out, bool(cut)
    if isinstance(value, list):
        kept, cut = [], False
        for item in value[:items]:
            shrunk, child_cut = _shrink(item, limit, items, dropped)
            kept.append(shrunk)
            cut = cut or child_cut
        if len(kept) < len(value):
            kept.append(f"...[cut: showing {len(kept)} of {len(value)} items{PREVIEW_CUT_NOTE}")
            cut = True
        return kept, cut
    return value, False

_INTEGER = re.compile(r"[+-]?\d+")
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")

def _shown(value):
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."

def _coerce(schema, value, where, errors):
    """value fixed to its schema type, where the form is unambiguous.

    Models often send "false" or "5" as strings, a bare string for a
    list of strings, or an array or object as a JSON string. Only those
    forms are fixed: "true"/"false" (any case) for booleans, digit
    strings for integers and numbers, a string that is not a JSON list
    as a one-item list of strings (also one that is JSON but not a
    list of strings, like the glob "[1]"), and a JSON string holding the
    expected array or object. Any other string for a boolean, number,
    array or object adds "<where>: expected ..., got ..." to errors, as
    does a non-boolean (other than null) for a boolean. Other values
    pass through unchanged.
    """
    kind = schema.get("type")
    if isinstance(value, str):
        text = value.strip()
        if kind == "boolean":
            if text.lower() in ("true", "false"):
                return text.lower() == "true"
            errors.append(f"{where}: expected true or false, got {_shown(value)}")
            return value
        if kind in ("integer", "number"):
            if _INTEGER.fullmatch(text):
                try:
                    return int(text)
                except ValueError:
                    # Past Python's int-from-string digit limit (4300).
                    errors.append(f"{where}: expected {'an integer' if kind == 'integer' else 'a number'}, "
                                  f"got a {len(text)}-digit number")
                    return value
            if kind == "number" and _NUMBER.fullmatch(text):
                return float(text)
            errors.append(f"{where}: expected {'an integer' if kind == 'integer' else 'a number'}, got {_shown(value)}")
            return value
        if kind in ("array", "object"):
            try:
                # strict=False: line breaks in its strings, which models often leave unescaped there.
                parsed, invalid = json.loads(value, strict=False), None
            except ValueError as e:
                parsed, invalid = None, e
            strings = kind == "array" and schema.get("items", {}).get("type") == "string"
            # "[1]" is JSON, but for a list of strings it is a one-item
            # list (a character-class glob), not [1].
            if strings and isinstance(parsed, list) and not all(isinstance(item, str) for item in parsed):
                return [value]
            if isinstance(parsed, list if kind == "array" else dict):
                value = parsed
            elif strings:
                return [value]
            else:
                wanted = "an array (a JSON list)" if kind == "array" else "an object"
                why = f" (not valid JSON: {invalid})" if invalid else ""
                errors.append(f"{where}: expected {wanted}, got {_shown(value)}{why}")
                return value
    if kind == "boolean" and value is not None and not isinstance(value, bool):
        # 1 or [] would pass a truthiness test, e.g. delete's recursive.
        errors.append(f"{where}: expected true or false, got {_shown(value)}")
        return value
    if kind == "array" and isinstance(value, list) and "items" in schema:
        return [_coerce(schema["items"], item, f"{where}[{index}]", errors) for index, item in enumerate(value)]
    if kind == "object" and isinstance(value, dict) and "properties" in schema:
        return _coerce_fields(schema["properties"], value, f"{where}.", errors)
    return value

def _coerce_fields(properties, args, prefix, errors):
    return {key: _coerce(properties[key], item, prefix + key, errors) if key in properties else item
            for key, item in args.items()}

SCHEMAS = {
    "workspace": {"type": "object", "properties": {
        "action": {"enum": ["get", "set_cwd", "map"], "description": "get returns roots and Git root, plus, in a Git repo, branch, dirty (git status --porcelain lines, repo-root relative, at most 50) and recent_commits (last 5), left out when the mode forbids running git; set_cwd changes runtime directory; map outlines the folder at path."},
        "path": {"type": "string", "description": "Directory for set_cwd, inside read roots: absolute while require_absolute_paths is on (default), relative to the cwd only when it is off; for map, the absolute folder to outline (the cwd if left out while require_absolute_paths is off)."},
        "budget_tokens": {"type": "integer", "description": "map: size of the outline in tokens, about 4 characters each (default 1000, 100 to 8000)."},
        "focus": {"type": "array", "items": {"type": "string"}, "description": "map: paths (relative to the mapped folder, or absolute) or names to rank first, such as the file you are about to change or an entry point like Program.cs."}}, "required": ["action"]},
    "filesystem": {"type": "object", "properties": {
        "action": {"enum": ["read", "list", "stat", "write", "replace_text", "multi_edit", "apply_patch", "mkdir", "delete", "move", "copy", "checkpoints", "restore", "undo"], "description": "read with line_start/line_end is line mode: numbered text (one 'N<TAB>line' per line, up to 2000 lines, each cut to 2000 characters; next_line continues). Without them, read of a text file over read_outline_bytes (default 18000 bytes) returns its outline (definitions or Markdown headings, when it has any), its line count (null when the file is too big to count) and its first lines, with truncated, and next_line when lines remain, unless full: true, a non-zero offset or max_bytes is passed; every other read is byte mode. read on a directory lists it like list, with a note. read on a PNG, JPEG, GIF or WebP image (up to 1.5 MB) returns the image itself, in either mode, and a bigger one shrunk (first frame, upright, 8-bit, re-encoded, scaled down; resized says how; the file is unchanged) when Pillow is installed, else image_too_large; batch and program results leave it out, unshrunk. read on a PDF, .docx or .pptx returns its text, each page (slide) after a '--- page N ---' line, with format, pages, pages_total, truncated (more remains) and next_page: continue with pages '<next_page>-', or, when one page was cut, with pages=next_page and offset=next_offset; line_start/line_end are refused there. list is paginated. multi_edit applies several exact replacements to one file, validated end-to-end and written once. apply_patch takes a unified diff string. copy duplicates a file (or a directory with recursive=true) without shell quoting issues. checkpoints lists the saved backups under the read roots, newest first (path: a file or folder; group; limit). restore puts back one checkpoint, or every file of a group, after backing up what it replaces (undo_group). undo (path required) reverts the newest change not yet undone; again steps further back; it does not redo: for that, restore with group=<undo_group>."},
        "path": {"type": "string", "description": "Target path: absolute, or relative to cwd. Reads need read roots, writes need write roots."},
        "cwd": {"type": "string", "description": "Folder a relative path and destination resolve against, else the runtime cwd, which every chat shares. While require_absolute_paths is on (default) it must be absolute, and a relative path without it is refused."},
        "content": {"type": "string", "description": "Full replacement content for write; overwrites the file."},
        "destination": {"type": "string", "description": "Destination path for move/copy; move and copy create missing parent dirs. An existing file there is refused unless overwrite is true; an existing directory is never replaced. A folder cannot go into itself, nor a file be copied onto itself."},
        "overwrite": {"type": "boolean", "description": "Let move/copy replace an existing destination file, default false."},
        "recursive": {"type": "boolean", "description": "true creates parent dirs for mkdir, deletes non-empty dirs for delete, copies directories for copy."},
        "encoding": {"type": "string", "description": "Text encoding, default utf-8. Pass utf-16 or utf-32 for such files (changes keep their byte order mark); write with utf-8 turns one into UTF-8 (a file with a byte order mark keeps one)."},
        "offset": {"type": "integer", "description": "Byte offset for legacy read mode; for a document read, characters to skip in the first page returned (next_offset); list page offset when action is list. Ignored in line mode."},
        "max_bytes": {"type": "integer", "description": "Byte cap for legacy read mode."},
        "pages": {"type": "string", "description": "read of a PDF, .docx or .pptx only: pages (slides) to return, such as 3, 1-5, 2,4,7-9 or 5- (page 5 on), at most 20 per call; default 1-. A range running past the end is clamped. A .docx is split at its page breaks. PDF needs the pdf extra."},
        "max_chars": {"type": "integer", "description": "read of a document only: most characters returned, at least 100; default and at most max(100, max_read_chars)."},
        "full": {"type": "boolean", "description": "read of a text file over read_outline_bytes: true returns it in byte mode (up to max_file_read_bytes) instead of its outline and first lines; default false. Changes nothing for line_start/line_end, a non-zero offset, max_bytes, pages, max_chars, smaller files, images or documents. A read a program makes is never outlined."},
        "old_text": {"type": "string", "description": "Text to find for replace_text; exact, else retried ignoring typographic quotes/dashes/spaces, then trailing whitespace per line, then without read's N<TAB> line-number prefixes (the result then has match); an exact match that could be those numbered lines instead is refused."},
        "new_text": {"type": "string", "description": "Replacement text for replace_text."},
        "expected_occurrences": {"type": "integer", "description": "Required match count for replace_text, default 1."},
        "replace_all": {"type": "boolean", "description": "replace_text: replace every exact match of old_text (at least one) without giving the count, no typography/whitespace fallback; with expected_occurrences too, exactly that many exact matches."},
        "edits": {"type": "array", "minItems": 1, "maxItems": 32,
            "description": "Exact replacements for multi_edit, applied in order: [{\"old_text\": \"foo\", \"new_text\": \"bar\"}]. The whole set is validated before anything is written; a failing edit leaves the file untouched. Pass expected_occurrences inside an entry when the text repeats.",
            "items": {"type": "object", "properties": {
                "old_text": {"type": "string", "description": "Text to find; exact, else retried ignoring typographic quotes/dashes/spaces, then trailing whitespace per line, then without read's N<TAB> line-number prefixes (the edit then has match); an exact match that could be those numbered lines instead is refused, as is numbered old_text reaching a line an earlier entry shifted or changed (put numbered edits first, bottom to top)."},
                "new_text": {"type": "string", "description": "Replacement text."},
                "expected_occurrences": {"type": "integer", "description": "Required match count, default 1."},
                "replace_all": {"type": "boolean", "description": "Replace every exact match (at least one); with expected_occurrences too, exactly that many exact matches."}},
                "required": ["old_text", "new_text"]}},
        "line_start": {"type": "integer", "description": "1-based first line for line-mode read, default 1. Past the end of the file, the last lines come back with a note. Negative -K reads the last K lines, numbered as in the file (no line_end)."},
        "line_end": {"type": "integer", "description": "Inclusive last line for line-mode read, default end of file."},
        "limit": {"type": "integer", "description": "Max list or checkpoints entries returned, default 200, clamped 1..1000."},
        "glob": {"type": "array", "items": {"type": "string"}, "description": "Fnmatch filters on entry name for list."},
        "include_hidden": {"type": "boolean", "description": "Include dotfiles in list, default false."},
        "patch": {"type": "string", "description": "Unified diff for apply_patch (git diff headers are fine): modify or create files, all-or-nothing. Each hunk goes where its context and removed lines match exactly, nearest the stated line, else retried ignoring trailing whitespace, then indentation (added lines take the file's indent), then typographic quotes/dashes/spaces (in indents too; added lines keep the patch's indent characters); header line counts are not checked. Each file in the reply has diff, added/removed, and hunks [{stated, placed, match?}] for hunks placed elsewhere or by a retry (match names it). Renames and copies are refused (move first), as is a file named in two sections (merge its hunks)."},
        "checkpoint": {"type": "string", "description": "restore: the checkpoint id an edit returned (or from action checkpoints)."},
        "group": {"type": "string", "description": "restore: a checkpoint_group, or the undo_group a restore or undo returned, to put back every file of that call; checkpoints: list only that group."}}, "required": ["action"]},
    "search": {"type": "object", "properties": {
        "query": {"type": "string", "description": "Text or regex to find. Omit it with files_only to list files by name."},
        "path": {"type": "string", "description": "File or directory to search: absolute, or relative to cwd."},
        "cwd": {"type": "string", "description": "Folder a relative path resolves against, else the runtime cwd, which every chat shares. While require_absolute_paths is on (default) it must be absolute, and a relative path without it is refused."},
        "glob": {"type": "array", "items": {"type": "string"}, "description": "Include patterns, relative to the search path, with ripgrep (.gitignore-style) rules: no slash matches at any depth, a slash anchors to the search path, ** spans folders, case-sensitive."},
        "exclude": {"type": "array", "items": {"type": "string"}, "description": "Extra excludes, relative to the search path; built-ins (.git, .venv, node_modules, etc.) always apply."},
        "case_sensitive": {"type": "boolean", "description": "Case-sensitive match, default false."},
        "max_results": {"type": "integer", "description": "Match cap 1..5000 (more is capped, with a note when cut), default 200; counts matches, not files (files with files_only)."},
        "files_only": {"type": "boolean", "description": "List file paths only: without a query every file (glob filters names), with one the files whose content matches, one per file."},
        "fixed_string": {"type": "boolean", "description": "Literal match when true, regex when false, default true."},
        "context_lines": {"type": "integer", "description": "Surrounding lines per match, clamped 0..5, ignored with files_only. Returned as before/after lists of 'N<TAB>line'."},
        "include_hidden": {"type": "boolean", "description": "Search hidden files, default false."},
        "max_file_size_bytes": {"type": "integer", "description": "Skip larger files, default 1000000, must be positive."},
        "count": {"type": "boolean", "description": "Per-file counts of matching lines (blocks with multiline) instead of lines: counts [{path, count}] (most first), total, files; max_results caps the files listed. Not with files_only or max_per_file."},
        "multiline": {"type": "boolean", "description": "Let a regex span lines (. matches a line break too; a break in the query matches LF, so CRLF files need \\r?\\n). A match is a block of consecutive matching lines (a match on the same or the next line joins it), with line (its first), end_line and text (the block's lines); context_lines go around the whole block."},
        "offset": {"type": "integer", "description": "Page through every match in path order, then line order (no round-robin spread): skip this many (files with files_only or count), return up to max_results, and next_offset when more remain (not on a page with incomplete: true, where ripgrep stopped early; see error). 0 or more."},
        "sort": {"enum": ["path", "mtime"], "description": "files_only order: path (default) or mtime, newest first (ties in path order), to find recent work. mtime without files_only is refused."},
        "max_per_file": {"type": "integer", "description": "At most this many matches per file, 1 or more; a file cut short gets more_in_file: true. Not with count."}}},
    "git": {"type": "object", "properties": {
        "action": {"enum": ["status", "diff", "log", "show", "branch", "root", "run"], "description": "Preset operation, or run for an arbitrary git argument array."},
        "args": {"type": "array", "items": {"type": "string"}, "description": "Extra args appended to presets, or the full git args for run."},
        "include_untracked": {"type": "boolean", "description": "diff: also show untracked files that .gitignore does not hide, as added (diffed through a fresh throwaway index after the plain diff; the real index is untouched). Each new file is cut to 8000 bytes; nested repos and files over max_file_read_bytes are listed in untracked_skipped instead. Working tree only: not with --cached/--staged or a revision (invalid_arguments); no colour output (--color, --color=always, --color-words, --word-diff=color are refused); option values must be attached (-U1), except after -S, -G, -O, --diff-filter. status: lists every untracked file (--untracked-files=all); other actions ignore it, with a note."},
        "cwd": {"type": "string", "description": "Repository directory, absolute; required unless require_absolute_paths is off, then defaults to runtime cwd (shared by every chat)."}}, "required": ["action"]},
    "execute": {"type": "object", "properties": {
        "command": {"description": "Command to run. Prefer an argv array: no shell parsing, no quoting bugs. A string runs through the configured default_shell, so match its syntax.", "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]},
        "cwd": {"type": "string", "description": "Working directory, absolute; required (for process: on start) unless require_absolute_paths is off, then defaults to runtime cwd (shared by every chat)."},
        "timeout": {"type": "number", "description": "Seconds to wait, not milliseconds; default 120 (execute_background_after_seconds). A command still running then keeps running in the background: error_type backgrounded plus a process_id to follow with process read/stop. Long foreground waits risk gateway/outpost timeouts; use the process tool for waits and polling."},
        "kill_on_timeout": {"type": "boolean", "description": "Stop the command at its timeout (error_type timeout) instead of moving it to the background, default false."},
        "idle_timeout": {"type": "number", "description": "Seconds without any output (stdout or stderr), while the command itself still runs, after which its process tree is stopped: error_type idle_timeout, the output so far and a hint (if stopping it failed twice, also stop_error and a process_id: it may still run, and process stop ends it; a stop still going when the call ends also gives the process_id; such a kept entry counts toward max_processes until it is stopped); catches a command stuck on a prompt. Default idle_timeout_seconds (0: off), max 86400. A command moved to the background keeps it."},
        "shell": {"type": "boolean", "description": "Rarely needed. Strings auto-enable the shell; set true only to force an argv array through the shell for pipes and operators."},
        "env": {"type": "object", "description": "Extra environment variables; denied names raise environment_denied."},
        "input": {"type": "string", "description": "Optional stdin text, max 65536 chars."}}, "required": ["command"]},
    "process": {"type": "object", "properties": {
        "action": {"enum": ["start", "read", "wait", "write", "status", "list", "restart", "stop", "interrupt"], "description": "start, read, wait, write, status, list, restart, stop, or interrupt. start needs command; the others except list need process_id. interrupt sends Ctrl+C (SIGINT to the process group; on Windows Ctrl+Break to its process group), as does write with text exactly \"\\u0003\", and returns interrupted and exited (whether it ended within ~2 s); interrupt: unsupported means Ctrl+C could not be sent, so use stop. wait blocks until the process exits, an output line after `after` (default 0: all kept output) matches pattern, or wait_ms passes (default 60000, max 270000), and returns reason (matched, exited, timeout), matched, tail (last tail_lines lines), and next_after (after a match, a wait or read from it goes on with the line after the matched one; output_held true when it exited but something it started still holds its output; without a pattern that ends the wait after ~1 s): use it instead of polling read during builds and tests."},
        "process_id": {"type": "string", "description": "Stable id; auto-generated when start omits it."},
        "command": {"description": "Command to start. Prefer an argv array: no shell parsing, no quoting bugs. A string runs through the configured default_shell, so match its syntax.", "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]},
        "cwd": {"type": "string", "description": "Working directory, absolute; required (for process: on start) unless require_absolute_paths is off, then defaults to runtime cwd (shared by every chat)."},
        "shell": {"type": "boolean", "description": "Rarely needed. Strings auto-enable the shell; set true only to force an argv array through the shell for pipes and operators."},
        "env": {"type": "object", "description": "Extra environment variables; denied names raise environment_denied."},
        "idle_timeout": {"type": "number", "description": "start: seconds without any output, while the process itself still runs, after which its tree is stopped, and status, read and wait then show ended: idle_timeout (and stop_error if stopping it failed twice). Default idle_timeout_seconds (0: off), max 86400; restart keeps it."},
        "after": {"type": "integer", "description": "Log cursor from previous next_after for incremental reads; for wait, pattern only looks at lines that end after it, a line the cursor cuts matched whole (default 0: all kept output)."},
        "limit_bytes": {"type": "integer", "description": "Max log bytes per read."},
        "wait_ms": {"type": "integer", "description": "Wait in milliseconds: for read, for new output (default 0, max 60000); for wait, the most it blocks (default 60000, max 270000)."},
        "pattern": {"type": "string", "description": "wait: regex searched in each finished output line (stdout or stderr); the first match ends the wait."},
        "tail_lines": {"type": "integer", "description": "wait: how many last output lines to return, default 40, max 1000."},
        "grep": {"type": "string", "description": "read: regex; only finished output lines (either stream) that match come back. With grep or max_lines, read returns lines [{stream, text}] instead of stdout/stderr, more (true when more such lines remain) and next_after just past the last line returned (a later read or wait goes on there; an unfinished line comes back once it ends or its stream closes)."},
        "max_lines": {"type": "integer", "description": "read: at most this many lines, oldest first from the cursor (see grep)."},
        "format": {"enum": ["text", "chunks"], "description": "read output shape: text (default) returns stdout and stderr strings; chunks returns per-read chunks with seq and timestamps."},
        "text": {"type": "string", "description": "Stdin text for write."},
        "append_newline": {"type": "boolean", "description": "Append newline to stdin write, default true."},
        "force": {"type": "boolean", "description": "Force-kill the process tree on stop."}}, "required": ["action"]},
    "todo": {"type": "object", "properties": {
        "action": {"enum": ["get", "add", "update", "delete", "clear"], "description": "get lists todos; add appends one; update changes title or status; delete removes one; clear removes all."},
        "id": {"type": "integer", "description": "Todo id from get or add; required for update and delete."},
        "title": {"type": "string", "description": "Task text; required for add, optional for update."},
        "status": {"enum": ["pending", "in_progress", "completed"], "description": "Task state for update."}}, "required": ["action"]},
    "multi_search": {"type": "object", "properties": {
        "searches": {"type": "array", "minItems": 1, "maxItems": 16,
            "description": "Up to 16 independent searches run in parallel, e.g. [{\"query\": \"UserService\", \"glob\": [\"*.py\"]}, {\"query\": \"TODO\", \"files_only\": true}]. Each entry takes the same arguments as the search tool, plus an optional label echoed back with its results.",
            "items": {"type": "object", "properties": {
                "label": {"type": "string", "description": "Optional label echoed back to identify this search in the results."},
                "query": {"type": "string", "description": "Text or regex to find. Omit it with files_only to list files by name."},
                "path": {"type": "string", "description": "File or directory to search: absolute, or relative to cwd."},
                "cwd": {"type": "string", "description": "Folder a relative path resolves against, else the runtime cwd, which every chat shares. While require_absolute_paths is on (default) it must be absolute, and a relative path without it is refused."},
                "glob": {"type": "array", "items": {"type": "string"}, "description": "Include patterns, relative to the search path, with ripgrep (.gitignore-style) rules: no slash matches at any depth, a slash anchors to the search path, ** spans folders, case-sensitive."},
                "exclude": {"type": "array", "items": {"type": "string"}, "description": "Extra excludes, relative to the search path; built-ins (.git, .venv, node_modules, etc.) always apply."},
                "case_sensitive": {"type": "boolean", "description": "Case-sensitive match, default false."},
                "max_results": {"type": "integer", "description": "Match cap 1..5000 (more is capped, with a note when cut), default 200; counts matches, not files (files with files_only)."},
                "files_only": {"type": "boolean", "description": "List file paths only: without a query every file (glob filters names), with one the files whose content matches, one per file."},
                "fixed_string": {"type": "boolean", "description": "Literal match when true, regex when false, default true."},
                "context_lines": {"type": "integer", "description": "Surrounding lines per match, clamped 0..5, ignored with files_only."},
                "include_hidden": {"type": "boolean", "description": "Search hidden files, default false."},
                "max_file_size_bytes": {"type": "integer", "description": "Skip larger files, default 1000000, must be positive."},
                "count": {"type": "boolean", "description": "Per-file match counts instead of lines, as in search."},
                "multiline": {"type": "boolean", "description": "Let a regex span lines, as in search."},
                "offset": {"type": "integer", "description": "Page in path order from this match, as in search."},
                "sort": {"enum": ["path", "mtime"], "description": "files_only order: path (default) or mtime, newest first."},
                "max_per_file": {"type": "integer", "description": "At most this many matches per file, as in search."}}}},
        "ranges": {"type": "boolean", "description": "Answer 'what should I read': merge every search's matches into ranked line ranges [{path, start, end, hits, searches}] (most searches, then most hits, first) plus total_ranges; entries then keep only index, label, match_count and error, plus truncated and incomplete when true (incomplete: true on the result too when any entry was, as ranges may then be missing). A count or files_only entry gets an error: it has no lines to make ranges from."},
        "range_pad": {"type": "integer", "description": "Lines around each match in a range, default 3, at most 200."},
        "range_gap": {"type": "integer", "description": "Ranges in one file with this many lines between them or fewer merge, default 5."},
        "max_ranges": {"type": "integer", "description": "Most ranges returned, default 20."},
        "range_text": {"type": "boolean", "description": "Add each range's numbered lines ('N<TAB>line') as text (a range that gets text has its end cut to the file's last line), about 20000 characters in all: a range that doesn't fit, or whose file can't be read any more or is binary (a NUL in its first 8 KB), comes without text, a note counts those, and smaller ones after it still get theirs."},
        }, "required": ["searches"]},
    "batch": {"type": "object", "properties": {
        "calls": {"type": "array", "minItems": 1, "maxItems": 16,
            "description": "Tool calls to run in parallel (or in order, with sequential), e.g. [{\"tool\": \"search\", \"arguments\": {\"query\": \"todo\"}}, {\"tool\": \"git\", \"arguments\": {\"action\": \"status\"}}].",
            "items": {"type": "object", "properties": {
                "tool": {"type": "string", "description": "Tool to run: workspace, filesystem, search, multi_search, git, execute, process, mcp, or lsp. bash/shell/powershell/cmd run as execute (string commands in the configured default_shell, not that shell) and grep/rg as search, with a note."},
                "arguments": {"type": "object", "description": "Arguments for the tool; same shape as a tools/call request."},
                "label": {"type": "string", "description": "Optional label echoed back with this call's result."}},
                "required": ["tool"]}},
        "sequential": {"type": "boolean", "description": "Run the calls one at a time in order and stop at the first failed call (an error, or a result with success false); later calls are reported as skipped, as are calls left once the run has taken longer than execute_background_after_seconds. Default false: run in parallel."},
        }, "required": ["calls"]},
    "program": {"type": "object", "properties": {
        "code": {"type": "string", "description": "The Python program to run; a top-level return sends its value back."},
        "timeout_seconds": {"type": "number", "description": "Time limit for this program in seconds (default {program_timeout}, max {program_max_timeout})."},
        "session": {"type": "string", "description": "Whose kept values the program gets (default \"default\"); background tasks pass a unique one."}},
        "required": ["code"]},
    "mcp": {"type": "object", "properties": {
        "action": {"enum": list(MCP_ACTIONS), "description": "servers: every configured server with its state, tool count, last error and instructions. search: tools across servers by query words (optional server, limit default 10, max 50). describe: one tool's full definition (server, tool). call: run a tool (server, tool, arguments). add: write an entry to the servers file (name, server: the entry object). remove: delete one (name) and stop it. stop: stop a running server (server, optional session)."},
        "server": {"description": "Server name, as servers and search show it. For add, the entry object instead: {\"command\": \"npx\", \"args\": [...], \"env\": {...}, \"cwd\": ...} or {\"url\": \"https://.../mcp\", \"headers\": {\"Authorization\": \"Bearer ${TOKEN_VAR}\"}}, plus optional description, enabled, per_session, timeout_seconds, startup_timeout_seconds, idle_seconds; ${NAME} expands from LocalForge's environment.", "oneOf": [{"type": "string"}, {"type": "object"}]},
        "tool": {"type": "string", "description": "Tool name on that server, as search shows it."},
        "arguments": {"type": "object", "description": "The tool's arguments, matching its inputSchema."},
        "query": {"type": "string", "description": "search: words to look for in tool names, server names and descriptions, e.g. \"navigate screenshot\"; empty lists a server's tools."},
        "limit": {"type": "integer", "description": "search: most hits, default 10, max 50."},
        "timeout_seconds": {"type": "number", "description": "call: seconds to wait, default the server's timeout_seconds (120), max 280."},
        "session": {"type": "string", "description": "Instance of a per_session server to use (default \"default\"); background tasks pass a unique one, the same on every call."},
        "name": {"type": "string", "description": "add and remove: the server's name in the servers file."}},
        "required": ["action"]},
    "lsp": {"type": "object", "properties": {
        "action": {"enum": list(LSP_ACTIONS), "description": "definition, references, implementations, hover (type and docs) and calls take path, line and symbol (or column). symbols: a file's outline. workspace_symbols: symbols by query in path's project, or in root's for language. diagnostics: a file's errors and warnings. status: the servers with their state and any reason. restart and stop (optional language, root): restart after changes made outside LocalForge; the next call starts the server again."},
        "path": {"type": "string", "description": "The file, absolute; required except for status, restart, stop, and workspace_symbols with root and language."},
        "line": {"type": "integer", "description": "1-based line of the symbol."},
        "symbol": {"type": "string", "description": "The name on that line to ask about, e.g. a function name; occurrence picks a later match on the line."},
        "occurrence": {"type": "integer", "description": "Which match of symbol on the line, default 1."},
        "column": {"type": "integer", "description": "1-based character column, instead of symbol."},
        "query": {"type": "string", "description": "workspace_symbols: a name or part of one."},
        "root": {"type": "string", "description": "A project folder, absolute: workspace_symbols without a path, or which servers restart and stop reach."},
        "language": {"enum": list(LSP_LANGUAGES), "description": "workspace_symbols with root, or which servers restart and stop reach."},
        "direction": {"enum": ["incoming", "outgoing"], "description": "calls: incoming (callers, default) or outgoing (callees)."},
        "include_declaration": {"type": "boolean", "description": "references: list the declaration too, default false."},
        "max_results": {"type": "integer", "description": "symbols: default 200; diagnostics: default 50."},
        "wait": {"type": "number", "description": "Seconds to wait for a server still starting (diagnostics: also for a fresh set), max 120; default 0 answers starting at once."}},
        "required": ["action"]},
}
DESCRIPTIONS = {
    "workspace": "Inspect workspace, Git root and repo state (branch, dirty, recent_commits; not in modes that forbid running git), or change runtime current directory. Call get once at the start of a task: it also returns the project's AGENTS.md/CLAUDE.md rules (project_instructions, from the Git root down to the cwd, outermost first), which you must follow; set_cwd returns them for the new folder too. map returns a ranked outline of the absolute folder at path: the files other code depends on most, each with its key classes and functions and their line numbers (12│def f():), fitted to budget_tokens (default 1000). Use it first in an unfamiliar repo, before searching. Python is read exactly, other languages by line patterns. truncated and notes say what was left out (budget, time limit, file cap, big or unparsable files), and a last line … +N files and M symbols not shown says how much. A huge repo can take about 20 s and still be cut: pass a subfolder as path. An entry point few files refer to (Program.cs, main.py) ranks low: pass it in focus.",
    "filesystem": "Policy-checked real filesystem operations: line or byte reads (a plain read of a big text file returns its outline and first lines; full: true reads it in byte mode), viewing images, the text of PDF, Word (.docx) and PowerPoint (.pptx) files by page, paginated lists, atomic writes, guarded text replacement, multi_edit for several exact replacements per file (all-or-nothing), policy-checked copy. Edits return a short diff (and a check result when edit_checks is configured), so no re-read is needed to confirm them, plus changed_since_read and a note when the file changed on disk since LocalForge last read or wrote it; a missed old_text gets the closest lines in the error, to retry from, and a missing path gets similar names (a relative one that exists from the Git root is read from there, with a note). Never edit files via execute, process, or scripts; use write, replace_text, multi_edit, and apply_patch. Edits, deletes, moves and copies save the file's previous state first: the result has checkpoint (checkpoint_group for a patch, move or folder), or checkpoint_skipped and a note when no backup could be taken. undo needs path and reverts the newest LocalForge change of that file not yet undone (a restore counts); calling it again steps further back. restore takes exactly one of checkpoint or group and puts back that backup or every file of that call; it returns undo_group, and restore with group=undo_group is the redo (undo is not); a restore whose own backup would be over checkpoint_max_bytes is refused and writes nothing. checkpoints lists backups (path, group, limit). Only LocalForge's own changes are covered, not files commands change.",
    "search": "Repository text or filename search with glob filters, default ignores, and context lines. Content matches come grouped by file: results [{path, matches: [{line, text, before?, after?}]}] plus match_count; max_results counts matches; a cut page is spread round-robin across files (spread, total_matches). For an overview pass count (per-file counts, no lines); for complete pages pass offset (0, then each next_offset: path order, no spread); max_per_file caps each file (more_in_file); multiline lets a regex span lines (end_line); files_only with sort mtime lists the newest files first. Result paths under the call's cwd (else the runtime cwd) are relative to it, unless require_absolute_paths is on (default): then absolute. Several searches: use multi_search (or batch) in one call, not one search per turn.",
    "git": "Common structured Git operations plus a generic argument-array action. Anything beyond the presets goes through run, e.g. {\"action\": \"run\", \"args\": [\"commit\", \"-m\", \"fix parser\", \"--\", \"src/parser.py\"]}. Stage explicit files only; git add -A / --all / . is blocked. git never prompts: GIT_EDITOR is true, so commit needs -m.",
    "execute": "Run a command and wait for it, with structured output; argv arrays preferred. {shell_note}Long output is cut to head and tail and saved at stdout_path/stderr_path (up to max_capture_bytes; past process_buffer_bytes the oldest part is dropped and marked). A command still running at its timeout keeps running in the background instead of being killed (so does one that exited while a process it started still holds its output); the result has the output so far, error_type backgrounded, and a process_id for the process tool (read, stop). One call waits at most 270 s (Quick ends a tool call at 300 s): a longer timeout moves the command to the background then, and with kill_on_timeout it is stopped there at its timeout (process status shows ended: timeout). idle_timeout stops a command that prints nothing for that many seconds (error_type idle_timeout), such as one stuck on a prompt. A nonzero exit that means no match (rg, grep or findstr exit 1 with empty stderr; git grep 1) or success with info (robocopy 1 to 7; git diff --exit-code or --quiet 1) gives success true, the exit_code and a note. For long waits or polling, use the process tool instead of a long-timeout execute. Do not edit files with it; prefer the filesystem write, replace_text, or apply_patch actions.",
    "process": "Manage long-running processes with stable IDs, split streams, cursors, stdin, restart, and tree stop. wait blocks until a process exits or prints a line matching pattern (up to 270 s per call), so a build or test run needs no read polling. read with grep (regex) or max_lines returns only those finished lines, as lines [{stream, text}], with more and next_after. execute commands that outlive their timeout appear here with exec-* ids. For file edits, prefer the filesystem write, replace_text, or apply_patch actions.",
    "multi_search": "Run up to 16 independent searches in one call, e.g. {\"searches\": [{\"query\": \"UserService\", \"glob\": [\"*.py\"], \"label\": \"users\"}, {\"query\": \"TODO\", \"files_only\": true}]}. Each entry takes the same arguments as the search tool and returns the same grouped-by-file results. A failing entry is reported per-entry without failing the batch. For 'what should I read', pass ranges: true: every search's matches merged into line ranges ranked by how many searches hit them ([{path, start, end, hits, searches}], range_text adds the numbered lines), so one call names what to read.",
    "batch": "Run up to 16 tool calls in one call, in parallel, e.g. {\"calls\": [{\"tool\": \"search\", \"arguments\": {\"query\": \"todo\"}}, {\"tool\": \"git\", \"arguments\": {\"action\": \"status\"}}]}. Each entry names a tool and its arguments; tool names may carry the host prefix (MyHost_localforge__search). Distinct paths run concurrently while edits to the same file serialize. Results come back with index and label; match on those. A failing call is reported per-call without failing the batch. For dependent steps (edit, then run tests, then git commit) pass sequential: true: calls run one at a time in order, and after the first failed call (an error, or a result with success false, such as a failing or backgrounded execute or git command) the rest come back as skipped, so the commit never runs when the tests fail. The reply adds completed (calls run without failure) and stopped_at (index of the failed call, or of the first call skipped because the run already took longer than execute_background_after_seconds, or null). The calls of one batch share 280 s (Quick ends a tool call at 300 s): once that is used, an execute or git command still running moves to the background and a process wait or read or an mcp call stops waiting. Other results never stop the run: an edit whose check has ok false still counts as done, so check it yourself.",
    "todo": "Persistent task list (TodoWrite-style) with get, add, update, delete, and clear. Keep it current across turns: add before starting work, mark in_progress while working, completed when done. State survives server restarts.",
    "program": (
        "Run Python on the user's PC that calls LocalForge tools in this server; only its return value comes back: chain calls, shrink big results.\n"
        "`code` is plain synchronous Python, no code fence; a top-level `return x` sends x back (none: null). Tools are lf.<tool>(**arguments) with the direct tools' arguments, e.g. lf.search(query=\"x\", path=r\"C:\\repo\"): plain dicts back; a refused call raises LocalForgeError (.type, .message), a failed command returns success False. Use absolute paths or an absolute cwd. Every tool works (lf.batch, lf.multi_search run calls in parallel); processes, todos and the cwd are the ones direct calls see, so set_cwd moves it for every chat.\n"
        "Edit files only through lf.filesystem: open(), os, shutil and subprocess skip LocalForge's checks. print() goes to logs; os.system and uncaptured subprocess output can break the reply channel.\n"
        "keep(name=value): pickled copies, ready variables in the session's later programs (sets stay sets; functions and classes a program defines can't be kept); forget(name, ...?) drops. Background tasks: pass a unique session.\n"
        "Limits: {program_timeout} s (timeout_seconds, up to {program_max_timeout}), {program_max_calls} calls; a blocking call outside lf (time.sleep) can't be stopped until it returns. Reply: ok, value|error, logs, warnings, kept, calls [{tool, status, input}] (interrupted may still finish); if ok, completed calls only as completed {tool: n}. Over {program_reply}: spilled {path, bytes}, a 4000-byte preview, the first and last 5 calls (all in the file); or return less."),
    "mcp": (
        "Use the tools of other MCP servers (LocalForge's hub servers file) through this one tool. "
        "First search (query words, e.g. \"navigate screenshot\"; optional server), then call with server, tool and "
        "arguments (an object). search includes each hit's inputSchema when 10 or fewer come back, and each server's "
        "instructions; else describe (server, tool) gives the schema. servers lists every server with its state and "
        "last error. Servers start on first use and stop when idle; stop frees one (a browser, say). A per_session "
        "server runs one instance per session: pass the same unique session (your task name) on every call. call "
        "returns success, content (text blocks) or value (one JSON object or array, parsed), structuredContent and "
        "resources; images come back on direct calls only, not in batch or program. add (name, server: the entry "
        "object) and remove (name) change the servers file; both need a mode that writes. Configured at startup "
        "(`servers` shows the current ones): {mcp_servers}"),
    "lsp": (
        "Ask the project's language servers what code means: definition, references, implementations, hover (type, "
        "docs), calls (callers or callees), symbols (a file's outline), workspace_symbols, diagnostics (a file's "
        "errors); status, restart, stop. Prefer it to search for meaning (where a name is defined, its real uses, a "
        "type, who calls it, errors); search is for text, comments, strings and other languages. Python: "
        "basedpyright; TypeScript/JavaScript: typescript-language-server (needs a TypeScript 5 tsserver); C#: "
        "csharp-ls in opted-in repos (also list csharp in lsp_languages). path is absolute; lines and columns are "
        "1-based; pass symbol (the name on the line), not a column. starting: the server is booting, call again "
        "shortly or pass wait (seconds, max 120). unavailable: reason says what to install. timeout: retry; with busy, "
        "another call holds the file. error: message says why. status, restart and stop return {status, servers}. "
        "Servers see only "
        "LocalForge's own edits: after git checkout/pull, an execute that rewrites files or another editor, call "
        "restart (optional language, root) before relying on results. Edits of served files report new errors in "
        "their lsp block."),
}

# Filled into the execute description from default_shell.
SHELL_NOTES = {
    "powershell": "String commands run in Windows PowerShell 5.1: && and || are rewritten into if ($?) checks, except inside ( ) or after an assignment. ",
    "pwsh": "String commands run in PowerShell 7 (pwsh): && and || work. ",
    "cmd": "String commands run in cmd.exe. ",
    "sh": "String commands run in /bin/sh. ",
}

# Tools, actions and arguments that only exist with advanced_features.
SWITCHED_TOOLS = ("multi_search", "batch", "program")
SWITCHED_ACTIONS = {"filesystem": ("multi_edit",)}
SWITCHED_ARGS = {"filesystem": ("edits",)}

def _cut(text, *pairs):
    """text with each (old, new) pair replaced; every old must be in it."""
    for old, new in pairs:
        if old not in text:
            raise ValueError(f"not in text: {old!r}")
        text = text.replace(old, new)
    return text

def _switch_off_surface():
    """Schemas and descriptions: the tool surface when advanced_features is off."""
    schemas = {name: copy.deepcopy(schema) for name, schema in SCHEMAS.items() if name not in SWITCHED_TOOLS}
    for name, keys in SWITCHED_ARGS.items():
        for key in keys:
            del schemas[name]["properties"][key]
    for name, actions in SWITCHED_ACTIONS.items():
        action = schemas[name]["properties"]["action"]
        action["enum"] = [item for item in action["enum"] if item not in actions]
    fs = schemas["filesystem"]["properties"]
    fs["action"]["description"] = _cut(fs["action"]["description"], (
        " multi_edit applies several exact replacements to one file, validated end-to-end and written once.",
        " Several changes to one file: one apply_patch (all-or-nothing) instead of one replace_text per change."),
        ("; batch and program results leave it out, unshrunk.", "."))
    fs["full"]["description"] = _cut(fs["full"]["description"], (" A read a program makes is never outlined.", ""))
    descriptions = {name: text for name, text in DESCRIPTIONS.items() if name not in SWITCHED_TOOLS}
    descriptions["filesystem"] = _cut(descriptions["filesystem"],
                                      ("multi_edit for several exact replacements per file (all-or-nothing), ",
                                       "apply_patch for several changes in one all-or-nothing step, "),
                                      ("replace_text, multi_edit, and apply_patch.", "replace_text, and apply_patch."))
    descriptions["search"] = _cut(descriptions["search"], (
        " Several searches: use multi_search (or batch) in one call, not one search per turn.",
        " Several patterns: one regex with | and fixed_string false (e.g. \"foo|bar\"), or several searches sent "
        "in the same turn."))
    descriptions["mcp"] = _cut(descriptions["mcp"], (
        "resources; images come back on direct calls only, not in batch or program.", "resources and images."))
    return schemas, descriptions

SWITCH_OFF_SCHEMAS, SWITCH_OFF_DESCRIPTIONS = _switch_off_surface()

class Server:
    def __init__(self, cfg):
        self.cfg = cfg
        advanced = cfg.advanced_features
        self.schemas = SCHEMAS if advanced else SWITCH_OFF_SCHEMAS
        self.descriptions = DESCRIPTIONS if advanced else SWITCH_OFF_DESCRIPTIONS
        self.instructions = INSTRUCTIONS if advanced else SWITCH_OFF_INSTRUCTIONS
        if not cfg.mcp_hub:
            self.schemas = {name: schema for name, schema in self.schemas.items() if name != "mcp"}
            self.descriptions = {name: text for name, text in self.descriptions.items() if name != "mcp"}
        if cfg.require_absolute_paths:
            self.instructions = self.instructions.replace("Long runs", ABSOLUTE_RULE + "Long runs", 1)
        self.paths = PathPolicy(cfg)
        self.policy = Policy(cfg, self.paths)
        self.processes = ProcessManager(cfg, self.paths, self.policy)
        self.state = StateStore(cfg.state_file) if cfg.state_file else None
        self.cap = Capabilities(cfg, self.paths, self.policy, self.processes, self.state)
        self.processes.room = self.cap._room
        self.processes.left = self.cap._left
        if not self.cap.lsp.on:
            self.schemas = {name: schema for name, schema in self.schemas.items() if name != "lsp"}
            self.descriptions = {name: text for name, text in self.descriptions.items() if name != "lsp"}
        else:  # language lists the configured languages only; SCHEMAS itself stays whole
            self.schemas = {**self.schemas, "lsp": copy.deepcopy(self.schemas["lsp"])}
            self.schemas["lsp"]["properties"]["language"]["enum"] = list(self.cap.lsp.specs)
        self.todos = TodoStore(self.state)
        self.hub = Hub(cfg, self.policy, self.processes, self.cap.images, _coerce_fields) if cfg.mcp_hub else None
        # The program tool's keep() values, shared by every session's programs.
        self.kept = program.Kept()
        # tools/call requests in flight, by JSON request id: notifications/cancelled sets the event, and the
        # thread handling the request finds it in self._request.cancel (program and execute stop on it).
        self._cancels = {}
        self._cancels_lock = threading.Lock()
        self._request = threading.local()
        self._client_log = None
        # Name the client sent in initialize, for call_log lines.
        self.client = None
        self._call_log_lock = threading.Lock()
        self._call_log_off = False
        self.pool = ThreadPoolExecutor(max_workers=int(cfg.max_concurrency),
                                       thread_name_prefix="localforge")
        atexit.register(self.cleanup)

    def _log_to_client(self, level, message):
        # Plumbed in by run_stdio; direct callers (tests,
        # embedding) have no client channel to notify.
        if self._client_log is not None:
            self._client_log(level, message)

    def cleanup(self):
        if self.hub is not None:
            self.hub.close_all()
        self.cap.lsp.close()
        self.processes.cleanup()
        self.pool.shutdown(wait=False)
        if self.cap.checkpoints is not None:
            self.cap.checkpoints.close()

    def tools(self):
        cfg = self.cfg
        fills = {"{shell_note}": SHELL_NOTES.get(str(cfg.default_shell).lower(), ""),
                 # A default over the most a program may ask for is that most, which is what a run gets.
                 "{program_timeout}": f"{min(cfg.program_timeout_seconds, cfg.program_max_timeout_seconds):g}",
                 "{program_max_timeout}": f"{cfg.program_max_timeout_seconds:g}",
                 "{program_max_calls}": str(cfg.program_max_calls),
                 # A direct program's reply is held to the reply cap; with it off, to REPLY_BYTES.
                 "{program_reply}": (f"{self._reply_room()} characters" if self._reply_room()
                                     else f"{program.REPLY_BYTES} bytes"),
                 "{mcp_servers}": self.hub.summary if self.hub else ""}

        def fill(text):
            for key, value in fills.items():
                text = text.replace(key, value)
            return text

        tools = []
        for name, text in self.descriptions.items():
            schema = self.schemas[name]
            if name == "program":
                schema = copy.deepcopy(schema)
                timeout = schema["properties"]["timeout_seconds"]
                timeout["description"] = fill(timeout["description"])
            tools.append({"name": name, "description": fill(text), "inputSchema": schema,
                          # They change nothing, so a host may ask less before running them.
                          **({"annotations": {"readOnlyHint": True}} if name in ("search", "multi_search") else {})})
        return tools

    ARG_KEYS = {
        "workspace": ("action", "path", "dir", "budget_tokens", "focus"),
        "filesystem": ("action", "path", "file", "target", "content", "text", "destination", "dest", "recursive", "encoding", "offset",
                        "max_bytes", "old_text", "old", "find", "new_text", "new", "replacement", "expected_occurrences", "edits",
                        "line_start", "start", "line_end", "end", "limit", "glob", "include_hidden", "patch", "overwrite", "replace_all", "cwd",
                        "pages", "max_chars", "checkpoint", "group", "full"),
        "search": ("query", "pattern", "path", "glob", "exclude", "case_sensitive", "max_results", "files_only",
                   "fixed_string", "context_lines", "include_hidden", "max_file_size_bytes", "cwd", "count", "multiline", "offset", "sort", "max_per_file"),
        "git": ("action", "args", "cwd", "include_untracked"),
        "execute": ("command", "cmd", "cwd", "timeout", "shell", "env", "input", "kill_on_timeout", "idle_timeout",
                    "inactivity_timeout"),
        "process": ("action", "process_id", "id", "command", "cmd", "cwd", "shell", "env", "after", "limit_bytes",
                    "wait_ms", "text", "append_newline", "force", "format", "pattern", "tail_lines", "idle_timeout",
                    "inactivity_timeout", "grep", "max_lines"),
        "multi_search": ("searches", "ranges", "range_pad", "range_gap", "max_ranges", "range_text"),
        "batch": ("calls", "sequential"),
        "todo": ("action", "id", "title", "status"),
        "program": ("code", "timeout_seconds", "session"),
        "mcp": ("action", "server", "tool", "arguments", "query", "limit", "timeout_seconds", "session", "name"),
        "lsp": ("action", "path", "line", "symbol", "occurrence", "column", "query", "root", "language", "direction",
                "include_declaration", "max_results", "wait"),
    }

    # Model-facing aliases: Quick's model is not trained on these
    # schemas, so it guesses nearby names (old/replacement instead
    # of old_text/new_text, as seen in dogfooding). Rename before
    # dispatch; a canonical key always wins over its alias.
    ALIASES = {
        "workspace": {"dir": "path"},
        "filesystem": {
            "file": "path", "target": "path",
            "old": "old_text", "find": "old_text",
            "new": "new_text", "replacement": "new_text",
            "text": "content", "dest": "destination",
            "start": "line_start", "end": "line_end",
        },
        "search": {"pattern": "query"},
        "execute": {"cmd": "command", "inactivity_timeout": "idle_timeout"},
        "process": {"cmd": "command", "id": "process_id", "inactivity_timeout": "idle_timeout"},
    }

    @classmethod
    def _apply_aliases(cls, name, arguments):
        renamed = dict(arguments)
        for alias, canonical in cls.ALIASES.get(name, {}).items():
            if alias not in renamed:
                continue
            if canonical in renamed:
                del renamed[alias]
            else:
                renamed[canonical] = renamed.pop(alias)
        # process has no timeout: callers send one in seconds, as execute's is, and Quick sends it as text
        # because the schema doesn't name it. wait caps wait_ms at 270 s anyway.
        if name == "process" and "timeout" in renamed and renamed.get("action") in ("wait", "read"):
            if "wait_ms" in renamed:
                del renamed["timeout"]
            elif not isinstance(renamed["timeout"], bool):
                try:
                    renamed["wait_ms"] = int(float(renamed["timeout"]) * 1000)
                    del renamed["timeout"]
                except (TypeError, ValueError, OverflowError):
                    pass
        return renamed

    def _arg_keys(self, name):
        keys = self.ARG_KEYS[name]
        if self.cfg.advanced_features:
            return keys
        return tuple(key for key in keys if key not in SWITCHED_ARGS.get(name, ()))

    def _unknown_argument(self, name, unknown):
        valid = self._arg_keys(name)
        hints = difflib.get_close_matches(unknown, valid, n=2, cutoff=0.6)
        message = f"Unknown argument '{unknown}'. Valid arguments: {', '.join(valid)}."
        if hints:
            message += f" Did you mean '{hints[0]}'?"
        return RuntimeFault("invalid_arguments", message)

    def _unknown_arg_fault(self, name, exc):
        match = re.search(r"unexpected keyword argument '([^']+)'", str(exc))
        if not match or name not in self.ARG_KEYS:
            raise exc
        return self._unknown_argument(name, match.group(1))

    def _refuse_switched_args(self, name, args):
        # Python names the first argument a function does not take; these
        # are taken by the capability, so name them the same way here.
        if self.cfg.advanced_features or name != "filesystem":
            return
        valid = self._arg_keys(name)
        for key in args:
            if key not in valid:
                if key in SWITCHED_ARGS[name]:
                    raise self._unknown_argument(name, key)
                return

    def call(self, name, arguments, images=False, from_program=False, nested=False, room=None, top=False):
        start = time.monotonic()
        # Only the request's own call logs progress, not the calls a batch or program makes on this thread.
        progress, self._request.progress = getattr(self._request, "progress", False), False
        fault = "ok"
        value = failure = None
        dropped = getattr(self.cap.images, "dropped", False)
        # A call a program makes, and any batch call inside it, reads without outlines: its result never reaches the model.
        in_program = getattr(self.cap.calling, "program", False)
        # outlined is this call's own: a nested read on this thread (sequential batch) restores it, so it never shows here.
        was_outlined, self.cap.calling.outlined = getattr(self.cap.calling, "outlined", False), False
        # The characters this call's reply may take, set by handle() for a direct call only: the calls it makes (a
        # batch's, a program's) see none, so their results come back whole.
        was_room, self.cap.calling.room = getattr(self.cap.calling, "room", None), room
        # A direct call's time (Quick ends a tool call at 300 s), shared by the calls it makes on this thread: a
        # sequential batch's, the edit checks of one patch (a batch hands it to its pool threads).
        was_deadline = getattr(self.cap.calling, "deadline", None)
        if top:
            self.cap.calling.deadline = start + CALL_SECONDS
        try:
            # Calls on this thread now (batch and program run theirs here) know their image would be dropped.
            self.cap.images.dropped = not images
            self.cap.calling.program = in_program or from_program
            value = self._dispatch(name, arguments)
            if not images and isinstance(value, dict) and IMAGE_KEY in value:
                del value[IMAGE_KEY]
                # filesystem read or mcp call: no alias renames action.
                self.cap._noted(value, NESTED_IMAGE_NOTE.format(tool=f"{name} {arguments.get('action')}"))
            return value
        except RuntimeFault as e:
            fault, failure = e.code, e
            raise
        except TypeError as e:
            enriched = self._unknown_arg_fault(name, e)
            fault, failure = enriched.code, enriched
            raise enriched from e
        except Exception as e:
            # The client gets a JSON-RPC internal error; call_log must not say ok.
            fault, failure = "internal_error", e
            raise
        finally:
            outlined, self.cap.calling.outlined = self.cap.calling.outlined, was_outlined
            self.cap.calling.room = was_room
            self.cap.calling.deadline = was_deadline
            self.cap.images.dropped = dropped
            self.cap.calling.program = in_program
            elapsed = int((time.monotonic() - start) * 1000)
            if os.environ.get("LOCALFORGE_LOG") == "1":
                print(f"localforge tool={name} ms={elapsed} {fault}", file=sys.stderr)
            if self.cfg.log_to_client:
                self._log_to_client("info", f"tool={name} ms={elapsed} {fault}")
            if self.cfg.call_log and not self._call_log_off:
                self._log_call(name, elapsed, fault, value, arguments, failure, progress,
                               nested=nested or from_program, outlined=outlined, top=top)

    def _log_call(self, name, ms, fault, value, arguments=None, failure=None, progress=False, nested=False,
                  outlined=False, top=False):
        # Tool, action, outcome, time and size only: arguments can hold paths, commands and secrets. call_log_errors
        # adds the start of what went wrong, which can hold them too, so it is off by default.
        failed = fault == "ok" and isinstance(value, dict) and (
            value.get("success") is False or (name == "program" and value.get("ok") is False))
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                 **({"client": self.client} if self.client else {}),
                 "tool": name, **self._log_action(name, arguments),
                 **({"progress": True} if progress else {}),
                 **({"nested": True} if nested else {}),
                 **({"image": True} if isinstance(value, dict) and value.get(IMAGE_KEY) else {}),
                 **({"outline": True} if outlined else {}),
                 # Mirrors _coerce, which reads a boolean argument given as a string by this rule.
                 **({"full": True} if isinstance(arguments, dict) and str(arguments.get("full")).strip().lower() == "true"
                    else {}),
                 "result": "failed" if failed else fault, "ms": ms}
        # Logging must never fail a call: on the first failure it warns and stays off, so the log has no silent gap.
        try:
            if value is not None:
                entry["chars"] = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str))
            if self.cfg.call_log_errors and entry["result"] != "ok":
                entry["error"] = self._log_error(failure, value)
        except (ValueError, TypeError) as e:
            self._log_failed(e)
            return
        if top:
            # handle() writes it once the reply is fitted, adding what was sent when the fit cut it.
            self._request.log = entry
        else:
            self._write_log(entry)

    def _flush_log(self, **sent):
        entry, self._request.log = getattr(self._request, "log", None), None
        if entry is not None:
            # cut and sent go before error, in the order README lists the keys.
            error = {"error": entry.pop("error")} if "error" in entry else {}
            self._write_log({**entry, **sent, **error})

    def _write_log(self, entry):
        try:
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            # shortcut: LocalForge servers of different clients can append to one file with no shared lock, and on Windows
            # two writes at the same instant can overwrite each other (a lost or broken line, never a failed call);
            # readers skip lines that don't parse. Add a file lock if that shows up.
            with self._call_log_lock:
                # Another thread may have just turned the log off; no line after its warning.
                if self._call_log_off:
                    return
                path = Path(self.cfg.call_log)
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(line)
        except (OSError, ValueError, TypeError) as e:
            self._log_failed(e)

    def _log_failed(self, e):
        with self._call_log_lock:
            if self._call_log_off:
                return
            self._call_log_off = True
        print(f"localforge: call_log unusable, calls are not logged until restart: {e}", file=sys.stderr)

    @staticmethod
    def _log_action(name, arguments):
        # The only argument values logged: a short identifier, else "other".
        def word(value):
            return value if len(value) <= 32 and re.fullmatch(r"[A-Za-z0-9_-]+", value) else "other"
        action = arguments.get("action") if isinstance(arguments, dict) else None
        if not isinstance(action, str):
            return {}
        logged = {"action": word(action)}
        args = arguments.get("args")
        if name == "git" and action == "run" and isinstance(args, list) and args:
            if isinstance(args[0], str) and not args[0].startswith("-"):
                logged["git_command"] = word(args[0])
        if name == "mcp" and isinstance(arguments.get("server"), str):
            logged["server"] = word(arguments["server"])
        return logged

    @staticmethod
    def _log_error(failure, value):
        # The first 200 characters of what went wrong, on one line. Only for a result that isn't ok: a fault, or a
        # value with success false (a command, an mcp call) or ok false (a program).
        if failure is not None:
            text = failure.message if isinstance(failure, RuntimeFault) else f"{type(failure).__name__}: {failure}"
        elif isinstance(value.get("error"), dict):
            text = f"{value['error'].get('kind')}: {value['error'].get('message')}"
        elif isinstance(value.get("error"), str):
            # An mcp call that got no result: its kind and message.
            text = f"{value.get('error_type')}: {value['error']}"
        elif "stdout" not in value and "stderr" not in value:
            # An mcp tool's own error result: its text, else its data.
            data = value.get("value", value.get("structuredContent"))
            text = " ".join(map(str, value.get("content") or [])) or (
                json.dumps(data, ensure_ascii=False, default=str) if data not in (None, "", [], {})
                else "an error result with no text")
        else:
            output = value.get("stderr") or value.get("stdout") or ""
            text = f"{value.get('error_type')} (exit {value.get('exit_code')}): {output}"
        return " ".join(str(text).split())[:200]

    def _dispatch(self, name, arguments):
        if name not in self.schemas:
            raise RuntimeFault("tool_not_found", f"Unknown tool: {name}")
        if not isinstance(arguments, dict):
            raise RuntimeFault("invalid_arguments", "Tool arguments must be an object")
        args = self._apply_aliases(name, arguments)
        missing = [key for key in self.schemas[name].get("required", []) if key not in args]
        if missing:
            raise RuntimeFault("invalid_arguments", f"Missing required argument(s): {', '.join(missing)}")
        errors = []
        properties = self.schemas[name]["properties"]
        if name == "multi_search":
            # Entries are fixed one by one below, so a bad one fails only itself.
            properties = {**properties, "searches": {key: item for key, item in properties["searches"].items()
                                                     if key != "items"}}
        args = _coerce_fields(properties, args, "", errors)
        if errors:
            raise RuntimeFault("invalid_arguments", "Invalid argument value(s): " + "; ".join(errors) + ".")
        self._refuse_switched_args(name, args)
        if self.cfg.require_absolute_paths:
            fault = _location_fault(name, args, self.cfg.mode)
            if fault:
                raise fault
        if name == "workspace": return self.cap.workspace(**args)
        if name == "filesystem": return self.cap.filesystem(**args)
        if name == "search": return self.cap.search(**args)
        if name == "multi_search":
            searches, invalid = args.get("searches"), {}
            if isinstance(searches, list):
                entry = SCHEMAS["multi_search"]["properties"]["searches"]["items"]["properties"]
                fixed = []
                for index, spec in enumerate(searches):
                    if isinstance(spec, dict):
                        problems = []
                        spec = _coerce_fields(entry, self._apply_aliases("search", dict(spec)),
                                              f"searches[{index}].", problems)
                        if problems:
                            invalid[index] = "Invalid argument value(s): " + "; ".join(problems) + "."
                        elif self.cfg.require_absolute_paths:
                            fault = _location_fault("search", spec, self.cfg.mode, f"multi_search searches[{index}]")
                            if fault:
                                invalid[index] = fault.as_dict()
                    fixed.append(spec)
                args["searches"] = fixed
            return self.cap.multi_search(**args, invalid=invalid)
        if name == "batch": return self.batch(**args)
        if name == "git": return self.cap.git(**args)
        if name == "execute": return self.cap.execute(**args, cancel=getattr(self._request, "cancel", None))
        if name == "todo": return self._todo(args)
        if name == "program": return program.run(self, **args, cancel=getattr(self._request, "cancel", None))
        if name == "mcp": return self.hub.run(**args, cancel=getattr(self._request, "cancel", None))
        if name == "lsp": return self.cap.lsp.tool(**args)
        action = args.pop("action")
        required_by_action = {
            "start": ["command"], "read": ["process_id"], "wait": ["process_id"], "write": ["process_id", "text"],
            "status": ["process_id"], "restart": ["process_id"], "stop": ["process_id"], "list": [],
            "interrupt": ["process_id"],
        }
        if action not in required_by_action:
            raise RuntimeFault("invalid_action", f"Unknown process action: {action}")
        missing = [key for key in required_by_action[action] if key not in args]
        if missing:
            raise RuntimeFault("invalid_arguments", f"Process {action} requires: {', '.join(missing)}")
        if action == "start": return self.processes.start(**args, base_cwd=self.cap.cwd)
        if action == "read": return self.processes.read(args.pop("process_id"), fmt=args.pop("format", "text"), **args)
        if action == "wait": return self.processes.wait(args.pop("process_id"), **args)
        if action == "write": return self.processes.write(args.pop("process_id"), args.pop("text"), **args)
        if action == "status": return self.processes.status(args["process_id"])
        if action == "list": return self.processes.list()
        if action == "restart": return self.processes.restart(args["process_id"])
        if action == "stop": return self.processes.stop(args.pop("process_id"), **args)
        if action == "interrupt": return self.processes.interrupt(args["process_id"])
        raise RuntimeFault("invalid_action", f"Unknown process action: {action}")

    def _todo(self, args):
        action = args.pop("action")
        if action == "get":
            return {"todos": self.todos.get()}
        if action == "add":
            title = args.get("title")
            if not isinstance(title, str) or not title.strip():
                raise RuntimeFault("invalid_arguments",
                                   "todo add requires a non-empty title, "
                                   'e.g. {"action": "add", "title": "Fix login bug"}')
            return self.todos.add(title.strip())
        if action in {"update", "delete"}:
            try:
                todo_id = int(args.get("id"))
            except (TypeError, ValueError):
                raise RuntimeFault("invalid_arguments",
                                   f"todo {action} requires an integer id "
                                   "from get or add")
            title = args.get("title")
            if title is not None and not isinstance(title, str):
                raise RuntimeFault("invalid_arguments", "todo title must be a string")
            if action == "delete":
                return self.todos.delete(todo_id)
            return self.todos.update(todo_id, title=title, status=args.get("status"))
        if action == "clear":
            return self.todos.clear()
        raise RuntimeFault("invalid_action", f"Unknown todo action: {action}")

    def batch(self, calls, sequential=False):
        """Run several tool calls in parallel within one tool call.

        Mirrors how CLI agents dispatch multiple tools per turn:
        the client spends one round-trip and gets every result back.
        Distinct paths run concurrently; edits to the same file
        serialize on that path. A failing call is reported per-call
        without failing the batch.

        With sequential, calls run one at a time in order and the run
        stops at the first call that raised or returned success false;
        the rest are reported as skipped, so dependent steps (edit,
        test, commit) fit in one round-trip.
        """
        if not isinstance(calls, list) or not calls:
            raise RuntimeFault("invalid_arguments",
                               "batch requires a non-empty calls array, "
                               "e.g. {\"calls\": [{\"tool\": \"search\", "
                               "\"arguments\": {\"query\": \"todo\"}}]}")
        if len(calls) > MAX_BATCH_CALLS:
            raise RuntimeFault("invalid_arguments",
                               f"batch accepts at most {MAX_BATCH_CALLS} calls")
        if not isinstance(sequential, bool):
            raise RuntimeFault("invalid_arguments", "batch sequential must be true or false")
        specs, notes = [], {}
        for index, call in enumerate(calls):
            if not isinstance(call, dict) or not isinstance(call.get("tool"), str):
                raise RuntimeFault("invalid_arguments",
                                   f"calls[{index}] must be an object with a "
                                   "'tool' name and an optional 'arguments' object")
            arguments = call.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise RuntimeFault("invalid_arguments",
                                   f"calls[{index}] arguments must be an object")
            name = _bare_tool_name(call["tool"])
            if name not in SCHEMAS and name.lower() in TOOL_ALIASES:
                alias = TOOL_ALIASES[name.lower()]
                notes[index] = f'There is no "{name}" tool, so this ran as "{alias}". Call "{alias}" directly.'
                if alias == "execute" and name.lower() != str(self.cfg.default_shell).lower():
                    notes[index] += (f" A string command runs in the configured default_shell "
                                     f"({self.cfg.default_shell}), not in {name}.")
                name = alias
            specs.append((index, name, dict(arguments), call.get("label")))
        results: list[dict] = [None] * len(specs)
        in_program = getattr(self.cap.calling, "program", False)
        deadline = getattr(self.cap.calling, "deadline", None)

        def finish(reply):
            for index, note in notes.items():
                results[index]["note"] = note
            return reply

        def run(index, name, arguments, label):
            # A batch's calls run on pool threads, which know nothing of the program that may have called it, nor of
            # the time its call has left.
            self.cap.calling.program, self.cap.calling.deadline = in_program, deadline
            if name in ("batch", "program"):
                results[index] = {"index": index, "tool": name, "label": label,
                                  "error": {"code": "invalid_arguments",
                                            "message": f"batch cannot nest {name} calls"}}
                return
            # Parallel calls would race on the cwd a set_cwd changes.
            if (name == "workspace" and not sequential
                    and self._apply_aliases(name, arguments).get("action") == "set_cwd"):
                results[index] = {"index": index, "tool": name, "label": label,
                                  "error": {"code": "invalid_arguments",
                                            "message": "set_cwd needs sequential: true in batch"}}
                return
            try:
                results[index] = {"index": index, "tool": name, "label": label,
                                  "result": self.call(name, arguments, nested=True)}
            except Exception as e:
                payload = e.as_dict() if isinstance(e, RuntimeFault) else {
                    "code": "internal_error", "message": str(e)}
                results[index] = {"index": index, "tool": name, "label": label,
                                  "error": payload}

        if sequential:
            stopped_at, reason = None, None
            # One worker runs the whole batch: past this budget the client
            # may have given up, so later calls (a commit, say) are skipped.
            budget = float(self.cfg.execute_background_after_seconds)
            started = time.monotonic()
            for index, name, arguments, label in specs:
                if stopped_at is None and index and time.monotonic() - started > budget:
                    stopped_at = index
                    reason = (f"the batch's time budget ({budget:g} s, execute_background_after_seconds) "
                              "was used up")
                if stopped_at is not None:
                    results[index] = {"index": index, "tool": name, "label": label, "skipped": True,
                                      "reason": reason}
                    continue
                run(index, name, arguments, label)
                result = results[index].get("result")
                if "error" in results[index] or (isinstance(result, dict) and result.get("success") is False):
                    stopped_at, reason = index, f"an earlier call failed (index {index})"
            completed = len(specs) if stopped_at is None else stopped_at
            return finish({"results": results, "completed": completed, "stopped_at": stopped_at})

        workers = min(len(specs), max(1, int(self.cfg.max_concurrency)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run, *spec) for spec in specs]
            for future in futures:
                future.result()
        return finish({"results": results})

    def _reply_room(self):
        """Characters a direct tools/call reply may take (max_reply_chars, or max_result_bytes when smaller), or None
        when the cap is off."""
        cap = int(self.cfg.max_reply_chars)
        return min(cap, int(self.cfg.max_result_bytes)) if cap else None

    def _fit_bytes(self, prefix, value, text, room, saved, shape=None, error=False, entries=None):
        """(value, text, fits): a reply fitted by fit.py to room characters and, trying smaller rooms, to
        max_result_bytes and, for a reply Quick shows as an error (error), to room characters as Quick counts it
        (_error_chars); fits is False when it is still over. Cut parts are saved with prefix, and saved maps each to
        its path ("" is the whole reply). shape(value, room) remakes a cut reply before it is measured; entries
        names a batch reply's list of results, for fit."""
        limit, most = int(self.cfg.max_result_bytes), room
        # The last try: at most 4 bytes a character, and in an error at most 12 characters as Quick counts it.
        floor = min(limit // 4, (most - ERROR_ENVELOPE - 2) // 12) if error else limit // 4
        lead = fit.ERROR_LEAD.format(room=most) if error else None

        def spill(data, suffix):
            return self.cap.spill(prefix, data, suffix, prune=False)

        def attempt(at):
            # One saved map for every try, so a part cut again is saved once.
            fitted, sent, cut = fit_reply(value, at, spill, text, saved, lead, entries)
            if cut and shape:
                fitted = shape(fitted, at)
                sent = json.dumps(fitted, ensure_ascii=False, separators=(",", ":"))
            size = len(sent.encode("utf-8", "surrogatepass"))
            shown = _error_chars(sent) if error else len(sent)
            return fitted, sent, size, shown, size <= limit and (shown <= most or not error)
        try:
            tries, over = 0, None  # over: the last room still over
            while True:
                fitted, sent, size, shown, fits = attempt(room)
                if fits or tries == 3:
                    break
                over = room
                # A room as much smaller as the worse of the two is over, the last try at the floor, which always
                # fits both.
                step = len(sent) * limit // size
                if error:
                    step = min(step, len(sent) * most // shown)
                room = floor if tries == 2 else max(floor, step - 64)
                tries += 1
            if fits and over is not None:
                # The steps take the cut part to be as dense as the whole reply, and it is often denser (an emoji
                # counts 12 in an error), so the room that fits can be far under the most that does: a few halvings
                # between it and the last room over (or the reply's own length) take the largest that fits.
                low, high = room, min(over, len(text))
                for _ in range(6):
                    if high - low <= max(32, high // 64):
                        break
                    middle = (low + high) // 2
                    found = attempt(middle)
                    if found[4]:
                        low, fitted, sent = middle, found[0], found[1]
                    else:
                        high = middle
            return fitted, sent, fits
        finally:
            if saved:
                self.cap.prune_spill()  # once a reply, however many parts it saved

    def _fit_result(self, name, value, text):
        """Keep a tool result under max_reply_chars (see fit.py) and max_result_bytes.

        With the cap off, or with the bytes still over after a few tries, only max_result_bytes:
        Hosts relay results through size-limited channels (Quick's
        device relay rejects roughly 300 KB). An oversized result is
        saved whole, indented so line-mode read can page through it.
        A dict result keeps its shape with long strings (and, if
        needed, long lists) cut until the reply fits a quarter of the
        limit; anything else is replaced by a short raw-JSON preview.
        Both carry the saved path. Returns (value, text).
        """
        room, saved = self._reply_room(), {}
        if room is not None:
            # What Quick shows as an error: isError (a program with ok false, see handle) or a top-level success false.
            error = isinstance(value, dict) and (value.get("success") is False
                                                 or (name == "program" and value.get("ok") is False))
            fitted, sent, fits = self._fit_bytes(f"{_bare_tool_name(name)}-cut", value, text, room, saved, error=error,
                                                 entries="results" if _bare_tool_name(name) == "batch" else None)
            if fits:
                return fitted, sent
            # Still over the bytes: the max_result_bytes preview below, which always holds them.
        limit = int(self.cfg.max_result_bytes)
        # surrogatepass: results can hold lone surrogates (Windows
        # file names), which plain UTF-8 encoding rejects.
        size = len(text.encode("utf-8", "surrogatepass"))
        if size <= limit:
            return value, text
        path = saved.get("")  # the whole reply, when fit() saved it already
        if path is None:
            try:
                path = self.cap.spill(f"{_bare_tool_name(name)}-result",
                                      json.dumps(value, ensure_ascii=False, indent=1), ".json")
            except OSError:
                path = None
        # A document read refuses line ranges and limit_bytes: it narrows by pages and max_chars.
        document = isinstance(value, dict) and "pages_total" in value
        narrow = ("narrow the call (pages, max_chars)." if document
                  else "narrow the call (max_results, line ranges, fewer batch entries)." if self.cfg.advanced_features
                  else "narrow the call (max_results, line ranges).")
        meta = {"result_too_large": True, "bytes": size, "result_path": path,
                "hint": ("Read result_path with filesystem read line_start/line_end or search it, or " + narrow)
                        if path else "Saving the full result failed; " + narrow}
        if isinstance(value, dict):
            budget = limit // 4
            steps, cut, items = [], budget, 1024
            while cut >= PREVIEW_MIN_CUT:
                steps.append((cut, None))
                cut //= 2
            while items:
                steps.append((PREVIEW_MIN_CUT, items))
                items //= 2
            for cut, items in steps:
                # The meta keys come first and win over same-named result
                # keys, except a hint of the result's own, which is kept.
                preview, dropped, own = dict(meta), set(), ""
                shrunk, _ = _shrink(value, cut, items, dropped)
                for key, item in shrunk.items():
                    if key == "hint" and isinstance(item, str):
                        own = item
                    else:
                        preview.setdefault(key, item)
                if dropped and path:
                    names = ", ".join(key for key in PREVIEW_STALE_KEYS if key in dropped)
                    preview["hint"] += (f" The cursors cut from this preview ({names}) are in result_path; "
                                        + ("or pass a smaller max_chars or fewer pages." if document
                                           else "or pass a smaller limit_bytes or line range."))
                if own:
                    preview["hint"] += " " + own
                out = json.dumps(preview, ensure_ascii=False, separators=(",", ":"))
                if len(out.encode("utf-8")) <= budget:
                    return preview, out
        value = meta
        safe = _safe_text(text)
        # JSON escaping can grow the preview, so shrink it until the reply fits.
        cap = min(2000, limit // 2)
        while True:
            value["preview"], _ = _clip(safe, cap)
            out = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            if len(out.encode("utf-8")) <= limit or cap == 0:
                return value, out
            cap //= 2

    def _cancel_event(self, request_id):
        with self._cancels_lock:
            return self._cancels.setdefault(json.dumps(request_id), threading.Event())

    def handle(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            raise ValueError("Invalid Request")
        method, request_id = request["method"], request.get("id")
        is_notification = "id" not in request
        if method == "initialize":
            params = request.get("params")
            info = params.get("clientInfo") if isinstance(params, dict) else None
            if isinstance(info, dict) and isinstance(info.get("name"), str):
                self.client = info["name"][:100]
            result = {"protocolVersion": PROTOCOL,
                      "capabilities": {"tools": {}, "logging": {}},
                      "serverInfo": {"name": "localforge-mcp", "version": __version__},
                      "instructions": self.instructions}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            params = request.get("params")
            cancel = self._cancel_event(request_id)
            self._request.log = None
            try:
                if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                    raise RuntimeFault("invalid_arguments", "tools/call requires params.name")
                self._request.cancel = cancel
                self._request.progress = _progress_token(params) is not None
                # One cancelled while it waited for a worker does not run at all.
                value = None if cancel.is_set() else self.call(params["name"], params.get("arguments", {}), images=True,
                                                               room=self._reply_room(), top=True)
            except Exception:
                self._flush_log()
                if not cancel.is_set():
                    raise
            finally:
                self._request.cancel = None
                self._request.progress = False
                with self._cancels_lock:
                    self._cancels.pop(json.dumps(request_id), None)
            if cancel.is_set():
                # MCP: the receiver of a cancel sends no reply to that request.
                self._flush_log()
                return None
            # An image goes in its own content block, after the text.
            images = value.pop(IMAGE_KEY, None) if isinstance(value, dict) else None
            # Compact separators: the model reads this text, so every
            # byte costs tokens. structuredContent repeats the whole
            # result; Quick showed both copies on failed calls, so it
            # is opt-in.
            text = sent = ""
            # From the reply as the tool gave it: a cut one (fit's last resort) may not hold ok any more.
            failed = params["name"] == "program" and isinstance(value, dict) and value.get("ok") is False
            try:
                text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                value, sent = self._fit_result(params["name"], value, text)
            finally:
                # Also when the dump or the fit fails, so the call still has its line.
                self._flush_log(**({"cut": True, "sent": len(sent)} if sent and sent != text else {}))
            result = {"content": [{"type": "text", "text": sent}]}
            # filesystem read gives one image, mcp call a list.
            for image in images if isinstance(images, list) else [images] if images else []:
                result["content"].append({"type": "image", **image})
            if failed:
                result["isError"] = True
            if self.cfg.structured_content:
                result["structuredContent"] = value
        elif method == "ping":
            result = {}
        elif method == "notifications/cancelled":
            params = request.get("params")
            if isinstance(params, dict):
                with self._cancels_lock:
                    event = self._cancels.get(json.dumps(params.get("requestId")))
                if event is not None:
                    event.set()
            return None
        elif method.startswith("notifications/") or method == "initialized":
            return None
        else:
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def respond(self, raw):
        """The JSON-RPC reply to one raw message, or None for a notification or a cancelled request."""
        request_id = None
        try:
            try:
                request = json.loads(raw)
            except ValueError:  # not JSON, or bytes that aren't UTF-8
                return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            request_id = request.get("id") if isinstance(request, dict) else None
            return self.handle(request)
        except ValueError as e:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": str(e)}}
        except RuntimeFault as e:
            return {"jsonrpc": "2.0", "id": request_id, "result": {
                "content": [{"type": "text", "text": self._fault_text(e.as_dict())}], "isError": True}}
        except TypeError as e:
            return {"jsonrpc": "2.0", "id": request_id, "result": {
                "content": [{"type": "text", "text": self._fault_text({"code": "invalid_arguments", "message": str(e)})}],
                "isError": True}}
        except Exception:
            print(traceback.format_exc(), file=sys.stderr)
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Internal error"}}

    def _fault_text(self, fault):
        """An error reply's text: as it is when it fits the reply room, counted as Quick counts an error, and
        max_result_bytes (max_result_bytes alone with the cap off), else with its message cut to a head and saved
        whole, as fit.py cuts any string, and the reply keeps its {code, message} shape: fit's lead note is left out."""
        text, limit, room = json.dumps(fault, ensure_ascii=False), int(self.cfg.max_result_bytes), self._reply_room()
        error, room = room is not None, room or limit  # counted as Quick counts an error while the cap is on
        if (_error_chars(text) if error else len(text)) <= room and len(text.encode("utf-8", "surrogatepass")) <= limit:
            return text

        def marker(path):
            return f"...[cut: the whole error is in {path}]" if path else "...[cut: saving the whole error failed]"

        def shape(fitted, room):
            fitted.pop("note", None)
            if "code" in fitted:
                return fitted
            # fit's last resort, the start of the reply's JSON (data under kept keys too long): the start of the
            # message, and where the whole error is saved.
            cut = marker(fitted.get("result_path"))
            out, message = {"code": fault["code"], "message": ""}, str(fault.get("message", ""))
            out["message"] = message[:fit.head(message, room - fit.size(out) - fit.chars(cut))] + cut
            return out
        compact, saved = json.dumps(fault, ensure_ascii=False, separators=(",", ":")), {}
        _, sent, fits = self._fit_bytes("error-cut", fault, compact, room, saved, shape, error)
        if fits:
            return sent
        # Still over after every try: only the code, and where the whole error is.
        path = saved.get("")
        if not path:
            try:
                path = self.cap.spill("error-cut", json.dumps(fault, ensure_ascii=False, indent=1), ".json")
            except OSError:
                path = None
        return json.dumps({"code": fault["code"], "message": marker(path)}, ensure_ascii=False, separators=(",", ":"))

    def run_stdio(self, out=None):
        """Serve newline-delimited JSON-RPC on stdio with concurrent tool calls.

        Each request is handled on the shared thread pool, so pipelined
        tools/call requests run in parallel instead of queueing behind the
        slowest call. Responses are matched to requests by id, so completion
        order does not matter; stdout writes are serialized per response.

        Durability: stdout writes run on a helper thread with a timeout, so
        a client that stops reading cannot pin a worker forever, and the
        pending-request count is bounded so a request flood cannot grow
        memory without limit. Once stdout is stuck or broken, the server
        stops writing and exits when stdin closes.
        """
        write_lock = threading.Lock()
        stdout_dead = False
        out = out or sys.stdout

        def _write(response):
            nonlocal stdout_dead
            if stdout_dead:
                return
            payload = json.dumps(response, separators=(",", ":")) + "\n"

            def _emit():
                with write_lock:
                    out.write(payload)
                    out.flush()

            if not _guarded_write(_emit, STDOUT_WRITE_TIMEOUT_SECONDS):
                # The client is not draining stdout (or the pipe is
                # broken): further writes would only pile up blocked
                # helper threads, so stop writing for good.
                stdout_dead = True

        def _notify(level, message):
            # MCP logging capability: surfaces tool-call
            # traces to the client when log_to_client is on.
            _write({"jsonrpc": "2.0", "method": "notifications/message",
                    "params": {"level": level, "logger": "localforge",
                               "data": message}})

        self._client_log = _notify
        interval = self.cfg.progress_interval_seconds
        progress = _Progress(_write, interval) if interval > 0 else None

        pending_lock = threading.Lock()
        pending = 0

        def _handle(raw, key=None):
            nonlocal pending
            try:
                response = self.respond(raw)
            finally:
                # Before the reply is written, so no notification can follow it.
                if key is not None:
                    progress.stop(key)
            if response is not None:
                _write(response)
            with pending_lock:
                pending -= 1

        def _submit(raw):
            # Bound the backlog: the pool queue is unbounded, so
            # a client that pipelines faster than execution drains
            # would grow memory without limit. Overloaded requests
            # get an immediate error; notifications are dropped,
            # as they expect no response anyway.
            nonlocal pending
            request_id = None
            request = None
            is_notification = False
            try:
                request = json.loads(raw)
                if isinstance(request, dict):
                    request_id = request.get("id")
                    is_notification = "id" not in request
            except ValueError:
                pass
            method = request.get("method") if isinstance(request, dict) else None
            if is_notification and method == "notifications/cancelled":
                # Handled here, not on the pool: a cancel must not wait behind the calls it stops.
                try:
                    self.handle(request)
                except Exception:
                    pass
                return
            with pending_lock:
                pending += 1
                overloaded = pending > MAX_PENDING_REQUESTS
            if overloaded:
                with pending_lock:
                    pending -= 1
                if not is_notification:
                    _write({"jsonrpc": "2.0", "id": request_id,
                            "error": {"code": -32603, "message":
                                      f"Server overloaded: more than {MAX_PENDING_REQUESTS} "
                                      "requests pending. Slow down or raise max_concurrency."}})
                return
            key = None
            if method == "tools/call" and not is_notification and request.get("jsonrpc") == "2.0":
                # Known from now on, so a cancel that comes before the call starts still stops it.
                cancel = self._cancel_event(request_id)
                token = _progress_token(request.get("params"))
                # Only a request that sent a token gets progress (MCP forbids it otherwise). It starts now,
                # so a call waiting for a free worker gets it too, and it ends before the reply.
                if progress and token is not None:
                    key = progress.start(token, cancel)
            try:
                self.pool.submit(_handle, raw, key)
            except RuntimeError:
                if key is not None:
                    progress.stop(key)
                with pending_lock:
                    pending -= 1

        try:
            for raw in sys.stdin.buffer:
                _submit(raw)
        except BaseException:
            # Abnormal exit (e.g. Ctrl+C): stop taking work and drop
            # the queued calls. Python still waits for the running
            # ones before the process exits.
            self.pool.shutdown(wait=False, cancel_futures=True)
            if progress:
                progress.close()
            raise
        # Clean EOF: let in-flight calls finish so their responses
        # are written before the server exits. The backlog is
        # bounded by MAX_PENDING_REQUESTS, so this cannot wait
        # forever on a flooded queue.
        self.pool.shutdown(wait=True)

    def run_http(self, port):
        """Serve MCP Streamable HTTP on 127.0.0.1:port (0: any free one), at /mcp/<http_token> only.

        Calls run on the worker pool (max_concurrency), as on stdio, and get plain
        JSON back: no SSE stream (GET and DELETE get 405) and no sessions, so no log
        notifications either. The token is the only auth, since Quick's connector
        can't send custom headers.
        shortcut: cancels match by request id alone, so two clients using the same
        id can stop each other's call; key them by session if a client needs that.
        """
        server, secret_path = self, ("/mcp/" + self.cfg.http_token).encode()
        waiting = threading.BoundedSemaphore(MAX_PENDING_REQUESTS)

        class Handler(BaseHTTPRequestHandler):
            timeout = 30  # seconds for each read or write on a connection

            def _reply(self, status, body=None):
                data = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
                self.send_response(status)
                if status == 405:
                    self.send_header("Allow", "POST")
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorised_or_404(self):
                # The path holds the token, so compare in constant time; anything else is just not there.
                if hmac.compare_digest(self.path.split("?", 1)[0].encode(), secret_path):
                    return True
                self._reply(404)
                return False

            def do_POST(self):
                if not self._authorised_or_404():
                    return
                # shortcut: Content-Length bodies only, a chunked one reads as empty (parse error); add a chunk reader if a proxy sends them.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0:
                    return self._reply(400)
                raw = self.rfile.read(length)
                try:
                    request = json.loads(raw)
                except Exception:
                    request = None  # respond() reports it
                method = request.get("method") if isinstance(request, dict) else None
                if method == "notifications/cancelled":
                    # Handled here, not on the pool: a cancel must not wait behind the calls it stops.
                    response = server.respond(raw)
                elif not waiting.acquire(blocking=False):
                    return self._reply(503)
                else:
                    try:
                        if method == "tools/call" and "id" in request and request.get("jsonrpc") == "2.0":
                            # Known from now on, so a cancel that comes while it waits for a worker still stops it.
                            server._cancel_event(request["id"])
                        response = server.pool.submit(server.respond, raw).result()
                    finally:
                        waiting.release()
                if response is None:
                    self._reply(202)
                else:
                    self._reply(200, response)

            def do_GET(self):
                if self._authorised_or_404():
                    self._reply(405)

            do_DELETE = do_GET

            def log_message(self, *args):
                pass  # the request line holds the token

        class Listener(ThreadingHTTPServer):
            # On Windows SO_REUSEADDR lets a second server share the port, and an old one would keep answering.
            allow_reuse_address = os.name != "nt"
            request_queue_size = 64  # each POST is a new connection: room for a burst of parallel calls

            def handle_error(self, request, client_address):
                # A client that left mid-call (Quick gives up after 5 minutes) is not a server fault.
                if not isinstance(sys.exc_info()[1], ConnectionError):
                    super().handle_error(request, client_address)

        try:
            httpd = Listener(("127.0.0.1", port), Handler)
        except OSError as e:
            print(f"localforge: cannot listen on 127.0.0.1:{port}: {e}", file=sys.stderr)
            raise SystemExit(2)
        print(f"localforge: MCP over HTTP at http://127.0.0.1:{httpd.server_address[1]}/mcp/<http_token>",
              file=sys.stderr)
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()


def _utf8_console():
    """Switch the server's console to UTF-8 (code page 65001).

    Children share the server's console (hidden when a host such as
    Quick starts it), and PowerShell and cmd encode piped output in its
    code page: the OEM code page by default (437 on US English), which
    turns é into garbage and 日本 into ??. Output is decoded as UTF-8,
    so the console has to match.
    The old code pages come back at a clean exit, for a server run in
    the user's own terminal.
    """
    if os.name != "nt":
        return
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    out_cp, in_cp = kernel32.GetConsoleOutputCP(), kernel32.GetConsoleCP()
    if not out_cp:
        print("localforge: no console, so child output keeps the system code page", file=sys.stderr)
        return
    if not (kernel32.SetConsoleOutputCP(65001) and kernel32.SetConsoleCP(65001)):
        print(f"localforge: could not switch the console to UTF-8 (error {ctypes.get_last_error()})",
              file=sys.stderr)
    atexit.register(lambda: (kernel32.SetConsoleOutputCP(out_cp), kernel32.SetConsoleCP(in_cp)))


def main():
    parser = argparse.ArgumentParser(prog="localforge-mcp")
    parser.add_argument("--http", type=int, metavar="PORT",
                        help="serve MCP over HTTP at http://127.0.0.1:PORT/mcp/<http_token> instead of stdio "
                             "(0: any free port, printed at start)")
    args = parser.parse_args()
    if args.http is not None and not 0 <= args.http <= 65535:
        parser.error("--http PORT must be 0 to 65535")
    # First, so its atexit restore runs last: atexit is last-in,
    # first-out, and process cleanup must still see UTF-8.
    _utf8_console()
    try:
        server = Server(Config.load())
        if args.http is not None and not re.fullmatch(r"[A-Za-z0-9_-]{16,}", server.cfg.http_token):
            raise ValueError("--http needs http_token in the config: 16 or more letters, digits, - or _")
    except Exception as e:
        print(f"configuration error: {e}", file=sys.stderr)
        raise SystemExit(2)
    # Programs run Python in this process: their stray writes to sys.stdout (sys.stdout.write, pprint) go to
    # stderr, and replies keep the real stdout to themselves.
    out, sys.stdout = sys.stdout, sys.stderr
    if args.http is None:
        server.run_stdio(out)
    else:
        server.run_http(args.http)


if __name__ == "__main__":
    main()
