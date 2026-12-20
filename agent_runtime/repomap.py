"""Repo map: a ranked, token-budgeted outline of a repo's files and their definitions.

Like Aider's repo map. Files are ranked by how much other code refers to them
(PageRank over a file graph), then the best definitions are printed until the
token budget is used. Python is read with `ast`; other languages use cheap
line patterns. No language servers, stdlib only.

Known pattern gaps: C# properties, events and delegates; Java package-private and
C# no-modifier members (a statement can look the same); Rust and TS `const`.
"""
from __future__ import annotations

import ast
import heapq
import itertools
import math
import os
import re
import stat
import subprocess
import time
import warnings
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache, partial

SOURCE_EXTS = frozenset((
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".cs", ".go", ".rs", ".java", ".kt",
    ".ps1", ".psm1", ".gd", ".c", ".h", ".cpp", ".hpp", ".rb", ".php", ".swift"))
# Never mapped, whatever lists them (compared lowercased).
ALWAYS_SKIP = frozenset((
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache",
    "site-packages"))  # venvs keep their packages under site-packages, whatever the venv is called
# Also pruned by the walk (lowercased); a git list or a caller's list may still name them.
SKIP_DIRS = ALWAYS_SKIP | frozenset((
    "dist", "build", "target", "bin", "obj", ".next", ".idea", ".vs", ".godot"))
VENDOR_DIRS = frozenset(("vendor", "third_party", "bower_components"))
_MINIFIED_NAME = re.compile(r"\.(?:min|bundle|chunk)\.js$", re.I)
MINIFIED_BYTES = 10_000   # a file over this size whose average line is longer than
MINIFIED_LINE = 500       # this many characters is minified or generated
_MINIFIED = ((), Counter(), None)  # cache entry for such a file: read once, never mapped
MAX_DEFINERS = 5      # a name defined in more files than this is too generic to link on
MAX_SIG = 120         # longest signature line shown
NESTING_LIMIT = 8     # a member may sit at most this far (in columns) inside its container
READ_THREADS = 8      # files are read this many at a time
READ_CHUNK = 64       # files handed to the reader threads per round; the time budget is checked per file
FOCUS_WEIGHT = 10     # a focused file weighs this many times the whole repo in the teleport vector


# --- Python (ast) --------------------------------------------------------

def _py_stmts(body):
    """Statements of a body, looking inside if/try/with so guarded definitions count."""
    for node in body:
        if isinstance(node, ast.If):
            yield from _py_stmts(node.body)
            yield from _py_stmts(node.orelse)
        elif isinstance(node, (ast.Try, ast.TryStar)):
            for part in (node.body, node.orelse, node.finalbody, *(h.body for h in node.handlers)):
                yield from _py_stmts(part)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            yield from _py_stmts(node.body)
        else:
            yield node


def _clip(sig):
    return sig[:MAX_SIG - 1] + "…" if len(sig) > MAX_SIG else sig


def _py_signature(node, word):
    a = node.args
    positional = a.posonlyargs + a.args
    defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
    parts = []
    for i, (arg, default) in enumerate(zip(positional, defaults)):
        parts.append(arg.arg + ("=…" if default is not None else ""))
        if a.posonlyargs and i == len(a.posonlyargs) - 1:
            parts.append("/")
    if a.vararg:
        parts.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        parts.append("*")
    for arg, default in zip(a.kwonlyargs, a.kw_defaults):
        parts.append(arg.arg + ("=…" if default is not None else ""))
    if a.kwarg:
        parts.append("**" + a.kwarg.arg)
    ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return _clip(f"{word} {node.name}({', '.join(parts)}){ret}:")


def _py_class_signature(node):
    bases = [ast.unparse(b) for b in node.bases] + [f"{k.arg}={ast.unparse(k.value)}" if k.arg else "**" + ast.unparse(k.value)
                                                    for k in node.keywords]
    return _clip(f"class {node.name}({', '.join(bases)}):" if bases else f"class {node.name}:")


def _parse_py(text):
    try:
        # parsing runs on one thread only, so catch_warnings is safe here
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # Python 2, a stray BOM, a huge expression: the line patterns still find the defs
        defs, refs, _ = _parse_pattern("py", text)
        return defs, refs, "syntax error"
    defs = []

    def add(node, depth, parent):
        if isinstance(node, ast.ClassDef):
            idx = len(defs)
            defs.append((node.name, _py_class_signature(node), depth, parent, node.lineno))
            for sub in _py_stmts(node.body):
                add(sub, depth + 1, idx)
        elif isinstance(node, ast.FunctionDef):
            defs.append((node.name, _py_signature(node, "def"), depth, parent, node.lineno))
        elif isinstance(node, ast.AsyncFunctionDef):
            defs.append((node.name, _py_signature(node, "async def"), depth, parent, node.lineno))

    for node in _py_stmts(tree.body):
        add(node, 0, -1)
    refs = Counter()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            refs[n.id] += 1
        elif isinstance(n, ast.Attribute):
            refs[n.attr] += 1
        elif isinstance(n, ast.Import):
            for alias in n.names:
                for part in alias.name.split("."):
                    refs["module:" + part] += 1
        elif isinstance(n, ast.ImportFrom):
            for part in (n.module or "").split("."):
                if part:
                    refs["module:" + part] += 1
            for alias in n.names:
                if alias.name != "*":
                    refs[alias.name] += 1
                    refs["module:" + alias.name] += 1  # may be a submodule
    return tuple(defs), refs, None


# --- other languages (line patterns) -------------------------------------
# A rule is (pattern, container, needs): container=True means members nest under it;
# needs is None, "any" (must sit inside a container) or "iface" (inside an interface/trait).
# shortcut: patterns see one line at a time, so multi-line signatures and odd layouts
# are missed; upgrade to tree-sitter if that hurts on real repos.

_SP = r"[ \t]"
# generics nested up to 3 deep: Task<IEnumerable<User>>, <T extends Comparable<T>>
_GEN = r"<(?:[^<>\n]|<(?:[^<>\n]|<[^<>\n]*>)*>)*>"
_NOT_CALL = r"(?!(?:if|for|foreach|while|switch|catch|return|else|using|lock|fixed|do|try|new|delete|throw|await|yield|sizeof|case|goto|with|super)\b)"
_CTYPE = rf"(?:\([^()\n]*\)|[\w.]+(?:{_GEN})?)(?:\[\])*\??"  # a name, generic or tuple type
# a method name is never a modifier (`private static readonly (int, int) Table`)
_NOT_NAME = r"(?!(?:public|private|protected|internal|static|readonly|const|override|virtual|async|abstract|unsafe|partial|sealed|extern|required|volatile|ref|out|in|final|synchronized|native|default)\b)"
_ATTRS = r"(?:\[[^\]\n]*\][ \t]*)*"
_ANNOTATIONS = r"(?:@\w+(?:\([^)\n]*\))?[ \t]+)*"  # Java/Kotlin: @Override public ..., @GetMapping("/x") ...
_TS_PARAMS = r"\((?:[^()\n]|\([^()\n]*\))*\)"  # one level of nested parens: (cb: () => void)


def _ts_rules():
    n = r"(?P<name>[A-Za-z_$][\w$]*)"
    return [
        (rf"^{_SP}*(?:export{_SP}+)?(?:default{_SP}+)?(?:declare{_SP}+)?(?:abstract{_SP}+)?(?:class|interface|(?:const{_SP}+)?enum|namespace){_SP}+{n}", True, None),
        (rf"^{_SP}*(?:export{_SP}+)?(?:default{_SP}+)?(?:declare{_SP}+)?(?:async{_SP}+)?function\b{_SP}*\*?{_SP}*{n}", False, None),
        (rf"^(?:export{_SP}+)?(?:default{_SP}+)?(?:const|let|var){_SP}+{n}{_SP}*(?::[^=\n]+)?={_SP}*(?:async{_SP}*)?"
         rf"(?:\([^)\n]*\)|[A-Za-z_$][\w$]*){_SP}*(?::[^=\n]+)?=>", False, None),
        # a PascalCase const built by a call: React.memo(...), forwardRef(...), a store slice
        (rf"^(?:export{_SP}+)?(?:default{_SP}+)?const{_SP}+(?P<name>[A-Z][\w$]*){_SP}*(?::[^=\n]+)?={_SP}*(?!require\b|import\b)[\w.]+\(", False, None),
        (rf"^{_SP}*(?:export{_SP}+)?(?:declare{_SP}+)?type{_SP}+{n}{_SP}*(?:{_GEN}{_SP}*)?=", False, None),
        (rf"^{_SP}*(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set){_SP}+)*(?:\*{_SP}*)?{_NOT_CALL}{n}"
         rf"{_SP}*(?:{_GEN}{_SP}*)?{_TS_PARAMS}{_SP}*(?::{_SP}*[^={{;\n]+)?{_SP}*\{{{_SP}*$", False, "any"),
    ]


def _clike_rules(type_mods, type_kws, method_mods, extra=(), attrs=_ATTRS):
    n = r"(?P<name>[A-Za-z_]\w*)"
    return [
        (rf"^{_SP}*{attrs}(?:(?:{type_mods}){_SP}+)*(?:{type_kws}){_SP}+{n}", True, None),
        *extra,
        (rf"^{_SP}*{attrs}(?:(?:{method_mods}){_SP}+)+(?:{_GEN}{_SP}+)?(?:{_CTYPE}{_SP}+)?{_NOT_NAME}{n}{_SP}*(?:{_GEN}{_SP}*)?\(", False, "any"),
        (rf"^{_SP}*{attrs}{_NOT_CALL}{_CTYPE}{_SP}+{n}{_SP}*(?:{_GEN}{_SP}*)?\([^\n]*\){_SP}*;", False, "iface"),
    ]


def _cs_rules():
    return _clike_rules(
        "public|private|protected|internal|static|sealed|abstract|partial|readonly|unsafe|file|ref",
        r"class|interface|struct|enum|record(?:[ \t]+(?:class|struct))?",
        "public|private|protected|internal|static|virtual|override|abstract|async|sealed|extern|unsafe|partial|readonly|required")


def _java_rules():
    kotlin_fun = (rf"^{_SP}*{_ANNOTATIONS}(?:(?:public|private|protected|internal|open|override|abstract|final|suspend|inline|operator|infix|tailrec|external|actual|expect){_SP}+)*"
                  rf"fun{_SP}+(?:{_GEN}{_SP}+)?(?:[\w.<>?]+\.)?(?P<name>[A-Za-z_]\w*){_SP}*\(", False, None)
    return _clike_rules(
        "public|private|protected|internal|static|final|abstract|sealed|non-sealed|strictfp|open|data|enum|annotation|inner|value|fun|companion",
        r"class|interface|enum|record|object|@interface",
        "public|private|protected|static|final|abstract|synchronized|native|default|strictfp",
        extra=(kotlin_fun,), attrs=_ANNOTATIONS)


def _go_rules():
    return [
        (rf"^func{_SP}+(?:\([^)\n]*\){_SP}*)?(?P<name>[A-Za-z_]\w*)", False, None),
        (rf"^type{_SP}+(?P<name>[A-Za-z_]\w*)", False, None),
    ]


# Go type specs grouped in `type ( ... )`: members sit one level in and show as `type Name ...`
_GO_GROUP = re.compile(r"^type[ \t]*\(\n(.*?)^\)", re.M | re.S)
_GO_MEMBER = re.compile(r"^(?:\t| {1,4})(?P<name>[A-Za-z_]\w*)[ \t]+\S", re.M)


def _rust_rules():
    pub = rf"(?:pub(?:\([^)\n]*\))?{_SP}+)?"
    return [
        (rf"^{_SP}*{pub}(?:struct|enum|trait|union|mod){_SP}+(?P<name>[A-Za-z_]\w*)", True, None),
        (rf"^{_SP}*(?:unsafe{_SP}+)?impl\b(?:{_GEN})?{_SP}+(?:[^\n{{]*?{_SP}+for{_SP}+)?(?P<name>[A-Za-z_]\w*)", True, None),
        (rf"^{_SP}*{pub}(?:(?:const|async|unsafe|extern(?:{_SP}+\"[^\"\n]*\")?){_SP}+)*fn{_SP}+(?P<name>[A-Za-z_]\w*)", False, None),
        (rf"^{_SP}*{pub}type{_SP}+(?P<name>[A-Za-z_]\w*)", False, None),
        (rf"^{_SP}*macro_rules!{_SP}*(?P<name>[A-Za-z_]\w*)", False, None),
    ]


def _ps_rules():
    return [(rf"^{_SP}*(?:function|filter|workflow){_SP}+(?:(?:global|script|local|private):)?(?P<name>[\w\-.]+)", False, None)]


def _gd_rules():
    return [
        (rf"^class_name{_SP}+(?P<name>\w+)", False, None),
        (rf"^{_SP}*class{_SP}+(?P<name>\w+)", True, None),
        (rf"^{_SP}*(?:static{_SP}+)?func{_SP}+(?P<name>\w+)", False, None),
    ]


def _c_rules():
    typec = r"[\w:<>~,]+"
    sep = r"(?:[ \t]*[*&]+[ \t]*|[ \t]+)"
    func = rf"{_NOT_CALL}(?!(?:typedef|define|public|private|protected)\b){typec}(?:{sep}{typec})*?{sep}(?P<name>[A-Za-z_~][\w:~]*){_SP}*\("
    return [
        (rf"^{_SP}*(?:typedef{_SP}+)?(?:template{_SP}*<[^>\n]*>{_SP}*)?(?:class|struct|union|namespace|enum(?:{_SP}+(?:class|struct))?){_SP}+(?P<name>[A-Za-z_]\w*){_SP}*(?:[:{{]|final\b|$)", True, None),
        (rf"^{func}", False, None),
        (rf"^{_SP}+{func}", False, "any"),
    ]


def _rb_rules():
    return [
        (rf"^{_SP}*(?:class|module){_SP}+(?:[A-Z]\w*::)*(?P<name>[A-Z]\w*)", True, None),
        (rf"^{_SP}*def{_SP}+(?:self\.)?(?P<name>[A-Za-z_]\w*[?!=]?)", False, None),
    ]


def _php_rules():
    return [
        (rf"^{_SP}*(?:(?:abstract|final|readonly){_SP}+)*(?:class|interface|trait|enum){_SP}+(?P<name>\w+)", True, None),
        (rf"^{_SP}*(?:(?:public|private|protected|static|final|abstract){_SP}+)*function{_SP}+&?(?P<name>\w+)", False, None),
    ]


def _swift_rules():
    mods = r"public|private|fileprivate|internal|open|final|static|class|override|mutating|nonmutating|required|convenience|indirect|package"
    return [
        (rf"^{_SP}*(?:@\w+{_SP}+)*(?:(?:{mods}){_SP}+)*(?:class|struct|enum|protocol|extension|actor){_SP}+(?P<name>\w+)", True, None),
        (rf"^{_SP}*(?:@\w+(?:\([^)\n]*\))?{_SP}+)*(?:(?:{mods}){_SP}+)*func{_SP}+(?P<name>\w+)", False, None),
        (rf"^{_SP}*(?:(?:{mods}){_SP}+)*(?P<name>init){_SP}*[?!]?{_SP}*\(", False, None),
    ]


def _py_rules():
    return [
        (rf"^{_SP}*class{_SP}+(?P<name>[A-Za-z_]\w*)", True, None),
        (rf"^{_SP}*(?:async{_SP}+)?def{_SP}+(?P<name>[A-Za-z_]\w*)", True, None),
    ]


_RULESETS = {
    "py": (_py_rules, 0),
    "ts": (_ts_rules, 0), "cs": (_cs_rules, 0), "java": (_java_rules, 0), "go": (_go_rules, 0),
    "rs": (_rust_rules, 0), "ps": (_ps_rules, re.I), "gd": (_gd_rules, 0), "c": (_c_rules, 0),
    "rb": (_rb_rules, 0), "php": (_php_rules, 0), "swift": (_swift_rules, 0)}
_EXT_KIND = {
    ".ts": "ts", ".tsx": "ts", ".js": "ts", ".jsx": "ts", ".mjs": "ts", ".cjs": "ts", ".cs": "cs",
    ".java": "java", ".kt": "java", ".go": "go", ".rs": "rs", ".ps1": "ps", ".psm1": "ps", ".gd": "gd",
    ".c": "c", ".h": "c", ".cpp": "c", ".hpp": "c", ".rb": "rb", ".php": "php", ".swift": "swift"}
_TOKEN = re.compile(r"[A-Za-z_]\w{2,}")
_PS_TOKEN = re.compile(r"[A-Za-z_][\w-]{2,}")
_IFACE = re.compile(r"\b(?:interface|trait|protocol)\b")


@lru_cache(maxsize=None)
def _rules(kind):
    build, extra = _RULESETS[kind]
    return [(re.compile(p, re.M | extra), container, needs) for p, container, needs in build()]


def _indent(line):
    n = 0
    for ch in line:
        if ch == " ":
            n += 1
        elif ch == "\t":
            n += 4
        else:
            break
    return n


def _parse_pattern(kind, text):
    if "\r" in text:
        text = text.replace("\r", "")
    rules = _rules(kind)
    hits = {}
    for r, (rx, _, _) in enumerate(rules):
        for m in rx.finditer(text):
            hits.setdefault(m.start(), (r, m.group("name")))
    if kind == "go":
        for g in _GO_GROUP.finditer(text):
            for m in _GO_MEMBER.finditer(text, g.start(1), g.end(1)):
                hits.setdefault(m.start(), (-1, m.group("name")))
    defs, stack = [], []  # stack of (indent, index, is_interface) for open containers
    pos, lineno = 0, 1
    for start in sorted(hits):
        lineno += text.count("\n", pos, start)
        pos = start
        r, name = hits[start]
        _, container, needs = rules[r] if r >= 0 else (None, False, None)
        end = text.find("\n", start)
        line = text[start:end if end >= 0 else len(text)]
        indent = _indent(line)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1] if stack else None
        if needs and (parent is None or (needs == "iface" and not parent[2])):
            continue
        if parent and indent - parent[0] > NESTING_LIMIT:
            continue
        sig = _clip(line.strip() if r >= 0 else "type " + line.strip())
        idx = len(defs)
        defs.append((name, sig, len(stack), parent[1] if parent else -1, lineno))
        if container:
            stack.append((indent, idx, bool(_IFACE.search(sig))))
    refs = Counter((_PS_TOKEN if kind == "ps" else _TOKEN).findall(text))
    return tuple(defs), refs, None


def _parse(ext, text):
    """Returns (defs, refs, error). A def is (name, signature, depth, parent index or -1, line)."""
    if ext == ".py":
        return _parse_py(text)
    return _parse_pattern(_EXT_KIND[ext], text)


def is_minified(size, newlines):
    """Whether a file of size bytes (or characters) and that many line breaks is minified or generated."""
    return size > MINIFIED_BYTES and size > MINIFIED_LINE * (newlines + 1)


_MD_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MD_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+\S")
OUTLINE_EXTS = frozenset((".py", ".md", ".markdown", *_EXT_KIND))


def outline(ext, text):
    """Rows of a file's outline, one per def (or Markdown heading), as workspace map prints them
    (line, a bar, the signature indented by depth); None when the file has none or can't be parsed."""
    if ext in (".md", ".markdown"):
        lines = text.split("\n")
        first = 0
        if lines[0].rstrip("\r") == "---":  # YAML front matter, up to its closing --- or ...
            first = next((i + 1 for i, line in enumerate(lines[1:], 1) if line.rstrip("\r") in ("---", "...")), 0)
        rows, fence = [], None
        for number, line in enumerate(lines[first:], first + 1):
            line = line.rstrip("\r")
            m = _MD_FENCE.match(line)
            if fence:
                if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip(" \t"):
                    fence = None
            elif m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence = m.group(1)
            elif m := _MD_HEADING.match(line):
                rows.append(f"{number}│" + "    " * (len(m.group(1)) - 1) + line.strip()[:MAX_SIG])
        return rows or None
    if ext not in OUTLINE_EXTS:
        return None
    defs, _, error = _parse(ext, text)
    if error:
        return None
    return [f"{line}│" + "    " * depth + signature for _, signature, depth, _, line in defs] or None


# --- file list -----------------------------------------------------------

def _ext(name):
    return os.path.splitext(name)[1].lower()


def _git_files(root):
    try:
        p = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=root,
                           capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return sorted({n for n in p.stdout.decode("utf-8", "replace").split("\0") if n})


def _is_link(path):
    """A symlink or a Windows junction (os.walk skips only symlinks, so a junction loop never ends)."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or (
        getattr(st, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1))


def iter_files(root, on_entry=None, skip_repos=False):
    """Every file under root, relative (os.sep), pruning SKIP_DIRS and links to folders, and with skip_repos any
    folder below root that holds a .git entry (a nested repository). on_entry, when given, is
    called with no arguments once per folder and file visited, before it; a true return ends the walk there."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d.lower() not in SKIP_DIRS and not _is_link(os.path.join(dirpath, d))
                             and not (skip_repos and os.path.lexists(os.path.join(dirpath, d, ".git"))))
        if on_entry is not None and on_entry():
            return
        base = os.path.relpath(dirpath, root)
        for name in sorted(filenames):
            if on_entry is not None and on_entry():
                return
            yield name if base == "." else base + os.sep + name


def walk_files(root):
    """Every file under root, relative (os.sep), pruning SKIP_DIRS and links to folders."""
    return list(iter_files(root))


def _fetch(root, cache, max_file_bytes, rel):
    """Stat a file and read it unless the cache already has it. Runs in a reader thread."""
    full = os.path.join(root, rel)
    try:
        st = os.lstat(full)  # never follow a link out of the tree
        if not stat.S_ISREG(st.st_mode):
            return rel, "special", None, None, None
        if st.st_size > max_file_bytes:
            return rel, "big", None, None, None
        key = (os.path.normcase(full), st.st_mtime_ns, st.st_size)
        hit = cache.get(key) if cache is not None else None
        if hit is not None:
            return rel, "ok", key, hit, None
        with open(full, "rb") as fh:
            return rel, "ok", key, None, fh.read()
    except OSError:
        return rel, "skip", None, None, None


def _as_list(value):
    """A single str or PathLike is one entry, not a sequence of characters."""
    if value is None:
        return []
    return [value] if isinstance(value, (str, os.PathLike)) else list(value)


def _vendored(low, folders):
    return bool(_MINIFIED_NAME.search(low)) or any(f in VENDOR_DIRS for f in folders) or \
        "/wwwroot/lib/" in "/" + low


def _list_files(root, files, notes):
    """Relative `/` paths of the source files to map, sorted, and how many were vendored."""
    if files is not None:
        names, outside = [], 0
        for f in _as_list(files):
            try:
                rel = os.path.relpath(os.path.join(root, os.fspath(f)), root)
            except ValueError:
                rel = ".."
            if rel == ".." or rel.startswith(".." + os.sep):
                outside += 1
            else:
                names.append(rel)
        if outside:
            notes.append(f"ignored {outside} files outside the root")
    else:
        names = _git_files(root)
    return list_files(root, names)


def list_files(root, names=None):
    """The files a map of root would read, as sorted relative `/` paths, and how many were vendored.

    names: relative paths to choose from, such as a git listing; None walks root. Only source files
    are kept, outside ALWAYS_SKIP folders and not vendored.
    """
    if names is None:
        names = walk_files(root)
    seen, out, vendored = set(), [], 0
    for name in names:
        rel = name.replace("\\", "/")
        if _ext(rel) not in SOURCE_EXTS or rel in seen:
            continue
        seen.add(rel)
        low = rel.lower()
        folders = low.split("/")[:-1]
        if any(f in ALWAYS_SKIP for f in folders):
            continue
        if _vendored(low, folders):
            vendored += 1
            continue
        out.append(rel)
    return sorted(out), vendored


# --- ranking -------------------------------------------------------------

def _pagerank(edges, personal, damping=0.85, iterations=30, stop=None):
    """Returns (rank, cut): cut is True when `stop()` ended it early."""
    n = len(edges)
    total = sum(personal)
    p = [x / total for x in personal]
    out = [sum(e.values()) for e in edges]
    rank = p[:]
    for _ in range(iterations):
        if stop is not None and stop():
            return rank, True
        dangling = sum(rank[i] for i in range(n) if not out[i])
        new = [(1 - damping + damping * dangling) * p[i] for i in range(n)]
        for i, e in enumerate(edges):
            if out[i]:
                share = damping * rank[i] / out[i]
                for j, w in e.items():
                    new[j] += share * w
        delta = sum(abs(a - b) for a, b in zip(new, rank))
        rank = new
        if delta < 1e-6:
            break
    return rank, False


_CAMEL = re.compile(r"[a-z][A-Z]")


def _name_weight(name):
    """Long snake_case/CamelCase names say more than `count` or `run` (Aider does the same)."""
    if name.startswith("module:"):
        return 5.0
    w = 10.0 if len(name) >= 8 and ("_" in name.strip("_") or _CAMEL.search(name)) else 1.0
    return w * 0.1 if name.startswith("_") else w


def _edges(rows, defs_of, refs_of, stop):
    """Who defines what, and edge i -> j when i refers to names j defines.

    Returns (definers, edges, nref, damped, cut): nref counts the files referring to each
    linking name; cut is True when `stop()` ended the build early (checked every 1,000 files).
    """
    n = len(rows)
    definers = defaultdict(list)
    for i in range(n):
        for name in {d[0] for d in defs_of[i] if len(d[0]) >= 3}:
            definers[name].append(i)
        if rows[i].endswith(".py"):
            stem = os.path.splitext(os.path.basename(rows[i]))[0]
            if stem == "__init__":
                stem = os.path.basename(os.path.dirname(rows[i]))
            if stem:
                definers["module:" + stem].append(i)
    weight = {name: _name_weight(name) for name in definers}
    edges = [{} for _ in range(n)]
    damped = [_damped(r) for r in rows]
    nref = Counter()
    for i in range(n):
        if i % 1000 == 0 and stop():
            return definers, edges, nref, damped, True
        e = edges[i]
        for name, count in refs_of[i].items():
            ds = definers.get(name)
            if ds is None or len(ds) > MAX_DEFINERS:
                continue
            nref[name] += 1
            # sqrt: one file calling a name 500 times is not 500 votes
            w = math.sqrt(count) * weight[name] / len(ds)
            for j in ds:
                if j != i:
                    e[j] = e.get(j, 0.0) + (w * TEST_WEIGHT if damped[j] else w)
    return definers, edges, nref, damped, False


_TESTY = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?|__mocks__|cypress|testdata)/|(?:^|/)[^/]*\.(?:tests?|unittests|integrationtests)/"
    r"|(?:^|/)test_[^/]*$|[._]tests?\.[^/]+$|(?-i:Tests?)\.[^/.]+$|[._]spec\.[^/]+$"
    r"|(?:^|/)conftest\.py$|test(?:helper|util)[^/]*$", re.I)
_GENERATED = re.compile(
    r"\.designer\.cs$|\.g(?:\.i)?\.cs$|\.generated\.[^/]+$|(?:^|/)migrations/|_pb2(?:_grpc)?\.py$|\.pb\.go$|\.d\.ts$", re.I)
# entry points get ENTRY_WEIGHT of the teleport vector: main.go, Program.cs, app.py, index.ts at depth 0 or 1
_ENTRY = re.compile(r"(?:^|/)(?:main|program|startup|app|server|cli|__main__)\.[^/.]+$|^(?:[^/]+/)?index\.[^/.]+$", re.I)
TEST_WEIGHT = 0.2     # test and generated files get this share of the teleport vector and of edges into them
ENTRY_WEIGHT = 3.0


def _damped(rel):
    return bool(_TESTY.search(rel) or _GENERATED.search(rel))


def _fold(path):
    return os.path.normcase(path).replace("\\", "/")


def _focus_path_match(rel, entry):
    rel, entry = _fold(rel), _fold(entry)
    return rel == entry or rel.startswith(entry + "/") or rel.endswith("/" + entry)


def _norm_focus(root, entry):
    entry = entry.replace("\\", "/")
    if os.path.isabs(entry):
        try:
            entry = os.path.relpath(entry, root).replace(os.sep, "/")
        except ValueError:
            pass
    entry = entry.strip()
    while entry.startswith("./"):
        entry = entry[2:]
    return entry.rstrip("/")


def _render(rows, defs_of, score, top, count):
    """Returns (text, shown file indexes, number of defs printed)."""
    chosen = defaultdict(set)
    for _, i, k in top[:count]:
        chosen[i].add(k)
    out, printed = [], 0
    shown = sorted(chosen, key=lambda i: (-score[i], i))
    for i in shown:
        defs = defs_of[i]
        keep = set(chosen[i])
        for k in chosen[i]:  # a member brings its enclosing classes along
            p = defs[k][3]
            while p >= 0 and p not in keep:
                keep.add(p)
                p = defs[p][3]
        out.append(rows[i] + ":")
        last = -1
        for k in sorted(keep):
            if k != last + 1:
                out.append("⋮")
            out.append(f"{defs[k][4]}│" + "    " * defs[k][2] + defs[k][1])
            last = k
        printed += len(keep)
        if last < len(defs) - 1:
            out.append("⋮")
    return "\n".join(out), shown, printed


def _cost(text):
    """Budget cost: a non-ASCII character (│, ⋮, …) costs about two characters' worth of tokens."""
    return 2 * len(text) - len(text.encode("ascii", "ignore"))


def _top(rel):
    return rel.split("/", 1)[0] if "/" in rel else ""


def _round_robin(rels):
    """Top-level folders take turns, shallow files first in each, so a cut still reaches every module."""
    groups = defaultdict(list)
    for r in rels:
        groups[_top(r)].append(r)
    queues = [sorted(g, key=lambda r: (r.count("/"), r)) for _, g in sorted(groups.items())]
    return [r for turn in itertools.zip_longest(*queues) for r in turn if r is not None]


def build_map(root, *, files=None, budget_tokens=1000, focus=None, max_files=20000,
              max_file_bytes=1_000_000, time_budget_seconds=20, cache=None, clock=time.monotonic):
    """Outline `root`: its most depended-on files and their key definitions, in ~budget_tokens.

    Returns a dict: text, files [{path, score}] shown in rank order, files_scanned,
    files_total, files_parsed (not served from `cache`), symbols_total, truncated,
    notes, elapsed_ms. `cache` is an optional dict that keeps parsed files between calls.
    """
    t0 = clock()
    deadline = t0 + time_budget_seconds
    scan_deadline = t0 + 0.75 * time_budget_seconds  # leave a quarter for edges, ranking and render
    root = os.path.abspath(os.fspath(root))
    if not os.path.isdir(root):
        return {"text": "", "files": [], "files_scanned": 0, "files_total": 0, "files_parsed": 0, "symbols_total": 0,
                "truncated": False, "notes": ["not a folder: " + root], "elapsed_ms": int((clock() - t0) * 1000)}
    notes = []
    found, vendored = _list_files(root, files, notes)
    files_total = len(found)
    truncated = False

    # Focused paths are scanned first, so a time cut loses the least useful files.
    focus_entries = [_norm_focus(root, os.fspath(f)) for f in _as_list(focus) if os.fspath(f).strip()]
    focus_paths = {rel for rel in found if any(_focus_path_match(rel, e) for e in focus_entries)}
    order = sorted(focus_paths) + _round_robin([r for r in found if r not in focus_paths])
    if len(order) > max_files:
        order = order[:max_files]
        truncated = True
        notes.append(f"file cap: mapped {max_files} of {files_total} files")

    rows, defs_of, refs_of = [], [], []
    parsed_now, too_big, errors, time_cut, special, minified, done = 0, [], [], False, 0, 0, 0
    fetch = partial(_fetch, root, cache, max_file_bytes)
    # reads run ahead within each round of 64 files
    with ThreadPoolExecutor(READ_THREADS) as pool:
        for lo in range(0, len(order), READ_CHUNK):
            if time_cut:
                break
            for rel, status, key, hit, data in pool.map(fetch, order[lo:lo + READ_CHUNK]):
                if clock() > scan_deadline:
                    time_cut = True
                    break
                done += 1
                if status == "big":
                    too_big.append(rel)
                    continue
                if status == "special":
                    special += 1
                    continue
                if status == "skip":
                    continue
                if hit is None:
                    if is_minified(len(data), data.count(b"\n")):
                        hit = _MINIFIED
                    else:
                        hit = _parse(_ext(rel), data.decode("utf-8-sig", "replace"))
                    parsed_now += 1
                    # shortcut: stale versions of a changed file stay in the cache; the caller can clear it when it grows.
                    if cache is not None:
                        cache[key] = hit
                if hit is _MINIFIED:
                    minified += 1
                    continue
                if hit[2]:
                    errors.append(rel)
                rows.append(rel)
                defs_of.append(hit[0])
                refs_of.append(hit[1])
    n = len(rows)
    if time_cut:
        truncated = True
        notes.append(f"scanned {n} of {files_total} files in the time budget ({time_budget_seconds:g}s)")
    if truncated:
        missed = sorted({_top(r) for r in found} - {_top(r) for r in order[:done]})
        if missed:
            names = [m or "(root files)" for m in missed]
            notes.append("not scanned: " + ", ".join(names[:3]) + (f", +{len(names) - 3} more" if len(names) > 3 else ""))
    if too_big:
        notes.append(f"skipped {len(too_big)} files over the size limit ({max_file_bytes} bytes): " + ", ".join(too_big[:3]))
    if special:
        notes.append(f"skipped {special} links or special files")
    if vendored + minified:
        notes.append(f"{vendored + minified} vendored or minified files left out")
    if errors:
        notes.append(f"{len(errors)} Python files read by patterns (syntax error): " + ", ".join(errors[:3]) + (f", +{len(errors) - 3} more" if len(errors) > 3 else ""))

    definers_all, edges, nref, damped, rank_cut = _edges(rows, defs_of, refs_of, lambda: clock() > deadline)

    # focus: teleport mostly to the focused files and to files defining focused names
    personal = [TEST_WEIGHT if damped[i] else ENTRY_WEIGHT if _ENTRY.search(rows[i]) else 1.0 for i in range(n)]
    focused = set()
    for entry in focus_entries:
        hit_files = {i for i in range(n) if _focus_path_match(rows[i], entry)}
        hit_files.update(definers_all.get(entry, ()))
        if not hit_files and not any(_focus_path_match(r, entry) for r in found):
            notes.append(f"focus not found: {entry}")
        focused.update(hit_files)
    for i in focused:
        personal[i] = FOCUS_WEIGHT * max(n, 1)
    score, cut = _pagerank(edges, personal, stop=lambda: clock() > deadline) if n else ([], False)
    if rank_cut or cut:
        truncated = True
        notes.append("time budget: ranking was cut short")

    # symbols: best first. A file's k-th best symbol is worth score/(1+k), so one big file can't eat the budget.
    symbols_total = sum(len(d) for d in defs_of)
    limit = max(int(budget_tokens), 0) * 4
    ranked = []
    for i in range(n):
        defs = defs_of[i]
        if not defs:
            continue
        refs = refs_of[i]
        outside_refs = [nref[d[0]] - (1 if d[0] in refs else 0) for d in defs]
        for rank, k in enumerate(sorted(range(len(defs)), key=lambda k: (-outside_refs[k], k))):
            ranked.append((-score[i] / (1 + rank), i, k))
    # no line is shorter than 3 characters, so only limit/3 symbols can ever fit
    top = heapq.nsmallest(limit // 3 + 1, ranked) if len(ranked) > limit // 3 + 1 else sorted(ranked)
    with_defs = len({i for _, i, _ in ranked})
    unscanned = files_total - done
    reason = "time budget" if time_cut or rank_cut or cut else "file cap" if unscanned else "budget"

    def compose(count, footer):
        text, shown, printed = _render(rows, defs_of, score, top, count)
        files_left, symbols_left = with_defs - len(shown) + unscanned, symbols_total - printed
        if footer and (files_left or symbols_left):
            text += f"\n… +{files_left} files and {symbols_left} symbols not shown ({reason})"
        return text, shown

    # with the footer if anything at all fits next to it, else without
    for footer in (True, False):
        lo, hi = 0, len(top)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _cost(compose(mid, footer)[0]) <= limit:
                lo = mid
            else:
                hi = mid - 1
        if lo:
            break
    text, shown = compose(lo, footer) if lo else ("", [])
    if lo < len(ranked) or unscanned:
        truncated = True
    return {
        "text": text,
        "files": [{"path": rows[i], "score": round(score[i], 6)} for i in shown],
        "files_scanned": n + minified,
        "files_total": files_total,
        "files_parsed": parsed_now,
        "symbols_total": symbols_total,
        "truncated": truncated,
        "notes": notes,
        "elapsed_ms": int((clock() - t0) * 1000),
    }
