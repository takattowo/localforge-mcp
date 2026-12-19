"""LocalForge's side of the language servers: one LspManager per Server, made on first use, and the lsp tool.

The filesystem tool's hooks (edit checks, read warm-up, change notices) live here too; none of them may fail
or hold up the call it serves beyond the manager's own budget.
"""
import threading
import time
from pathlib import Path

from . import lsp, repomap
from .errors import RuntimeFault
from .security import child_environment

ACTIONS = ("definition", "references", "implementations", "hover", "symbols", "workspace_symbols", "calls",
           "diagnostics", "status", "restart", "stop")
LANGUAGES = tuple(lsp.default_specs())
MAX_WAIT = 120
MAX_FOLDER_FILES = 1000  # files of a folder delete, move or copy told to the servers; past it they may be stale
MAX_FOLDER_WALK = 20_000  # entries (folders and files) walked looking for them
WALK_SECONDS = 2  # and the time that walk may take
NO_ANSWER = ("starting", "pending", "timeout", "busy")  # lsp block statuses after which an apply_patch checks no more
# Modes that run no programs run no language servers either: a server runs repo code (see SECURITY.md).
NO_PROGRAM_MODES = ("READ_ONLY", "WORKSPACE")


def _text(raw):
    """False for UTF-16/32 (byte order mark) or binary (a NUL in the first 8 KB, as _refuse_binary looks)."""
    return raw[:2] not in (b"\xff\xfe", b"\xfe\xff") and b"\x00" not in raw[:8192]


def specs_for(cfg):
    """The configured languages' specs, with lsp_idle_timeout and lsp_edit_wait applied."""
    specs = lsp.default_specs()
    out = {}
    for language in cfg.lsp_languages:
        spec = specs.get(language)
        if spec is None:
            continue
        if language in cfg.lsp_idle_timeout:
            spec.idle_timeout = cfg.lsp_idle_timeout[language]
        if language in cfg.lsp_edit_wait:
            spec.edit_wait = cfg.lsp_edit_wait[language]
        out[language] = spec
    return out


class LspBridge:
    def __init__(self, cfg, paths):
        self.cfg, self.paths = cfg, paths
        self.specs = specs_for(cfg) if cfg.lsp and cfg.mode not in NO_PROGRAM_MODES else {}
        self.on = bool(self.specs)  # off with no language left too (lsp_languages: [])
        self._manager = None
        self._closed = False
        self._lock = threading.Lock()
        self._roots = [Path(r).resolve() for r in (cfg.allowed_read_roots or [cfg.workspace_root])]
        self._extensions = {e.lower() for s in self.specs.values() for e in s.extensions}
        self._shown = set()  # (language, root, reason) of unavailable blocks an edit result already showed

    def existing(self):
        """The manager if one was made, else None: hooks that must not start anything use this."""
        return self._manager

    def manager(self):
        """The manager, made on first use; None when lsp is off or after close."""
        with self._lock:
            if self._manager is None and self.on and not self._closed:
                self._manager = lsp.LspManager(self._roots, specs=self.specs, overrides=self.cfg.lsp_overrides,
                                               tsserver=self.cfg.lsp_tsserver, opt_in=self.cfg.lsp_opt_in,
                                               max_open=int(self.cfg.lsp_max_open), spawn=self._spawn)
            return self._manager

    def _spawn(self, argv, cwd, env):
        """A server runs repo code (plugins, import hooks, MSBuild): LocalForge's environment plus extra_environment,
        minus deny_environment, the rule the MCP hub uses."""
        return lsp.default_spawn(argv, cwd, child_environment(self.cfg))

    def close(self):
        with self._lock:
            self._closed = True
            manager = self._manager
        if manager is not None:
            manager.close_all()

    def _resolve(self, value):
        return self.paths.resolve(value, access="read", must_exist=True)

    def wants(self, path):
        """True when a configured server knows path's extension and path is in a read root, outside ignored folders."""
        if not self.on or Path(path).suffix.lower() not in self._extensions:
            return False
        path = Path(path).resolve()
        for root in self._roots:
            try:
                parts = path.relative_to(root).parts
            except ValueError:
                continue
            return not lsp.IGNORED_PARTS.intersection(p.lower() for p in parts)
        return False

    def prefetch(self, path):
        """After a text read: warm path's diagnostics when a ready server serves it. Never starts one, never fails."""
        m = self._manager
        if m is None or not self.wants(path):
            return
        try:
            if Path(path).stat().st_size <= lsp.MAX_FILE_BYTES:
                m.prefetch(path)
        except Exception:  # noqa: BLE001 - a warm-up only: the read stands
            pass

    def snapshot(self, path):
        """Before a delete, move or copy of path: (paths relative to it a server may know, cut, error), or None
        when no manager runs, so no server can be stale. A file is [""]; a folder is walked as the repo map
        walks (links and vendored folders pruned), cut by a file past MAX_FOLDER_FILES, by MAX_FOLDER_WALK
        entries (folders and files) or by WALK_SECONDS: the path locks are held meanwhile."""
        if self._manager is None:
            return None
        try:
            if not Path(path).is_dir():
                return [""], False, None
            found, walked, cut, end = [], 0, False, time.monotonic() + WALK_SECONDS

            def over():  # the entry cap and the time cap, counted by iter_files for every folder and file
                nonlocal walked, cut
                cut = cut or walked > MAX_FOLDER_WALK or time.monotonic() > end
                walked += 1
                return cut
            for rel in repomap.iter_files(path, on_entry=over):
                if Path(rel).suffix.lower() in self._extensions:
                    if len(found) >= MAX_FOLDER_FILES:
                        return found, True, None
                    found.append(rel)
            return found, cut, None
        except Exception as e:  # noqa: BLE001 - reported by notify; the call goes on
            return [], False, e

    def release(self, folder):
        """Before a folder delete or move: stop the servers rooted in folder and wait briefly for them to go, as
        Windows can't remove a running process's working folder. Never starts anything, never fails."""
        m = self.existing()
        if m is None:
            return
        try:
            m.stop_under(folder)
        except Exception:  # noqa: BLE001 - the delete or move goes on and reports its own error
            pass

    def notify(self, snap, gone=None, added=None, overwrote=False):
        """After a delete, move or copy: one files_changed batch (gone kind 3; added kind 1, or 2 when it overwrote a
        file), then sync each added file open on a server. Returns (lsp block, note): a status error block on a
        failure, which never fails the call, and a note when the folder had too many files to tell."""
        if snap is None:
            return None, None
        files, cut, error = snap
        if error is None:
            changes = [(Path(gone) / rel, 3) for rel in files] if gone else []
            changes += [(Path(added) / rel, 2 if overwrote else 1) for rel in files] if added else []
            error = self._tell((p, kind) for p, kind in changes if self.wants(p))
        block = None if error is None else {"status": "error", "message": f"{type(error).__name__}: {error}"}
        return block, f"language servers may be stale for {added or gone}; call lsp restart." if cut else None

    def restored(self, paths, existed):
        """After a checkpoint restore or undo wrote paths: files_changed with each kind from the file's existence
        before (existed: str(path) -> bool) and after, then sync the open ones. No block; never raises: a later
        call or restart catches the servers up."""
        if self._manager is not None:
            self._tell((Path(p), (2 if existed.get(str(p), True) else 1) if Path(p).exists() else 3)
                       for p in paths if self.wants(p))

    def _tell(self, changes):
        """files_changed for changes [(path, kind)], read here, then sync each open file not deleted.
        Returns the exception, or None."""
        m = self._manager
        try:
            changes = list(changes)
            if changes and m is not None:
                m.files_changed(changes)
                for p, kind in changes:
                    if kind != 3 and m.document(p) is not None:
                        m.sync(p)
        except Exception as e:  # noqa: BLE001 - the change on disk stands
            return e
        return None

    def before(self, path):
        """Just before a write of path: what after_edit needs, or None when no server serves path."""
        if not self.wants(path):
            return None
        try:
            if Path(path).stat().st_size > lsp.MAX_FILE_BYTES:
                return True, None
            return True, Path(path).read_bytes()
        except FileNotFoundError:
            return False, b""
        except OSError:
            return True, None

    def after_edit(self, path, before, check=True):
        """After a write, inside its path lock: tell the servers (files_changed), then check the edit, or sync an
        open file that gets no check (check false too). Returns the edit result's lsp block, or None; with check
        false {status: skipped} when a check would have run (no UTF-16, NUL, over-size or unread file) and path's
        server would answer it (starting, running or stopped, or not made yet but resolvable; none is started here).
        Never raises: a failure is a status error block."""
        if before is None:
            return None
        existed, old = before
        try:
            m = self.manager() if self.cfg.lsp_check_edits else self._manager
            if m is None:
                return None
            m.files_changed([(path, 2 if existed else 1)])
            new = None
            if self.cfg.lsp_check_edits and old is not None and Path(path).stat().st_size <= lsp.MAX_FILE_BYTES:
                new = Path(path).read_bytes()
                if not _text(old) or not _text(new):  # the manager reads UTF-8: no check, a sync if open
                    new = None
            if new is None or not check:
                if m.document(path) is not None:
                    m.sync(path)  # over 5 MB it refuses and closes the doc instead
                # skipped only where path's server would answer a check: one not installed or failed would show
                # nothing new, and none is started here
                return {"status": "skipped"} if new is not None and m.served(path) else None
            # Decoded exactly as the manager reads files, so its cached baseline's hash matches.
            return self._block(m.check_edit(path, old.decode("utf-8-sig", "replace"),
                                            new.decode("utf-8-sig", "replace")))
        except Exception as e:  # noqa: BLE001 - the edit itself stands
            text = str(e) if isinstance(e, lsp.LspInputError) else f"{type(e).__name__}: {e}"
            return {"status": "error", "message": text}

    def after_patch(self, items):
        """after_edit for each (path, before) of one apply_patch, inside its path locks, within one deadline: 2 x
        the largest edit_wait among their languages. After a starting, pending, timeout or busy block, or past
        the deadline, the rest are only told and synced: block status skipped. Returns (blocks, a note or None)."""
        waits = [s.edit_wait for path, before in items if before is not None
                 for s in self.specs.values() if Path(path).suffix.lower() in s.extensions]
        deadline = time.monotonic() + 2 * max(waits, default=0)
        blocks, skipped, stop = [], 0, False
        for path, before in items:
            if before is None or not (stop or time.monotonic() >= deadline):
                block = self.after_edit(path, before)
                stop = stop or isinstance(block, dict) and block.get("status") in NO_ANSWER
            else:
                block = self.after_edit(path, before, check=False)
                skipped += isinstance(block, dict) and block.get("status") == "skipped"
            blocks.append(block)
        cause = "server busy or not answering" if stop else "time budget"
        note = (f"edit checks skipped for {skipped} file{'s' if skipped > 1 else ''} ({cause}); "
                "call lsp diagnostics for them") if skipped else None
        return blocks, note

    def _block(self, r):
        """check_edit's result as the edit result's lsp block (None: nothing to show)."""
        status = r.get("status")
        if r.get("busy"):
            return {"status": "busy"}
        if status == "ok":
            if not r.get("new_count") and not r.get("fixed_count"):
                return "ok"
            return {"new_errors": r.get("new_errors", []), "new_count": r.get("new_count", 0),
                    "fixed_count": r.get("fixed_count", 0)}
        if status == "unavailable":
            if r.get("language") is None:
                return None  # no server for the extension
            key = (r.get("language"), r.get("root"), r.get("reason"))
            with self._lock:
                if key in self._shown:
                    return None
                self._shown.add(key)
            return {"status": "unavailable", "reason": r.get("reason")}
        if status == "starting":
            progress = f" ({r['progress']})" if r.get("progress") else ""
            return {"status": "starting",
                    "message": f"the {r.get('language')} server is starting{progress}; new errors unknown"}
        return {"status": status, "message": r.get("message", "")}

    def tool(self, action, path=None, line=None, symbol=None, occurrence=1, column=None, query=None, root=None,
             language=None, direction="incoming", include_declaration=False, max_results=None, wait=0):
        if action not in ACTIONS:
            raise RuntimeFault("invalid_action", f"Unknown lsp action: {action}")
        if language is not None and language not in self.specs:
            raise RuntimeFault("invalid_arguments", "language must be one of: " + ", ".join(self.specs))
        file = self._resolve(path) if path is not None else None
        folder = self._resolve(root) if root is not None else None
        wait = min(max(float(wait or 0), 0.0), MAX_WAIT)
        m = self.manager()
        if m is None:
            return {"status": "unavailable", "reason": "the language servers are shut down"}
        try:
            if action == "status":
                return {"status": "ok", "servers": m.status()}
            if action in ("restart", "stop"):
                getattr(m, action)(language=language, root=folder)
                return {"status": "ok", "servers": m.status()}
            if action == "workspace_symbols":
                if query is None:
                    raise RuntimeFault("invalid_arguments", "lsp workspace_symbols needs query")
                return self._screen(m.workspace_symbols(query, path=file, root=folder, language=language, wait=wait))
            if file is None:
                raise RuntimeFault("invalid_arguments", f"lsp {action} needs path")
            cap = {} if max_results is None else {"max_results": max(1, int(max_results))}
            if action == "symbols":
                return m.symbols(file, wait=wait, **cap)
            if action == "diagnostics":
                return m.diagnostics(file, wait=wait, **cap)
            if line is None:
                raise RuntimeFault("invalid_arguments", f"lsp {action} needs line (1-based) and symbol or column")
            at = {"symbol": symbol, "column": column, "occurrence": occurrence, "wait": wait}
            if action == "references":
                return self._screen(m.references(file, line, include_declaration=bool(include_declaration), **at))
            if action == "calls":
                return self._screen(m.calls(file, line, direction=direction, **at))
            return self._screen(getattr(m, action)(file, line, **at))
        except lsp.LspInputError as e:
            raise RuntimeFault("invalid_arguments", str(e)) from None

    def _screen(self, r):
        """Drop result entries in denied paths (counted in omitted, with a note, and out of total): the servers read
        the whole project. Entries outside the read roots (site-packages, typeshed) keep path and line, not the
        preview. Any list of entries with a path or call_path is screened, whatever its key."""
        omitted = 0
        for key, entries in r.items():
            if not (isinstance(entries, list)
                    and any(isinstance(e, dict) and ("path" in e or "call_path" in e) for e in entries)):
                continue
            kept = []
            for entry in entries:
                if not isinstance(entry, dict):  # fail closed: an entry it can't check is not passed on
                    omitted += 1
                    continue
                refused = {self._refusal(entry[k]) for k in ("path", "call_path") if entry.get(k)} - {None}
                if "path_denied" in refused:
                    omitted += 1
                    continue
                if refused:
                    entry["preview"] = None
                kept.append(entry)
            r[key] = kept
        if omitted:
            r["omitted"] = omitted
            if isinstance(r.get("total"), int):
                r["total"] = max(0, r["total"] - omitted)
            note = f"{omitted} result{'s' if omitted > 1 else ''} in denied paths left out"
            r["note"] = f"{r['note']} {note}" if r.get("note") else note
        return r

    def _refusal(self, path):
        """The read policy's fault code for path, or None when it may be read."""
        try:
            self.paths.resolve(path, access="read", must_exist=False)
            return None
        except RuntimeFault as e:
            return e.code
