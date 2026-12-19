"""File checkpoints: a backup of each file taken just before LocalForge changes it,
so an edit can be undone or restored. Kept outside the user's repos.

Layout under root: blobs/<first 2 hex>/<sha256> holds each content once, and
index.jsonl is an append-only log of entries (plus settle and undo records), and .lock
keeps a second LocalForge process off the same root.
Only LocalForge's own edits are covered, not files that shell commands change.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import stat
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

ACTIONS = frozenset({"write", "replace_text", "multi_edit", "apply_patch", "delete", "move_source",
                     "move_destination", "copy_destination", "restore"})
MOVES = ("move_source", "move_destination")
CHUNK = 1 << 20
# Saves between automatic prunes.
PRUNE_EVERY = 200
# Most entries kept: past it prune drops the oldest groups.
MAX_ENTRIES = 50_000
# Fields an index entry record must have.
_REQUIRED = ("id", "group", "time", "path", "key", "action", "existed")


class CheckpointError(Exception):
    """An error callers must see; code is not_found, blob_missing, blob_corrupt, invalid_arguments,
    restore_failed or in_use."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message
        self.restored = []  # a restore that failed midway: the paths it had already put back
        self.undo_group = None  # and the group that puts those back


def default_root():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(Path.home(), "AppData", "Local")
        return Path(base) / "LocalForge" / "checkpoints"
    return Path.home() / ".localforge" / "checkpoints"


def _path_key(path):
    """Resolved path, case-folded on Windows: one key per file however it is spelled."""
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _one_line(exc):
    return " ".join(f"{type(exc).__name__}: {exc}".split())


def _copy_hashed(src, dst=None):
    """sha256 and size of the file src, written on to the open binary file dst if given."""
    digest, size = hashlib.sha256(), 0
    with open(src, "rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
            if dst is not None:
                dst.write(chunk)
    return digest.hexdigest(), size


def _hash_file(path):
    """sha256 of a file, or None if there is no file there."""
    try:
        return _copy_hashed(path)[0]
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
    except PermissionError:
        if os.path.isdir(path):  # Windows says PermissionError for a folder
            return None
        raise


def _retry(operation):
    """operation(), retried for about a second: on Windows a virus scanner can briefly hold
    a file that was just written, and replacing or deleting it then fails with PermissionError."""
    for delay in (0.05, 0.1, 0.2, 0.3, 0.4):
        try:
            return operation()
        except PermissionError:
            time.sleep(delay)
    return operation()


def _replace(src, dst):
    return _retry(lambda: os.replace(src, dst))


def _lock_byte(handle, unlock=False):
    """Lock (or unlock) byte 0 of an open file, exclusive and non-blocking: OSError if
    another process holds it."""
    handle.seek(0)
    if os.name == "nt":
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


def clear_read_only(path):
    """On Windows clear a read-only attribute so the file can be replaced or deleted; never
    on links or hard-linked files. True if cleared. capabilities' delete hook uses it too."""
    try:
        if (os.name != "nt" or os.path.islink(path) or getattr(os.path, "isjunction", lambda _: False)(path)
                or os.stat(path).st_mode & stat.S_IWRITE or os.stat(path, follow_symlinks=False).st_nlink != 1):
            return False
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        return False
    return True


def _writable(operation, path, again=None):
    """Run operation(); on PermissionError clear path's read-only attribute and run again()
    (default: operation), putting the attribute back if that fails too. With again given, it
    also runs when the attribute was not the cause."""
    cleared = False
    try:
        return operation()
    except PermissionError:
        cleared = clear_read_only(path)
        if not cleared and again is None:
            raise
    try:
        return (again or operation)()
    except OSError:
        if cleared:
            try:
                os.chmod(path, stat.S_IREAD)
            except OSError:
                pass
        raise


class CheckpointStore:
    def __init__(self, root, *, max_age_seconds=7 * 86400, max_bytes=1_000_000_000,
                 max_file_bytes=20_000_000, clock=time.time, monotonic=time.monotonic):
        for name, value in (("max_age_seconds", max_age_seconds), ("max_bytes", max_bytes),
                            ("max_file_bytes", max_file_bytes)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise CheckpointError("invalid_arguments", f"{name} must be a positive number")
        self.root = Path(root)
        self.max_age_seconds = max_age_seconds
        self.max_bytes = max_bytes
        self.max_file_bytes = max_file_bytes
        self.clock = clock
        self._monotonic = monotonic  # a clock that never steps: what "busy" and the retry cap read
        self._lock = threading.RLock()
        self._entries = {}  # id -> entry, in index (oldest first) order
        self._labels = {}
        self._tally = {}  # group -> ({sha256: size}, bytes, entries) of what save added to it
        self._counter = 0
        self._bad_lines = 0
        self._index = self.root / "index.jsonl"
        self._blobs = self.root / "blobs"
        self._needs_newline = False
        self._saves = 0
        self._rewrite_due = False
        self._lock_file = None  # the open .lock while this store owns the root
        self._closed = False
        self._prune_paused = 0  # restores running: an auto-prune due then waits until they end
        self._prune_due = False
        self._prune_at = None  # when to prune again after a prune that left the store over its limits
        self._last_auto_prune = float("-inf")  # self._monotonic() of the last one; caps retries a clock step back asks for
        self._ready()  # never blocks; another process's store only makes this one wait

    def _load(self):
        """Read the index once. Unreadable lines are skipped and counted in stats()["bad_lines"]."""
        try:
            raw = self._index.read_bytes()
        except FileNotFoundError:
            return
        # A crash mid-append leaves a partial last line: the next record must not join it.
        self._needs_newline = bool(raw) and not raw.endswith(b"\n")
        self._rewrite_due = self._needs_newline
        for line in raw.decode("utf-8", "replace").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if "entry" in record:
                    entry = record["entry"]
                    if not all(k in entry for k in _REQUIRED):
                        raise ValueError("entry without its fields")
                    entry = {"size": None, "sha256": None, "mode": None, "after_sha256": None,
                             "settled": False, "undone": None, **entry}
                    entry["_ts"] = datetime.fromisoformat(entry["time"]).timestamp()
                    self._entries[entry["id"]] = entry
                elif "settle" in record:
                    if record["settle"] in self._entries:
                        self._entries[record["settle"]].update(after_sha256=record["after_sha256"], settled=True)
                elif "undone" in record:
                    ids = record["undone"]
                    for i in record.get("cleared", ()):  # applied first: the same id may be cleared and undone again
                        if i in self._entries:
                            self._entries[i]["undone"] = None
                    for i in [ids] if isinstance(ids, str) else ids:  # a list, or one id (older indexes)
                        if i in self._entries:
                            self._entries[i]["undone"] = record["by"]
                else:
                    raise ValueError("unknown record")
            except (ValueError, TypeError, KeyError, AttributeError):
                self._bad_lines += 1
                self._rewrite_due = True

    # owning the root ------------------------------------------------

    def _ready(self):
        """True once this store owns the root. One LocalForge process per root: the store takes
        an exclusive lock on <root>/.lock, never blocking, held until close() or exit. Without
        it the store waits and every call tries again; the first success loads and prunes."""
        with self._lock:
            if self._lock_file is None:
                if self._closed:
                    return False
                self._blobs.mkdir(parents=True, exist_ok=True)  # makes the root too
                handle = open(self.root / ".lock", "a+b")
                try:
                    _lock_byte(handle)
                except OSError:
                    handle.close()
                    return False
                try:
                    self._load()
                except BaseException:
                    handle.close()
                    raise
                self._lock_file = handle
                try:
                    self.prune()
                except OSError:
                    pass  # the next prune tries again
            return True

    def _require(self):
        if not self._ready():
            if self._closed:
                raise CheckpointError("in_use", "this checkpoint store is closed")
            raise CheckpointError("in_use", f"another LocalForge process uses the checkpoint folder {self.root}; "
                                  "set checkpoint_dir to use another one")

    def close(self):
        """Release the root's lock; this store then answers like one that never got it."""
        with self._lock:
            self._closed = True
            handle, self._lock_file = self._lock_file, None
            if handle is not None:
                try:
                    _lock_byte(handle, unlock=True)
                except OSError:
                    pass  # closing the handle drops the lock anyway
                handle.close()

    # ids -------------------------------------------------------------

    def _new_id(self, prefix=""):
        with self._lock:
            self._counter += 1
            return f"{prefix}{int(self.clock() * 1000):013d}-{self._counter:06d}-{secrets.token_hex(3)}"

    def begin(self, label=None):
        """A new group id: one tool call is one group (one apply_patch over several files, say)."""
        group = self._new_id("g")
        if label:
            with self._lock:
                # shortcut: labels stay in memory for the server's life (a few bytes per call); prune them if it matters.
                self._labels[group] = str(label)
        return group

    # saving ----------------------------------------------------------

    def _blob(self, sha256):
        return self._blobs / sha256[:2] / sha256

    def _append(self, record):
        lead = "\n" if self._needs_newline else ""
        self._needs_newline = True  # until the write is known whole: a failed one can leave a partial line
        with open(self._index, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(lead + json.dumps(record, separators=(",", ":")) + "\n")
            if "entry" in record:  # a backup must outlast a crash; a lost settle or undo mark costs far less
                handle.flush()
                os.fsync(handle.fileno())
        self._needs_newline = False

    def _mark(self, ids, by, cleared=()):
        """Record entries as undone by group by, and cleared ones as undoable again, in one index
        record. An older index records the second as undone by None."""
        if ids or cleared:
            self._append({"undone": ids, "by": by, **({"cleared": cleared} if cleared else {})})
            for i in cleared:
                self._entries[i]["undone"] = None
            for i in ids:
                self._entries[i]["undone"] = by

    def _stage_blob(self, path):
        """Copy path to blobs/.tmp-* while hashing it, outside the lock: big files must not
        hold up other saves. Returns (temp, sha256, size)."""
        self._blobs.mkdir(parents=True, exist_ok=True)  # the root may have been deleted
        fd, temp = tempfile.mkstemp(prefix=".tmp-", dir=self._blobs)
        try:
            with os.fdopen(fd, "wb") as out:
                # No fsync: a blob a crash cut short fails the sha256 check restore makes, so it
                # costs only that backup (the index entry naming it is fsynced).
                sha256, size = _copy_hashed(path, out)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise
        return temp, sha256, size

    def _stored(self, sha256, size):
        """Outside the lock: the (size, mtime) of the blob of sha256 if it is stored whole, else
        None. Hashing a big blob must not hold up other saves; _place_blob checks the stat again."""
        blob = self._blob(sha256)
        try:
            info = blob.stat()
            whole = info.st_size == size and _hash_file(blob) == sha256
        except OSError:  # gone, or held by a save replacing it right now: _place_blob replaces it
            return None
        return (info.st_size, info.st_mtime_ns) if whole else None

    def _place_blob(self, temp, sha256, size, stored):
        """Under the lock: drop a staged copy if _stored found that content whole and the blob is
        unchanged since, else move the copy to its blob path (a blob of the wrong size or content,
        left by a crash or a bad disk, is replaced)."""
        blob = self._blob(sha256)
        try:
            info = blob.stat()
            stored = stored is not None and (info.st_size, info.st_mtime_ns) == stored
        except FileNotFoundError:
            stored = False
        if stored:
            _retry(lambda: os.unlink(temp))
        else:
            blob.parent.mkdir(parents=True, exist_ok=True)
            _replace(temp, blob)

    def _auto_prune(self):
        """The prune every PRUNE_EVERY saves. While a restore runs, prune waits and runs after it."""
        stamp, self._last_auto_prune = self._last_auto_prune, self._monotonic()
        try:
            if self.prune().get("skipped"):  # it waits for a restore: no prune ran, so no retry is held back
                self._last_auto_prune = stamp
        except Exception:
            pass  # the next prune tries again; the save or restore it follows still counts

    def save(self, path, *, group, action, _undone=None):
        """Back up path just before an edit changes it. Never raises for I/O trouble: a
        failure returns {"skipped": "error", ...} so the edit still goes ahead. One that would
        put its group over max_bytes or MAX_ENTRIES returns {"skipped": "too_large_group"}.
        _undone: an undo's own backups are saved already undone, so undo never redoes."""
        if action not in ACTIONS:
            raise CheckpointError("invalid_arguments", f"Unknown checkpoint action: {action}")
        if not group:
            raise CheckpointError("invalid_arguments", "save requires a group from begin()")
        temp = None
        try:
            if not self._ready():
                return {"skipped": "in_use"}
            path = os.path.abspath(str(path))
            try:
                info = os.stat(path)
            except FileNotFoundError:
                info = None
            if info is not None and stat.S_ISDIR(info.st_mode):
                return {"skipped": "directory"}
            if info is not None and info.st_size > self.max_file_bytes:
                return {"skipped": "too_large", "size": info.st_size}
            sha256 = size = mode = stored = None
            if info is not None:
                temp, sha256, size = self._stage_blob(path)
                stored = self._stored(sha256, size)
                mode = stat.S_IMODE(info.st_mode)
            with self._lock:
                self._saves += 1
                # A retry due now, or over a minute away after a clock step back, runs at most once a
                # monotonic minute: a clock that keeps stepping would make every save prune.
                wait = None if self._prune_at is None else self._prune_at - self.clock()
                if self._saves >= PRUNE_EVERY or (wait is not None and (wait <= 0 or wait > 60) and (
                        self._monotonic() - self._last_auto_prune >= 60)):
                    # Before this save's blob is placed, so it is never taken for an orphan.
                    self._saves = 0
                    self._auto_prune()
                # A group must fit whole, else prune would drop it, or part of it mid-call. Read after
                # the prune, which may have dropped the group's older entries.
                shas, total, count = self._tally.get(group, ({}, 0, 0))
                total += size if info is not None and sha256 not in shas else 0
                if total > self.max_bytes or count >= MAX_ENTRIES:
                    return {"skipped": "too_large_group"}
                if temp is not None:
                    self._place_blob(temp, sha256, size, stored)
                    temp = None
                now = self.clock()
                entry = {"id": self._new_id(), "group": group,
                         "time": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds"),
                         "path": path, "key": _path_key(path), "action": action, "existed": info is not None,
                         "size": size, "sha256": sha256, "mode": mode, "after_sha256": None,
                         "settled": False, "undone": _undone}
                if group in self._labels:
                    entry["label"] = self._labels[group]
                self._append({"entry": entry})
                entry["_ts"] = now
                entry["_mono"] = self._monotonic()  # not saved to the index: a loaded entry is not busy
                self._entries[entry["id"]] = entry
                if info is not None:
                    shas[sha256] = size
                self._tally[group] = (shas, total, count + 1)
                return self._entry_view(entry)
        except Exception as e:
            return {"skipped": "error", "error": _one_line(e)}
        finally:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    # reading ---------------------------------------------------------

    def _entry_view(self, entry):
        out = {k: v for k, v in entry.items() if not k.startswith("_") and k not in ("settled", "mode")}
        out["undone"] = entry["undone"] is not None
        out["blob"] = self._blob(entry["sha256"]).is_file() if entry["existed"] else None
        return out

    def _get(self, entry_id):
        entry = self._entries.get(entry_id)
        if entry is None:
            raise CheckpointError("not_found", f"No checkpoint {entry_id}")
        return entry

    def list(self, *, path=None, folder=None, group=None, limit=50, where=None):
        """Entries newest first, filtered by file, folder (key prefix) or group, and by where
        (a test of each entry's path, such as the caller's read policy) before the limit."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise CheckpointError("invalid_arguments", "limit must be a positive integer")
        self._require()
        key = _path_key(path) if path is not None else None
        prefix = _path_key(folder).rstrip(os.sep) + os.sep if folder is not None else None
        picked = []
        with self._lock:  # a snapshot: where may be slow (a policy check per path), so it runs outside
            for entry in reversed(self._entries.values()):
                if key is not None and entry["key"] != key:
                    continue
                if prefix is not None and not entry["key"].startswith(prefix):
                    continue
                if group is not None and entry["group"] != group:
                    continue
                picked.append(dict(entry))
                if where is None and len(picked) >= limit:
                    break
        out = []
        for entry in picked:
            if where is not None and not where(entry["path"]):
                continue
            out.append(self._entry_view(entry))
            if len(out) >= limit:
                break
        return out

    def group_paths(self, group):
        """Every file of a group, once each, in the order a group restore writes them back."""
        self._require()
        with self._lock:
            return [e["path"] for e in self._firsts(group).values()]

    def get(self, entry_id):
        """One entry, as list shows it."""
        self._require()
        with self._lock:
            return self._entry_view(self._get(entry_id))

    def undo_paths(self, path):
        """The files an undo of path may write: path first, then every file of each move that
        touched it (undo puts a move back whole). Lock them all before calling undo."""
        self._require()
        key = _path_key(path)
        out = {key: os.path.abspath(str(path))}
        with self._lock:
            moves = {e["group"] for e in self._entries.values() if e["key"] == key and e["action"] in MOVES}
            for e in self._entries.values():
                if e["group"] in moves:
                    out.setdefault(e["key"], e["path"])
        return list(out.values())

    def stats(self):
        with self._lock:
            shas = {e["sha256"]: e["size"] for e in self._entries.values() if e["existed"]}
            return {"root": str(self.root), "entries": len(self._entries), "blobs": len(shas),
                    "bytes": sum(shas.values()), "bad_lines": self._bad_lines}

    # restoring -------------------------------------------------------

    def restore(self, *, entry_id=None, group=None):
        """Put files back as they were before an entry, or before a group (its earliest
        entry per file). The current state is saved first, in the returned undo_group."""
        if (entry_id is None) == (group is None):
            raise CheckpointError("invalid_arguments", "restore takes entry_id or group, not both or neither")
        self._require()

        def pick():
            if entry_id is not None:
                return [self._get(entry_id)]
            targets = list(self._firsts(group).values())
            if not targets:
                raise CheckpointError("not_found", f"No checkpoints in group {group}")
            return targets

        with self._pausing(pick) as targets:
            return self._restore(targets)

    @contextlib.contextmanager
    def _pausing(self, pick):
        """Pause pruning while a restore writes back the targets pick() chose: a prune in between
        could drop them. pick runs under the lock, in the same hold that pauses; a prune due
        meanwhile runs once the last restore ends."""
        with self._lock:
            picked = pick()  # a not_found raises before the pause
            self._prune_paused += 1
        try:
            yield picked
        finally:
            with self._lock:
                self._prune_paused -= 1
                due = self._prune_due and not self._prune_paused
                self._prune_due = self._prune_due and not due
            if due:
                self._auto_prune()

    def _firsts(self, group):
        """The earliest entry per file of a group: what a group restore writes back."""
        firsts = {}
        for entry in self._entries.values():
            if entry["group"] == group:
                firsts.setdefault(entry["key"], entry)
        return firsts

    def _scan(self):
        """One pass over the index: each id's position, each file's entries in index order, and
        each file's last entry per group."""
        pos, by_key, last = {}, {}, {}
        for i, e in enumerate(self._entries.values()):
            pos[e["id"]] = i
            by_key.setdefault(e["key"], []).append(e)
            last[e["group"], e["key"]] = e
        return pos, by_key, last

    @staticmethod
    def _marks_for(targets, skipped, revived, pos, by_key):
        """(marks, clears) of a restore of targets: the entries it undoes, and the ones it brings
        back. skipped is set for an undo: the ids it skipped, marked along with its target.
        revived: ids an earlier undo lost the marks of, live again and cleared with this one."""
        marks, clears, live = list(skipped or ()), list(revived), set(revived)
        for t in targets:
            mine = by_key[t["key"]]
            if t["action"] == "restore":
                # Reverting restore G brings back, for this file, the edits G undid.
                clears += [e["id"] for e in mine if e["undone"] == t["group"] and e["group"] != t["group"]]
                if skipped is not None:
                    marks.append(t["id"])
            else:
                # The file is back before t: t and its later edits are undone.
                marks += [e["id"] for e in mine if pos[e["id"]] >= pos[t["id"]]
                          and e["action"] != "restore" and (e["undone"] is None or e["id"] in live)]
        return list(dict.fromkeys(marks)), clears

    def _restore(self, targets, skipped=None, revived=()):
        """Write targets back, every check done first, then mark what that undid. skipped is set
        for an undo. Callers run it inside _pausing. The store lock is taken per file and for the
        marking only, so saves go on while a big group is written."""
        what = "restore" if skipped is None else "undo"
        missing = [e["path"] for e in targets if e["existed"] and not self._blob(e["sha256"]).is_file()]
        if missing:
            raise CheckpointError("blob_missing", "Backup content is gone (pruned or deleted) for: "
                                  + ", ".join(missing) + "; nothing was restored")
        folders = [e["path"] for e in targets if os.path.isdir(e["path"])]
        if folders:
            raise CheckpointError("restore_failed", "A folder is there now: " + ", ".join(folders)
                                  + "; nothing was restored")
        sizes = {}
        for entry in targets:
            self._check_target(entry["path"])
            try:
                sizes[entry["id"]] = os.path.getsize(entry["path"])
            except OSError:
                pass  # no file there: nothing to back up
        if sum(sizes.values()) > self.max_bytes:  # over at a glance: count what save would store
            stored = {}
            for entry in targets:
                sha256 = self._hash_now(entry["path"]) if entry["id"] in sizes else None
                if sha256 not in (None, entry["sha256"]):  # an unchanged file is not backed up
                    stored[sha256] = sizes[entry["id"]]  # the same content is stored once
                    if sum(stored.values()) > self.max_bytes:
                        break  # already refused: hash no more files
            total = sum(stored.values())
            if total > self.max_bytes:  # save would refuse part way through
                raise CheckpointError("restore_failed", "nothing was restored: backing up the current files "
                                      f"would need more than checkpoint_max_bytes (at least {total / 1e6:.1f} MB of "
                                      "current files); restore single checkpoints, or raise checkpoint_max_bytes")
        undo_group = self.begin(what)
        own = undo_group if skipped is not None else None
        with self._lock:
            pos, by_key, last = self._scan()
        restored = []
        for entry in targets:
            try:
                restored.append(self._restore_one(entry, last[entry["group"], entry["key"]], undo_group, own))
            except (OSError, CheckpointError) as e:
                changed = [r["path"] for r in restored if r["result"] != "unchanged"]
                code, why = ((e.code, e.message) if isinstance(e, CheckpointError)
                             else ("restore_failed", f"{entry['path']}: {_one_line(e)}"))
                with self._lock:
                    kept = any(k["group"] == undo_group for k in self._entries.values())
                err = CheckpointError(code, f"{why}. Restored before it: {', '.join(changed) or 'none'}"
                                      + (f"; restore group {undo_group} puts those back." if kept else "."))
                err.restored, err.undo_group = changed, undo_group if kept else None
                raise err from e
        result = {"restored": restored, "undo_group": undo_group}
        with self._lock:
            marks, clears = self._marks_for(targets, skipped, revived, pos, by_key)
            try:
                self._mark(marks, undo_group, clears)
            except OSError as e:
                result["warning"] = f"the {what} worked but couldn't be recorded: {_one_line(e)}"
        return result

    def _check_target(self, path):
        """Before any write: refuse a target whose current file can't be backed up, or whose
        nearest existing ancestor is a file rather than a folder."""
        try:
            info = os.stat(path)
        except OSError:
            info = None
        if info is not None and stat.S_ISREG(info.st_mode) and info.st_size > self.max_file_bytes:
            raise CheckpointError("restore_failed", f"{path} is too large to back up first ({info.st_size / 1e6:.1f} MB, "
                                  "over checkpoint_max_file_bytes): move that file aside; nothing was restored")
        parent = os.path.dirname(path)
        while not os.path.lexists(parent) and os.path.dirname(parent) != parent:
            parent = os.path.dirname(parent)
        if not os.path.isdir(parent):
            raise CheckpointError("restore_failed", f"{parent} is a file, not a folder, so {path} can't be "
                                  "put back; nothing was restored")

    @staticmethod
    def _hash_now(path):
        try:
            return _hash_file(path)
        except OSError as e:
            raise CheckpointError("restore_failed", f"{path}: {_one_line(e)}") from e

    def _unchanged(self, target, current):
        """True if restoring target would change nothing: its file already matches (both None
        means no file either way). A move touches two files, so every one of them must match."""
        if target["action"] in MOVES:
            return all(self._hash_now(e["path"]) == e["sha256"] for e in self._firsts(target["group"]).values())
        return target["sha256"] == current

    def undo(self, path):
        """Revert the newest change of path not yet undone, an explicit restore included; again
        steps further back. Checkpoints whose restore would change nothing are skipped."""
        self._require()
        key = _path_key(path)
        # Callers must hold the path locks of undo_paths(path) (capabilities does): an edit in
        # flight, saved but not yet written, would otherwise be taken for a no-op and skipped.
        def pick():
            queue = [e for e in reversed(self._entries.values()) if e["key"] == key and e["undone"] is None]
            if not queue:
                raise CheckpointError("not_found", f"No edit of {path} left to undo")
            pos = {i: n for n, i in enumerate(self._entries)}
            current = self._hash_now(queue[0]["path"])
            skipped, revived, i = [], [], 0
            while i < len(queue):
                target = queue[i]
                if not self._unchanged(target, current):
                    break
                skipped.append(target["id"])
                if target["action"] == "restore":
                    # Its own undo may have lost its marks: what it undid is live again.
                    back = [e for e in self._entries.values() if e["key"] == key
                            and e["undone"] == target["group"] and e["group"] != target["group"]]
                    revived += [e["id"] for e in back]
                    queue[i + 1:] = sorted(queue[i + 1:] + back, key=lambda e: -pos[e["id"]])
                i += 1
            else:
                raise CheckpointError("not_found", f"nothing to undo: every checkpoint of {path} matches it as it is now")
            # A move is undone whole: its source comes back and its destination goes.
            moved = target["action"] in MOVES
            targets = list(self._firsts(target["group"]).values()) if moved else [target]
            return targets, skipped, revived, target

        with self._pausing(pick) as (targets, skipped, revived, target):
            return {**self._restore(targets, skipped, revived), "undone": target["id"]}

    def _restore_one(self, entry, last, undo_group, own=None):
        """Put back one file, holding the store lock for that file only. last: the file's last
        entry in entry's group, whose settled hash tells whether something changed the file
        after that call."""
        with self._lock:
            path = entry["path"]
            current = _hash_file(path)
            item = {"path": path, "entry_id": entry["id"]}
            if current == entry["sha256"]:  # both None: still no file
                if entry["existed"] and entry["mode"] is not None and stat.S_IMODE(os.stat(path).st_mode) != entry["mode"]:
                    os.chmod(path, entry["mode"])  # same bytes, but the permissions changed since
                return {**item, "result": "unchanged"}
            if last["settled"] and current != last["after_sha256"]:
                item["overwrote_later_changes"] = True
            backup = self.save(path, group=undo_group, action="restore", _undone=own)
            if "skipped" in backup:  # writing anyway would lose the current content
                raise CheckpointError("restore_failed", f"{path}: couldn't back up the current file first "
                                      f"({backup.get('error') or backup['skipped']}), so it was left as it is")
            if entry["existed"]:
                self._write_back(Path(path), self._blob(entry["sha256"]), entry["sha256"], entry.get("mode"))
                result = "written"
            else:
                _writable(lambda: os.unlink(path), path, again=lambda: _retry(lambda: os.unlink(path)))
                result = "deleted"
            if "id" in backup:
                self.settle(backup["id"])
            return {**item, "result": result}

    @staticmethod
    def _write_back(dest, blob, sha256, mode):
        """Atomic: a temp file in the same folder, then os.replace. The copy is checked
        against sha256 on the way, so a damaged backup leaves dest untouched."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".localforge-", dir=dest.parent)
        try:
            with os.fdopen(fd, "wb") as out:
                got, _ = _copy_hashed(blob, out)
                out.flush()
                os.fsync(out.fileno())  # whole on disk before it replaces the file: a power cut can't truncate it
            if got != sha256:
                raise CheckpointError("blob_corrupt", f"The backup of {dest} is damaged (its content no longer "
                                      "matches its sha256); that file was left as it is")
            if mode is not None:
                os.chmod(temp, mode)  # the file's permissions from before the edit
            # The retries (a virus scanner may still hold the file an edit just wrote) run with the read-only attribute cleared.
            _writable(lambda: os.replace(temp, dest), dest, again=lambda: _replace(temp, dest))
        finally:
            if os.path.exists(temp):
                with contextlib.suppress(OSError):  # a leftover temp must not hide how the restore ended
                    os.chmod(temp, stat.S_IWRITE | stat.S_IREAD)
                    _retry(lambda: os.unlink(temp))

    def settle(self, entry_id):
        """Record the file's hash after a successful edit (None if the edit removed it)."""
        if not self._ready():
            return {"skipped": "in_use"}
        with self._lock:
            entry = self._get(entry_id)
        try:
            after = _hash_file(entry["path"])
            with self._lock:
                self._append({"settle": entry_id, "after_sha256": after})
                entry["after_sha256"], entry["settled"] = after, True
                return self._entry_view(entry)
        except OSError as e:
            return {"skipped": "error", "error": _one_line(e)}  # the entry stays unsettled

    # pruning ---------------------------------------------------------

    def _over_limits(self, entries):
        """True if these entries (one group) alone are over max_bytes or MAX_ENTRIES: no prune can keep them."""
        shas = {e["sha256"]: e["size"] or 0 for e in entries if e["existed"]}
        return sum(shas.values()) > self.max_bytes or len(entries) > MAX_ENTRIES

    def prune(self):
        """Drop whole groups, never part of one: first any group over max_bytes or MAX_ENTRIES on
        its own, then those whose newest entry is past max_age_seconds (never the newest group, unless it alone is
        over the limit),
        then the oldest while the blobs they reference total over max_bytes or the entries number
        over MAX_ENTRIES, skipping any whose last entry was saved in the last minute and the group
        saved to last (a call may still be saving).
        Then delete blobs nothing references."""
        self._require()
        with self._lock:
            if self._prune_paused:  # a restore is reading blobs: the prune runs when it ends
                self._prune_due = True
                return {"skipped": "restore_running"}
            members, last = {}, {}
            for i, e in enumerate(self._entries.values()):
                members.setdefault(e["group"], []).append(e)
                last[e["group"]] = i
            order = sorted(members, key=last.get)  # oldest first, by each group's newest entry

            mono = self._monotonic()  # once per prune, so every group is judged at the same instant

            def busy(g):  # the group saved to last, or saved to in the last monotonic minute: a call may still be saving
                return g == order[-1] or mono - members[g][-1].get("_mono", float("-inf")) < 60

            cutoff = self.clock() - self.max_age_seconds
            newest = {g: max(e["_ts"] for e in members[g]) for g in order[:-1]}
            aged_busy = {g for g in order[:-1] if newest[g] < cutoff and busy(g)}
            kept = [g for g in order[:-1] if newest[g] >= cutoff or g in aged_busy] + order[-1:]
            kept = [g for g in kept if not self._over_limits(members[g])]
            retry_aged = any(g in aged_busy for g in kept)  # aged out once no longer busy: prune again then
            refs, sizes = {}, {}
            for g in kept:
                for e in members[g]:
                    if e["existed"]:
                        refs[e["sha256"]] = refs.get(e["sha256"], 0) + 1
                        sizes[e["sha256"]] = e["size"] or 0
            total, count, drop = sum(sizes.values()), sum(len(members[g]) for g in kept), set()
            now = self.clock()
            held = False
            for g in kept:
                if total <= self.max_bytes and count <= MAX_ENTRIES:
                    break
                if busy(g):
                    held = True
                    continue
                for e in members[g]:
                    count -= 1
                    if e["existed"]:
                        refs[e["sha256"]] -= 1
                        if not refs[e["sha256"]]:
                            total -= sizes.pop(e["sha256"])
                drop.add(g)
            # Busy groups kept the store over its limits, or kept an aged group: prune again once they stop being busy.
            over = total > self.max_bytes or count > MAX_ENTRIES
            self._prune_at = now + 60 if (held and over) or retry_aged else None
            keep = set(kept) - drop
            self._tally = {g: t for g, t in self._tally.items() if g in keep}
            kept = [e for e in self._entries.values() if e["group"] in keep]
            removed = len(self._entries) - len(kept)
            if removed or self._rewrite_due:
                self._rewrite(kept)
                self._entries = {e["id"]: e for e in kept}
            blobs_removed = 0
            for blob in self._blobs.glob("*/*"):
                if blob.name not in sizes:
                    try:
                        if self.clock() - blob.stat().st_mtime < 3600:
                            continue  # maybe another process's save, placed but not yet indexed
                        os.unlink(blob)
                        blobs_removed += 1
                    except OSError:
                        pass  # in use or gone: the next prune tries again
            for temp in [*self._blobs.glob(".tmp-*"), *self.root.glob(".index-*")]:
                try:
                    # Wall-clock age, not self.clock: a save in flight has its temp staged already.
                    if time.time() - temp.stat().st_mtime > 86400:
                        os.unlink(temp)  # left by a crash mid-save or mid-rewrite
                except OSError:
                    pass
            return {"entries_removed": removed, "blobs_removed": blobs_removed, "entries": len(kept), "bytes": total}

    def _rewrite(self, entries):
        """Replace the index with one entry record per kept entry, its state folded in."""
        fd, temp = tempfile.mkstemp(prefix=".index-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
                for e in entries:
                    record = {k: v for k, v in e.items() if not k.startswith("_")}
                    out.write(json.dumps({"entry": record}, separators=(",", ":")) + "\n")
                out.flush()
                os.fsync(out.fileno())
            _replace(temp, self._index)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
        self._needs_newline = self._rewrite_due = False
