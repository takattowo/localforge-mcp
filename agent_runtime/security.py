from __future__ import annotations
from pathlib import Path
import fnmatch
import functools
import json
import os
import re
import shlex
import subprocess
from .errors import RuntimeFault

def _looks_like_argv(text):
    stripped = text.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return False
    try:
        value = json.loads(stripped)
    except ValueError:
        return False
    return isinstance(value, list) and bool(value) and all(isinstance(x, str) for x in value)


def coerce_command(command):
    """Parse a stringified JSON argv array back into a real argv list.

    Some MCP hosts serialize the command array into a JSON string before
    sending. Passing that string to a shell breaks quoting, so coerce it
    back to a list. Returns the original command when it is not a
    stringified argv array.
    """
    if isinstance(command, str) and _looks_like_argv(command):
        try:
            value = json.loads(command.strip())
        except ValueError:
            return command
        if isinstance(value, list) and bool(value) and all(isinstance(x, str) for x in value):
            return value
    return command


class PathPolicy:
    def __init__(self, cfg):
        self.cfg = cfg
        self.workspace = self._canonical(cfg.workspace_root, must_exist=True)
        self.read_roots = [self._canonical(p, must_exist=True) for p in cfg.allowed_read_roots]
        self.write_roots = [self._canonical(p, must_exist=True) for p in cfg.allowed_write_roots]
        self.denied = [self._canonical(p, must_exist=False) for p in cfg.denied_paths]

    def _canonical(self, value, base=None, must_exist=False):
        raw = os.path.expandvars(os.path.expanduser(str(value)))
        p = Path(raw)
        if not p.is_absolute():
            p = Path(base or getattr(self, "workspace", Path.cwd())) / p
        try:
            return p.resolve(strict=must_exist)
        except (FileNotFoundError, OSError) as e:
            raise RuntimeFault("path_not_found", f"Path cannot be resolved: {p}") from e

    @staticmethod
    def _within(path: Path, roots: list[Path]) -> bool:
        for root in roots:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def resolve(self, value, *, cwd=None, access="read", must_exist=False):
        p = self._canonical(value or ".", cwd or self.workspace, must_exist)
        if self._within(p, self.denied):
            raise RuntimeFault("path_denied", f"Denied path: {p}")
        roots = self.read_roots if access == "read" else self.write_roots
        if self.cfg.mode != "FULL_ACCESS" and not self._within(p, roots):
            cfg_path = getattr(self.cfg, "config_path", None) or "localforge.json"
            raise RuntimeFault("path_outside_roots",
                f"Path outside {access} roots: {p}. "
                f"Add it to allowed_{access}_roots in {cfg_path} then restart MCP (toggle connection off/on).")
        return p

# The filesystem actions READ_ONLY mode allows; the absolute-path guard in server.py skips the rest there.
READ_ACTIONS = frozenset({"read", "list", "stat", "checkpoints"})

class Policy:
    NETWORK_TOOLS = {"curl", "curl.exe", "wget", "git", "git.exe", "npm", "npm.cmd", "npx", "npx.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd", "pip", "pip3", "python", "python.exe", "py", "docker", "docker.exe", "gh", "gh.exe"}
    NETWORK_MARKERS = ("install", "fetch", "pull", "push", "clone", "http://", "https://")
    # gh subcommands almost always hit the GitHub API; only local-only
    # invocations are exempt from network classification.
    GH_LOCAL_ONLY = ("--version", "--help", "auth status")

    def __init__(self, cfg, paths):
        self.cfg, self.paths = cfg, paths

    def authorize_path(self, action):
        if self.cfg.mode == "READ_ONLY" and action not in READ_ACTIONS:
            raise RuntimeFault("permission_denied", "Active mode is read-only")

    def authorize_command(self, command, cwd, shell=False):
        if self.cfg.mode in {"READ_ONLY", "WORKSPACE"}:
            raise RuntimeFault("execution_denied", f"Mode {self.cfg.mode} does not allow process execution")
        command = coerce_command(command)
        if isinstance(command, str):
            if not shell:
                raise RuntimeFault("invalid_command", "String commands require shell=true; use an argv array otherwise")
            if not self.cfg.allow_shell_commands:
                raise RuntimeFault("shell_denied", "Shell commands are disabled")
            head = command.strip().split(maxsplit=1)[0] if command.strip() else ""
            display = command
        elif isinstance(command, list) and command and all(isinstance(x, str) for x in command):
            if shell and not self.cfg.allow_shell_commands:
                raise RuntimeFault("shell_denied", "Shell commands are disabled")
            head, display = command[0], " ".join(command)
        else:
            raise RuntimeFault("invalid_command", "Command must be a non-empty string or string array")
        # Windows drops trailing spaces and dots from a file name: "npx.cmd ." runs npx.cmd.
        exe = Path(head.strip('"')).name.rstrip(" .").lower()
        # Markers are looked for past the program's folder: a full path to
        # git under, say, D:\installs is still plain git.
        rest = command[1:] if isinstance(command, list) else command.strip().split(maxsplit=1)[1:]
        lowered = " ".join([exe, *rest]).lower()
        if exe in {"gh", "gh.exe"}:
            network = not any(marker in lowered for marker in self.GH_LOCAL_ONLY)
        else:
            network = exe in self.NETWORK_TOOLS and any(x in lowered for x in self.NETWORK_MARKERS)
        if network and self.cfg.network == "disabled":
            raise RuntimeFault("network_denied", "Recognized network command blocked by configuration")
        return {"command": display, "cwd": str(cwd), "shell": shell, "network_classified": network}


# Windows PowerShell 5.1 aliases curl and wget to Invoke-WebRequest,
# which takes none of their flags. Drop the aliases so the real
# curl.exe runs. pwsh 6+ has no such aliases.
# Same line as the command, so error line numbers stay as written.
POWERSHELL_PRELUDE = "Remove-Item Alias:curl, Alias:wget -Force -ErrorAction SilentlyContinue; "
# Statements PowerShell accepts only at the very start of a script
# (after blank lines and comments); such commands run without the
# prelude. #requires lines stay visible to the start check.
_PS_LEADING = re.compile(r"\A(?:\s|#(?!requires)[^\n]*|<#.*?#>)*", re.S | re.I)
_PS_SCRIPT_START = re.compile(r"using\s|#requires|param\s*\(|\[cmdletbinding", re.I)
# Only commands that name curl or wget need the prelude; every other
# command runs as written, so its errors show its own text and columns.
_PS_NEEDS_PRELUDE = re.compile(r"\b(?:curl|wget)\b", re.I)
# Windows PowerShell 5.1 has no && or ||. They become what PowerShell 7
# defines them as, left to right, each looking at $? of what ran last:
# a && b || c is a; if ($?) { b }; if (-not $?) { c }. A command the
# scanner is unsure of runs as written, so it fails as before.
# shortcut: in 5.1, $? after a native command with 2>&1 is false once it writes to stderr, even on success (PowerShell 7 fixed it); install PowerShell 7 where that matters.
# PowerShell reads these as quotes too; --% passes the rest of the line on as written.
_PS_UNSURE = re.compile("[\u2018\u2019\u201a\u201b\u201c\u201d\u201e]|--%")
# Skipped: escapes, block comments, here-strings, single-quoted strings, ${names}.
_PS_CODE = re.compile(r"""`.|<\#.*?\#>|@'.*?\n'@|@".*?\n"@|'(?:[^']|'')*'|\$\{[^}]*\}
    |(?P<comment>(?<!\S)\#[^\r\n]*)|(?P<op>&&|\|\|)|(?P<open>[$@]?\(|@?\{|\[)|(?P<close>[)}\]])
    |(?P<end>[;\r\n])|(?P<quote>")|(?P<odd>[#']|@["'])""", re.S | re.X)
_PS_STRING = re.compile(r'`.|""|(?P<open>\$\()|(?P<close>")', re.S)
_PS_CLOSER = {"(": ")", "$(": ")", "@(": ")", "{": "}", "@{": "}", "[": "]", '"': '"'}


def _powershell_chains(command):
    """command with && and || rewritten for Windows PowerShell 5.1, or as written when unsure."""
    if not ("&&" in command or "||" in command) or _PS_UNSURE.search(command):
        return command
    edits, stack, at = [], [["", 0, []]], 0  # each level: opener, chain start, operator positions
    while True:
        level = stack[-1]
        m = (_PS_STRING if level[0] == '"' else _PS_CODE).search(command, at)
        if not m:
            break
        kind, at = m.lastgroup, m.end()
        if kind == "op" and level[0] in ("", "$(", "@(", "{"):
            level[2].append(m.start())
        elif kind in ("open", "quote"):
            stack.append([m.group(), at, []])
        elif kind in ("end", "comment", "close"):
            if not _chain_end(command, level, m.start(), edits):
                return command
            if kind != "close":
                level[1:] = [at, []]
            elif _PS_CLOSER.get(level[0]) == m.group():
                stack.pop()
            else:
                return command
        elif kind:  # an operator in ( ), [ ] or @{ }, or anything odd
            return command
    if len(stack) > 1 or not _chain_end(command, stack[0], len(command), edits):
        return command
    out, last = [], 0
    for pos, size, text in sorted(edits):
        out += [command[last:pos], text]
        last = pos + size
    return "".join(out) + command[last:]


def _chain_end(command, level, end, edits):
    """Queue the rewrite of level's chain, which ends at end; False when unsure."""
    _, start, ops = level
    if not ops:
        return True
    parts = [command[a:b].strip() for a, b in zip([start] + [p + 2 for p in ops], ops + [end])]
    # PowerShell 7 assigns the whole chain, also one after a line ending in =; a line ending in | goes on.
    if (not all(parts) or any(p.endswith("|") for p in parts) or re.match(r"[$\[].*=", parts[0], re.S)
            or command[:start].rstrip().endswith("=")):
        return False
    for k, p in enumerate(ops):
        edits.append((p, 2, ("}" if k else "") + ("; if ($?) {" if command[p] == "&" else "; if (-not $?) {")))
    edits.append((end, 0, " }"))
    return True


def _powershell_script(command):
    command = _powershell_chains(command)
    if not _PS_NEEDS_PRELUDE.search(command):
        return command
    body = command[_PS_LEADING.match(command).end():]
    if _PS_SCRIPT_START.match(body):
        return command
    return POWERSHELL_PRELUDE + command

@functools.lru_cache(maxsize=None)
def find_pwsh():
    """Path to PowerShell 7+ (pwsh.exe), or None when it is not installed.

    Checks the PATH entries (never the current folder), then the MSI
    and Store/winget install locations: a host started before pwsh was
    installed still has its old PATH. Cached; restart the server to
    pick up a new install.
    """
    found = find_program("pwsh")
    if found:
        return found
    if os.name != "nt":
        return None
    candidates = [Path(base) / "PowerShell" / "7" / "pwsh.exe"
                  for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")) if base]
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WindowsApps" / "pwsh.exe")
    return next((str(c) for c in candidates if c.is_file()), None)


@functools.lru_cache(maxsize=None)
def find_rg():
    """Path to ripgrep (rg.exe), or None when there is none.

    Checks the PATH entries (never the current folder), then on Windows
    the copy AWS Quick ships with its desktop app. Cached; restart the
    server to pick up a new install.
    """
    found = find_program("rg")
    if found or os.name != "nt" or not os.environ.get("LOCALAPPDATA"):
        return found
    bundled = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "quickwork" / "resources" / "bin" / "rg.exe"
    return str(bundled) if bundled.is_file() else None


@functools.lru_cache(maxsize=None)
def find_program(name):
    """Absolute path to program name from the PATH entries only, or None.

    Never the current folder: for a bare name, Windows CreateProcess
    (and shutil.which) look there before PATH, so a planted git.exe
    would run. Empty, "." and relative entries are skipped too. On
    Windows only name.exe counts, like a bare name in CreateProcess:
    Python runs a .cmd/.bat through cmd.exe, which treats & and | in
    the arguments as commands. Cached; restart the server to pick up a
    new install.
    """
    file_name = name + ".exe" if os.name == "nt" else name
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(folder):
            continue
        candidate = os.path.join(folder, file_name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


# cmd.exe runs a .cmd/.bat shim and reads these in its arguments as its own syntax.
CMD_SPECIAL = re.compile(r'[&|<>^%"\r\n]')


def is_cmd_script(name):
    """Whether Windows runs name through cmd.exe: a .cmd or .bat, in any case, past the trailing spaces and dots it
    drops from a file name."""
    return os.name == "nt" and name.rstrip(" .").lower().endswith((".cmd", ".bat"))


def cmd_script(name):
    """A .cmd or .bat shim for name on PATH (npx is npx.cmd on Windows; a name with one of those extensions is
    looked for as it is), or None."""
    if os.name != "nt":
        return None
    exts = ("",) if is_cmd_script(name) else (".cmd", ".bat")
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(folder):
            continue
        for ext in exts:
            candidate = os.path.join(folder, name + ext)
            if os.path.isfile(candidate):
                return candidate
    return None


def cmd_problem(script, args):
    """Why cmd.exe, which runs the .cmd/.bat script, would misread it with these args, or None: it reads CMD_SPECIAL
    in its path and arguments as its own syntax (a folder named R&D would run D as a command)."""
    if CMD_SPECIAL.search(script):
        return f"{script} runs through cmd.exe, which reads & | < > ^ % and quotes in its path as commands"
    bad = next((item for item in args if CMD_SPECIAL.search(item)), None)
    if bad is not None:
        return (f"{os.path.basename(script)} runs through cmd.exe, which reads & | < > ^ % and quotes in its "
                f"arguments as commands ({bad!r})")
    return None


def resolve_shell(name):
    """Turn default_shell "auto" into a concrete shell; other names pass through.

    auto picks pwsh when installed (it has && and ||, and no curl/wget
    aliases), else Windows PowerShell 5.1, or sh off Windows.
    """
    if str(name).lower() != "auto":
        return name
    if find_pwsh():
        return "pwsh"
    return "powershell" if os.name == "nt" else "sh"


def _shell_line(command, kind):
    """An argv array as one command line for shell kind: an item that is empty or holds whitespace or a quote quoted
    as one word, every other item as it is, so the shell still reads the operators, pipes and variables in them."""
    def word(item, argument):
        if item and not any(char.isspace() or char in "'\"`\u2018\u2019\u201a\u201b\u201c\u201d\u201e" for char in item):
            return item
        if kind in ("pwsh", "powershell"):
            if kind == "powershell" and os.name == "nt" and argument:
                # Windows PowerShell 5.1 hands a program its arguments with their quotes unescaped, wraps one with a
                # space in quotes, and drops an empty one: escape them as the C runtime reads them, as pwsh 7.3+ does.
                item = re.sub(r'(\\*)"', lambda found: found.group(1) * 2 + '\\"', item)
                if any(char.isspace() for char in item):
                    item = re.sub(r"(\\+)$", lambda found: found.group(1) * 2, item)
                item = item or '""'
            # Each of these ends a single-quoted string in PowerShell; doubled, it stands for itself.
            return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", item) + "'"
        if kind == "sh":
            return shlex.quote(item)
        if re.search('["\r\n]', item):
            # cmd reads every quote as its own, an escaped one too, so one in a word could leave the operators after
            # it quoted, and a line break ends its command.
            raise RuntimeFault("invalid_command", f"default_shell cmd can't pass an argument holding a double quote or "
                                                  f"a line break ({item!r}) as one word: pass the command as one string")
        # cmd passes quoted text on as it is, so the program's own parsing (the C runtime's) undoes this.
        return subprocess.list2cmdline([item])
    words = [word(item, index > 0) for index, item in enumerate(command)]
    if kind in ("pwsh", "powershell") and words[0] != command[0]:
        words[0] = "& " + words[0]  # a quoted program runs only through the call operator
    return " ".join(words)


def command_for_spawn(cfg, command, shell):
    if not shell:
        return command
    kind = resolve_shell(cfg.default_shell).lower()
    if isinstance(command, list):
        # An argv array sent through the shell for its operators (shell: true).
        command = _shell_line(command, kind)
    if kind == "powershell":
        executable = "powershell.exe" if os.name == "nt" else "pwsh"
        return [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _powershell_script(command)]
    if kind == "pwsh":
        return [find_pwsh() or "pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
    if kind == "cmd":
        # One string, as Python's own shell=True builds it: as a list, Popen would backslash-escape the quotes in
        # command, which cmd.exe doesn't read. /S takes off only the outer quotes.
        return f'"{os.environ.get("COMSPEC", "cmd.exe")}" /D /S /C "{command}"'
    if kind == "sh":
        return ["/bin/sh", "-c", command]
    raise RuntimeFault("invalid_shell", f"Unsupported default_shell: {cfg.default_shell}")

def spawn_environment(cfg, shell, overrides=None):
    """safe_environment, plus defaults that keep child output readable.

    PYTHONUTF8=1 (Python 3.7+ UTF-8 mode): piped Python children
    otherwise write in the ANSI code page (cp1252 on US English), which
    crashes on characters like 日本; output is decoded as UTF-8. UTF-8
    mode, unlike PYTHONIOENCODING, also makes a child's own subprocess
    pipes UTF-8, so the setting is safe to inherit. Python 2 and 3.6
    ignore it. NO_COLOR=1 for pwsh shell
    commands: pwsh colours its errors with ANSI codes, which reach the
    agent as noise. GIT_TERMINAL_PROMPT=0 and GCM_INTERACTIVE=never: a
    git credential prompt (stdin is empty) would otherwise wait until the
    timeout. Values from the config or the caller win; denied names are
    not added.
    """
    env = safe_environment(cfg, overrides)
    env.setdefault("PYTHONUTF8", "1")
    if shell and resolve_shell(cfg.default_shell).lower() == "pwsh":
        env.setdefault("NO_COLOR", "1")
    for key, value in NO_PROMPT.items():
        if not _env_denied(cfg, key):
            env.setdefault(key, value)
    return env

NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

def git_environment(cfg, read_only):
    """Variables the git tool adds so git never waits for input: no
    credential prompt, and GIT_EDITOR/GIT_SEQUENCE_EDITOR=true (a commit
    without -m then aborts with git's empty-message error). For
    read-only commands also GIT_OPTIONAL_LOCKS=0, so status does not
    take index.lock from under the user's IDE. Names the config already
    sets, and denied names, are left out."""
    base = safe_environment(cfg)
    extra = {**NO_PROMPT, "GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true"}
    if read_only:
        extra["GIT_OPTIONAL_LOCKS"] = "0"
    return {k: v for k, v in extra.items() if k not in base and not _env_denied(cfg, k)}

def _env_denied(cfg, key):
    return any(fnmatch.fnmatch(key.upper(), pattern.upper()) for pattern in cfg.deny_environment)

def _extra_environment(cfg):
    """The config's extra_environment as strings, minus the names deny_environment blocks."""
    return {str(k): str(v) for k, v in cfg.extra_environment.items() if not _env_denied(cfg, k)}

def child_environment(cfg, own=None):
    """A long-lived child's environment (MCP hub server, language server): LocalForge's own minus
    deny_environment, then extra_environment minus denied names, then own (the server's mapping) on top."""
    env = {k: v for k, v in os.environ.items() if not _env_denied(cfg, k)}
    env.update(_extra_environment(cfg))
    env.update(own or {})
    return env

def safe_environment(cfg, overrides=None):
    source, result = os.environ, {}
    def denied(key):
        return _env_denied(cfg, key)
    for key in cfg.inherit_environment:
        if key in source and not denied(key):
            result[key] = source[key]
    result.update(_extra_environment(cfg))
    for key, value in (overrides or {}).items():
        if denied(key):
            raise RuntimeFault("environment_denied", f"Environment variable denied: {key}")
        result[key] = str(value)
    return result

_SECRET = re.compile(r"(?i)(token|secret|password|api[_-]?key)(\s*[:=]\s*)([^\s,;]+)")

_CODE_REF = re.compile(r"^[A-Za-z_]\w*(\.\w+)+$")

def _looks_like_code(value):
    """True when a redaction candidate is code, not a credential.

    execute output often contains source listings (e.g. Get-Content of a
    config class). Redacting `Password = OverrideSecret(` or
    `secret = cfg.Secret` destroys the listing while hiding nothing.
    Skip call expressions, dotted code references, and common literals.
    Long blobs (tokens, base64 certs) still redact.
    """
    if "(" in value or ")" in value:
        return True
    if _CODE_REF.match(value):
        return True
    if value.strip("\"'").lower() in {"null", "true", "false", "none", ""}:
        return True
    return len(value.strip("\"'")) < 4

def redact(text):
    def _sub(m):
        if _looks_like_code(m.group(3)):
            return m.group(0)
        return m.group(1) + m.group(2) + "[REDACTED]"
    return _SECRET.sub(_sub, text)
