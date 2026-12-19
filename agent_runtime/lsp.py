"""Language-server (LSP) client: server specs, command resolution, positions and a stdio JSON-RPC client.

Part A of the lsp tool: transport and client only. The server manager, document sync and the
operations build on LspClient.
"""
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit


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
    query_timeout: float = 5
    idle_timeout: float = 600
    install_hint: str = ""
    opt_in: bool = False  # off unless the repo turns it on


def default_specs():
    return {
        "python": ServerSpec(
            language="python", argv=["basedpyright-langserver", "--stdio"], extensions=[".py", ".pyi"],
            root_markers=["pyproject.toml", "setup.cfg", "setup.py", "requirements.txt", ".git"],
            install_hint="pip install basedpyright"),
        "typescript": ServerSpec(
            language="typescript", argv=["typescript-language-server", "--stdio"],
            extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"],
            root_markers=["tsconfig.json", "jsconfig.json", "package.json", ".git"],
            ready_timeout=60, edit_wait=2, idle_timeout=300,
            install_hint="npm i -g typescript-language-server (and TypeScript 5.x in the project)"),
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
        found = shutil.which(spec.argv[0])
        if not found:
            hint = f"; install it: {spec.install_hint}" if spec.install_hint else ""
            return None, f"{spec.argv[0]} not found on PATH{hint}"
    args = list(spec.argv[1:])
    if os.name == "nt" and found.lower().endswith((".cmd", ".bat")):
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
    return None, "no tsserver.js found: install TypeScript 5.x in the project or set a tsserver path"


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
    return subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False).stdout


def check_dotnet_sdk(root, run=_default_run):
    """(the SDK version global.json selects, None) or (None, reason). run(argv) returns stdout."""
    pin = roll = None
    for folder in _up(root):
        gj = folder / "global.json"
        if gj.is_file():
            try:
                sdk = json.loads(gj.read_text(encoding="utf-8-sig")).get("sdk") or {}
            except (OSError, ValueError, AttributeError) as e:
                return None, f"cannot read {gj}: {e}"
            pin, roll = sdk.get("version"), sdk.get("rollForward")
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
    want, roll = _sdk_key(pin), roll or "latestPatch"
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


def uri_key(uri):
    """A file URI as a comparable path: servers answer with file:///d%3A/... for file:///D:/..."""
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return uri
    path = unquote(parts.path)
    if os.name == "nt":
        if re.match(r"/[A-Za-z]:", path):
            path = path[1:]
        if parts.netloc:
            path = f"//{parts.netloc}{path}"
    return os.path.normcase(os.path.normpath(path))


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
                length = None
    body = bytearray()
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            return None
        body += chunk
    return json.loads(body.decode("utf-8"))
