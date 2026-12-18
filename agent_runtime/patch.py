from __future__ import annotations
import bisect
from dataclasses import dataclass, field
import re
from .errors import RuntimeFault

MAX_DIFF_CHARS = 262144
MAX_FILES = 10

_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NO_NEWLINE = "\\ No newline at end of file"
# Lines git writes before a file's "---" header. They carry nothing a
# content patch needs and are skipped; a rename or copy is refused.
_GIT_HEADERS = ("diff --git ", "index ", "similarity index ", "dissimilarity index ",
                "new file mode ", "deleted file mode ", "old mode ", "new mode ",
                "rename from ", "rename to ", "copy from ", "copy to ")

# Typographic variants, each mapped to one ASCII character so offsets
# into the normalized text stay valid for the original.
_TYPOGRAPHY = str.maketrans({**dict.fromkeys("\u2018\u2019\u201a\u201b", "'"),
                             **dict.fromkeys("\u201c\u201d\u201e\u201f", '"'),
                             **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
                             **dict.fromkeys("\u00a0\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
                                             "\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " ")})


def typography(text):
    return text.translate(_TYPOGRAPHY)


# Looser line comparisons tried in order when a hunk matches nowhere
# exactly, as Codex's seek_sequence does; a pass that strips leading
# whitespace needs one consistent indent change (_indent_shift), compared
# on lines passed through its third item.
# shortcut: the typography pass's shift is in normalised characters, so added lines keep the patch's own
# indent characters (spaces for a file indented with U+00A0); keep the file's if that ever matters.
_PASSES = (("trailing_whitespace", str.rstrip, None),
           ("whitespace", str.strip, lambda line: line),
           ("typography", lambda line: typography(line).strip(), typography))


@dataclass
class Hunk:
    header: str
    old_start: int
    # As stated in the header: only 0 matters (an insert after
    # old_start); the real count comes from the body.
    old_len: int
    ops: list[str] = field(default_factory=list)  # ' ', '-', '+'
    texts: list[str] = field(default_factory=list)
    newlines: list[bool] = field(default_factory=list)  # trailing "\n" present per line


@dataclass
class FilePatch:
    old_path: str
    new_path: str
    hunks: list[Hunk]


def _strip_prefix(path):
    for prefix in ("a/", "b/"):
        if path.startswith(prefix):
            return path[2:]
    return path


def _check_rel(path):
    if not path or path == "/dev/null":
        return
    if "\x00" in path:
        raise RuntimeFault("invalid_arguments", "Patch path contains NUL")
    p = path.replace("\\", "/")
    if p.startswith("/") or (len(p) > 1 and p[1] == ":"):
        raise RuntimeFault("invalid_arguments", f"Patch path must be relative: {path}")
    if ".." in p.split("/"):
        raise RuntimeFault("invalid_arguments", f"Patch path escapes base: {path}")


def _refuse_move(old, new, verb="renames"):
    raise RuntimeFault("invalid_arguments",
                       f"Patch {verb} {old} to {new}; apply_patch does not rename or copy files. "
                       "Move or copy the file with filesystem move/copy first, then patch it under its new path.")


def _in_body(lines, i):
    """True when lines[i] continues a hunk body.

    A "--- " line ends the body only when a "+++ " line and then a hunk
    header follow (the next file's header): otherwise it is a removed
    line starting "-- " (and the "+++ " one an added line "++ ").
    """
    line = lines[i]
    if line == _NO_NEWLINE:
        return True
    if line[:1] not in (" ", "-", "+"):
        return False
    return not (line.startswith("--- ") and i + 2 < len(lines) and lines[i + 1].startswith("+++ ")
                and lines[i + 2].startswith("@@"))


def parse(text):
    if not isinstance(text, str) or not text.strip():
        raise RuntimeFault("invalid_arguments", "patch must be a non-empty unified diff string")
    if len(text) > MAX_DIFF_CHARS:
        raise RuntimeFault("invalid_arguments", f"patch exceeds {MAX_DIFF_CHARS} chars")
    lines = text.replace("\r\n", "\n").split("\n")
    files, moved_from = [], {}
    i, n = 0, len(lines)
    while i < n:
        if lines[i] == "" and i == n - 1:
            break
        if lines[i].startswith(_GIT_HEADERS):
            for kind, verb in (("rename", "renames"), ("copy", "copies")):
                if lines[i].startswith(f"{kind} from "):
                    moved_from[kind] = lines[i][len(kind) + 6:]
                elif lines[i].startswith(f"{kind} to "):
                    _refuse_move(moved_from.get(kind, "a file"), lines[i][len(kind) + 4:], verb)
            i += 1
            continue
        if lines[i].startswith(("Binary files ", "GIT binary patch")):
            raise RuntimeFault("binary_file", "Binary file patch is not supported")
        if not lines[i].startswith("--- "):
            raise RuntimeFault("invalid_arguments", f"Expected '--- ' header at diff line {i + 1}")
        old_raw = lines[i][4:].split("\t")[0].strip()
        i += 1
        if i >= n or not lines[i].startswith("+++ "):
            raise RuntimeFault("invalid_arguments", f"Expected '+++ ' header at diff line {i + 1}")
        new_raw = lines[i][4:].split("\t")[0].strip()
        i += 1
        old_path, new_path = _strip_prefix(old_raw), _strip_prefix(new_raw)
        _check_rel(old_path)
        _check_rel(new_path)
        # git's a/ and b/ naming two files is a rename; a plain
        # "diff -u x.orig x" patches the new name, as before.
        if old_raw.startswith("a/") and new_raw.startswith("b/") and old_path != new_path:
            _refuse_move(old_path, new_path)
        if old_path != "/dev/null" and new_path == "/dev/null":
            raise RuntimeFault("invalid_arguments",
                               f"Patch deletes {old_path}; use the delete action instead")
        hunks = []
        while i < n and lines[i].startswith("@@"):
            match = _HUNK.match(lines[i])
            if not match:
                raise RuntimeFault("invalid_arguments", f"Bad hunk header at diff line {i + 1}: {lines[i]}")
            header = lines[i]
            old_start = int(match.group(1))
            old_len = int(match.group(2)) if match.group(2) is not None else 1
            i += 1
            hunk = Hunk(header=header, old_start=old_start, old_len=old_len)
            # The header's counts are not checked: models often get them
            # wrong, and the body says how many lines there are.
            while i < n and _in_body(lines, i):
                if lines[i] == _NO_NEWLINE:
                    if not hunk.ops:
                        raise RuntimeFault("invalid_arguments",
                                           f"Stray no-newline marker at diff line {i + 1}")
                    hunk.newlines[-1] = False
                    i += 1
                    continue
                op, content = lines[i][0], lines[i][1:]
                hunk.ops.append(op)
                hunk.texts.append(content)
                hunk.newlines.append(True)
                i += 1
            hunks.append(hunk)
        if not hunks:
            raise RuntimeFault("invalid_arguments", f"No hunks for {new_raw}")
        files.append(FilePatch(old_path=old_path, new_path=new_path, hunks=hunks))
    if not files:
        raise RuntimeFault("invalid_arguments", "patch contains no files")
    if len(files) > MAX_FILES:
        raise RuntimeFault("invalid_arguments", f"patch touches {len(files)} files, max {MAX_FILES}")
    return files


def _split_lines(text):
    """Split on LF only, keeping each line's ending.

    str.splitlines also breaks on CR, form feed, and other separators,
    which would misnumber lines and rewrite their endings.
    """
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _body(line):
    body = line[:-1] if line.endswith("\n") else line
    return body[:-1] if body.endswith("\r") else body


def _view(lines, key=None):
    """The lines' bodies (passed through key, when given) as one string,
    each ended by "\\n", and where each line starts in it."""
    starts, offset = [], 0
    bodies = [_body(line) for line in lines]
    if key:
        bodies = [key(body) for body in bodies]
    for body in bodies:
        starts.append(offset)
        offset += len(body) + 1
    return "".join(body + "\n" for body in bodies), starts


def _matches(view, old, cursor, last):
    """Indexes in cursor..last where the lines old start, in order.

    str.find compares, so a long run of equal lines costs about the
    text it scans instead of lines times hunk size.
    """
    text, starts = view
    found = []
    if cursor > last:
        return found
    needle = "".join(line + "\n" for line in old)
    at = text.find(needle, starts[cursor])
    while at >= 0:
        index = bisect.bisect_left(starts, at)
        if index > last:
            break
        if starts[index] == at:
            found.append(index)
        at = text.find(needle, at + 1)
    return found


def _stated(hunk):
    # A hunk whose body only adds lines inserts after line N (as a
    # zero-length old range -N,0 states), so it starts at index N; any
    # other hunk starts at line N. The body decides, as in _place.
    pure_insert = all(op == "+" for op in hunk.ops)
    return hunk.old_start if pure_insert else max(hunk.old_start - 1, 0)


def _nearest(found, stated, hunk, rel):
    nearest = min(abs(at - stated) for at in found)
    found = [at for at in found if abs(at - stated) == nearest]
    if len(found) > 1:
        raise RuntimeFault("content_mismatch",
                           f"Patch hunk is ambiguous in {rel}: {hunk.header} matches equally well "
                           f"at lines {found[0] + 1} and {found[1] + 1}; add context lines to pick one")
    return found[0]


def _indent(text):
    return text[:len(text) - len(text.lstrip())]


def _indent_shift(old, found, norm):
    """("+", pad) when every non-blank file line is its patch line with pad
    more leading whitespace, ("-", pad) when pad less, else None; both sides passed through norm."""
    shift = None
    for want, line in zip(old, found):
        if not want.strip():
            continue
        have, theirs = _indent(norm(_body(line))), _indent(norm(want))
        if have.startswith(theirs):
            this = ("+", have[len(theirs):])
        elif theirs.startswith(have):
            this = ("-", theirs[len(have):])
        else:
            return None
        if shift not in (None, this):
            return None
        shift = this
    return shift


def _reindent(text, shift):
    sign, pad = shift
    if not pad or not text.strip():
        return text
    if sign == "+":
        return pad + text
    # shortcut: a line indented less than pad loses all its indent; fine for the usual whole-block shift.
    return text[len(pad):] if text.startswith(pad) else text.lstrip()


def _fallback(lines, hunk, old, cursor, stated, rel, views):
    """(index, pass name, indent shift or None) from the first of _PASSES
    that places the hunk, else None. views caches each pass's _view by name."""
    if not any(text.strip() for text in old):
        return None  # a blank-only hunk would match any blank lines
    last = len(lines) - len(old)
    for name, key, reindent in _PASSES:
        if name not in views:
            views[name] = _view(lines, key)
        found = _matches(views[name], [key(text) for text in old], cursor, last)
        shifts = {at: _indent_shift(old, lines[at:at + len(old)], reindent) if reindent else None for at in found}
        found = [at for at in found if not reindent or shifts[at]]
        if found:
            at = _nearest(found, stated, hunk, rel)
            return at, name, shifts[at]
    return None


def _place(lines, hunk, cursor, rel, views=None):
    """Where a hunk's old lines start, found by content: (index, pass
    name or None when exact, indent shift for added lines or None).

    Takes the line the header states when they match there, else the
    nearest index, at or after cursor (the end of the previous hunk),
    where the old lines match exactly; failing that, the same with each
    of _PASSES in turn. Two equally near matches are refused, naming
    both lines. views caches _view(lines) under None and each pass's
    view under its name, shared by a file's hunks.
    """
    views = {} if views is None else views
    old = [text for op, text in zip(hunk.ops, hunk.texts) if op != "+"]
    stated = _stated(hunk)
    if not old:
        if stated < cursor or stated > len(lines):
            raise RuntimeFault("content_mismatch",
                               f"Patch hunk out of order in {rel}: {hunk.header}")
        return stated, None, None
    last = len(lines) - len(old)
    if None not in views:
        views[None] = _view(lines)
    found = _matches(views[None], old, cursor, last)
    if found:
        return _nearest(found, stated, hunk, rel), None, None
    loose = _fallback(lines, hunk, old, cursor, stated, rel, views)
    if loose:
        return loose
    if stated < cursor:
        raise RuntimeFault("content_mismatch",
                           f"Patch hunk out of order in {rel}: {hunk.header} (its lines are not found "
                           "after the previous hunk)")
    at = stated
    for want in old:
        if at >= len(lines) or _body(lines[at]) != want:
            break
        at += 1
    found = _body(lines[at]) if at < len(lines) else "<end of file>"
    raise RuntimeFault("content_mismatch",
                       f"Patch hunk failed in {rel}: {hunk.header} (expected {old[at - stated]!r}, found {found!r})")


def _drop_bom(hunk):
    """Strip the byte order mark a git diff shows on line 1.

    The file is read without its BOM (it is written back), so the first
    old and new line of a hunk at line 1 compare without it.
    """
    if hunk.old_start > 1:
        return
    for side in (" -", " +"):
        first = next((k for k, op in enumerate(hunk.ops) if op in side), None)
        if first is not None and hunk.texts[first].startswith("\ufeff"):
            hunk.texts[first] = hunk.texts[first][1:]


def build_new(original, filepatch, rel, eol=None, bom=False, moved=None):
    # Untouched lines keep their exact bytes; added lines take the
    # file's dominant line ending (eol), LF when it has none. parse
    # LF-normalizes patch text, so lines compare without endings.
    # bom: the file had a byte order mark, removed from original.
    # moved: a list that gets {stated, placed} (header line numbers)
    # for each hunk placed away from the line its header states, or by
    # a looser pass (named in match).
    newline = eol or "\n"
    lines = _split_lines(original)
    out = []
    if bom:
        for hunk in filepatch.hunks:
            _drop_bom(hunk)

    def emit(line):
        # A line after one that lacks a newline (the old last line)
        # needs a break between them.
        if out and not out[-1].endswith("\n"):
            out[-1] += newline
        out.append(line)

    cursor = 0
    views = {}
    for hunk in filepatch.hunks:
        start, match, shift = _place(lines, hunk, cursor, rel, views)
        if moved is not None and (start != _stated(hunk) or match):
            moved.append({"stated": hunk.old_start, "placed": start + any(op != "+" for op in hunk.ops)})
            if match:
                moved[-1]["match"] = match
        for line in lines[cursor:start]:
            emit(line)
        cursor = start
        for op, text, nl in zip(hunk.ops, hunk.texts, hunk.newlines):
            if op in (" ", "-"):
                if op == " ":
                    emit(lines[cursor])
                cursor += 1
            else:
                emit((_reindent(text, shift) if shift else text) + (newline if nl else ""))
    for line in lines[cursor:]:
        emit(line)
    return "".join(out)
