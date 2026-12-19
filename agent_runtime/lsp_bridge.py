"""LocalForge's side of the language servers: one LspManager per Server, made on first use, and the lsp tool.

The filesystem tool's hooks (edit checks, read warm-up, change notices) live here too; none of them may fail
or hold up the call it serves beyond the manager's own budget.
"""
import threading
from pathlib import Path

from . import lsp
from .errors import RuntimeFault

ACTIONS = ("definition", "references", "implementations", "hover", "symbols", "workspace_symbols", "calls",
           "diagnostics", "status", "restart", "stop")
LANGUAGES = tuple(lsp.default_specs())
MAX_WAIT = 120
# Modes that run no programs run no language servers either: a server runs repo code (see SECURITY.md).
NO_PROGRAM_MODES = ("READ_ONLY", "WORKSPACE")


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
        self.on = bool(cfg.lsp) and cfg.mode not in NO_PROGRAM_MODES
        self.specs = specs_for(cfg) if self.on else {}
        self._manager = None
        self._closed = False
        self._lock = threading.Lock()
        self._roots = [Path(r).resolve() for r in (cfg.allowed_read_roots or [cfg.workspace_root])]
        self._extensions = {e.lower() for s in self.specs.values() for e in s.extensions}

    def existing(self):
        """The manager if one was made, else None: hooks that must not start anything use this."""
        return self._manager

    def manager(self):
        """The manager, made on first use; None when lsp is off or after close."""
        with self._lock:
            if self._manager is None and self.on and not self._closed:
                self._manager = lsp.LspManager(self._roots, specs=self.specs, overrides=self.cfg.lsp_overrides,
                                               tsserver=self.cfg.lsp_tsserver, opt_in=self.cfg.lsp_opt_in,
                                               max_open=int(self.cfg.lsp_max_open))
            return self._manager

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
                return m.workspace_symbols(query, path=file, root=folder, language=language, wait=wait)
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
                return m.references(file, line, include_declaration=bool(include_declaration), **at)
            if action == "calls":
                return m.calls(file, line, direction=direction, **at)
            return getattr(m, action)(file, line, **at)
        except lsp.LspInputError as e:
            raise RuntimeFault("invalid_arguments", str(e)) from None
