from __future__ import annotations
from dataclasses import dataclass, field, fields
from pathlib import Path
import json
import os
import re
from .lsp import default_specs
from .security import resolve_shell

MODES = {"READ_ONLY", "WORKSPACE", "DEVELOPMENT", "FULL_ACCESS"}
# Room for a cut reply's note, markers and continuation keys.
MIN_REPLY_CHARS = 2000
# The repo folder: localforge.json there is used when no variable names a config.
SERVER_DIR = Path(__file__).resolve().parent.parent
NETWORK_MODES = {"disabled", "unrestricted"}

@dataclass
class Config:
    workspace_root: str
    mode: str = "DEVELOPMENT"
    allowed_read_roots: list[str] = field(default_factory=list)
    allowed_write_roots: list[str] = field(default_factory=list)
    denied_paths: list[str] = field(default_factory=list)
    network: str = "unrestricted"
    # "auto" becomes pwsh when PowerShell 7 is installed, else
    # powershell (Windows PowerShell 5.1), or sh off Windows.
    default_shell: str = "auto"
    default_timeout_seconds: int = 600
    # execute with no timeout waits this long in the foreground, then
    # leaves the command running in the background as a process entry.
    execute_background_after_seconds: int = 120
    # execute and process start stop a command silent this long (seconds); 0 is off.
    idle_timeout_seconds: float = 0
    max_capture_bytes: int = 1_000_000
    max_file_read_bytes: int = 1_000_000
    max_read_chars: int = 60_000
    read_outline_bytes: int = 18_000
    process_buffer_bytes: int = 4_000_000
    process_ttl_seconds: int = 3600
    max_processes: int = 50
    # Tool calls run at once; a running program holds one slot for its whole run.
    max_concurrency: int = 16
    # The program tool: default and longest time limit per program, and lf.* calls per program.
    program_timeout_seconds: int = 120
    program_max_timeout_seconds: int = 280
    program_max_calls: int = 5000
    # workspace map: time limit per call, files mapped, biggest file read, parsed files kept in memory (0: none).
    repo_map_time_budget_seconds: int = 20
    repo_map_max_files: int = 20_000
    repo_map_max_file_bytes: int = 1_000_000
    repo_map_cache_files: int = 50_000
    state_file: str | None = None
    config_path: str | None = None
    inherit_environment: list[str] = field(default_factory=lambda: [
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC",
        "USERPROFILE", "APPDATA", "LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)",
        "ProgramData", "SystemDrive", "USERNAME", "USERDOMAIN", "COMPUTERNAME",
        "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
        "ProgramW6432", "CommonProgramFiles", "CommonProgramFiles(x86)", "CommonProgramW6432", "ALLUSERSPROFILE",
        "PUBLIC", "HOMEDRIVE", "HOMEPATH", "OS", "PSModulePath", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL",
        "PROCESSOR_REVISION",
    ])
    deny_environment: list[str] = field(default_factory=lambda: [
        "*TOKEN*", "*SECRET*", "*PASSWORD*", "*KEY*", "AWS_*", "AZURE_*",
        "GITHUB_*", "NPM_TOKEN",
    ])
    extra_environment: dict[str, str] = field(default_factory=dict)
    allow_shell_commands: bool = True
    log_to_client: bool = False
    # File that gets one JSON line per tool call (tool, outcome, time, size, never arguments); unset logs nothing.
    call_log: str | None = None
    call_log_errors: bool = False
    # stdio tools/call requests with a progressToken get notifications/progress this often; 0 sends none.
    progress_interval_seconds: float = 10
    structured_content: bool = False
    kill_children_on_exit: bool = True
    max_inline_output_bytes: int = 30_000
    max_result_bytes: int = 200_000
    # Most characters a direct tools/call reply takes, counted on its compact JSON (Quick shows a text block whole up
    # to 20,000 characters, else a preview); longer replies are cut to fit. 0 turns the cap off.
    max_reply_chars: int = 19_500
    spill_dir: str | None = None
    edit_diff_max_bytes: int = 4_000
    # Glob on the file name -> argv run after each edit of a
    # matching file; "{path}" becomes the edited file's path.
    edit_checks: dict[str, list[str]] = field(default_factory=dict)
    edit_check_timeout_seconds: int = 30
    # Backups of each file LocalForge edits, for filesystem undo/restore; kept outside the repos.
    checkpoints: bool = True
    # None: on Windows %LOCALAPPDATA%\LocalForge\checkpoints, elsewhere ~/.localforge/checkpoints.
    checkpoint_dir: str | None = None
    checkpoint_days: float = 7
    checkpoint_max_bytes: int = 1_000_000_000
    checkpoint_max_file_bytes: int = 20_000_000
    # Agent rule files workspace get returns, from every folder between
    # the Git root (or workspace_root) and the cwd; false reads none.
    load_project_instructions: bool = True
    project_instruction_files: list[str] = field(default_factory=lambda: ["AGENTS.md", "CLAUDE.md"])
    max_project_instruction_bytes: int = 8_000
    # Turns on the batch and multi_search tools and filesystem multi_edit.
    advanced_features: bool = False
    # One server serves every chat and task, and a set_cwd anywhere moves its cwd: edits, git, execute and
    # process start must then name an absolute path or cwd, so one chat can't change another's repo.
    require_absolute_paths: bool = True
    # Secret path segment for --http: MCP is served only at /mcp/<http_token>.
    http_token: str = ""
    # The mcp tool (MCP hub), and the JSON file listing its servers; relative to this config's folder,
    # default localforge.mcp.json there.
    mcp_hub: bool = True
    mcp_servers_file: str | None = None
    # Language servers: the lsp tool, new errors on edit results, a warm-up on reads. A server starts only when its
    # program resolves (lsp_overrides, LocalForge's own scripts folder, then PATH) and stops when idle.
    lsp: bool = True
    lsp_languages: list[str] = field(default_factory=lambda: ["python", "typescript"])
    lsp_overrides: dict[str, str] = field(default_factory=dict)  # language -> server program path
    lsp_tsserver: str | None = None  # a TypeScript 5 tsserver.js, when the project has none
    lsp_opt_in: dict[str, list[str]] = field(default_factory=dict)  # {"csharp": [repo roots]}
    # language -> seconds; a language left out keeps the server's own default.
    lsp_idle_timeout: dict[str, float] = field(default_factory=dict)
    lsp_edit_wait: dict[str, float] = field(default_factory=dict)
    lsp_max_open: int = 200
    lsp_check_edits: bool = True

    def __post_init__(self):
        # Resolved once, so the rest of the server only sees real shells.
        self.default_shell = resolve_shell(self.default_shell)
        if int(self.max_result_bytes) < 1024:
            # Room for the oversized-result reply's own keys and path.
            raise ValueError("max_result_bytes must be at least 1024")
        reply = self.max_reply_chars
        if isinstance(reply, float) and reply.is_integer():
            reply = self.max_reply_chars = int(reply)  # a JSON config can give 19500.0
        if isinstance(reply, bool) or not isinstance(reply, int) or (reply != 0 and reply < MIN_REPLY_CHARS):
            raise ValueError(f"max_reply_chars must be 0 (off) or a whole number of at least {MIN_REPLY_CHARS}")
        if reply and int(self.max_result_bytes) < 4 * MIN_REPLY_CHARS:
            # The room is the smaller of the two, and it needs MIN_REPLY_CHARS characters for notes and continuation
            # keys, which take up to 4 bytes each.
            raise ValueError(f"max_result_bytes must be at least {4 * MIN_REPLY_CHARS} while max_reply_chars is on: "
                             "raise max_result_bytes, or set max_reply_chars 0 to turn the cap off")

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        path = path or os.environ.get("LOCALFORGE_CONFIG") or os.environ.get("WIN_AGENT_RUNTIME_CONFIG")
        if not path:
            path = "localforge.json"
            if not Path(path).is_file() and (SERVER_DIR / path).is_file():
                path = SERVER_DIR / path
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        # Compatibility with 1.0 configuration.
        if "shell" in data and "default_shell" not in data:
            data["default_shell"] = data.pop("shell")
        data.pop("network_hosts", None)
        data.pop("approval_ttl_seconds", None)
        data.pop("config_path", None)
        # Checked here, so a typo gets a plain message, not Python's own hint.
        unknown = [key for key in data if key not in {item.name for item in fields(cls)}]
        if unknown:
            raise ValueError(("unknown config key: " if len(unknown) == 1 else "unknown config keys: ") + ", ".join(unknown))
        cfg = cls(**data)
        cfg.config_path = str(Path(path).expanduser())
        cfg.workspace_root = str(Path(cfg.workspace_root).expanduser())
        if not cfg.allowed_read_roots:
            cfg.allowed_read_roots = [cfg.workspace_root]
        if not cfg.allowed_write_roots:
            cfg.allowed_write_roots = [cfg.workspace_root]
        if cfg.mode not in MODES:
            raise ValueError(f"invalid mode: {cfg.mode}")
        if cfg.network not in NETWORK_MODES:
            raise ValueError("network must be 'disabled' or 'unrestricted'")
        for name in ("default_timeout_seconds", "execute_background_after_seconds", "max_capture_bytes", "max_file_read_bytes", "max_read_chars", "process_buffer_bytes", "process_ttl_seconds", "max_processes", "max_concurrency", "max_inline_output_bytes", "max_result_bytes", "edit_check_timeout_seconds", "max_project_instruction_bytes", "program_timeout_seconds", "program_max_timeout_seconds", "program_max_calls", "repo_map_time_budget_seconds", "repo_map_max_files", "repo_map_max_file_bytes", "lsp_max_open"):
            if int(getattr(cfg, name)) <= 0:
                raise ValueError(f"{name} must be positive")
        if int(cfg.max_read_chars) < 64:
            # Room for a line number plus the line-cut marker.
            raise ValueError("max_read_chars must be at least 64")
        if int(cfg.read_outline_bytes) < 0:
            raise ValueError("read_outline_bytes must be 0 (off) or positive")
        if int(cfg.edit_diff_max_bytes) < 0:
            raise ValueError("edit_diff_max_bytes must be 0 (off) or positive")
        if int(cfg.repo_map_cache_files) < 0:
            raise ValueError("repo_map_cache_files must be 0 (off) or positive")
        if not isinstance(cfg.load_project_instructions, bool):
            raise ValueError("load_project_instructions must be true or false")
        if not isinstance(cfg.advanced_features, bool):
            raise ValueError("advanced_features must be true or false")
        if not isinstance(cfg.require_absolute_paths, bool):
            raise ValueError("require_absolute_paths must be true or false")
        if not isinstance(cfg.call_log_errors, bool):
            raise ValueError("call_log_errors must be true or false")
        if not isinstance(cfg.mcp_hub, bool):
            raise ValueError("mcp_hub must be true or false")
        if cfg.mcp_servers_file is not None and (not isinstance(cfg.mcp_servers_file, str) or not cfg.mcp_servers_file):
            raise ValueError("mcp_servers_file must be a file path or null")
        servers = Path(cfg.mcp_servers_file or "localforge.mcp.json").expanduser()
        cfg.mcp_servers_file = str(servers if servers.is_absolute() else Path(cfg.config_path).parent / servers)
        interval = cfg.progress_interval_seconds
        # Below 0.05 s the timer would flood the client.
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not (
                interval == 0 or 0.05 <= interval <= 86400):
            raise ValueError("progress_interval_seconds must be 0 (off) or a number of seconds from 0.05 to 86400")
        idle = cfg.idle_timeout_seconds
        if isinstance(idle, bool) or not isinstance(idle, (int, float)) or not 0 <= idle <= 86400:
            raise ValueError("idle_timeout_seconds must be 0 (off) or a number of seconds up to 86400")
        if not isinstance(cfg.edit_checks, dict) or not all(
                isinstance(argv, list) and argv and all(isinstance(part, str) for part in argv)
                for argv in cfg.edit_checks.values()):
            raise ValueError('edit_checks must map a file glob to an argv array, e.g. {"*.py": ["python", "-m", "py_compile", "{path}"]}')
        if not isinstance(cfg.checkpoints, bool):
            raise ValueError("checkpoints must be true or false")
        if cfg.checkpoint_dir is not None:
            if not isinstance(cfg.checkpoint_dir, str) or not cfg.checkpoint_dir.strip():
                raise ValueError("checkpoint_dir must be a folder path")
            cfg.checkpoint_dir = str(Path(cfg.checkpoint_dir).expanduser())
        for name in ("checkpoint_days", "checkpoint_max_bytes", "checkpoint_max_file_bytes"):
            value = getattr(cfg, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be positive")
        if cfg.checkpoint_max_bytes < cfg.checkpoint_max_file_bytes:
            raise ValueError("checkpoint_max_bytes must be at least checkpoint_max_file_bytes")
        _check_lsp(cfg)
        if not cfg.state_file:
            cfg.state_file = str(Path(cfg.config_path).parent / ".localforge-state.json")
        if cfg.call_log is not None and not isinstance(cfg.call_log, str):
            raise ValueError("call_log must be a file path or null")
        if cfg.call_log:
            cfg.call_log = _log_path(cfg.call_log, Path(cfg.config_path).parent)
        return cfg


def _check_lsp(cfg):
    """Validate the lsp_* keys in place; paths get ~ expanded."""
    known = list(default_specs())
    for name in ("lsp", "lsp_check_edits"):
        if not isinstance(getattr(cfg, name), bool):
            raise ValueError(f"{name} must be true or false")
    langs = cfg.lsp_languages
    if not isinstance(langs, list) or not all(isinstance(x, str) and x in known for x in langs):
        raise ValueError("lsp_languages must be a list of: " + ", ".join(known))
    if not isinstance(cfg.lsp_overrides, dict) or not all(
            lang in known and isinstance(path, str) and path for lang, path in cfg.lsp_overrides.items()):
        raise ValueError('lsp_overrides must map a language to its server program, e.g. {"python": "C:/venv/Scripts/basedpyright-langserver.exe"}')
    cfg.lsp_overrides = {lang: str(Path(path).expanduser()) for lang, path in cfg.lsp_overrides.items()}
    if cfg.lsp_tsserver is not None:
        if not isinstance(cfg.lsp_tsserver, str) or not cfg.lsp_tsserver.strip():
            raise ValueError("lsp_tsserver must be a tsserver.js path or null")
        cfg.lsp_tsserver = str(Path(cfg.lsp_tsserver).expanduser())
    if not isinstance(cfg.lsp_opt_in, dict) or not all(
            lang in known and isinstance(roots, list) and all(isinstance(r, str) and r for r in roots)
            for lang, roots in cfg.lsp_opt_in.items()):
        raise ValueError('lsp_opt_in must map a language to a list of folders, e.g. {"csharp": ["D:/repo"]}')
    cfg.lsp_opt_in = {lang: [str(Path(r).expanduser()) for r in roots] for lang, roots in cfg.lsp_opt_in.items()}
    if "csharp" in langs and not cfg.lsp_opt_in.get("csharp"):
        raise ValueError('csharp needs its repos in lsp_opt_in, e.g. {"csharp": ["D:/repo"]}: its server runs the repo\'s build')
    # An edit holds its path-lock stripe for up to twice lsp_edit_wait, so it is capped.
    for name, most in (("lsp_idle_timeout", None), ("lsp_edit_wait", 15)):
        value = getattr(cfg, name)
        if not isinstance(value, dict) or not all(
                lang in known and not isinstance(s, bool) and isinstance(s, (int, float)) and s > 0
                and (most is None or s <= most)
                for lang, s in value.items()):
            cap = f", at most {most}" if most else ""
            raise ValueError(f'{name} must map a language to a positive number of seconds{cap}, e.g. {{"python": 3}}')


# ${NAME} anywhere, %NAME% on Windows, bare $NAME. One pass checks and expands, unlike os.path.expandvars, which on
# Windows skips text after a quote and turns $$ or %% into one character.
_VARIABLE = re.compile(r"\$\{([^}]+)\}|%([A-Za-z_][A-Za-z0-9_()]*)%|\$([A-Za-z_][A-Za-z0-9_]*)")


def _log_path(raw, base):
    missing = []

    def expand(match):
        braced, percent, bare = match.groups()
        name = braced or percent or bare
        if percent is not None and os.name != "nt":
            return match.group(0)
        if name in os.environ:
            return os.environ[name]
        # A bare $name that isn't set is part of a real path ($Recycle.Bin, an admin share's d$); ${NAME} and %NAME% are
        # unmistakably references, so an unset one is an error rather than a folder named after it.
        if bare is None:
            missing.append(name)
        return match.group(0)

    expanded = _VARIABLE.sub(expand, raw)
    if missing:
        raise ValueError(f"call_log names unset environment variable(s): {', '.join(sorted(set(missing)))}")
    log = Path(expanded).expanduser()
    return str(log if log.is_absolute() else base / log)
