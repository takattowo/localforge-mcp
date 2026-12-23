from __future__ import annotations
import codecs
from collections import deque
from dataclasses import dataclass, field
import os
import re
import shlex
import signal
import subprocess
import threading
import time
import types
import uuid
from .errors import RuntimeFault
from . import fit
from .job import adopt as job_adopt
from .job import track as job_track
from .security import cmd_problem, cmd_script, coerce_command, command_for_spawn, redact, spawn_environment

STDIN_WRITE_TIMEOUT_SECONDS = 30
# Output lines process wait returns by default, and at most.
WAIT_TAIL_LINES = 40
MAX_WAIT_TAIL_LINES = 1000
# Quick ends a tool call at 300 s: a wait may block up to 270 s, a read for new output up to 60 s.
MAX_WAIT_MS = 270_000
# The calls one tools/call makes (a batch's, the edit checks of one patch) share this many seconds: each wait in them
# is cut to what is left.
CALL_SECONDS = 280
# wait match marks kept per process (see Managed.marks).
MAX_WAIT_MARKS = 32
# What one chunk of a read with format chunks takes in JSON besides its text (seq, stream, at).
CHUNK_KEYS = 64
# How long wait gives output still held after the process exits.
EXIT_GRACE_SECONDS = 1.0
# How long interrupt waits to see the process exit.
INTERRUPT_WAIT_SECONDS = 2

@dataclass
class Chunk:
    seq: int
    stream: str
    text: str
    at: float
    raw_len: int = 0

@dataclass
class Managed:
    id: str
    proc: subprocess.Popen
    command: str | list[str]
    cwd: str
    shell: bool
    env: dict | None
    started: float
    chunks: deque = field(default_factory=deque)
    bytes: int = 0
    next_seq: int = 1
    lock: threading.RLock = field(default_factory=threading.RLock)
    stdin_lock: threading.Lock = field(default_factory=threading.Lock)
    chunk_cond: threading.Condition = field(init=False)
    pumps: list = field(default_factory=list)
    # Windows: a job holding the process tree (see job.track).
    job: object = None
    # Streams that lost output to the process_buffer_bytes cap.
    dropped: set = field(default_factory=set)
    # wait matches: chunk seq -> (offset in its text just past the
    # matched line, so a wait from that cursor goes on from there;
    # seqs of the last chunks whose unfinished line it matched at exit).
    marks: dict = field(default_factory=dict)
    # Seconds without output before the tree is stopped (0: never), the
    # last output's monotonic time, and why it ended early, if it did.
    idle_timeout: float = 0
    last_output: float = field(default_factory=time.monotonic)
    ended: str | None = None
    # When to stop it, a time.monotonic() value, and the timeout that set it (see stop_at), or None.
    deadline: float | None = None
    limit: float | None = None
    # Any non-blank stderr came, even if the buffer dropped it since.
    stderr_seen: bool = False
    # Why stopping it at its idle timeout failed, if it did, and whether a stop has worked since.
    stop_error: str | None = None
    stopped_ok: bool = False
    # When it ended, exited with its output pipes closed (time.time(), see _reap): process_ttl_seconds counts from it.
    done: float | None = None

    def __post_init__(self):
        self.chunk_cond = threading.Condition(self.lock)


def held(item):
    """True while something it started still holds its output pipes.

    Such an entry can still be read and stopped even after its own
    process exited, so it is kept and counted like a running one.
    """
    return any(p.is_alive() for p in item.pumps)


def idle_seconds(value, default):
    """A call's idle_timeout in seconds (None: default); 0 is off."""
    value = default if value is None else value
    try:
        seconds = -1.0 if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        seconds = -1.0
    if not 0 <= seconds <= 86400:
        raise RuntimeFault("invalid_arguments", "idle_timeout must be 0 (off) or a number of seconds up to 86400")
    return seconds


def harmless_exit(command, code, stderr_empty):
    """A note when a nonzero exit code means no match or success with info, else None.

    Told by the program's name (argv[0], or a string command's first word when the string
    chains nothing outside quotes and has no escaped or unpaired quote): rg, grep, findstr
    exit 1 with empty stderr; robocopy 1..7; git diff --exit-code/--quiet and git grep exit 1.
    """
    if not code:
        return None
    if isinstance(command, str):
        # |, ||, &&, ;, & or a line break outside quotes: the code is the chain's last command's. A quote left
        # over, or an escaped one (\" before more text, or PowerShell's `"), leaves the quoting unknown: no note
        # either. \" before a space or the end closes a quoted folder ("C:\dir\").
        bare = re.sub(r"\"[^\"]*\"|'[^']*'", "", command.strip())
        if re.search(r"[|;&\n\"']", bare) or re.search(r'\\"(?=\S)', command) or '`"' in command:
            return None
        try:
            words = [word.strip("\"'") for word in shlex.split(command, posix=False)]
        except ValueError:
            return None
    else:
        words = list(command)
    if not words:
        return None
    name = re.split(r"[\\/]", words[0])[-1].lower()
    name = name[:-4] if name.endswith(".exe") else name
    if name in ("rg", "grep", "findstr") and code == 1 and stderr_empty:
        return "exit code 1: no matches"
    if name == "robocopy" and 1 <= code <= 7:
        return f"robocopy exit code {code}: files copied or extra files found, no failure (8 and up is a failure)"
    if name == "git" and code == 1:
        rest = words[1:]
        while rest and rest[0].startswith("-"):
            # These take a value as the next word.
            rest = rest[2:] if rest[0] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else rest[1:]
        if rest and rest[0] == "diff" and ("--exit-code" in rest or "--quiet" in rest):
            return "exit code 1: differences found"
        if rest and rest[0] == "grep":
            return "exit code 1: no matches"
    return None


# Dropped ids remembered for process_not_found; the oldest go first.
GONE_KEEP = 200


def _cut_note(waited):
    """The note of a process wait or read its batch's time cut short to waited seconds."""
    return (f"waited {int(waited * 10) / 10:g} s, all its batch had left: the calls of one batch share {CALL_SECONDS} s, "
            "as Quick ends a tool call at 300 s")


def _with_note(result, note):
    """result with note after the one it may have (status() notes a harmless exit code)."""
    result["note"] = f"{result['note']} {note}" if result.get("note") else note
    return result


def _ago(seconds):
    seconds = max(0, seconds)
    return f"{int(seconds)} s" if seconds < 120 else f"{int(seconds // 60)} min"


class ProcessManager:
    def __init__(self, cfg, paths, policy):
        self.cfg, self.paths, self.policy = cfg, paths, policy
        self.items = {}
        self.born = time.time()
        # Ids _gc dropped, id -> (when, why), the newest GONE_KEEP: a later miss can say it was dropped.
        self.gone = {}
        self.lock = threading.RLock()
        # The characters a direct call's reply may take, or None: the server points it at its own.
        self.room = lambda: None
        # Seconds the direct call this thread runs has left, or None: the server points it at its own.
        self.left = lambda: None

    @staticmethod
    def _creation():
        if os.name == "nt":
            return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        return {"start_new_session": True}

    def _popen(self, command, cwd, shell, env, stdin=subprocess.PIPE):
        return subprocess.Popen(
            command_for_spawn(self.cfg, command, shell), cwd=cwd, shell=False, stdin=stdin,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False,
            env=spawn_environment(self.cfg, shell, env), **self._creation(),
        )

    def _gc(self):
        now = time.time()
        ttl = int(self.cfg.process_ttl_seconds)
        with self.lock:
            live = {k: v for k, v in self.items.items()
                    if v.proc.poll() is None or held(v) or v.done is None or now - v.done < ttl}
            for key in self.items:
                if key not in live:
                    self.gone[key] = (now, "its entry expired (process_ttl_seconds)")
            if len(live) > int(self.cfg.max_processes):
                # The ones that ended longest ago go first.
                exited = sorted(((k, v) for k, v in live.items() if v.proc.poll() is not None and not held(v)),
                                key=lambda kv: (kv[1].done or now, kv[1].started))
                drop = len(live) - int(self.cfg.max_processes)
                for key, _ in exited[:drop]:
                    live.pop(key, None)
                    self.gone[key] = (now, "max_processes was reached")
            while len(self.gone) > GONE_KEEP:
                del self.gone[next(iter(self.gone))]
            self.items = live
            active = sum(1 for v in self.items.values() if v.proc.poll() is None or held(v))
            return active

    def _pump(self, item, pipe, stream):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while True:
                data = os.read(pipe.fileno(), 4096)
                if not data:
                    break
                item.last_output = time.monotonic()
                text = decoder.decode(data)
                if not text:
                    continue
                text = redact(text)
                with item.lock:
                    item.stderr_seen |= stream == "stderr" and bool(text.strip())
                    item.chunks.append(Chunk(item.next_seq, stream, text, time.time(), len(data)))
                    item.next_seq += 1
                    item.bytes += len(data)
                    while item.bytes > self.cfg.process_buffer_bytes and item.chunks:
                        old = item.chunks.popleft()
                        item.bytes -= old.raw_len
                        item.dropped.add(old.stream)
                    item.chunk_cond.notify_all()
        finally:
            tail = decoder.decode(b"", final=True)
            with item.lock:
                if tail:
                    item.stderr_seen |= stream == "stderr" and bool(tail.strip())
                    item.chunks.append(Chunk(item.next_seq, stream, redact(tail), time.time(), 0))
                    item.next_seq += 1
                # Wake readers so a wait ends promptly when
                # the stream closes, even without new chunks.
                item.chunk_cond.notify_all()
            pipe.close()

    @staticmethod
    def _reap(item):
        """Stamp item.done once it exited and its output pipes closed (what it started may hold them longer)."""
        item.proc.wait()
        for pump in item.pumps:
            pump.join()
        item.done = time.time()

    def start(self, command, cwd=None, shell=False, env=None, process_id=None, base_cwd=None, idle_timeout=None):
        return self.status(self.spawn(command, cwd, shell, env, process_id, base_cwd, idle_timeout=idle_timeout).id)

    def spawn(self, command, cwd=None, shell=False, env=None, process_id=None, base_cwd=None,
              enforce_limit=True, stdin=subprocess.PIPE, idle_timeout=None):
        """Start a managed process and return its entry.

        enforce_limit=False skips the max_processes check; execute
        uses it and checks the limit itself before keeping a command.
        stdin is passed to Popen; execute gives DEVNULL when it has no
        input, so the child sees an empty stdin, not a closed pipe.
        """
        # base_cwd is the runtime cwd; a relative or missing cwd
        # resolves against it, like execute.
        work = self.paths.resolve(cwd or ".", cwd=base_cwd, access="read", must_exist=True)
        command = coerce_command(command)
        idle = idle_seconds(idle_timeout, self.cfg.idle_timeout_seconds)
        shell = bool(shell or isinstance(command, str))
        self.policy.authorize_command(command, work, shell)
        active = self._gc()
        if active >= int(self.cfg.max_processes) and enforce_limit:
            raise RuntimeFault("process_limit",
                               f"Too many processes: {active} running or still holding their output "
                               f"(max {self.cfg.max_processes}). Stop one with process stop; "
                               "process list shows them, including exited ones whose output is still held.")
        pid = process_id or f"proc-{uuid.uuid4().hex[:10]}"
        with self.lock:
            if pid in self.items and self.items[pid].proc.poll() is None:
                raise RuntimeFault("process_exists", f"Process id already active: {pid}")
            try:
                if os.name == "nt" and not shell and command[0].lower().endswith((".cmd", ".bat")):
                    # Named with its extension, or by its path, a .cmd/.bat runs through cmd.exe all the same.
                    named = command[0] if os.path.dirname(command[0]) else cmd_script(command[0]) or command[0]
                    problem = cmd_problem(named, command[1:])
                    if problem:
                        raise RuntimeFault("invalid_command", f"{problem}: pass the command as one string instead")
                proc = self._popen(command, str(work), shell, env, stdin)
            except FileNotFoundError as e:
                # npx, npm and tsc are .cmd shims on Windows, which CreateProcess finds only by their whole name.
                script = None if shell or os.path.dirname(command[0]) else cmd_script(command[0])
                if script is None:
                    hint = (" Check PATH, or pass the full path; a .ps1 script runs as a string command."
                            if os.name == "nt" else "")
                    spawned = command_for_spawn(self.cfg, command, shell)
                    # cmd's line is one string: its program is the first quoted word.
                    program = spawned[0] if isinstance(spawned, list) else spawned.split('"')[1]
                    raise RuntimeFault("command_not_found", f"Program not found: {program}.{hint}") from e
                problem = cmd_problem(script, command[1:])
                if problem:
                    raise RuntimeFault("invalid_command", f"{problem}: pass the command as one string instead") from e
                proc = self._popen([script, *command[1:]], str(work), shell, env, stdin)
            if self.cfg.kill_children_on_exit:
                # Kernel-side cleanup: the child dies with
                # this process however it dies, not just on
                # a clean exit (see agent_runtime/job.py).
                job_adopt(proc.pid)
            # After job_adopt, so this job nests inside that one.
            item = Managed(pid, proc, command, str(work), shell, env, time.time(), job=job_track(proc.pid),
                           idle_timeout=idle)
            self.items[pid] = item
            # A reused id is live again; a later drop records it as the newest.
            self.gone.pop(pid, None)
        for stream, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            pump = threading.Thread(target=self._pump, args=(item, pipe, stream), daemon=True)
            item.pumps.append(pump)
            pump.start()
        threading.Thread(target=self._reap, args=(item,), daemon=True).start()
        if idle:
            threading.Thread(target=self._watch_idle, args=(item,), daemon=True).start()
        return item

    def _watch_idle(self, item):
        """Stop item's tree once it has printed nothing for item.idle_timeout seconds while it still runs (once it
        exits, what it started is left alone), or once item.deadline passes while it runs or holds its output.
        An entry can have two watchers (see stop_at): the first to set ended stops it."""
        with item.lock:
            while True:
                if item.ended:
                    return
                running = item.proc.poll() is None
                if not running and (item.deadline is None or not held(item)):
                    return
                now, left = time.monotonic(), 0.25
                if item.deadline is not None:
                    if now >= item.deadline:
                        item.ended = "timeout"
                        break
                    left = min(left, item.deadline - now)
                if running and item.idle_timeout:
                    idle = item.last_output + item.idle_timeout - now
                    if idle <= 0:
                        item.ended = "idle_timeout"
                        break
                    left = min(left, idle)
                # Pumps notify on output; the slice catches the exit, which nothing notifies.
                item.chunk_cond.wait(left)
        error = None
        for _ in range(2):
            try:
                self._stop(item, True)
                return
            except Exception as e:
                # Tried once more (a hung taskkill included): a watcher that died here would leave the tree
                # running unseen.
                error = e
        end = time.monotonic() + 1  # one deadline for every join: an exited process's pumps end within moments
        while True:
            exited = item.proc.poll() is not None
            if exited:  # don't take its ending pumps for a holder; a live process's never end: no wait then
                for pump in item.pumps:
                    pump.join(max(0, end - time.monotonic()))
            with item.lock:
                if not exited and item.proc.poll() is not None:
                    continue  # it exited since the look above: wait for its pumps first
                # Only news while it may still run: a stop can raise after the tree is gone, and a process stop
                # that worked meanwhile has the last word.
                if not item.stopped_ok and (not exited or held(item)):
                    item.stop_error = f"{type(error).__name__}: {error}"
                return

    def active(self):
        """Running processes plus exited ones whose output is still held,
        after pruning old exited ones."""
        return self._gc()

    def stop_at(self, item, seconds, since=None):
        """Stop item's tree seconds after since (a time.monotonic() value, default now) if it still runs or holds its
        output then, with ended timeout: an execute with kill_on_timeout that went on in the background past one
        call's wait. restart gives the new run the same timeout, counted from the restart."""
        with item.lock:
            item.limit = seconds
            item.deadline = (time.monotonic() if since is None else since) + seconds
        threading.Thread(target=self._watch_idle, args=(item,), daemon=True).start()

    def discard(self, item):
        """Forget an entry, unless its id now names another process."""
        with self.lock:
            if self.items.get(item.id) is item:
                del self.items[item.id]

    def read(self, process_id, after=0, limit_bytes=None, wait_ms=0, fmt="text", grep=None, max_lines=None):
        if fmt not in {"text", "chunks"}:
            raise RuntimeFault("invalid_arguments", "format must be 'text' or 'chunks'")
        lines_mode = grep is not None or max_lines is not None
        try:
            regex = re.compile(grep) if grep is not None else None
        except re.error as e:
            raise RuntimeFault("invalid_arguments", f"Invalid grep: {e}") from e
        if max_lines is not None and (isinstance(max_lines, bool) or int(max_lines) < 1):
            raise RuntimeFault("invalid_arguments", "max_lines must be a positive number of lines")
        item = self._get(process_id)
        room = self.room()
        # A direct call: output while its JSON fits the room beside the status keys.
        budget = None if room is None else room - fit.PAGE_KEYS - fit.size(self.status(process_id))
        if limit_bytes is None:
            # Small pages by default: the agent keeps reading from
            # next_after, and each page stays cheap to relay.
            limit_bytes = self.cfg.max_inline_output_bytes
        limit_bytes = max(1, min(int(limit_bytes), self.cfg.max_capture_bytes))
        seconds = min(max(int(wait_ms), 0), 60_000) / 1000
        # The calls of one batch share its call's time: a read in one waits at most what is left (cut).
        left = self.left()
        wait = seconds if left is None else min(seconds, left)
        cut = wait < seconds
        deadline = time.monotonic() + wait
        # Wait on a condition notified by the pump threads
        # instead of polling: readers wake the moment new
        # chunks land, and idle waits cost no CPU.
        with item.lock:
            while time.monotonic() < deadline:
                if any(c.seq > after for c in item.chunks):
                    break
                # A plain read also shows the rest of chunk after past its mark.
                if not lines_mode and next(self._unread(item, after), None) is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                item.chunk_cond.wait(remaining)
            output, used, truncated = [], 0, False
            oldest = item.chunks[0].seq if item.chunks else item.next_seq
            lost = bool(after and after < oldest - 1)
            if lines_mode:
                lines, more, cursor = self._read_lines(item, int(after), regex, max_lines, limit_bytes, budget)
                reply = {**self.status(process_id), "oldest_sequence": oldest, "cursor_lost": lost,
                         "lines": lines, "more": more, "next_after": cursor}
                return _with_note(reply, _cut_note(wait)) if cut and not lines else reply
            spent = 0
            for chunk, text in self._unread(item, after):
                size = len(text.encode("utf-8", "replace"))
                cost = 0 if budget is None else fit.chars(text) + (CHUNK_KEYS if fmt == "chunks" else 0)
                if output and (used + size > limit_bytes or (budget is not None and spent + cost > budget)):
                    truncated = True
                    break
                output.append({"seq": chunk.seq, "stream": chunk.stream, "text": text, "at": chunk.at})
                used += size
                spent += cost
                # The agent has seen the whole chunk: a wait from this
                # cursor goes on after it, not inside it past an old match.
                item.marks.pop(chunk.seq, None)
        result = {
            **self.status(process_id), "oldest_sequence": oldest,
            "cursor_lost": lost, "truncated": truncated,
            "next_after": output[-1]["seq"] if output else after,
        }
        if fmt == "chunks":
            result["chunks"] = output
        else:
            # One string per stream: far fewer tokens than a JSON
            # object per 4 KB pipe read.
            for stream in ("stdout", "stderr"):
                result[stream] = "".join(c["text"] for c in output if c["stream"] == stream)
        if cut and not output:
            _with_note(result, _cut_note(wait))
        return result

    @staticmethod
    def _unread(item, after):
        """(chunk, text) a plain read from cursor after shows, oldest first: each later
        chunk, after the rest of chunk after past its mark (where a wait match or a lines
        read stopped) unless that chunk's unfinished last line was already done."""
        mark = item.marks.get(after)
        for chunk in item.chunks:
            if chunk.seq > after:
                yield chunk, chunk.text
            elif chunk.seq == after and mark is not None and after not in mark[1] and chunk.text[mark[0]:]:
                yield chunk, chunk.text[mark[0]:]

    def _read_lines(self, item, after, regex, max_lines, limit_bytes, budget=None):
        """read with grep or max_lines (caller holds item.lock): the finished lines
        after the cursor, either stream, in arrival order, those regex matches, at most
        max_lines (and about limit_bytes, and budget JSON characters when given). A stream's unfinished last line counts once
        the stream has closed, where it arrived (at its last chunk), or at the cursor when
        that point was already passed. Returns (lines, more, cursor);
        the cursor is a wait mark (see wait), so a read or wait from it goes on after
        the last line returned.
        """
        mark = item.marks.get(after)
        # Unfinished last lines already done, as in wait: a mark's, else those
        # at or before a plain cursor, which a text read showed.
        done = set(mark[1]) if mark is not None else set(
            {c.stream: c.seq for c in item.chunks if c.seq <= after}.values())
        lines, used, more, cursor, spent = [], 0, False, None, 0
        for stream, text, past, final in self._lines_after(item, after, mark, done):
            if regex is None or regex.search(text):
                size = len(text.encode("utf-8", "replace"))
                cost = 0 if budget is None else fit.size({"stream": stream, "text": text}) + 1
                if (max_lines is not None and len(lines) >= int(max_lines)) or (lines and used + size > limit_bytes) or (
                        lines and budget is not None and spent + cost > budget):
                    more = True
                    break
                lines.append({"stream": stream, "text": text})
                used += size
                spent += cost
            # Past this line, returned or filtered out.
            cursor = past
            if final is not None:
                done.add(final)
        return lines, more, self._lines_cursor(item, after, cursor if more else None, done)

    @staticmethod
    def _lines_after(item, after, mark, done):
        """The lines a lines read from cursor after goes through, in arrival order, as
        (stream, text, cursor just past it, None, or for a closed stream's unfinished
        last line the seq of its last chunk). That line comes where it arrived (its last
        chunk), or first, at the cursor, when that point was already passed (its stream
        closed later than the cursor)."""
        first = after if mark is not None else after + 1
        heads = ProcessManager._line_heads(item, first - 1)
        if mark is not None and mark[0]:
            # The text before the mark ends with the line taken there.
            heads.pop(next((c.stream for c in item.chunks if c.seq == after), None), None)
        last = {c.stream: c.seq for c in item.chunks}
        ends = {last[stream] for stream, pump in zip(("stdout", "stderr"), item.pumps)
                if stream in last and not pump.is_alive()}

        def final(chunk, past):
            line = heads.get(chunk.stream, "").rstrip("\r")
            if chunk.seq in ends and line and chunk.seq not in done:
                yield chunk.stream, line, past, chunk.seq

        if mark is not None:
            for chunk in [c for c in item.chunks if c.seq in ends and c.seq < after]:
                yield from final(chunk, (after, mark[0]))
        for chunk in item.chunks:
            if chunk.seq < first:
                continue
            start = mark[0] if chunk.seq == after else 0
            while (end := chunk.text.find("\n", start)) >= 0:
                line = (heads.pop(chunk.stream, "") + chunk.text[start:end]).rstrip("\r")
                yield chunk.stream, line, (chunk.seq, end + 1), None
                start = end + 1
            heads[chunk.stream] = heads.get(chunk.stream, "") + chunk.text[start:]
            yield from final(chunk, (chunk.seq, len(chunk.text)))

    def _lines_cursor(self, item, after, cut, done):
        """next_after for a lines read, marked so a read or wait from it goes on there:
        just past the last line taken when the read was cut, else at the newest chunk
        past its last newline, as a wait that matched nothing."""
        if not item.chunks:
            return after
        if cut is None:
            newest = item.chunks[-1]
            cut = (newest.seq, newest.text.rfind("\n") + 1)
        self._mark(item, *cut, done)
        return cut[0]

    def wait(self, process_id, pattern=None, wait_ms=60_000, after=0, tail_lines=WAIT_TAIL_LINES):
        """Block until the process exits, an output line matches pattern,
        or wait_ms (default 60000, max 270000) passes; saves polling read during long
        builds and test runs.

        pattern is a regex searched in each output line (either stream)
        that ends after the after cursor; a line the cursor cuts is
        matched whole. While the process runs, only finished lines are
        matched, so a line still being written cannot match half-way.
        Returns the status plus reason (matched, exited, or timeout), the
        matched line (None without one), tail (the last tail_lines lines of
        the kept output, both streams in arrival order, within
        max_inline_output_bytes), and next_after. After a match that is the
        chunk holding the matched line (the newest chunk for an unfinished
        last line at exit), and a wait or read from it goes on with the line
        after the match (a wait from a cursor a plain read returned goes on
        after the whole chunk). Otherwise it is the newest chunk, and a wait
        from it still looks at unfinished last lines. A process whose pipes
        something it started still holds counts as exited EXIT_GRACE_SECONDS
        after it exits, with output_held true; with a pattern it is watched
        until wait_ms passes instead, so a daemon it started can still print
        the line waited for.
        """
        try:
            regex = re.compile(pattern) if pattern is not None else None
        except re.error as e:
            raise RuntimeFault("invalid_arguments", f"Invalid pattern: {e}") from e
        tail_lines = max(1, min(int(tail_lines), MAX_WAIT_TAIL_LINES))
        item = self._get(process_id)
        after = int(after)
        seconds = min(max(int(wait_ms), 0), MAX_WAIT_MS) / 1000
        # The calls of one batch share its call's time: a wait in one ends when that is up (cut).
        left = self.left()
        wait = seconds if left is None else min(seconds, left)
        cut = wait < seconds
        deadline = time.monotonic() + wait
        matched, reason, hit = None, "timeout", None

        def first_match(lines):
            return next((index for index, line in enumerate(lines) if regex.search(line.rstrip("\r"))), None)

        with item.lock:
            # A cursor from a match goes on in its chunk, past the matched line.
            mark = item.marks.get(after)
            skip = {after: mark[0]} if mark is not None else {}
            # From any other cursor (a read's, or 0), each stream's output at or
            # before it was already shown, unfinished last lines included: start
            # with those last chunks done, so a wait mark saved below keeps them.
            tails = mark[1] if mark is not None else frozenset(
                {c.stream: c.seq for c in item.chunks if c.seq <= after}.values())
            scanned = after - 1 if skip else after
            partial = self._line_heads(item, scanned) if regex is not None and scanned > 0 else {}
            for seq, offset in skip.items():
                # The text before the mark ends with the matched line (a mark
                # at 0, from an unfinished line, ends no line in this chunk).
                if offset:
                    partial.pop(next((c.stream for c in item.chunks if c.seq == seq), None), None)
            exit_seen = None
            while True:
                code = item.proc.poll()
                if code is not None and exit_seen is None:
                    exit_seen = time.monotonic()
                # Something it started may hold its output pipes for long:
                # past a short grace for the rest of its own output, it
                # counts as exited all the same (output_held says so).
                # A pattern may still come from what it started: keep
                # watching until the deadline.
                exited = code is not None and (not held(item) or (
                    regex is None and time.monotonic() - exit_seen >= EXIT_GRACE_SECONDS))
                if regex is not None:
                    for chunk in item.chunks:
                        if chunk.seq <= scanned:
                            continue
                        scanned = chunk.seq
                        start = skip.get(chunk.seq, 0)
                        head = partial.get(chunk.stream, "")
                        *done, partial[chunk.stream] = (head + chunk.text[start:]).split("\n")
                        index = first_match(done)
                        if index is not None:
                            matched = done[index].rstrip("\r")
                            # Just past the matched line's "\n", in chunk.text.
                            end = sum(len(line) + 1 for line in done[:index + 1]) - len(head) + start
                            hit = (chunk.seq, end, tails)
                            break
                    if matched is None and exited and not held(item):
                        # Nothing more is coming: unfinished last lines count too,
                        # oldest stream first. A stream whose last chunk is at or
                        # before the cursor has nothing new, unless the cursor is
                        # a wait mark whose waits have not matched that line yet.
                        finals = {c.stream: c for c in item.chunks if c.seq <= scanned}
                        for final in sorted(finals.values(), key=lambda c: c.seq):
                            line = partial.get(final.stream)
                            new = final.seq > after or (mark is not None and final.seq not in tails)
                            if new and line and regex.search(line.rstrip("\r")):
                                matched = line.rstrip("\r")
                                # Marked at the newest chunk, past its last newline, so
                                # the cursor never moves back and a wait from it still
                                # sees every unfinished line; tails keeps this one
                                # from matching again.
                                newest = item.chunks[-1]
                                hit = (newest.seq, newest.text.rfind("\n") + 1, tails | {final.seq})
                                break
                    if matched is not None:
                        reason = "matched"
                        if hit is not None:
                            self._mark(item, *hit)
                        break
                if exited:
                    reason = "exited"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # Pumps notify on new output and when a stream closes; the
                # short slice catches the exit itself, which nothing notifies.
                item.chunk_cond.wait(min(remaining, 0.25))
            if matched is None and item.chunks:
                # A wait from this cursor goes on past the finished lines but
                # still looks at unfinished last lines; read() clears the mark.
                # An existing mark (a match's) keeps its offset; the last lines
                # this wait already counted as done are added to its tails.
                newest = item.chunks[-1]
                old = item.marks.get(newest.seq)
                if old is None:
                    self._mark(item, newest.seq, newest.text.rfind("\n") + 1, tails)
                else:
                    item.marks[newest.seq] = (old[0], old[1] | tails)
            chunks, last = list(item.chunks), item.next_seq - 1
        text = "".join(c.text for c in chunks).replace("\r\n", "\n").rstrip("\n")
        tail = "\n".join(text.split("\n")[-tail_lines:]) if text else ""
        raw = tail.encode("utf-8", "replace")
        cap = int(self.cfg.max_inline_output_bytes)
        result = {**self.status(process_id), "reason": reason, "matched": matched,
                  "next_after": hit[0] if hit is not None else last if reason != "matched" else scanned}
        if cut and reason == "timeout":
            _with_note(result, _cut_note(wait))
        if len(raw) > cap:
            tail = raw[len(raw) - cap:].decode("utf-8", "ignore")
            result["tail_truncated"] = True
        if item.proc.poll() is not None and held(item):
            result["output_held"] = True
        room = self.room()
        if room is not None and isinstance(matched, str) and fit.chars(matched) > room // 4:
            # A direct call: a long matched line keeps its head, so the tail keeps its room.
            marker = f"...[line cut: {len(matched)} chars]"
            result["matched"] = matched[:fit.head(matched, room // 4 - len(marker))] + marker
        budget = None if room is None else room - fit.PAGE_KEYS - fit.size({**result, "tail": "", "tail_truncated": True})
        if budget is not None and fit.chars(tail) > budget:
            # A direct call: the last lines that fit, or the end of the last one.
            kept, spent = [], 0
            for line in reversed(tail.split("\n")):
                spent += fit.chars(line) + (2 if kept else 0)
                if spent > budget:
                    break
                kept.append(line)
            tail = "\n".join(reversed(kept)) if kept else tail[fit.tail(tail, max(0, budget)):]
            result["tail_truncated"] = True
        result["tail"] = tail
        return result

    @staticmethod
    def _line_heads(item, upto):
        """Per stream, the start of the line still open at chunk upto: the
        text after its last newline in the kept chunks up to upto."""
        heads, closed = {}, set()
        for chunk in reversed(item.chunks):
            if chunk.seq > upto or chunk.stream in closed:
                continue
            cut = chunk.text.rfind("\n")
            heads.setdefault(chunk.stream, []).append(chunk.text[cut + 1:])
            if cut >= 0:
                closed.add(chunk.stream)
                if len(closed) == 2:
                    break
        return {stream: "".join(reversed(parts)) for stream, parts in heads.items()}

    @staticmethod
    def _mark(item, seq, offset, tails):
        # Only marks for kept chunks, and only the newest few.
        oldest = item.chunks[0].seq if item.chunks else item.next_seq
        for key in [k for k in item.marks if k < oldest]:
            del item.marks[key]
        item.marks[seq] = (offset, frozenset(tails))
        while len(item.marks) > MAX_WAIT_MARKS:
            del item.marks[min(item.marks)]

    def write(self, process_id, text, append_newline=True):
        if text == "\x03":
            # Ctrl+C typed as text: a pipe can't carry it as a signal.
            return self.interrupt(process_id)
        item = self._get(process_id)
        if item.proc.poll() is not None:
            raise RuntimeFault("process_exited", "Process already exited")
        if item.proc.stdin is None:
            # Started without a stdin pipe (execute with no input).
            raise RuntimeFault("stdin_closed", "Process stdin is closed")
        data = (text + ("\n" if append_newline else "")).encode("utf-8")
        # stdin is a pipe: a child that never drains it fills
        # the buffer and blocks the write forever, pinning a
        # worker. Write on a helper thread with a timeout; the
        # helper stays blocked only until the child exits and
        # the pipe breaks. Writes serialize per process.
        with item.stdin_lock:
            outcome: dict = {}

            def _do_write():
                try:
                    item.proc.stdin.write(data)
                    item.proc.stdin.flush()
                    outcome["ok"] = True
                except (BrokenPipeError, OSError, ValueError) as e:
                    outcome["error"] = e

            writer = threading.Thread(target=_do_write, daemon=True)
            writer.start()
            writer.join(STDIN_WRITE_TIMEOUT_SECONDS)
        if writer.is_alive():
            raise RuntimeFault("stdin_blocked",
                               f"Process did not drain stdin within "
                               f"{STDIN_WRITE_TIMEOUT_SECONDS}s; the write "
                               "may complete later or fail when the process exits.")
        if "error" in outcome:
            raise RuntimeFault("stdin_closed", "Process stdin is closed") from outcome["error"]
        if "ok" not in outcome:
            raise RuntimeFault("stdin_closed", "Process stdin is closed")
        return {"process_id": process_id, "written_bytes": len(data)}

    def interrupt(self, process_id):
        """Ctrl+C: SIGINT to the process group on POSIX; on Windows CTRL_BREAK_EVENT
        to its process group (each child starts in its own, see _creation, which
        ignores CTRL_C_EVENT), which reaches it when it shares this server's console."""
        item = self._get(process_id)
        if item.proc.poll() is not None:
            raise RuntimeFault("process_exited", "Process already exited")
        try:
            if os.name == "nt":
                os.kill(item.proc.pid, signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(item.proc.pid, signal.SIGINT)
        except OSError as e:
            return {**self.status(process_id), "interrupted": False, "interrupt": "unsupported",
                    "note": f"Could not send Ctrl+C ({e}); use process stop."}
        try:
            item.proc.wait(timeout=INTERRUPT_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        return {**self.status(process_id), "interrupted": True, "exited": item.proc.poll() is not None}

    def _terminate_tree(self, item, force=False):
        # An exited process may have left children running (holding its
        # output pipes, say); they are stopped too.
        if os.name == "nt":
            if item.proc.poll() is None:
                command = ["taskkill", "/PID", str(item.proc.pid), "/T"]
                if force:
                    command.append("/F")
                subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=15)
            # Exited before or during taskkill: /T cannot reach what it
            # started through a dead PID, the job can.
            if item.job is not None and item.proc.poll() is not None:
                item.job.terminate()
        else:
            if item.proc.poll() is not None and not held(item):
                # The leader is gone and nothing holds its output, so the
                # group is most likely empty, and its id may already
                # belong to an unrelated group. (If what holds the output
                # left the group with setsid, the group can be empty and
                # its id reused all the same; that is not detected.)
                return
            # The process group outlives its leader while members remain.
            try:
                os.killpg(item.proc.pid, signal.SIGKILL if force else signal.SIGTERM)
            except ProcessLookupError:
                pass

    def terminate(self, proc, job):
        """Stop proc and what it started, as stop does, for a process this manager did not start (an mcp server)."""
        self._terminate_tree(types.SimpleNamespace(proc=proc, job=job, pumps=[]), force=True)
        if job is not None:
            job.terminate()

    def stop(self, process_id, force=False):
        item = self._get(process_id)
        self._stop(item, force)
        # This stop worked: an idle stop's earlier failure is no longer news.
        with item.lock:
            item.stopped_ok, item.stop_error = True, None
        return self.status(process_id)

    def _stop(self, item, force):
        self._terminate_tree(item, force)
        try:
            item.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._terminate_tree(item, True)
            item.proc.wait(timeout=10)
        if item.job is not None:
            # The leader may have exited only after _terminate_tree looked
            # (a graceful close, or taskkill /F finishing late), so end what
            # it left running through its job now that it is gone.
            item.job.terminate()

    def restart(self, process_id):
        old = self._get(process_id)
        command, cwd, shell, env = old.command, old.cwd, old.shell, old.env
        self.stop(process_id, True)
        with self.lock:
            self.items.pop(process_id, None)
        item = self.spawn(command, cwd, shell, env, process_id, idle_timeout=old.idle_timeout)
        if old.limit is not None:
            self.stop_at(item, old.limit)
        return self.status(item.id)

    def status(self, process_id):
        item = self._get(process_id)
        code = item.proc.poll()
        result = {
            "process_id": process_id, "pid": item.proc.pid,
            "state": "running" if code is None else "exited", "exit_code": code,
            "command": item.command, "cwd": item.cwd, "started_at": item.started,
        }
        if item.ended:
            result["ended"] = item.ended
            if item.stop_error:
                result["stop_error"] = item.stop_error
        if code and not held(item):
            # Once the pumps are done: before, stderr may still be unread.
            note = harmless_exit(item.command, code, not item.stderr_seen and "stderr" not in item.dropped)
            if note:
                result["note"] = note
        return result

    def list(self):
        self._gc()
        return [self.status(key) for key in list(self.items)]

    def _get(self, process_id):
        with self.lock:
            if process_id not in self.items:
                now = time.time()
                if process_id in self.gone:
                    when, why = self.gone[process_id]
                    raise RuntimeFault(
                        "process_not_found",
                        f"Process {process_id} exited and was dropped {_ago(now - when)} ago: {why}. "
                        "Its output is gone; run the command again if you need it.")
                # Agents often wait from one client on a process another one started.
                known = ", ".join(self.items) or "none"
                raise RuntimeFault(
                    "process_not_found",
                    f"Unknown process: {process_id}. Known here: {known}. Each LocalForge server keeps its own "
                    "processes (each client starts its own server): read, wait or stop "
                    f"from the one that started it. This server has run for {_ago(now - self.born)}; a restart "
                    "forgets every process started before it.")
            return self.items[process_id]

    def cleanup(self):
        for process_id in list(self.items):
            try:
                self.stop(process_id, True)
            except Exception:
                pass
