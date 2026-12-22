from __future__ import annotations
import codecs
from collections import deque
import contextlib
import base64
import bisect
import difflib
import errno
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import fnmatch
import hashlib
import io
import itertools
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from . import checkpoints, documents, fit, repomap
from .checkpoints import CheckpointError, CheckpointStore, clear_read_only
from .errors import RuntimeFault
from .lsp_bridge import LspBridge
from .patch import build_new as build_patched
from .patch import parse as parse_diff
from .patch import typography as _typography
from .processes import CALL_SECONDS, MAX_WAIT_MS, harmless_exit, held
from .security import coerce_command, find_program, find_rg, git_environment, redact, safe_environment

# pypdf reads pages on demand, but a PDF this big is still too slow to page through.
MAX_PDF_BYTES = 200 * 1024 * 1024

def _fs_error(action, target, exc):
    if isinstance(exc, FileNotFoundError):
        raise RuntimeFault("path_not_found", f"Path not found: {target}") from exc
    if isinstance(exc, PermissionError):
        raise RuntimeFault("permission_denied", f"Permission denied: {target}") from exc
    if isinstance(exc, NotADirectoryError):
        raise RuntimeFault("not_directory", f"Not a directory: {target}") from exc
    if isinstance(exc, IsADirectoryError):
        raise RuntimeFault("not_file", f"Not a file: {target}") from exc
    if isinstance(exc, OSError):
        raise RuntimeFault("io_error", f"Filesystem error during {action}: {exc}") from exc
    raise

def _remove_read_only(func, path, exc):
    """Delete error hook (rmtree onexc/onerror): Windows refuses to delete
    read-only entries, such as Git object files. Clear the attribute and
    retry once. Links are never changed: not a symbolic link or junction,
    nor a file with other hard links (git clone --local links objects),
    which share the attribute; their error is raised. Other systems are
    unchanged."""
    exc = exc[1] if isinstance(exc, tuple) else exc
    if not (isinstance(exc, PermissionError) and clear_read_only(path)):
        raise exc
    try:
        func(path)
    except OSError:
        # Still there: leave it read-only, as it was.
        try:
            os.chmod(path, stat.S_IREAD)
        except OSError:
            pass
        raise

_RMTREE_HOOK = "onexc" if sys.version_info >= (3, 12) else "onerror"
# How long a cross-drive move retries putting a file's copy in place: antivirus or the search
# indexer can hold a file for a moment after it is written (npm retries the same way).
REPLACE_RETRY_SECONDS = 2
WRITE_RETRY_SECONDS = 1
# Most files a folder delete, move or copy backs up; past it the call has no checkpoint.
FOLDER_CHECKPOINT_FILES = 500
# Why an edit has no checkpoint, by its checkpoint_skipped, for the result's note.
SKIPPED_WHY = {
    "too_large": "the file is over checkpoint_max_file_bytes",
    "too_large_group": "the call's backups would total over checkpoint_max_bytes (half of it for a folder)",
    "too_many_files": f"the folder holds over {FOLDER_CHECKPOINT_FILES} files",
    "directory": "folders are not backed up",
    "link": "the folder is a link (symbolic link or junction)",
    "error": "the backup failed",
    "in_use": "another LocalForge process uses the checkpoint folder (set checkpoint_dir to give each its own)",
}


def _delete(path, recursive=True):
    """Delete a file, or a folder (recursive for a non-empty one), read-only entries too."""
    if path.is_dir() and recursive:
        shutil.rmtree(path, **{_RMTREE_HOOK: _remove_read_only})
        return
    remove = os.rmdir if path.is_dir() else os.unlink
    try:
        remove(path)
    except OSError as e:
        _remove_read_only(remove, path, e)


def _discard(path, error):
    """Delete the partial copy a failed move made; if that fails too, raise an error naming it."""
    try:
        if path.exists():
            _delete(path)
    except OSError as e:
        raise RuntimeFault("io_error", f"The move failed ({error}), and its partial copy at {path} could not be "
                                       f"removed ({e.strerror or e}): delete it by hand.") from error


def _replace_retrying(src, dest, seconds=None, pause=0.25):
    """os.replace, retried on PermissionError every pause seconds for seconds, default REPLACE_RETRY_SECONDS."""
    deadline = time.monotonic() + (REPLACE_RETRY_SECONDS if seconds is None else seconds)
    while True:
        try:
            return os.replace(src, dest)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(pause)


def _refuse_link(path, work_dir):
    """Refuse a symlink or junction as the path to delete or move: resolving it would act on what it points to."""
    raw = os.path.abspath(os.path.join(work_dir, os.path.expandvars(os.path.expanduser(str(path)))))
    # Its own lstat, not repomap._is_link: an entry it can't read is not refused as a link, where that walk prunes it.
    try:
        st = os.lstat(raw)
    except OSError:
        return  # missing or unreadable: the action itself says so
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1):
        raise RuntimeFault("invalid_arguments", f"{raw} is a link (symlink or junction); delete or move the folder "
                                                "or file it points to by its real path, or remove the link with execute")


def _first_link(folder):
    """The first symlink or junction inside folder, else None: copying a folder follows them."""
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(root, name)
            if repomap._is_link(path):
                try:
                    os.lstat(path)
                except FileNotFoundError:
                    continue  # deleted since the listing, e.g. a build's temp file
                return path
    return None


def _lf(text: str):
    return text.replace("\r\n", "\n")


BOM = "\ufeff"


def _split_bom(text: str):
    """(text without a leading byte order mark, whether it had one).

    Reads hide the mark and edits write it back, as they keep line
    endings, so it never shows in returned text or breaks a match on
    line 1.
    """
    return (text[1:], True) if text.startswith(BOM) else (text, False)


# UTF-32 LE starts with the UTF-16 LE mark, so UTF-32 is checked first.
_WIDE_BOMS = ((codecs.BOM_UTF32_LE, "utf-32", "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32", "utf-32-be"),
              (codecs.BOM_UTF16_LE, "utf-16", "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16", "utf-16-be"))


def _codec_name(encoding: str):
    try:
        return codecs.lookup(encoding).name
    except LookupError:
        raise RuntimeFault("invalid_arguments", f"Unknown encoding: {encoding}") from None


def _wide_unit(encoding: str):
    """Bytes per code unit: 2 for UTF-16, 4 for UTF-32, else 1."""
    name = _codec_name(encoding)
    return 2 if name.startswith("utf-16") else 4 if name.startswith("utf-32") else 1


def _file_codec(encoding: str, head):
    """encoding, with plain utf-16/utf-32 swapped for the -le/-be codec
    the file's byte order mark names (none: -le). Decoding then keeps
    the mark as a character for _split_bom, so a read past it or a file
    without a mark decodes right, and an edit writes the mark back as it
    was instead of a fresh little-endian one. head is the file's first
    bytes, None for a new file; a new or empty file keeps the plain codec
    (it writes a mark)."""
    name = _codec_name(encoding)
    if not head or name not in ("utf-16", "utf-32"):
        return encoding
    big = codecs.BOM_UTF32_BE if name == "utf-32" else codecs.BOM_UTF16_BE
    return f"{name}-be" if head.startswith(big) else f"{name}-le"


def _is_wide(head: bytes):
    """Whether a file's first bytes look like UTF-16/32 text: a wide byte
    order mark, or a NUL byte, which any ASCII character (a newline, say)
    has in those encodings."""
    return any(head.startswith(mark) for mark, _, _ in _WIDE_BOMS) or b"\x00" in head


def _write_codecs(encoding: str, head: bytes):
    """(codec to read an existing file's old text with, codec to write the
    new text with) for write. The old text, read for its line endings,
    mark and diff, is decoded in the file's own encoding, so converting
    keeps them: a wide mark names it, a wide file without one takes the
    -le/-be form of a wide encoding (else UTF-8), and a file that is not
    wide is read with encoding, or UTF-8 when converting it to UTF-16/32.
    A wide file is written back in its byte order; one that is not wide
    with encoding as given, so plain utf-16/32 adds a mark."""
    if not _is_wide(head):
        return ("utf-8" if _wide_unit(encoding) > 1 else encoding), encoding
    for mark, _, codec in _WIDE_BOMS:
        if head.startswith(mark):
            return codec, _file_codec(encoding, head)
    own = _file_codec(encoding, head) if _wide_unit(encoding) > 1 else "utf-8"
    return own, _file_codec(encoding, head)


def _wide_hint(head: bytes):
    """': ... so pass encoding utf-16' when head starts with a UTF-16/32
    byte order mark, else ''."""
    for mark, codec, _ in _WIDE_BOMS:
        if head.startswith(mark):
            return f": it starts with a {codec.upper()} byte order mark, so pass encoding {codec}"
    return ""


# A read result's image, {data, mimeType}: the server sends it as an MCP image block in a
# tools/call reply, and leaves it out of batch and program results.
IMAGE_KEY = "_image"
# shortcut: one fixed cap, from Quick's device relay, which carried a 1.64 MB image and dropped
# a 1.95 MB one; make it a config key if a client without that relay needs bigger images.
IMAGE_MAX_BYTES = 1_500_000
# Encodes tried by _shrink_image: the image as is, then each 0.75 times the size of the last.
IMAGE_SHRINK_TRIES = 6


def _shrink_image(path, limit=IMAGE_MAX_BYTES):
    """A copy of the image at path (or in path, the image's bytes) that fits in limit bytes, as (data, mime,
    resized): the first frame, re-encoded (JPEG at quality 85, PNG when it
    has transparency) and scaled down until it fits. A str saying why not
    when Pillow (the images extra) is missing or can't do it."""
    try:
        from PIL import Image, ImageOps  # optional: the images extra
    except ImportError:
        return "Installing the images extra (Pillow) lets LocalForge shrink such files."
    try:
        with Image.open(io.BytesIO(path) if isinstance(path, bytes) else path) as image:
            # A phone photo's pixels may be stored sideways: the re-encode drops the EXIF tag that turns them.
            image = ImageOps.exif_transpose(image)
            if image.mode in ("I", "F") or image.mode.startswith("I;16"):
                # convert would clip high-bit-depth values to white, so scale them to 8 bits first.
                # Only a 16-bit PNG (I;16) gets here today; the I and F cases are defensive.
                image = image if image.mode == "F" else image.convert("I")
                low, high = image.getextrema()
                if image.mode == "I" and low >= 0 and high <= 65535:
                    scale, offset = 1 / 256, 0
                else:
                    scale = 255 / (high - low) if high > low else 0
                    offset = -low * scale
                image = image.point(lambda v: v * scale + offset).convert("L")
            alpha = image.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in image.info
            frame = image.convert("RGBA" if alpha else "RGB")
        width, height = frame.size
        for _ in range(IMAGE_SHRINK_TRIES):
            buffer = io.BytesIO()
            if alpha:
                frame.save(buffer, "PNG", optimize=True)
            else:
                frame.save(buffer, "JPEG", quality=85)
            data = buffer.getvalue()
            if len(data) <= limit:
                return data, "image/png" if alpha else "image/jpeg", {
                    "original": {"width": width, "height": height,
                                 "bytes": len(path) if isinstance(path, bytes) else os.path.getsize(path)},
                    "returned": {"width": frame.width, "height": frame.height, "bytes": len(data)}}
            frame = frame.resize((max(1, round(frame.width * 0.75)), max(1, round(frame.height * 0.75))),
                                 Image.LANCZOS)
    except Exception as e:  # Pillow raises many kinds for a bad file
        return f"LocalForge could not shrink it ({type(e).__name__}: {e})."
    return f"LocalForge could not shrink it under the limit in {IMAGE_SHRINK_TRIES} tries."


def _image_type(head: bytes):
    """The mime type of a PNG, JPEG, GIF or WebP file, from its first 12 bytes; None for any other file."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _refuse_binary(head: bytes, encoding: str, what: str):
    """Fail with binary_file when head holds a NUL byte, unless the
    encoding is UTF-16 or UTF-32, whose ASCII characters hold zero bytes.
    A UTF-16/32 byte order mark gets a hint naming that encoding."""
    if _wide_unit(encoding) == 1 and b"\x00" in head:
        raise RuntimeFault("binary_file", f"Binary file {what} is not supported{_wide_hint(head)}")


def _detect_eol(text: str):
    """Return the dominant line ending of decoded text; LF on a tie.

    None when the text has no line break, so it is written as sent.
    Runs on decoded text because in UTF-16 a CRLF is not b"\\r\\n".
    """
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    if not crlf and not lf:
        return None
    return "\r\n" if crlf > lf else "\n"


def _clip(data: str, cap: int):
    raw = data.encode("utf-8")
    if len(raw) <= cap:
        return data, False
    cut = raw[:cap].decode("utf-8", "replace")
    while len(cut.encode("utf-8")) > cap:
        cut = cut[:-1]
    return cut, True


def _rg_text(field):
    """Text of a ripgrep --json field.

    ripgrep sends {"text": ...} for UTF-8 data and {"bytes": <base64>}
    otherwise (e.g. a line in a cp1252 file), which used to come back
    empty. Decoded as UTF-8 with replacement, like the Python engine.
    """
    if not isinstance(field, dict):
        return None
    if "text" in field:
        return field["text"]
    if "bytes" in field:
        return base64.b64decode(field["bytes"]).decode("utf-8", "replace")
    return None


def _edit_diff(before: str, after: str, cap: int):
    """Unified diff of an edit in the LF view, capped at cap bytes.

    Lets the agent confirm an edit without reading the file again.
    Returns (diff, truncated); diff is None when cap is 0 or nothing
    changed.
    """
    if cap <= 0:
        return None, False
    lines = list(difflib.unified_diff(_lf(before).splitlines(keepends=True),
                                      _lf(after).splitlines(keepends=True), n=2))
    # Drop the ---/+++ header: the result already names the file.
    body = "".join(line if line.endswith("\n") else line + "\n" for line in lines[2:])
    if not body:
        return None, False
    return _clip(body, cap)


# A capped content search keeps up to max_results matches per file and
# this many times max_results in all, to spread the page across files.
SEARCH_SPREAD_FACTOR = 5
# Most characters of numbered lines multi_search range_text returns in all.
RANGE_TEXT_CHARS = 20_000


def _path_order(path):
    """Sort key of offset paging: path by path, part by part, the same for both engines."""
    return Path(path).parts


def _rg_lines(data):
    """A ripgrep event's lines as text: only its own final line break dropped (a block may end in an empty
    line), and each line's CR."""
    text = _rg_text(data["lines"]) or ""
    return "\n".join(line.rstrip("\r") for line in (text[:-1] if text.endswith("\n") else text).split("\n"))


def _cap_events(events, per_file):
    """Paths whose matches max_per_file cut. ripgrep ran with -m per_file + 1 (multiline: without -m, so
    every match is there): the matches past the cap only mark the cut, so they become context lines
    (the lines are still there for context_lines)."""
    if not per_file:
        return set()
    seen, cut = {}, set()
    for event in events:
        if event.get("type") == "match":
            path = _rg_text(event["data"]["path"])
            seen[path] = seen.get(path, 0) + 1
            if seen[path] > per_file:
                event["type"] = "context"
                cut.add(path)
    return cut


def _mtime(path):
    """Modification time for newest-first lists; a file gone since the walk sorts last."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0


def _file_lines(path, windows, budget=None):
    """{line number: text} for the lines inside windows, sorted (first, last) pairs (1-based), LF only like
    the search engines, without a UTF-8 byte order mark; keeps no other line and reads no further than the
    last window. Each line is kept cut by _cap_line; a window whose lines would take the kept ones past
    budget characters (each with its N<TAB> prefix and a newline) keeps none, its first line maps to None,
    and reading goes on for the windows after it. None when the file can't be read or is binary (a NUL in
    its first 8 KB, as the engines see it)."""
    lines, windows = {}, iter(windows)
    first, last = next(windows, (1, 0))
    left = budget  # the budget as the current window starts
    try:
        with open(path, "rb") as handle:
            head = handle.read(8192)
            if b"\0" in head:
                return None
            handle.seek(len(codecs.BOM_UTF8) if head.startswith(codecs.BOM_UTF8) else 0)
            for number, raw in enumerate(handle, 1):
                while number > last:
                    first, last = next(windows, (None, None))
                    if first is None:
                        return lines
                    left = budget
                if number < first or lines.get(first, "") is None:
                    continue  # before the window, or the window is already over the budget
                line = raw.rstrip(b"\n").decode("utf-8", "replace")
                lines[number] = line = _cap_line(line[:-1] if line.endswith("\r") else line)
                if budget is not None:
                    budget -= len(line) + len(str(number)) + 2  # the caller's "N<TAB>" prefix and newline
                    if budget < 0:
                        # Over the budget: drop the window, mark it bare, and read on for a smaller one after it.
                        for n in range(first, number + 1):
                            del lines[n]
                        lines[first], budget = None, left
    except OSError:
        return None
    return lines


def _page_words(count, files_only, newest):
    """What a search pages through and in which order, for its hints."""
    return ("file" if files_only or count else "match",
            "count order" if count else "newest-first order" if newest else "path order")


def _spread_page(matches, maximum, total, exact=True):
    """A search page of at most maximum of matches (grouped by file, in
    order). With more, they are taken round-robin by file, so every file
    gets a share; files keep their order and matches their line order.
    total counts every match found, a lower bound unless exact."""
    page = {"results": matches, "truncated": total > maximum}
    if len(matches) > maximum:
        files = {}
        for match in matches:
            files.setdefault(match["path"], []).append(match)
        files = list(files.values())
        taken, left, active = [0] * len(files), maximum, list(range(len(files)))
        while left:
            for i in active[:left]:
                taken[i] += 1
            left -= min(left, len(active))
            active = [i for i in active if taken[i] < len(files[i])]
        page["results"] = [m for kept, n in zip(files, taken) for m in kept[:n]]
        if len({m["path"] for m in page["results"]}) > 1:
            page["spread"] = True
    if page["truncated"]:
        page["total_matches" if exact else "total_matches_at_least"] = total
    return page


def _clip_ends(data: str, cap: int):
    """Clip data to cap UTF-8 bytes, keeping the head and the tail.

    Builds and test runs usually print the decisive lines last, so a
    head-only cut hides them. Tiny caps fall back to head-only.
    """
    raw = data.encode("utf-8")
    if len(raw) <= cap:
        return data, False
    if cap < 400:
        return _clip(data, cap)
    head, _ = _clip(data, cap // 4)
    head_len = len(head.encode("utf-8"))
    # 64 bytes is room for the cut marker below.
    tail = raw[len(raw) - (cap - head_len - 64):].decode("utf-8", "ignore")
    cut = len(raw) - head_len - len(tail.encode("utf-8"))
    return f"{head}\n...[{cut} bytes cut]...\n{tail}", True


def _clip_ends_json(data: str, cap: int):
    """data cut to about cap JSON characters as _clip_ends cuts it: a quarter head, the rest tail."""
    first = fit.head(data, cap // 4)
    last = max(first, fit.tail(data, cap - fit.chars(data[:first]) - 40))  # 40: the marker
    return f"{data[:first]}\n...[{len(data[first:last].encode('utf-8', 'replace'))} bytes cut]...\n{data[last:]}"

# **/ makes each one apply at any depth: ripgrep reads a glob with a
# slash as anchored to the search root, like a .gitignore line. The
# trailing slash means a folder, so ripgrep skips the whole folder
# instead of walking it, and a file named like one is kept.
DEFAULT_EXCLUDES = ["**/.git/", "**/.venv/", "**/__pycache__/", "**/node_modules/", "**/.hg/",
                    "**/target/", "**/dist/", "**/build/", "**/*.egg-info/"]

# Brace alternatives multiply; patterns come from the agent.
MAX_GLOB_EXPANSIONS = 64
_NEVER = re.compile(r"(?!)")


def _expand_braces(pattern):
    """Expand {a,b} alternatives into plain globs, at most MAX_GLOB_EXPANSIONS."""
    done, todo = [], [pattern]
    while todo:
        current = todo.pop()
        match = re.search(r"\{([^{}]*)\}", current)
        if not match:
            done.append(current)
        else:
            head, tail = current[:match.start()], current[match.end():]
            todo.extend(head + alt + tail for alt in match.group(1).split(","))
        if len(done) + len(todo) > MAX_GLOB_EXPANSIONS:
            raise RuntimeFault("invalid_arguments",
                               f"Glob {pattern!r} expands to more than {MAX_GLOB_EXPANSIONS} patterns")
    return done


def _glob_tokens(glob):
    """Split one brace-free glob into (kind, regex) tokens.

    kind is "star" (*), "dstar" (**), "sep" (anything that can match
    "/") or "lit" (anything matching one non-"/" character).
    """
    tokens, i = [], 0
    while i < len(glob):
        c = glob[i]
        if (glob.startswith("**", i) and (i == 0 or glob[i - 1] == "/")
                and (i + 2 == len(glob) or glob[i + 2] == "/")):
            last = i + 2 == len(glob)
            if tokens and tokens[-1] == ("dstar", "(?:.*/)?"):
                # **/** is **: a run of them would backtrack exponentially.
                tokens.pop()
            tokens.append(("dstar", ".*" if last else "(?:.*/)?"))
            i += 2 if last else 3
            continue
        if c == "*":
            # A run of stars inside a folder name is one star.
            while i + 1 < len(glob) and glob[i + 1] == "*":
                i += 1
            tokens.append(("star", "[^/]*"))
        elif c == "?":
            tokens.append(("lit", "[^/]"))
        elif c == "\\" and i + 1 < len(glob):
            i += 1
            tokens.append(("sep" if glob[i] == "/" else "lit", re.escape(glob[i])))
        elif c == "[" and (end := glob.find("]", i + (3 if glob[i + 1:i + 2] in ("!", "^") else 2))) == -1:
            # ripgrep refuses an unclosed class too.
            raise RuntimeFault("invalid_arguments", f"Invalid glob {glob!r}: unclosed character class; missing ']'")
        elif c == "[":
            # A ] right after [ or [! is part of the class.
            body = glob[i + 1:end]
            negate = body[0] in "!^"
            if negate:
                body = body[1:]
            # Rebuild with every character escaped, so Python reads none of
            # them as nesting, a set operation or an escape; only a bare "-"
            # between two characters makes a range. Like ripgrep, a range
            # followed by -X has its end replaced by X ([a-c-e] is a to e,
            # [a-c-b] is a to b); a reversed step stops the chain, so the
            # reversed range fails to compile ([b-a-c] is an error).
            items, j = [], 0
            while j < len(body):
                if j + 2 < len(body) and body[j + 1] == "-":
                    last = j + 2
                    while body[last] >= body[j] and last + 2 < len(body) and body[last + 1] == "-":
                        last += 2
                    items.append(re.escape(body[j]) + "-" + re.escape(body[last]))
                    j = last + 1
                else:
                    items.append(re.escape(body[j]))
                    j += 1
            cls = "[" + ("^" if negate else "") + "".join(items) + "]"
            try:
                re.compile(cls)
            except re.error:
                tokens.append(("lit", cls))  # reported when the whole glob compiles
            else:
                # Like ripgrep 16, a class never matches "/", even a range or negation that covers it.
                tokens.append(("lit", "(?:(?!/)" + cls + ")"))
            i = end
        else:
            tokens.append(("sep" if c == "/" else "lit", re.escape(c)))
        i += 1
    return tokens


def _glob_body(glob):
    """Translate one brace-free glob to a regex that cannot blow up.

    A star followed by fixed text and then another star in the same
    folder name, or a ** followed by fixed folders and then another **,
    only needs the earliest match of that text: the next star can absorb
    anything after it. Committing to it with an atomic group keeps the
    match time linear instead of exponential in the number of stars.
    """
    tokens = _glob_tokens(glob)
    out, k = [], 0
    while k < len(tokens):
        kind, rx = tokens[k]
        middle_dstar = kind == "dstar" and rx != ".*"
        if kind == "star" or middle_dstar:
            fixed = ("lit",) if kind == "star" else ("lit", "sep")
            j = k + 1
            while j < len(tokens) and tokens[j][0] in fixed:
                j += 1
            if j > k + 1 and j < len(tokens) and tokens[j][0] == kind:
                lead = "[^/]*?" if kind == "star" else "(?:.*?/)??"
                out.append("(?>" + lead + "".join(r for _, r in tokens[k + 1:j]) + ")")
                k = j
                continue
        out.append(rx)
        k += 1
    return "".join(out)


def _glob_regex(pattern, folders=True):
    """Compile a glob the way ripgrep -g reads it, for root-relative posix paths.

    Like a .gitignore line: a glob with no slash matches at any depth, a
    leading or inner slash anchors it to the search root, a trailing slash
    means a folder, ** spans any number of folders, {a,b} alternates, and
    matching is case-sensitive. Anchoring and the trailing slash are read
    from the whole pattern before braces expand, as ripgrep does. A
    folder-only pattern matches whatever lies inside a matching folder,
    and never matches when folders is false (includes match files).
    Returns None for a pattern ripgrep ignores: an empty one, a lone "/",
    or slashes alone as an exclude; other slashes-only includes match nothing.
    """
    core = pattern.rstrip("/")
    if not pattern:
        return None
    if not core.strip("/"):
        return None if folders or pattern == "/" else _NEVER
    anchored = "/" in core
    core = core.lstrip("/")
    suffix = ""
    if pattern.endswith("/"):
        if not folders:
            return _NEVER
        # Regex, not "/**": a**/ must not also match a's own files.
        suffix = "/.*"
    prefix = "" if anchored else "(?:.*/)?"
    parts = [prefix + _glob_body(glob) + suffix for glob in _expand_braces(core)]
    try:
        return re.compile("(?:" + "|".join(parts) + ")")
    except re.error as e:
        raise RuntimeFault("invalid_arguments", f"Invalid glob {pattern!r}: {e}") from e

MAX_BATCH_SEARCHES = 16
MAX_READ_LINES = 2000
# What a direct line-mode read keeps for its other keys and a note, besides its path.
READ_REPLY_KEYS = fit.PAGE_KEYS
# An outline read (a plain read of a file over read_outline_bytes): head lines and characters, with and without
# an outline, and the outline's own cap; all counted as JSON, so a reply stays under 12000 characters.
OUTLINE_HEAD_LINES, OUTLINE_HEAD_CHARS, OUTLINE_SHORT_HEAD_CHARS, OUTLINE_CHARS = 200, 6000, 3000, 6000
# Most characters an outline read streams to count a file's lines; past that the count is left out.
OUTLINE_COUNT_CHARS = 256 * 2**20
# A shown line that ends in one of the cut markers (_cap_line's or LINE_CUT) lost the rest of that line.
_LINE_CUT_END = re.compile(r"\.\.\.\[line cut(?:: \d+ chars)?\]$")
# Last lines a line-mode read past the end of the file shows.
PAST_END_LINES = 100
LINE_CUT = " ...[line cut]"
# Longest line read and search return; a minified line cannot use the whole budget.
MAX_LINE_CHARS = 2000
RG_TIMEOUT_SECONDS = 60
# Most of one new file a git diff with include_untracked shows.
UNTRACKED_DIFF_BYTES = 8000
# Most untracked files a git diff with include_untracked lists as skipped.
UNTRACKED_SKIPPED_SHOWN = 50
BATCH_SEARCH_WORKERS = 8
GIT_ROOT_TTL_SECONDS = 30
# workspace get/set_cwd: per git call, and how many dirty paths to list.
GIT_STATE_TIMEOUT_SECONDS = 5
GIT_STATE_MAX_DIRTY = 50
# workspace map: git ls-files, which takes ~2 s on a 40,000-file repo.
REPO_MAP_GIT_TIMEOUT_SECONDS = 10
PATH_LOCK_STRIPES = 4096
# Saved outputs kept in the spill folder; older ones are pruned.
# A cut reply saves each cut part as its own file (a batch of 16 cut entries: 16), so this keeps many replies' worth.
SPILL_KEEP = 500
# Every spill file starts with this; pruning touches nothing else.
SPILL_PREFIX = "lf-"
# ripgrep's stderr when a pattern does not compile (default engine, PCRE2, or over its size limit).
RG_REGEX_ERRORS = ("regex parse error", "error compiling pattern", "exceeds size limit")
# Most matches (or files) one search returns.
MAX_SEARCH_RESULTS = 5000

def _compile_failed(result):
    """True when ripgrep could not compile the pattern, so nothing ran. Exit 2 alone also means some files could not
    be read, and any output means the search ran."""
    return (result.returncode == 2 and not (result.stdout or "").strip()
            and any(mark in (result.stderr or "") for mark in RG_REGEX_ERRORS))


def _rg_stopped(result, events):
    """True when a --json run exited 2 without its closing summary: ripgrep gave up part way, not just on
    files it could not read."""
    return result.returncode == 2 and not any(event.get("type") == "summary" for event in events)
# difflib grows worse than quadratically on big repetitive files,
# so edits above this many characters (before + after) skip the diff.
EDIT_DIFF_MAX_INPUT = 128_000
# Failure output an edit check returns inline.
EDIT_CHECK_OUTPUT_BYTES = 4000
# Hint for an edit that finds old_text the wrong number of times.
HINT_LINES = 12
HINT_LINE_CHARS = 200
HINT_MATCH_LINES = 10
# A line found more often than this in the file (a lone brace, "end")
# says nothing about where old_text is, and costs a vote per copy.
HINT_COMMON_LINE = 100
# How the hint names each fallback tier of _find_spans.
FALLBACK_LABELS = {"typography": "ignoring typography",
                   "trailing_whitespace": "ignoring trailing whitespace"}



def _occurrences(text, needle, step=None):
    """(start, end) spans of needle in text; step=1 also finds overlapping ones."""
    if not needle:
        # Like str.count and str.replace: once at every position.
        return [(i, i) for i in range(len(text) + 1)]
    spans, at = [], text.find(needle)
    while at != -1:
        spans.append((at, at + len(needle)))
        at = text.find(needle, at + (step or len(needle)))
    return spans


def _trim_end(line):
    # Trailing whitespace, but not a CR: a stray CR is content.
    end = len(line)
    while end and line[end - 1].isspace() and line[end - 1] != "\r":
        end -= 1
    return line[:end]


def _line_occurrences(view, old):
    """Spans of runs of whole lines equal to old's lines, ignoring
    trailing whitespace and typographic variants."""
    def key(line):
        return _typography(_trim_end(line))

    trailing = old.endswith("\n")
    wanted = old.split("\n")
    if trailing:
        wanted.pop()
    wanted = [key(line) for line in wanted]
    parts = view.split("\n")
    if view.endswith("\n"):
        parts.pop()
    lines, pos = [], 0
    for part in parts:
        end = pos + len(part)
        lines.append((pos, end, key(part), end < len(view)))
        pos = end + 1
    spans = []
    for first in range(len(lines) - len(wanted) + 1):
        if all(lines[first + k][2] == want for k, want in enumerate(wanted)):
            last = lines[first + len(wanted) - 1]
            if trailing and not last[3]:
                continue
            spans.append((lines[first][0], last[1] + 1 if trailing else last[1]))
    return spans


def _find_spans(view, old, new, expected, exact_only=False):
    """Matches of old in the LF view, the tier that found them, and the
    fallback tiers tried.

    Exact matches win. Only when there are none, and the edit has no
    lone CR (one asks for exact bytes, as when old and new differ only
    in line endings), retry ignoring typographic variants, then per
    line ignoring trailing whitespace too, then (for one expected match)
    old copied with read's 'N<TAB>' line-number prefixes. A fallback
    tier counts only
    with exactly expected matches, none overlapping; otherwise the next
    one is tried. Returns (spans, tier, tried); tier None is a mismatch,
    spans then being the exact matches. tried lists (tier, spans) for
    each fallback tier that did not count. Tier "numbered_clash" refuses
    the one exact match of an old that also reads as line-numbered lines
    (see _numbered_clash); tried then holds that reading's spans.
    """
    exact = _occurrences(view, old)
    if expected is None or exact_only:
        # replace_all: exact matches only. A fallback match that is
        # wrong would be repeated at every match, unseen. With a count
        # too (exact_only), exactly that many.
        found = bool(exact) if expected is None else len(exact) == expected
        return exact, "exact" if found else None, []
    if exact or "\r" in old or "\r" in new or not old.strip():
        if len(exact) == expected == 1:
            clash = _numbered_clash(view, old, exact[0])
            if clash is not None:
                return exact, "numbered_clash", [("line_numbers", clash)]
        return exact, "exact" if len(exact) == expected else None, []
    tried = []
    for tier, find in (("typography", lambda: _occurrences(_typography(view), _typography(old), step=1)),
                       ("trailing_whitespace", lambda: _line_occurrences(view, old))):
        spans = find()
        if spans and _apart(spans) and len(spans) == expected:
            return spans, tier, tried
        tried.append((tier, spans))
    span = _numbered_span(view, old) if expected == 1 else None
    if span:
        return [span], "line_numbers", tried
    return [], None, tried


_LINE_NUMBER = re.compile(r"([0-9]{1,9})\t")
NUMBERED_HINT = (" old_text lines start with line numbers (N<TAB>) that do not match the file there;"
                 " leave the line-number prefixes out.")
NUMBERED_SHIFT_HINT = ("old_text lines start with line numbers (N<TAB>), but an earlier edit in this call"
                       " changed the line count from line {line} on, so they may point at other lines than"
                       " the ones read; put line-numbered edits first, ordered bottom to top, or drop the prefixes.")
NUMBERED_CHANGED_HINT = ("old_text lines start with line numbers (N<TAB>), but an earlier edit in this call"
                         " changed those lines, so they no longer match what was read; put line-numbered edits"
                         " first, or fold this change into the earlier edit.")
NUMBERED_CLASH_HINT = (" old_text also reads as lines copied with line-number prefixes (N<TAB>), so the edit"
                       " is unclear: leave the prefixes out to edit those lines, or include more context.")


def _split_numbered(text, consecutive=True):
    """(first number, lines without prefix, ends with a line break) when
    every line of text starts with an 'N<TAB>' prefix, as line-mode read
    prints them, numbered on from 1 or more if consecutive; else None."""
    trailing = text.endswith("\n")
    parts = text.split("\n")
    if trailing:
        parts.pop()
    numbers, lines = [], []
    for part in parts:
        m = _LINE_NUMBER.match(part)
        if not m:
            return None
        numbers.append(int(m.group(1)))
        lines.append(part[m.end():])
    if not numbers or consecutive and (numbers[0] < 1 or numbers != list(range(numbers[0], numbers[0] + len(numbers)))):
        return None
    return numbers[0], lines, trailing


def _numbered_span(view, old):
    """Span of old copied with line-number prefixes, when its lines are
    exactly the view's lines at those numbers; else None."""
    numbered = _split_numbered(old)
    if numbered is None:
        return None
    first, wanted, trailing = numbered
    lines = view.split("\n")
    real = len(lines) - 1 if view.endswith("\n") else len(lines)
    last = first + len(wanted) - 1
    if last > real or lines[first - 1:last] != wanted:
        return None
    start = sum(len(line) + 1 for line in lines[:first - 1])
    end = start + sum(len(line) + 1 for line in wanted) - 1
    if trailing:
        if end >= len(view):
            return None
        end += 1
    return start, end


def _numbered_clash(view, old, exact):
    """For old that also reads as line-numbered lines, whose one exact
    match starts inside a line or whose numbered lines match too: the
    numbered reading's spans ([] or one). None when the match is clear."""
    if _split_numbered(old) is None:
        return None
    numbered = _numbered_span(view, old)
    if numbered is None and (exact[0] == 0 or view[exact[0] - 1] == "\n"):
        return None
    return [numbered] if numbered else []


def _clash_miss(view, exact, numbered):
    """(found, hint) for a _numbered_clash: where each reading starts."""
    start = exact[0]
    inside = start > 0 and view[start - 1] != "\n"
    found = "1 exact" + (" inside a line" if inside else "")
    hint = f" The exact match starts {'inside' if inside else 'at'} line {view.count(chr(10), 0, start) + 1}"
    if numbered:
        found += ", 1 by line numbers"
        hint += f"; read by its line numbers, old_text is at line {view.count(chr(10), 0, numbered[0][0]) + 1}"
    return found, hint + "." + NUMBERED_CLASH_HINT


def _strip_numbers(new):
    """new without 'N<TAB>' prefixes when every line has one, as given
    when none has; None when only some lines have one."""
    numbered = _split_numbered(new, consecutive=False)
    if numbered is None:
        return None if any(_LINE_NUMBER.match(line) for line in new.split("\n")) else new
    _, lines, trailing = numbered
    return "\n".join(lines) + ("\n" if trailing else "")


def _apart(spans):
    return all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))


def _match_lines(view, starts):
    """' start on lines 1, 3.' for match offsets in view, capped."""
    lines = list(dict.fromkeys(view.count("\n", 0, at) + 1 for at in starts))
    more = ", ..." if len(lines) > HINT_MATCH_LINES else ""
    return f" start on lines {', '.join(map(str, lines[:HINT_MATCH_LINES]))}{more}."


def _fallback_miss(view, exact, tried):
    """(found, hint) for an edit whose fallback tiers matched, but not
    the expected number of times: each tier's count, and the lines its
    matches start on."""
    counts, hint = [f"{exact} exact"], ""
    for tier, spans in tried:
        label = FALLBACK_LABELS[tier]
        counts.append(f"{len(spans)} {label}" + ("" if _apart(spans) else " (overlapping)"))
        if spans:
            hint += f" Matches {label}" + _match_lines(view, (start for start, _ in spans[:HINT_MATCH_LINES * 2]))
    return ", ".join(counts), hint


def _replace_spans(text, spans, new):
    out, at = [], 0
    for start, end in spans:
        out += [text[at:start], new]
        at = end
    out.append(text[at:])
    return "".join(out)


def _source_spans(source, spans):
    """Map spans in the LF view of source back to source itself."""
    # View offset of the LF of each CRLF; a span boundary moves right by
    # the CRs removed before it, so a CRLF pair is never split.
    removed = [m.start() - n for n, m in enumerate(re.finditer("\r\n", source))]
    return [(start + bisect.bisect_left(removed, start), end + bisect.bisect_left(removed, end))
            for start, end in spans]


def _miss_hint(view, old, new, found, expected):
    """Hint for an edit whose old_text matched found times, not expected.

    Lets the agent retry without reading the file again. For a miss:
    new_text is already there (the edit may already be applied), or the
    lines closest to old_text, numbered like line-mode read. Lines vote
    for where old_text starts when they match ignoring whitespace; only
    lines with a letter or digit vote, and at least half of them must
    agree. Only the span from the first to the last matched line is
    shown, so padding old_text reveals nothing past it. For too many
    matches, the lines they start on. view is the LF view; returns ""
    when there is nothing useful to say.
    """
    if found > 1 and expected == 1:
        starts, at = [], view.find(old)
        while at != -1 and len(starts) <= HINT_MATCH_LINES:
            starts.append(view.count("\n", 0, at) + 1)
            at = view.find(old, at + len(old))
        more = ", ..." if len(starts) > HINT_MATCH_LINES else ""
        return f" Matches start on lines {', '.join(map(str, starts[:HINT_MATCH_LINES]))}{more}."
    if found:
        return ""
    stripped = new.strip()
    if len(stripped) >= 20 and _typography(stripped) in _typography(view):
        return " new_text is already in the file, so this edit may already be applied."

    def key(line):
        return re.sub(r"\s+", "", _typography(line))

    def votes_for(text):
        return any(c.isalnum() for c in text)

    lines = view.split("\n")
    positions = {}
    for number, line in enumerate(lines):
        if votes_for(k := key(line)):
            positions.setdefault(k, []).append(number)
    search = old.split("\n")
    votes, wanted = {}, 0
    for offset, line in enumerate(search):
        if not votes_for(k := key(line)) or len(positions.get(k, ())) > HINT_COMMON_LINE:
            continue
        wanted += 1
        for number in positions.get(k, ()):
            votes[number - offset] = votes.get(number - offset, 0) + 1
    if not votes:
        return ""
    start, count = max(votes.items(), key=lambda vote: (vote[1], -vote[0]))
    if count * 2 < wanted:
        return ""
    matched = [start + offset for offset, line in enumerate(search)
               if key(line) and 0 <= start + offset < len(lines) and key(lines[start + offset]) == key(line)]
    first = matched[0]
    shown = []
    for number in range(first, min(matched[-1] + 1, first + HINT_LINES)):
        line = lines[number]
        if len(line) > HINT_LINE_CHARS:
            line = line[:HINT_LINE_CHARS] + LINE_CUT
        shown.append(f"{number + 1}\t{line}")
    return "\nClosest lines in the file (N<TAB>line):\n" + "\n".join(shown)


# Entries of one folder read for path suggestions; folders can be huge.
SUGGEST_SCAN_LIMIT = 10_000
SUGGEST_MAX = 3


def _stem(name):
    return os.path.splitext(name)[0] or name


def _edit_distance(a, b):
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def _similar(names, requested):
    """Names in a folder that look like a missing one, best first.

    Ranked like CLI agents do: the same name ignoring case, then the
    same stem with another extension, then one name containing the
    other (3+ characters), then a typo in the stem (edit distance 1 for
    stems under 5 characters, 2 above, none under 3). A generator: a
    rank is sorted (by edit distance) only when the caller gets to it.
    """
    name = requested.lower()
    wanted = _stem(name)
    typos = 0 if len(wanted) < 3 else 1 if len(wanted) < 5 else 2
    ranked = {1: [], 2: [], 3: [], 4: []}
    for entry in names:
        if entry == requested:
            continue
        candidate = entry.lower()
        found = _stem(candidate)
        if candidate == name:
            rank = 1
        elif found == wanted:
            rank = 2
        elif min(len(found), len(wanted)) >= 3 and (name in candidate or candidate in name
                                                    or wanted in found or found in wanted):
            rank = 3
        elif typos and abs(len(found) - len(wanted)) <= typos and _edit_distance(found, wanted) <= typos:
            rank = 4
        else:
            continue
        ranked[rank].append(entry)
    for entries in ranked.values():
        if len(entries) > 1:
            entries.sort(key=lambda entry: (_edit_distance(entry.lower(), name), entry))
        yield from entries


def _did_you_mean(paths):
    return "\nDid you mean one of these?\n" + "\n".join(paths) if paths else ""


def _search_timed_out():
    return RuntimeFault("timeout", f"Search timed out after {RG_TIMEOUT_SECONDS} s. Narrow it: a smaller "
                        "path, a glob such as [\"*.py\"], or excludes for big folders.")


def _cap_line(text, length=None):
    """text cut to MAX_LINE_CHARS, marked with the line's full length."""
    length = len(text) if length is None else length
    if length <= MAX_LINE_CHARS:
        return text
    return f"{text[:MAX_LINE_CHARS]}...[line cut: {length} chars]"


def _cap_new_files(diff, cap=UNTRACKED_DIFF_BYTES):
    """Each new file's part of a git diff cut to cap bytes, on a line end."""
    out = []
    for part in re.split(r"(?m)^(?=diff --git )", diff):
        size = len(part.encode("utf-8"))
        if size <= cap or "\nnew file mode " not in part.split("\n@@", 1)[0]:
            out.append(part)
            continue
        kept, _ = _clip(part, cap)
        kept = kept[:kept.rfind("\n") + 1] or kept
        out.append(f"{kept}...[new file cut: showing {len(kept.encode('utf-8'))} of {size} bytes; "
                   "read the file for the rest]\n")
    return "".join(out)


def _json_chars(text):
    return len(json.dumps(text, ensure_ascii=False)) - 2


def _fit_json(lines, limit):
    """lines cut (last ones dropped, then the first one shortened) until they join to at most limit JSON characters."""
    while len(lines) > 1 and _json_chars("\n".join(lines)) > limit:
        lines.pop()
    cut = lines[0]
    while _json_chars(lines[0]) > limit:
        cut = cut[:len(cut) // 2]
        lines[0] = cut + LINE_CUT
    return lines


def _fit_outline(rows):
    """Outline rows joined, cut at OUTLINE_CHARS of JSON with a last line saying how many were left out."""
    used, shown = 0, 0
    for row in rows:
        used += _json_chars(row) + 2
        if used > OUTLINE_CHARS:
            break
        shown += 1
    if shown == len(rows):
        return "\n".join(rows)
    return "\n".join(rows[:shown] + [f"… +{len(rows) - shown} more: lsp symbols, search or a line range shows the rest"])


def _numbered(number, body, length, budget, as_json=False):
    # One "N<TAB>line" of a line-mode read, within the read budget too. A direct call's budget is JSON characters,
    # and a line cut to it says its whole length, as _cap_line's cut does.
    text = f"{number}\t" + _cap_line(body, length)
    if not as_json:
        if len(text) > budget:
            text = text[:max(0, budget - len(LINE_CUT))] + LINE_CUT
        return text
    if fit.chars(text) > budget:
        marker, start = f"...[line cut: {length} chars]", f"{number}\t{body}"
        text = start[:max(len(f"{number}\t"), fit.head(start, budget - len(marker)))] + marker
    return text


def _byte_page(data, codec, unit, budget, bom):
    """How many bytes at the start of data (a byte-mode page) decode to at most budget JSON characters: whole code
    units and characters, cut after a line end when one is in the second half; at least one unit."""
    def shown(count):
        decoder = codecs.getincrementaldecoder(codec)("replace")
        text = decoder.decode(data[:count])  # not final: a character cut in two stays out
        return (_split_bom(text)[0] if bom else text), count - len(decoder.getstate()[0])
    # A character takes at most 4 bytes and at least one JSON character.
    low, high = 0, min(len(data), 4 * budget + 4) // unit
    while low < high:
        middle = (low + high + 1) // 2
        if _json_chars(shown(middle * unit)[0]) <= budget:
            low = middle
        else:
            high = middle - 1
    count = shown(low * unit)[1]
    newline = "\n".encode(codec)[-unit:]  # without the mark a utf-16/32 codec puts first
    end = data.rfind(newline, 0, count)
    while end >= 0 and end % unit:
        end = data.rfind(newline, 0, end + len(newline) - 1)
    if end >= 0 and end + len(newline) >= count // 2:
        count = end + len(newline)
    return max(count, unit)

# git log options that may take their value as the next argument, so that value is never read as a count.
LOG_VALUE_OPTIONS = {"--grep", "--author", "--committer", "-S", "-G", "-O", "--since", "--until", "--after",
                     "--before", "--skip", "--min-parents", "--max-parents", "--encoding", "--format", "--pretty"}

def _log_sets_count(args):
    # A count option before "--" (paths after it can look like -5), not another option's value.
    previous = None
    for arg in args:
        if arg == "--":
            return False
        if previous not in LOG_VALUE_OPTIONS and re.fullmatch(r"-\d+|-n\d*|--max-count(=.*)?", arg):
            return True
        previous = arg
    return False

def _git_program():
    # From PATH only: a bare "git" would also run a git.exe in the cwd.
    git = find_program("git")
    if git is None:
        raise RuntimeFault("command_not_found", "Program not found: git. Check PATH.")
    return git

# Files LocalForge last read or wrote, as (st_mtime_ns, st_size) by path, newest last; an
# edit of one whose stat differs gets changed_since_read. Server-wide: calls name no chat.
SEEN_MAX = 10_000
CHANGED_NOTE = ("The file changed on disk since LocalForge last read or wrote it; "
                "re-read it before edits that depend on surrounding lines.")


class Capabilities:
    def __init__(self, cfg, paths, policy, processes, store=None):
        self.cfg, self.paths, self.policy, self.processes = cfg, paths, policy, processes
        self._cwd_lock = threading.Lock()
        self._seen, self._seen_lock = {}, threading.Lock()
        # images.dropped: set by Server.call while a batch or program call runs, whose result loses the image.
        self.images = threading.local()
        # calling.program: set by Server.call while a program's call runs (its reads never reach the model, so they
        # get no outline); calling.outlined: set when this thread's read returned an outline, for the call log.
        self.calling = threading.local()
        self._cwd = paths.workspace
        # Striped path locks: a fixed-size table (bounded memory
        # over long sessions) where each path maps to one stripe
        # by hash. The same path always maps to the same stripe,
        # so same-file mutations still serialize; paths that share
        # a stripe serialize as a tradeoff, which is rare at the
        # default concurrency.
        self._path_locks = [threading.Lock() for _ in range(PATH_LOCK_STRIPES)]
        self._git_lock = threading.Lock()
        self._git_root_cache = (None, None, 0.0)
        # workspace map: parsed files by (path, mtime, size), for every chat; one lock per mapped folder
        # (the dict guarded by _repomap_lock), so a parallel map of the same repo waits and reuses the parse.
        self._repomap_cache, self._repomap_lock, self._repomap_locks = {}, threading.Lock(), {}
        self.store = store
        self.checkpoints = None  # self.store is the todo/cwd state
        if cfg.checkpoints:
            try:
                self.checkpoints = CheckpointStore(cfg.checkpoint_dir or checkpoints.default_root(),
                                                   max_age_seconds=cfg.checkpoint_days * 86400,
                                                   max_bytes=cfg.checkpoint_max_bytes,
                                                   max_file_bytes=cfg.checkpoint_max_file_bytes)
            except (OSError, CheckpointError) as e:
                # An unusable folder must not stop the server.
                print(f"localforge: checkpoints off, the checkpoint folder is unusable: {e}", file=sys.stderr)
        # Language servers: one manager, made on first use (the lsp tool, an edit check).
        self.lsp = LspBridge(cfg, paths)
        # Oversized outputs are saved here so the reply can stay
        # small. The folder is added to the read roots so the agent
        # can read a saved output back with filesystem read or search.
        self.spill_dir = None
        try:
            if cfg.spill_dir:
                spill = paths._canonical(cfg.spill_dir)
            else:
                # One folder per config, so instances with different
                # policies never read or prune each other's output.
                key = os.path.normcase(str(Path(cfg.config_path or cfg.workspace_root).resolve()))
                digest = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:12]
                spill = Path(tempfile.gettempdir()) / "localforge-results" / digest
            spill.mkdir(parents=True, exist_ok=True)
            self.spill_dir = spill.resolve()
        except (OSError, RuntimeFault) as e:
            print(f"localforge: spill_dir unusable, large output will only be clipped: {e}", file=sys.stderr)
        if self.spill_dir is not None and self.spill_dir not in paths.read_roots:
            paths.read_roots.append(self.spill_dir)
        if self.store is not None:
            saved = self.store.load().get("cwd")
            if isinstance(saved, str) and saved:
                try:
                    self._cwd = self.paths.resolve(saved, access="read", must_exist=True)
                except RuntimeFault:
                    self._cwd = paths.workspace

    @property
    def cwd(self):
        with self._cwd_lock:
            return self._cwd

    def _room(self):
        """Characters the reply of the direct tools/call this thread runs may take (Server.call sets it), else None."""
        return getattr(self.calling, "room", None)

    def _left(self):
        """Seconds the direct tools/call this thread runs has left (Server.call sets its deadline), else None."""
        deadline = getattr(self.calling, "deadline", None)
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    def _call_cwd(self, cwd):
        """The folder a call's relative paths resolve against: its own cwd
        argument, else the runtime cwd (which every chat shares)."""
        if cwd is None:
            return self.cwd
        work = self.paths.resolve(cwd, cwd=self.cwd, access="read", must_exist=True)
        if not work.is_dir():
            raise RuntimeFault("not_directory", f"Not a directory: {work}")
        return work

    def _path_lock(self, target):
        return self._path_locks[hash(str(target)) % PATH_LOCK_STRIPES]

    @contextlib.contextmanager
    def _locked_paths(self, targets):
        """Serialize mutations on the same path; distinct paths stay parallel.

        Mirrors how CLI agents serialize edits to one file while editing
        several files at once. Stripes are acquired in a process-stable
        order (sorted by object identity) so concurrent mutations of
        overlapping path sets cannot deadlock.
        """
        locks = sorted({self._path_lock(t) for t in targets}, key=id)
        for lock in locks:
            lock.acquire()
        try:
            yield
        finally:
            for lock in reversed(locks):
                lock.release()

    def workspace(self, action, path=None, budget_tokens=None, focus=None):
        if action == "get":
            return self._workspace_info()
        if action == "set_cwd":
            resolved = self.paths.resolve(path, cwd=self.cwd, access="read", must_exist=True)
            if not resolved.is_dir():
                raise RuntimeFault("not_directory", f"Not a directory: {resolved}")
            with self._cwd_lock:
                self._cwd = resolved
            if self.store is not None:
                self.store.save_cwd(str(resolved))
            return self._workspace_info()
        if action == "map":
            return self._repo_map(path, budget_tokens, focus)
        raise RuntimeFault("invalid_action", "workspace action must be get, set_cwd or map")

    def _repo_map(self, path, budget_tokens, focus):
        t0 = time.monotonic()
        if not (focus is None or isinstance(focus, str) or
                (isinstance(focus, list) and all(isinstance(item, str) for item in focus))):
            raise RuntimeFault("invalid_arguments", "focus must be a string or a list of strings")
        if budget_tokens is not None and (isinstance(budget_tokens, bool) or not isinstance(budget_tokens, int)):
            raise RuntimeFault("invalid_arguments", "budget_tokens must be an integer")
        # Default the cwd, as git and search do; the cwd itself never moves.
        root = self.paths.resolve(path or ".", cwd=self.cwd, access="read", must_exist=True)
        if not root.is_dir():
            raise RuntimeFault("not_directory", f"Not a directory: {root}")
        budget = max(100, min(8000, int(1000 if budget_tokens is None else budget_tokens)))
        files, listing_notes = self._repo_map_files(root)
        if time.monotonic() - t0 >= self.cfg.repo_map_time_budget_seconds:
            listing_notes.append("listing the files used the time budget")
        limit = int(self.cfg.repo_map_cache_files)
        with self._repomap_lock:
            lock = self._repomap_locks.setdefault(os.path.normcase(str(root)), threading.Lock())
        with lock:
            # Stale versions of changed files stay in the cache, so it is emptied once past the cap.
            if len(self._repomap_cache) > limit:
                self._repomap_cache.clear()
            # The budget is for the whole call: listing the files and waiting for the lock count too.
            seconds = round(max(1, self.cfg.repo_map_time_budget_seconds - (time.monotonic() - t0)), 1)
            room, lowered, result = self._room(), False, {}
            for attempt in range(4):
                result = repomap.build_map(root, files=files, budget_tokens=budget, focus=focus,
                                           max_files=int(self.cfg.repo_map_max_files),
                                           max_file_bytes=int(self.cfg.repo_map_max_file_bytes),
                                           time_budget_seconds=seconds,
                                           cache=self._repomap_cache if limit else None)
                if room is None or budget <= 100 or attempt == 3:
                    break
                fits = room - fit.PAGE_KEYS
                if fit.size(result) <= fits:
                    break
                # A direct call: a smaller map (the files parsed above are cached), until the reply fits.
                budget, lowered = max(100, int(budget * fits / fit.size(result) * 0.9)), True
            if len(self._repomap_cache) > limit:  # one repo can be bigger than the cap
                self._repomap_cache.clear()
        result["root"] = str(root)
        result["notes"].extend(listing_notes)
        if lowered:
            result["notes"].append(f"One reply holds at most {room} characters, so budget_tokens was lowered to {budget}.")
        return result

    def _repo_map_files(self, root):
        """The source files under root to map, as / paths, and notes on what was left out.

        One git call lists them (tracked plus untracked, not ignored) with the hardened call workspace get
        uses. Untracked folders come back whole (--directory): links and nested repositories among them are
        skipped, the rest walked pruned (git itself would follow a junction loop in one until its timeout)
        until repo_map_max_files names in all or half the time budget from the start of this call, with a
        note when cut; git check-ignore then drops what the walk found that .gitignore hides, and names
        that are not UTF-8. Where the mode forbids git, or git fails, the folder is walked instead. Each
        folder goes through the read policy once, so a junction or link out of the read roots is dropped,
        and one inside them too (else a loop would list the same files again and again); each file is
        checked against denied_paths. Resolving every file would cost seconds on a big repo.
        """
        start = time.monotonic()
        names, cut = None, False
        listed = self._repo_map_git(root, "ls-files", "-z", "-c", "-o", "--directory", "--exclude-standard")
        if listed is not None and listed.returncode == 0:
            entries = [name for name in listed.stdout.decode("utf-8", "replace").split("\0") if name]
            names = [name for name in entries if not name.endswith("/")]
            walked, cap = [], int(self.cfg.repo_map_max_files)
            end = start + self.cfg.repo_map_time_budget_seconds / 2

            def over():  # iter_files calls it before each folder and file
                nonlocal cut
                cut = cut or len(names) + len(walked) >= cap or time.monotonic() >= end
                return cut
            for name in entries:
                folder = root / name
                if not name.endswith("/") or repomap._is_link(folder) or (folder / ".git").exists():
                    continue
                for part in repomap.iter_files(str(folder), on_entry=over, skip_repos=True):
                    rel = name + part.replace(os.sep, "/")
                    try:
                        rel.encode("utf-8")
                    except UnicodeEncodeError:
                        continue  # a lone surrogate from an NTFS name: check-ignore can't take it
                    walked.append(rel)
                if cut:
                    break
            if walked:
                # The walk doesn't know .gitignore: git drops what it ignores.
                ignored = self._repo_map_git(root, "check-ignore", "--stdin", "-z",
                                             data="\0".join(walked).encode("utf-8"))
                if ignored is None or ignored.returncode not in (0, 1):
                    names = None
                else:
                    drop = set(ignored.stdout.decode("utf-8", "replace").split("\0"))
                    names += [name for name in walked if name not in drop]
        notes = []
        if cut and names is not None:
            # The hook runs before folders too, so the cap or time can be hit with nothing left to drop.
            notes.append("untracked folders may be listed in part (file cap or time limit)")
        if names == []:
            # Only when git ignores the folder itself, not when it merely ignores the files in it.
            ignored = self._repo_map_git(root, "check-ignore", "-q", "--", str(root))
            if (ignored is not None and ignored.returncode == 0 and
                    any(os.path.splitext(name)[1].lower() in repomap.SOURCE_EXTS
                        for name in itertools.islice(repomap.iter_files(str(root)), int(self.cfg.repo_map_max_files)))):
                notes.append("this folder is ignored by git; nothing to map")
        # Only the files a map would read go on, so the rest cost nothing below.
        names, vendored = repomap.list_files(str(root), names)
        folders, kept, refused, linked = {}, [], 0, 0
        for name in names:
            parent, _, base = name.rpartition("/")
            if parent not in folders:
                try:
                    folders[parent] = self.paths.resolve(root / parent, access="read")
                except RuntimeFault:
                    folders[parent] = None
                else:
                    if os.path.normcase(str(folders[parent])) != os.path.normcase(str(root / parent)):
                        folders[parent] = False  # reached through a link inside the roots
            folder = folders[parent]
            if folder is False:
                linked += 1
            elif folder is None or any((folder / base).is_relative_to(denied) for denied in self.paths.denied):
                refused += 1
            else:
                kept.append(name)
        if vendored:
            notes.append(f"{vendored} vendored files left out")
        if refused:
            notes.append(f"left out {refused} files the read policy refuses")
        if linked:
            notes.append(f"left out {linked} files reached through links")
        return kept, notes

    def _repo_map_git(self, root, *args, data=None):
        """The hardened git call workspace get uses, run in root with data (bytes) on stdin; None where the mode
        forbids git or git can't run."""
        if not self._may_run_git(root):
            return None
        env = {**safe_environment(self.cfg), **git_environment(self.cfg, True)}
        feed = None if data is not None else subprocess.DEVNULL
        try:
            return subprocess.run([_git_program(), "-c", "core.fsmonitor=false", "-C", str(root), *args],
                                  capture_output=True, timeout=REPO_MAP_GIT_TIMEOUT_SECONDS, env=env,
                                  input=data, stdin=feed)
        except (OSError, subprocess.TimeoutExpired, RuntimeFault):
            return None

    def _workspace_info(self):
        # One read: a parallel set_cwd must not mix two folders.
        cwd = self.cwd
        info = {"workspace_root": str(self.paths.workspace), "cwd": str(cwd),
                "repository_root": self._git_root(cwd)}
        if self.cfg.load_project_instructions:
            instructions = self._project_instructions(info["repository_root"], cwd)
            if instructions:
                info["project_instructions"] = instructions
        if info["repository_root"] and self._may_run_git(cwd):
            info.update(self._git_state(cwd))
        return info

    def _may_run_git(self, cwd):
        # git status runs programs named in .git/config (core.fsmonitor),
        # which modes without process execution let the agent write.
        try:
            self.policy.authorize_command(["git", "status"], cwd, False)
        except RuntimeFault:
            return False
        return True

    def _git_state(self, cwd):
        """branch, dirty and recent_commits for the repo at cwd.

        Read-only git, no prompts or optional locks; a field whose git
        call fails or times out is left out.
        """
        env = {**safe_environment(self.cfg), **git_environment(self.cfg, True)}

        def git(*args):
            try:
                result = subprocess.run(
                    [_git_program(), "-c", "core.quotepath=false", "-c", "core.fsmonitor=false",
                     "-c", "log.showSignature=false", "-C", str(cwd), *args],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=GIT_STATE_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=env)
            except (OSError, subprocess.TimeoutExpired, RuntimeFault):
                return None
            return redact(result.stdout) if result.returncode == 0 else None

        state = {}
        branch = git("branch", "--show-current")
        if branch is not None and not branch.strip():
            sha = git("rev-parse", "--short", "HEAD")
            branch = f"(detached at {sha.strip()})" if sha and sha.strip() else None
        if branch:
            state["branch"] = branch.strip()
        status = git("status", "--porcelain")
        if status is not None:
            dirty = [line for line in status.splitlines() if line.strip()]
            state["dirty"] = dirty[:GIT_STATE_MAX_DIRTY]
            if len(dirty) > GIT_STATE_MAX_DIRTY:
                state["dirty_truncated"] = True
                state["dirty_count"] = len(dirty)
        log = git("log", "-5", "--format=%h %s")
        if log is not None:
            state["recent_commits"] = log.splitlines()
        return state

    def _project_instructions(self, repo_root, cwd):
        """Read agent rule files (AGENTS.md, CLAUDE.md) like CLI agents do.

        Looks in every folder from the Git root down to the cwd, so a
        subfolder's rules apply when working in it; with no Git root,
        from workspace_root down to the cwd (just the cwd when it is
        outside workspace_root). Outermost first. All files share one
        max_project_instruction_bytes budget; a file the policy denies
        or that cannot be read is skipped.
        """
        cwd = Path(cwd).resolve()
        top = Path(repo_root).resolve() if repo_root else Path(self.paths.workspace).resolve()
        try:
            parts = cwd.relative_to(top).parts
        except ValueError:
            top, parts = cwd, ()
        folders = [top]
        for part in parts:
            folders.append(folders[-1] / part)
        budget = int(self.cfg.max_project_instruction_bytes)
        found = []
        for folder in folders:
            for name in self.cfg.project_instruction_files:
                try:
                    target = self.paths.resolve(folder / name, access="read", must_exist=True)
                    if not target.is_file():
                        continue
                    if budget <= 0:
                        found.append({"path": str(target), "skipped": "budget"})
                        continue
                    with target.open("rb") as handle:
                        raw = handle.read(budget + 1)
                except (RuntimeFault, OSError):
                    continue
                cut = len(raw) > budget
                # On a cut read, final=False holds back only a partial
                # character at the end; bad bytes elsewhere become U+FFFD.
                text = codecs.getincrementaldecoder("utf-8")("replace").decode(raw[:budget], final=not cut)
                text, _ = _split_bom(text)
                content, extra = _clip(text, budget)
                cut = cut or extra
                budget -= len(content.encode("utf-8"))
                entry = {"path": str(target), "content": content}
                if cut:
                    entry["truncated"] = True
                found.append(entry)
        return found

    def _git_root(self, cwd):
        # rev-parse costs a process spawn; cache the answer per
        # directory for a short TTL so repeated workspace calls in
        # the same directory do not pay it every time.
        key = str(cwd)
        now = time.monotonic()
        with self._git_lock:
            cached_cwd, cached_root, checked_at = self._git_root_cache
            if cached_cwd == key and now - checked_at < GIT_ROOT_TTL_SECONDS:
                return cached_root
        root = None
        try:
            result = subprocess.run(
                [_git_program(), "-C", key, "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                stdin=subprocess.DEVNULL,
                env=safe_environment(self.cfg),
            )
            if result.returncode == 0:
                root = result.stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired, RuntimeFault):
            pass
        with self._git_lock:
            self._git_root_cache = (key, root, time.monotonic())
        return root

    def _guard_file_size(self, action, target):
        # replace_text and multi_edit read the whole file into
        # memory; refuse anything beyond the configured read cap
        # instead of an unbounded read.
        try:
            size = target.stat().st_size
        except OSError as e:
            _fs_error(action, target, e)
        if size > int(self.cfg.max_file_read_bytes):
            raise RuntimeFault("file_too_large",
                               f"{target} is {size} bytes; {action} is capped at "
                               f"max_file_read_bytes ({self.cfg.max_file_read_bytes}). "
                               "Raise the limit in the config for large files.")

    def _resolve_existing(self, path, access, retry=False, cwd=None):
        """Resolve a path that must exist; a miss suggests similar names.

        Returns (target, note). A relative path missing from the cwd
        that exists from the Git root (copied from git status after a
        set_cwd into a subfolder, say) is used from there when retry is
        set, for read-only actions, with a note saying so; otherwise
        the error names it. Either way it passes the same path policy.
        """
        cwd = cwd or self.cwd
        try:
            return self.paths.resolve(path, cwd=cwd, access=access, must_exist=True), None
        except RuntimeFault as e:
            if e.code != "path_not_found":
                raise
            found = self._from_git_root(path, access, cwd)
            if found is not None and retry:
                return found, f"{path} is not in the cwd ({cwd}); used {found}, relative to the Git root."
            if found is not None:
                e.message += (f"\nRelative to the Git root it is {found}; writes, deletes and moves are not "
                              "retried there, so check it is the file you mean before passing that path.")
            else:
                e.message += self._missing_hint(path, cwd)
            e.args = (e.message,)
            raise

    def _from_git_root(self, path, access, cwd):
        """path resolved from the Git root of cwd, when it is relative,
        the root is not cwd itself, and it exists there under the path
        policy; else None."""
        raw = Path(os.path.expandvars(os.path.expanduser(str(path or "."))))
        if raw.is_absolute() or raw.drive or raw.root:
            return None
        root = self._git_root(cwd)
        if not root or Path(root).resolve() == Path(cwd).resolve():
            return None
        try:
            return self.paths.resolve(str(path), cwd=Path(root), access=access, must_exist=True)
        except RuntimeFault:
            return None

    @staticmethod
    def _noted(result, note):
        if note:
            result["note"] = f"{result['note']} {note}" if result.get("note") else note
        return result

    def _remember(self, path, info=None):
        """Record a file's stat (info, else taken now) as what LocalForge last read or wrote."""
        try:
            info = info or os.stat(path)
        except OSError:
            return
        if not stat.S_ISREG(info.st_mode):
            return
        key = os.path.normcase(str(path))
        with self._seen_lock:
            self._seen.pop(key, None)
            self._seen[key] = (info.st_mtime_ns, info.st_size)
            while len(self._seen) > SEEN_MAX:
                del self._seen[next(iter(self._seen))]

    def _flag_changed(self, result, path):
        """Add changed_since_read and a note when path has a record its stat no longer matches."""
        with self._seen_lock:
            seen = self._seen.get(os.path.normcase(str(path)))
        try:
            info = os.stat(path) if seen is not None else None
        except OSError:
            info = None  # gone: nothing to compare
        if info is not None and (info.st_mtime_ns, info.st_size) != seen:
            result["changed_since_read"] = True
            self._noted(result, CHANGED_NOTE)

    def _checkpoint(self, out, path, action, group=None, note=True):
        """Back up path just before an edit changes it; out gets checkpoint (the entry id) or
        checkpoint_skipped and a note (without note, why: the reason alone). Returns the id to
        settle once the edit is done, or None."""
        if self.checkpoints is None:
            return None
        saved = self.checkpoints.save(path, group=group or self.checkpoints.begin(action), action=action)
        if "id" in saved:
            out["checkpoint"] = saved["id"]
            return saved["id"]
        out["checkpoint_skipped"] = saved["skipped"]
        why = self._skip_why(saved["skipped"], saved.get("error"))
        if note:
            self._skip_note(out, why)
        else:
            out["why"] = why
        return None

    @staticmethod
    def _skip_why(reason, error=None):
        return SKIPPED_WHY.get(reason, reason) + (f" ({error})" if error else "")

    def _skip_note(self, out, why):
        self._noted(out, f"No checkpoint: {why}; this edit can't be undone with filesystem undo.")

    @staticmethod
    def _partial_note(unsaved, saved, group=None):
        """The one note for a call that saved some files but not unsaved, (name, why) pairs: with its group, how
        to restore the rest; without one (a folder move's source rule), that an undo of the rest leaves them."""
        many, more = len(unsaved) > 1, f" +{len(unsaved) - 5} more" if len(unsaved) > 5 else ""
        head = f"{len(unsaved)} file{'s' if many else ''} not backed up ("
        if group is None:
            names = ", ".join(name for name, _ in unsaved[:5]) + more
            return f"{head}{names}); an undo of the rest leaves {'them' if many else 'it'} behind."
        names = "; ".join(f"{name}: {why}" for name, why in unsaved[:5]) + more
        return (f"{head}{names}); {'they' if many else 'it'} "
                f"can't be undone. The other {saved} {'were' if saved > 1 else 'was'} saved: filesystem restore "
                f"group={group} puts {'them' if saved > 1 else 'it'} back.")

    def _checkpoint_files(self, out, items, label, whys=None):
        """Back up several (path, action) files as one group: a move's two ends, a folder's
        files. out gets checkpoint_group once any file was saved (for a move, only when every
        file was), and checkpoint_skipped for the first file not saved; a note only when there
        is no group (the caller notes a partial one). whys, if given, gets each file's skip
        reason (None where saved). Returns each file's entry id (None where skipped), to settle.
        A move's ends come as (move_source, move_destination) pairs: a source with no backup
        gets no destination entry either (its undo would delete the only copy); a file the move
        replaces there is still saved, as a delete, so undo can bring it back."""
        if self.checkpoints is None:
            return []
        group, ids, whole, lost, replaced, skip = self.checkpoints.begin(label), [], True, False, None, None
        moving = any(action == "move_source" for _, action in items)
        whys = [] if whys is None else whys
        for path, action in items:
            swapped = False
            if lost and action == "move_destination":
                lost = False
                if not os.path.isfile(path):
                    ids.append(None)
                    whys.append(None)
                    continue
                action, swapped = "delete", True
            one = {}
            ids.append(self._checkpoint(one, path, action, group, note=False))
            whys.append(one.get("why"))
            if swapped and ids[-1] is not None:
                replaced = path
            lost = action == "move_source" and "checkpoint_skipped" in one
            whole = whole and "checkpoint_skipped" not in one
            if "checkpoint_skipped" in one and skip is None:
                skip = one
                out["checkpoint_skipped"] = one["checkpoint_skipped"]
        if any(ids) and (whole or not moving):  # a group restore never touches a file it didn't save
            out["checkpoint_group"] = group
        if replaced:  # one note: the move as a whole can't be undone, the file it replaced can
            self._noted(out, f"No backup of the moved file ({skip['why']}), so the move can't be undone as a "
                             f"whole. The file it replaced was saved: filesystem undo of {replaced} puts it back "
                             "and keeps the moved file in the undo_group."
                             + (" The moved file is over checkpoint_max_file_bytes, so move it aside first; "
                                "undo refuses while it sits there." if skip["checkpoint_skipped"] == "too_large" else ""))
        elif skip and "checkpoint_group" not in out:
            self._skip_note(out, skip["why"])
        return ids

    def _checkpoint_folder(self, out, folder, label, ends, sized=True):
        """Back up a folder delete, move or copy: each regular file under folder gives the
        (path, action) pairs ends(file), all in one group; links, and folders reached through
        them, are skipped and counted in a note. Past FOLDER_CHECKPOINT_FILES files, or with sized
        a file over max_file_bytes or a total over max_bytes / 2, nothing is saved. out gets
        checkpoint_files, the files actually saved. Returns the ids to settle."""
        if self.checkpoints is None:
            return []
        if repomap._is_link(folder):
            out["checkpoint_skipped"] = "link"
            self._skip_note(out, self._skip_why("link"))
            return []
        files, total, links = [], 0, 0
        for root, dirs, names in os.walk(folder):
            kept = [d for d in dirs if not repomap._is_link(os.path.join(root, d))]  # a junction leads out of it
            links += len(dirs) - len(kept)
            dirs[:] = kept
            for name in names:
                path = Path(root) / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    links += stat.S_ISLNK(info.st_mode)
                    continue
                files.append(path)
                total += info.st_size
                why = ("too_many_files" if len(files) > FOLDER_CHECKPOINT_FILES
                       else "too_large" if sized and info.st_size > self.checkpoints.max_file_bytes
                       else "too_large_group" if sized and total > self.checkpoints.max_bytes / 2 else None)
                if why:
                    out["checkpoint_skipped"] = why
                    self._skip_note(out, self._skip_why(why))
                    return []
        if links:
            self._noted(out, f"{links} link{'s' if links > 1 else ''} not backed up; "
                             f"undo won't recreate {'them' if links > 1 else 'it'}.")
        if not files:
            out["checkpoint_files"] = 0
            return []
        pairs = [ends(f) for f in files]
        whys = []
        ids = self._checkpoint_files(out, [item for p in pairs for item in p], label, whys)
        unsaved, at = [], 0
        for f, p in zip(files, pairs):
            if not all(ids[at:at + len(p)]):
                unsaved.append((f.relative_to(folder).as_posix(), next((w for w in whys[at:at + len(p)] if w), "not saved")))
            at += len(p)
        out["checkpoint_files"] = len(files) - len(unsaved)
        if unsaved and ("checkpoint_group" in out or out["checkpoint_files"]):
            self._noted(out, self._partial_note(unsaved, out["checkpoint_files"], out.get("checkpoint_group")))
        return ids

    def _checkpoint_call(self, action, path, checkpoint, group, limit, cwd, offset=0):
        """filesystem checkpoints (list), restore (checkpoint or group) and undo (path)."""
        work_dir = self._call_cwd(cwd)
        self.policy.authorize_path(action)
        store = self.checkpoints
        if store is None:
            if action == "checkpoints":
                return {"checkpoints": [], "note": "checkpoints is off in the config"}
            raise RuntimeFault("invalid_arguments", f"checkpoints is off in the config, so there is nothing to {action}")
        existed = {}  # each file's existence just before the restore, for the language servers
        try:
            if action == "checkpoints":
                file = folder = None
                if path is not None:
                    where = self.paths.resolve(path, cwd=work_dir, access="read", must_exist=False)
                    # A deleted folder still lists: a gone path with no entries of its own is taken as one.
                    file, folder = ((None, where) if where.is_dir() or (not where.exists() and not store.list(path=where, limit=1))
                                    else (where, None))

                def readable(p):  # the read roots as they are now: the store may hold other configs' files
                    try:
                        self.paths.resolve(p, access="read", must_exist=False)
                        return True
                    except RuntimeFault:
                        return False

                off, lim = max(0, int(offset or 0)), max(1, min(int(limit), 1000))
                # One past the page, to tell whether more remain.
                entries = store.list(path=file, folder=folder, group=group, limit=off + lim + 1, where=readable)[off:]
                stats = store.stats()
                result = {"checkpoints": entries[:lim], "offset": off, "root": stats["root"], "entries": stats["entries"],
                          "bytes": stats["bytes"]}
                if path is not None or group is not None:
                    result["note"] = "entries and bytes count the whole store, not only the checkpoints listed."
                return self._paged(result, "checkpoints", off, len(entries) > lim)
            if action == "restore":
                if (checkpoint is None) == (group is None):
                    raise RuntimeFault("invalid_arguments", "restore takes checkpoint or group, not both or neither")

                def find():
                    return store.group_paths(group) if group is not None else [store.get(checkpoint)["path"]]

                def run():
                    return store.restore(entry_id=checkpoint, group=group)
            else:
                if path is None:
                    raise RuntimeFault("invalid_arguments", "undo requires path")
                target = self.paths.resolve(path, cwd=work_dir, access="write", must_exist=False)

                def find():
                    return store.undo_paths(target)  # a move is undone whole: both its ends

                def run():
                    return store.undo(target)

            def tracked(run=run):
                if self.lsp.existing() is not None:
                    existed.update((str(p), os.path.exists(p)) for p in find())
                return run()
            result = self._run_locked(find, tracked)
        except CheckpointError as e:
            for p in e.restored:
                self._remember(p)  # what it put back before it failed
            self.lsp.restored(e.restored, existed)
            data = {"restored": e.restored, "undo_group": e.undo_group} if e.undo_group else None
            raise RuntimeFault(e.code, e.message, data) from e
        for item in result["restored"]:
            self._remember(item["path"])
        self.lsp.restored([item["path"] for item in result["restored"] if item["result"] != "unchanged"], existed)
        return result

    def _run_locked(self, find, run):
        """run() under the locks of every file find() names, each checked against the write policy
        as it is now, not as it was at the edit; the locks keep an edit in flight out. find runs
        again under the locks: an edit that ended meanwhile (a new move) may name more files, so
        lock the union and look again, at most 3 times."""
        paths = []
        for _ in range(3):
            paths = list(dict.fromkeys([*paths, *find()]))
            targets = [self.paths.resolve(p, access="write", must_exist=False) for p in paths]
            with self._locked_paths(targets):
                if set(find()) <= set(paths):
                    return run()
        raise RuntimeFault("in_use", "The files to put back kept changing while LocalForge locked them; try again")

    def _settle(self, entry_id):
        """Record the file's state after a finished edit. The edit is done either way: a lost
        settle only costs the overwrote_later_changes flag of a later restore."""
        if entry_id:
            with contextlib.suppress(CheckpointError, OSError):
                self.checkpoints.settle(entry_id)

    def _missing_hint(self, path, cwd=None):
        """"Did you mean" text for a missing path, or "".

        When the parent folder exists, up to SUGGEST_MAX similar entries
        in it; otherwise the first missing folder, the nearest existing
        parent, and similar names there. Only folders and entries the
        read policy allows are listed or named.
        """
        def readable(candidate):
            try:
                self.paths.resolve(candidate, access="read", must_exist=True)
                return True
            except RuntimeFault:
                return False

        def similar(folder, name, show):
            try:
                with os.scandir(folder) as entries:
                    names = [entry.name for _, entry in zip(range(SUGGEST_SCAN_LIMIT), entries)]
            except OSError:
                return []
            # Policy checks only until SUGGEST_MAX names pass.
            found = []
            for n in _similar(names, name):
                if readable(folder / n):
                    found.append(show(n))
                    if len(found) == SUGGEST_MAX:
                        break
            return found

        try:
            target = self.paths._canonical(path or ".", cwd or self.cwd)
        except RuntimeFault:
            return ""
        child, parent = target, target.parent
        while not parent.exists():
            if parent.parent == parent:
                return ""
            child, parent = parent, parent.parent
        if not parent.is_dir() or not readable(parent):
            return ""
        if child == target:
            base = os.path.dirname(str(path))
            return _did_you_mean(similar(parent, target.name, lambda n: os.path.join(base, n)))
        return (f"\nThe folder {child} does not exist; the nearest folder that does is {parent}."
                + _did_you_mean(similar(parent, child.name, lambda n: str(parent / n))))

    def filesystem(self, action, path=None, content=None, destination=None, recursive=False,
                   encoding="utf-8", offset=0, max_bytes=None, expected_occurrences=None,
                   old_text=None, new_text=None, edits=None, line_start=None, line_end=None,
                   limit=200, glob=None, include_hidden=False, patch=None, overwrite=False, replace_all=False, cwd=None,
                   pages=None, max_chars=None, checkpoint=None, group=None, full=False):
        if action in ("checkpoints", "restore", "undo"):
            return self._checkpoint_call(action, path, checkpoint, group, limit, cwd, offset)
        path = "." if path is None else path
        work_dir = self._call_cwd(cwd)
        if action == "copy":
            if not destination:
                raise RuntimeFault("invalid_arguments", "copy requires destination")
            src, _ = self._resolve_existing(path, "read", cwd=work_dir)
            dest = self.paths.resolve(destination, cwd=work_dir, access="write", must_exist=False)
            self.policy.authorize_path("copy")
            with self._locked_paths([src, dest]):
                try:
                    if src.is_file():
                        self._check_destination("copy", src, dest, overwrite)
                        saved = {}
                        lsp_snap, replaced = self.lsp.snapshot(src), dest.exists()
                        entry_id = self._checkpoint(saved, dest, "copy_destination")
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dest)
                        self._remember(dest)
                        self._settle(entry_id)
                        done = {"source": str(src), "destination": str(dest), "bytes": dest.stat().st_size, **saved}
                        return self._told(done, self.lsp.notify(lsp_snap, added=dest, overwrote=replaced))
                    if src.is_dir():
                        if not recursive:
                            raise RuntimeFault("invalid_arguments", "copying a directory requires recursive=true")
                        self._check_destination("copy", src, dest, overwrite)
                        saved = {}
                        lsp_snap = self.lsp.snapshot(src)
                        ids = self._checkpoint_folder(saved, src, "copy", lambda f: [
                            (dest / f.relative_to(src), "copy_destination")], sized=False)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copytree(src, dest)
                        count = sum(1 for _ in dest.rglob("*")) + 1
                        for entry_id in ids:
                            self._settle(entry_id)
                        done = {"source": str(src), "destination": str(dest), "copied_items": count, **saved}
                        return self._told(done, self.lsp.notify(lsp_snap, added=dest))
                except OSError as e:
                    _fs_error("copy", src, e)
            raise RuntimeFault("not_file", f"Not a file or directory: {src}")
        access = "read" if action in {"read", "list", "stat"} else "write"
        must_exist = action not in {"write", "mkdir"}
        note = None
        if must_exist:
            target, note = self._resolve_existing(path, access, retry=access == "read", cwd=work_dir)
        else:
            target = self.paths.resolve(path, cwd=work_dir, access=access, must_exist=False)
            if action == "write" and not target.exists() and not str(path).startswith(("./", ".\\")):
                # read retries such a path from the Git root; writing it here would
                # make a second file instead of changing the one read.
                found = self._from_git_root(path, "read", work_dir)
                if found is not None:
                    raise RuntimeFault("invalid_arguments",
                                       f"{path} is not in the cwd ({work_dir}) but exists relative to the Git "
                                       f"root: {found}. Writes are not retried there: pass {found} to "
                                       f"overwrite that file, or ./{path} to create a new file in the cwd.")
        self.policy.authorize_path(action)
        if action == "read":
            if target.is_dir():
                # Like CLI agents: reading a folder lists it, as list does.
                return self._noted(self._paged({**self._list_dir(target, limit, offset, glob, include_hidden),
                                                "note": f"{target} is a directory, so its entries are listed, as by action list."},
                                               "entries", max(0, int(offset))), note)
            if not target.is_file():
                raise RuntimeFault("not_file", f"Not a file: {target}")
            try:
                # Taken first: a change made while the read runs (an image shrink takes seconds) is not seen.
                seen = os.stat(target)
                image = self._read_image(target)
                kind = None if image else documents.detect(target)  # may raise DocumentError("corrupt")
            except OSError as e:
                _fs_error("read", target, e)
            if image:
                self._remember(target, seen)
                return self._noted(image, note)
            if kind:
                result = self._read_document(target, kind, pages, max_chars, offset, line_start, line_end)
                self._remember(target, seen)
                return self._noted(result, note)
            if pages is not None or max_chars is not None:
                raise RuntimeFault("invalid_arguments", f"pages and max_chars are for PDF, .docx and .pptx files, "
                                                        f"and {target.name} is not one")
            if line_start is not None or line_end is not None:
                result = self._read_lines(target, encoding, line_start, line_end)
                self._remember(target, seen)
                self.lsp.prefetch(target)
                return self._noted(result, note)
            if (not (full or max_bytes or offset) and 0 < int(self.cfg.read_outline_bytes) < seen.st_size
                    and not getattr(self.calling, "program", False)):
                result = self._read_outline(target, encoding, seen.st_size)
                self.calling.outlined = True
                self._remember(target, seen)
                self.lsp.prefetch(target)
                return self._noted(result, note)
            if max_bytes is not None and int(max_bytes) < 0:
                raise RuntimeFault("invalid_arguments", "max_bytes must be 0 or more (0: max_file_read_bytes)")
            cap = min(int(max_bytes or self.cfg.max_file_read_bytes), self.cfg.max_file_read_bytes)
            offset = max(0, int(offset))
            unit = _wide_unit(encoding)
            if unit > 1:
                # Whole code units only, so a page never starts or ends
                # inside one and the next page decodes right too.
                if offset % unit:
                    raise RuntimeFault("invalid_arguments",
                                       f"offset must be a multiple of {unit} for {encoding}, "
                                       f"whose code units are {unit} bytes")
                cap = max(unit, cap - cap % unit)
            with target.open("rb") as handle:
                codec = _file_codec(encoding, handle.read(4))
                handle.seek(offset)
                # Up to 3 bytes more end a character the page would hold only part of; one more says the file goes on.
                data = handle.read(cap + 4)
            end = min(len(data), cap)
            if len(data) > cap:
                # The page ends after a whole character, so next_offset reads on from the next one; a page that would
                # hold only part of one takes the rest of it, at most 3 bytes past max_bytes (whole code units), even
                # when invalid bytes never end one.
                decoder = codecs.getincrementaldecoder(codec)("replace")
                decoder.decode(data[:cap])
                end = cap - len(decoder.getstate()[0])
                if not end:
                    end, most = cap, min(len(data), cap + 3 - 3 % unit)
                    while decoder.getstate()[0] and end < most:
                        decoder.decode(data[end:end + 1])
                        end += 1
            more = len(data) > end  # the read itself found bytes past the page
            data = data[:end]
            _refuse_binary(data, encoding, "read")
            size = target.stat().st_size
            # The file goes on past this page: by what the read found, or by its size (the extension can take every
            # byte the read got); an empty page never does, so following next_offset always moves on.
            truncated = more or (end > 0 and offset + end < size)
            content = data.decode(codec, "replace")
            if offset == 0:
                content, _ = _split_bom(content)
            self._remember(target, seen)
            self.lsp.prefetch(target)
            result = {"path": str(target), "content": content, "offset": offset, "bytes_returned": len(data),
                      "size": size, "truncated": truncated}
            if truncated:
                result["next_offset"] = offset + len(data)
            room = self._room()
            if room is not None and fit.size(result) > room - READ_REPLY_KEYS:
                # A direct call: the bytes that fit, and where the next page starts.
                budget = room - READ_REPLY_KEYS - fit.size({**result, "content": ""})
                data = data[:_byte_page(data, codec, unit, max(1, budget), offset == 0)]
                content = data.decode(codec, "replace")
                if offset == 0:
                    content, _ = _split_bom(content)
                result.update(content=content, bytes_returned=len(data), truncated=True, next_offset=offset + len(data),
                              note=f"One reply holds at most {room} characters, so this read stops early: pass "
                                   f"offset {offset + len(data)} (next_offset) for the rest.")
            return self._noted(result, note)
        if action == "list":
            if not target.is_dir():
                raise RuntimeFault("not_directory", f"Not a directory: {target}")
            return self._noted(self._paged(self._list_dir(target, limit, offset, glob, include_hidden), "entries",
                                           max(0, int(offset))), note)
        if action == "stat":
            try:
                stat = target.stat()
            except OSError as e:
                _fs_error("stat", target, e)
            return self._noted({"path": str(target), "type": "dir" if target.is_dir() else "file",
                                "size": stat.st_size, "modified": stat.st_mtime, "created": stat.st_ctime}, note)
        if action == "write":
            data = content or ""
            flagged = {}
            with self._locked_paths([target]):
                self._flag_changed(flagged, target)
                lsp_before = self.lsp.before(target)
                try:
                    # An existing file keeps its line endings; a new
                    # file is written exactly as sent.
                    eol = None
                    before = None
                    existed = False
                    bom = False
                    codec = _file_codec(encoding, None)
                    try:
                        with target.open("rb") as handle:
                            reading, codec = _write_codecs(encoding, handle.read(8192))
                        with target.open("r", encoding=reading, errors="replace", newline="") as handle:
                            existed = True
                            head, bom = _split_bom(handle.read(65536))
                            eol = _detect_eol(head)
                            if target.stat().st_size <= EDIT_DIFF_MAX_INPUT:
                                before = head + handle.read()
                    except FileNotFoundError:
                        pass
                    target.parent.mkdir(parents=True, exist_ok=True)
                    # A file that starts with a byte order mark keeps it, like
                    # its line endings, whatever the content starts with; a
                    # file without one gets it only from the content.
                    data, own_bom = _split_bom(data)
                    entry_id = self._checkpoint(flagged, target, "write")
                    written = self._atomic_write(target, data, codec, eol, bom or own_bom)
                except OSError as e:
                    _fs_error("write", target, e)
                self._remember(target)
                self._settle(entry_id)
                lsp_block = self.lsp.after_edit(target, lsp_before)
            result = {"path": str(target), "bytes": written, **flagged}
            if eol is not None:
                # Tells the agent its line endings were kept; delete
                # the file first to change them.
                result["eol"] = "CRLF" if eol == "\r\n" else "LF"
            if before is not None:
                self._add_diff(result, before, data)
            elif existed and int(self.cfg.edit_diff_max_bytes) > 0:
                result["diff_skipped"] = "too_large"
            self._add_check(result, target)
            self._add_lsp(result, lsp_block)
            return result
        if action == "replace_text":
            if not target.is_file():
                raise RuntimeFault("not_file", f"Not a file: {target}")
            if old_text is None or new_text is None:
                raise RuntimeFault("invalid_arguments", "replace_text requires old_text and new_text")
            old_text, new_text = _lf(old_text), _lf(new_text)
            if old_text == new_text:
                raise RuntimeFault("invalid_arguments", "old_text and new_text are identical; nothing would change")
            self._guard_file_size("replace_text", target)
            # None: replace_all, every exact match (at least one).
            expected = self._expected(replace_all, expected_occurrences, old_text, "")
            flagged = {}
            with self._locked_paths([target]):
                self._flag_changed(flagged, target)
                lsp_before = self.lsp.before(target)
                try:
                    original, eol, bom, codec = self._read_text(target, encoding)
                except OSError as e:
                    _fs_error("replace_text", target, e)
                updated, counts, tiers, write_eol = self._apply_edits(
                    original, eol, [(old_text, new_text, expected, bool(replace_all))],
                    lambda index, want, found, hint: RuntimeFault(
                        "content_mismatch", ("replace_all found no exact occurrence of old_text." if want is None else
                                             f"Expected {want} occurrence(s), found {found}."
                                             + (" Pass expected_occurrences (or replace_all: true) to replace all of "
                                                "them at once." if found else "")) + hint))
                try:
                    entry_id = self._checkpoint(flagged, target, "replace_text")
                    written = self._atomic_write(target, updated, codec, write_eol, bom)
                except OSError as e:
                    _fs_error("replace_text", target, e)
                self._remember(target)
                self._settle(entry_id)
                lsp_block = self.lsp.after_edit(target, lsp_before)
            result = {"path": str(target), "replacements": counts[0], "bytes": written, **flagged}
            if tiers[0] != "exact":
                # Not an exact match: say which fallback found it.
                result["match"] = tiers[0]
            self._add_diff(result, original, updated)
            self._add_check(result, target)
            self._add_lsp(result, lsp_block)
            return result
        if action == "multi_edit" and self.cfg.advanced_features:
            if not isinstance(edits, list) or not edits:
                raise RuntimeFault("invalid_arguments",
                                   "multi_edit requires a non-empty edits array, "
                                   'e.g. {"action": "multi_edit", "path": "src/app.py", '
                                   '"edits": [{"old_text": "foo", "new_text": "bar"}]}')
            if not target.is_file():
                raise RuntimeFault("not_file", f"Not a file: {target}")
            self._guard_file_size("multi_edit", target)
            for index, edit in enumerate(edits):
                if (not isinstance(edit, dict)
                        or not isinstance(edit.get("old_text"), str)
                        or not isinstance(edit.get("new_text"), str)):
                    raise RuntimeFault("invalid_arguments",
                                       f"edits[{index}] must be an object with "
                                       "old_text and new_text strings")
            specs = []
            for index, edit in enumerate(edits):
                old, new = _lf(edit["old_text"]), _lf(edit["new_text"])
                if old == new:
                    raise RuntimeFault("invalid_arguments",
                                       f"edits[{index}] old_text and new_text "
                                       "are identical; nothing would change")
                specs.append((old, new, self._expected(edit.get("replace_all"), edit.get("expected_occurrences"),
                                                       old, f"edits[{index}]: "), bool(edit.get("replace_all"))))
            flagged = {}
            with self._locked_paths([target]):
                self._flag_changed(flagged, target)
                lsp_before = self.lsp.before(target)
                try:
                    original, eol, bom, codec = self._read_text(target, encoding)
                except OSError as e:
                    _fs_error("multi_edit", target, e)
                # Edits apply in order against the evolving content and
                # are all validated before anything is written: a
                # failing edit leaves the file untouched, so a
                # coherent multi-part change never lands half-applied.
                content, counts, tiers, write_eol = self._apply_edits(
                    original, eol, specs,
                    lambda index, want, found, hint: RuntimeFault(
                        "content_mismatch", (f"edits[{index}]: replace_all found no exact occurrence of old_text. "
                                             "Edits apply in order, so earlier edits may have changed the text."
                                             if want is None else
                                             f"edits[{index}]: expected {want} occurrence(s), found {found}. Edits "
                                             "apply in order, so earlier edits may have changed the text"
                                             + ("; pass expected_occurrences (or replace_all) when it repeats."
                                                if found else ".")) + hint))
                try:
                    entry_id = self._checkpoint(flagged, target, "multi_edit")
                    written = self._atomic_write(target, content, codec, write_eol, bom)
                except OSError as e:
                    _fs_error("multi_edit", target, e)
                self._remember(target)
                self._settle(entry_id)
                lsp_block = self.lsp.after_edit(target, lsp_before)
            applied = [{"index": index, "replacements": count} for index, count in enumerate(counts)]
            for entry, tier in zip(applied, tiers):
                if tier != "exact":
                    entry["match"] = tier
            result = {"path": str(target), "edits": applied, "bytes": written, **flagged}
            self._add_diff(result, original, content)
            self._add_check(result, target)
            self._add_lsp(result, lsp_block)
            return result
        if action == "apply_patch":
            if patch is None:
                raise RuntimeFault("invalid_arguments", "apply_patch requires patch")
            if not target.is_dir():
                raise RuntimeFault("not_directory", f"Patch base is not a directory: {target}")
            self.policy.authorize_path("apply_patch")
            entries = list(parse_diff(patch))
            planned_paths, seen = [], {}
            for fp in entries:
                rel = fp.new_path if fp.new_path != "/dev/null" else fp.old_path
                dest = self.paths.resolve(rel, cwd=target, access="write", must_exist=False)
                # Each section is built from the file on disk, so a second
                # one for the same file would drop the first one's change.
                key = os.path.normcase(str(dest))
                if key in seen:
                    raise RuntimeFault("invalid_arguments",
                                       f"Patch names {dest} in two sections ({seen[key]} and {rel}); "
                                       "merge its hunks into one section")
                seen[key] = rel
                planned_paths.append((fp, rel, dest))
            with self._locked_paths([dest for _, _, dest in planned_paths]):
                planned, lsp_befores = [], {}
                for fp, rel, dest in planned_paths:
                    creating = fp.old_path == "/dev/null"
                    if creating:
                        if dest.exists():
                            raise RuntimeFault("invalid_arguments", f"Patch creates existing file: {dest}")
                        original, eol, bom, codec = "", None, False, _file_codec(encoding, None)
                    else:
                        if not dest.exists():
                            raise RuntimeFault("path_not_found", f"Path not found: {dest}")
                        if not dest.is_file():
                            raise RuntimeFault("not_file", f"Not a file: {dest}")
                        try:
                            raw = dest.read_bytes()
                        except OSError as e:
                            _fs_error("apply_patch", dest, e)
                        _refuse_binary(raw[:8192], encoding, "patch")
                        codec = _file_codec(encoding, raw[:4])
                        original, bom = _split_bom(raw.decode(codec, "replace"))
                        eol = _detect_eol(original)
                    moved = []
                    updated = build_patched(original, fp, rel, eol, bom, moved)
                    ops = [op for hunk in fp.hunks for op in hunk.ops]
                    info = {"added": ops.count("+"), "removed": ops.count("-")}
                    if moved:
                        # Only hunks placed away from their stated line or by a looser pass.
                        info["hunks"] = moved
                    if not creating:
                        self._flag_changed(info, dest)
                    lsp_befores[str(dest)] = self.lsp.before(dest)
                    planned.append((dest, updated, creating, bom, codec, original, info))
                results, diffs = [], []
                group = self.checkpoints.begin("apply_patch") if self.checkpoints else None
                try:
                    for dest, updated, creating, bom, codec, original, info in planned:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        entry_id = self._checkpoint(info, dest, "apply_patch", group, note=False)
                        # build_new keeps untouched lines byte-exact,
                        # so the result is written verbatim.
                        written = self._atomic_write(dest, updated, codec, bom=bom)
                        # Listed before the bookkeeping: a Ctrl+C there must not leave a written file untold.
                        results.append({"path": str(dest), "created": creating, "bytes": written, **info})
                        # Like write: a new file's diff would only repeat it.
                        diffs.append(None if creating else (original, updated))
                        self._remember(dest)
                        self._settle(entry_id)
                except BaseException as e:
                    # Any error, a cancel too: the servers still hear about the files already written
                    # (after_edit never raises, so the error survives).
                    for entry in results:
                        self.lsp.after_edit(Path(entry["path"]), lsp_befores.get(entry["path"]), check=False)
                    if isinstance(e, OSError):
                        _fs_error("apply_patch", dest, e)
                    raise
                lsp_blocks, lsp_note = self.lsp.after_patch([(Path(e["path"]), lsp_befores.get(e["path"])) for e in results])
            for entry, change, block in zip(results, diffs, lsp_blocks):
                if change:
                    self._add_diff(entry, *change)
                self._add_check(entry, Path(entry["path"]))
                self._add_lsp(entry, block)
            done = {"base": str(target), "files": results}
            self._noted(done, lsp_note)
            saved = sum("checkpoint" in entry for entry in results)
            unsaved = []
            if saved:  # a group restore never touches a file it didn't save
                done["checkpoint_group"] = group
            for entry in results:
                if "checkpoint_skipped" in entry:
                    why = entry.pop("why")
                    if not saved:
                        self._skip_note(entry, why)
                    name = entry["path"]
                    with contextlib.suppress(ValueError):  # another drive than the base
                        name = os.path.relpath(name, target)
                    unsaved.append((name, why))
            if saved and unsaved:
                self._noted(done, self._partial_note(unsaved, saved, group))
            return done
        if action == "mkdir":
            with self._locked_paths([target]):
                try:
                    target.mkdir(parents=recursive, exist_ok=True)
                except OSError as e:
                    _fs_error("mkdir", target, e)
            return {"path": str(target)}
        if action == "delete":
            _refuse_link(path, work_dir)
            saved = {}
            with self._locked_paths([target]):
                try:
                    count = sum(1 for _ in target.rglob("*")) + 1 if target.is_dir() else 1
                    if not target.is_dir():
                        ids = [self._checkpoint(saved, target, "delete")]
                    elif recursive:
                        ids = self._checkpoint_folder(saved, target, "delete", lambda f: [(f, "delete")])
                    else:
                        ids = []  # an empty folder has nothing to back up, and a full one is refused
                    lsp_snap = self.lsp.snapshot(target)
                    if target.is_dir() and (recursive or not any(target.iterdir())):  # else _delete refuses it
                        self.lsp.release(target)
                    _delete(target, recursive)
                except OSError as e:
                    _fs_error("delete", target, e)
                for entry_id in ids:
                    self._settle(entry_id)
            done = {"path": str(target), "deleted_items": count, **saved}
            return self._told(done, self.lsp.notify(lsp_snap, gone=target))
        if action == "move":
            if not destination:
                raise RuntimeFault("invalid_arguments", "move requires destination")
            _refuse_link(path, work_dir)
            dest = self.paths.resolve(destination, cwd=work_dir, access="write", must_exist=False)
            self.policy.authorize_path("move")
            saved = {}
            with self._locked_paths([target, dest]):
                self._check_destination("move", target, dest, overwrite)
                ids = (self._checkpoint_folder(saved, target, "move", lambda f: [
                           (f, "move_source"), (dest / f.relative_to(target), "move_destination")])
                       if target.is_dir() else self._checkpoint_files(
                           saved, [(target, "move_source"), (dest, "move_destination")], "move"))
                if ids and all(ids) and not target.is_dir():
                    saved["checkpoint"] = {"source": ids[0], "destination": ids[1]}
                skip_note = saved.pop("note", None)
                lsp_snap, replaced = self.lsp.snapshot(target), dest.is_file()
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if target.is_dir():
                        self.lsp.release(target)
                    # The resolved dest has the on-disk case; the name asked for may not.
                    wanted = Path(str(destination).rstrip("/\\")).name
                    if (wanted and wanted != target.name and dest.exists() and os.path.samefile(target, dest)
                            and wanted.lower() == target.name.lower()):
                        # Case-only rename on a case-insensitive file system. Windows
                        # renames in place; where a plain replace leaves the name as
                        # it was, go through a temporary name.
                        renamed = dest.with_name(wanted)
                        target.replace(renamed)
                        names = os.listdir(target.parent)
                        if wanted in names and target.name in names:
                            # Hard links to one file on a case-sensitive file system:
                            # rename leaves both names, so drop the old one.
                            target.unlink()
                        elif wanted not in names:
                            temp = target.with_name(f".localforge-{uuid.uuid4().hex[:8]}-{target.name}")
                            target.replace(temp)
                            try:
                                temp.replace(renamed)
                            except OSError:
                                try:
                                    temp.replace(target)
                                except OSError as e:
                                    raise RuntimeFault("io_error", f"Case-only rename failed; the file is left at {temp}: {e}") from e
                                raise
                        dest = renamed
                    else:
                        try:
                            target.replace(dest)
                        except OSError as e:
                            if e.errno != errno.EXDEV:
                                raise
                            done = self._move_across_drives(target, dest)
                            self._remember(dest)
                            for entry_id in ids:
                                self._settle(entry_id)
                            done = {**done, **saved}
                            self._told(done, self.lsp.notify(lsp_snap, gone=target, added=dest, overwrote=replaced))
                            return self._noted(done, skip_note)
                except OSError as e:
                    _fs_error("move", target, e)
                self._remember(dest)
                for entry_id in ids:
                    self._settle(entry_id)
            done = {"source": str(target), "destination": str(dest), **saved}
            self._told(done, self.lsp.notify(lsp_snap, gone=target, added=dest, overwrote=replaced))
            return self._noted(done, skip_note)
        raise RuntimeFault("invalid_action", f"Unknown filesystem action: {action}")

    @staticmethod
    def _move_across_drives(target, dest):
        """Move target to dest on another drive, which replace can't do.

        A folder holding a symlink or junction is refused: the copy would
        follow it. A folder is copied straight to dest (a move never merges
        into a folder, so whatever is there is this copy); a file goes to a
        temporary file beside dest that then replaces it, so a file it
        overwrites stays whole if the copy fails. A failed copy is removed, so
        the move can be retried. A source that can't be fully deleted
        afterwards still counts as moved; the reply says what is left.
        """
        folder = target.is_dir()
        if folder:
            link = _first_link(target)
            if link:
                raise RuntimeFault("invalid_arguments",
                                   f"{target} holds a link ({link}), and a move to another drive would copy what it "
                                   "points to. Remove or move the link first, or copy the folder with execute.")
            try:
                shutil.copytree(target, dest)
            except FileExistsError:
                raise  # dest appeared after the check: not this copy's to remove
            except BaseException as e:
                _discard(dest, e)
                raise
        else:
            fd, name = tempfile.mkstemp(prefix=".lf-", dir=dest.parent)
            os.close(fd)
            temp = Path(name)
            try:
                shutil.copy2(target, temp)
                try:
                    _replace_retrying(temp, dest)
                except PermissionError as e:
                    raise RuntimeFault("permission_denied",
                                       f"Permission denied: the copy could not be put in place at {dest} for "
                                       f"{REPLACE_RETRY_SECONDS} s ({e.strerror}); {target} was not moved.") from e
            except BaseException as e:
                _discard(temp, e)
                raise
        try:
            _delete(target)
        except OSError as e:
            # In use by another program (ERROR_SHARING_VIOLATION), or a file delete refuses too.
            advice = "delete it once nothing uses it" if getattr(e, "winerror", None) == 32 else "delete it by hand"
            left = (f"deleting {target} stopped at {e.filename or target} ({e.strerror or e}), so part of it is "
                    "still there" if folder else f"{target} could not be deleted ({e.strerror or e})")
            return {"source": str(target), "destination": str(dest), "source_left": True,
                    "note": f"Moved: {dest} is complete, but {left}; {advice}."}
        return {"source": str(target), "destination": str(dest)}

    @staticmethod
    def _check_destination(action, src, dest, overwrite):
        """Refuse an existing move/copy destination, unless overwrite
        replaces a file with a file.

        An existing directory is never replaced or merged. A move onto
        the source itself (another spelling of its path) is not an
        overwrite; a copy onto it is refused, as is a folder moved or
        copied into itself (copytree would recurse into its own copy).
        """
        name = action.capitalize()
        same = False
        with contextlib.suppress(OSError):
            same = dest.exists() and os.path.samefile(src, dest)
        if same and action == "copy":
            raise RuntimeFault("invalid_arguments", f"Copy destination {dest} is the source itself.")
        if src.is_dir() and not same:
            inner, outer = (os.path.normcase(os.path.realpath(p)) for p in (dest, src))
            if inner.startswith(outer.rstrip(os.sep) + os.sep):
                raise RuntimeFault("invalid_arguments",
                                   f"{name} destination {dest} is inside the source folder {src}; "
                                   "a folder cannot go into itself.")
        if not dest.exists():
            return
        if same:
            return
        if dest.is_dir():
            raise RuntimeFault("invalid_arguments",
                               f"{name} destination is an existing directory: {dest}. A directory is never "
                               "replaced or merged: give the full destination path, or delete it first.")
        if src.is_dir():
            raise RuntimeFault("invalid_arguments",
                               f"{name} destination is an existing file: {dest}; a directory never replaces a file.")
        if not overwrite:
            raise RuntimeFault("invalid_arguments",
                               f"{name} destination already exists: {dest}. Pass overwrite: true to replace it.")

    @staticmethod
    def _expected(replace_all, expected_occurrences, old, where):
        """Match count an edit needs: None for replace_all alone (every exact
        match, at least one), else expected_occurrences or 1. replace_all with
        expected_occurrences means every exact match, and exactly that many."""
        if not old:
            raise RuntimeFault("invalid_arguments", f"{where}old_text is empty; pass the text to replace "
                                                    "(write replaces a whole file)")
        if expected_occurrences is not None:
            return int(expected_occurrences)
        return None if replace_all else 1

    def _paged(self, result, key, offset, more=None):
        """result with its result[key] entries cut to those that fit a direct call's reply, and next_offset whenever
        entries remain after them (more: past the page itself; by default, from result's total)."""
        room = self._room()
        if room is None or fit.size(result) <= room - READ_REPLY_KEYS:
            remains = more if more is not None else offset + len(result[key]) < result.get("total", 0)
            if remains:
                result["next_offset"] = offset + len(result[key])
            return result
        budget, keep = room - READ_REPLY_KEYS - fit.size({**result, key: []}), 0
        for entry in result[key]:
            budget -= fit.size(entry) + 1
            if budget < 0:
                break
            keep += 1
        keep = max(keep, 1)
        result[key] = result[key][:keep]
        result.update(truncated=True, next_offset=offset + keep)
        return self._noted(result, f"One reply holds at most {room} characters, so this page has {keep} entries: "
                                   f"pass offset {offset + keep} (next_offset) for the rest.")

    @staticmethod
    def _list_dir(target, limit, offset, glob, include_hidden):
        lim = max(1, min(int(limit), 1000))
        off = max(0, int(offset))
        patterns = list(glob or [])
        visible = []
        for item in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if not include_hidden and item.name.startswith("."):
                continue
            if patterns and not any(fnmatch.fnmatch(item.name, p) for p in patterns):
                continue
            try:
                stat = item.stat()
                visible.append({"name": item.name, "path": str(item), "type": "dir" if item.is_dir() else "file",
                                "size": stat.st_size if item.is_file() else None, "modified": stat.st_mtime})
            except OSError as e:
                visible.append({"name": item.name, "path": str(item), "type": "unavailable", "error": str(e)})
        return {"path": str(target), "entries": visible[off:off + lim],
                "total": len(visible), "offset": off, "limit": lim}

    def _add_diff(self, result, before, after):
        if int(self.cfg.edit_diff_max_bytes) <= 0:
            return
        if len(before) + len(after) > EDIT_DIFF_MAX_INPUT:
            result["diff_skipped"] = "too_large"
            return
        if "\x00" in before or "\x00" in after:
            result["diff_skipped"] = "binary"
            return
        diff, cut = _edit_diff(before, after, int(self.cfg.edit_diff_max_bytes))
        if diff is not None:
            result["diff"] = diff
            if cut:
                result["diff_truncated"] = True

    def _told(self, done, told):
        """LspBridge.notify's (lsp block, note) on a delete, move or copy result."""
        block, note = told
        if block is not None:
            done["lsp"] = block
        return self._noted(done, note)

    @staticmethod
    def _add_lsp(result, block):
        """The lsp block (new errors) after_edit made inside the edit's path lock, so a later edit of the file
        waits for its check; None shows nothing."""
        if block is not None:
            result["lsp"] = block

    def _add_check(self, result, target):
        """Run the edit_checks command whose glob matches the edited file.

        Runs after the write, outside the path lock; the edit stays
        written either way. A pass is just {"ok": true}; a failure
        carries the command, exit code, and clipped output.
        """
        argv = next((cmd for pattern, cmd in self.cfg.edit_checks.items()
                     if fnmatch.fnmatch(target.name, pattern)), None)
        if argv is None or not target.is_file():
            return
        command = [part.replace("{path}", str(target)) for part in argv]
        timeout = min(self.cfg.edit_check_timeout_seconds, MAX_WAIT_MS / 1000)
        # The edit checks of one call (a patch's files, a batch's edits) share its time.
        left = self._left()
        if left is not None and left < 1:
            result["check"] = {"ok": False, "command": command, "error": (
                f"not run: its call had no time left (the checks of one call share {CALL_SECONDS} s, as Quick ends a "
                "tool call at 300 s); run it yourself")}
            return
        try:
            # kill_on_timeout and foreground: a check never outlives its timeout (at most one call's wait) or the time
            # its call has left, and never moves to the background.
            # The file's own folder, not the shared runtime cwd: a linter there finds that repo's config.
            # The user's own command: its exit code counts as is, and no idle_timeout default.
            run = self._execute(command, cwd=str(target.parent), timeout=timeout, kill_on_timeout=True, idle_timeout=0,
                                raw_exit=True, foreground=True)
        except RuntimeFault as e:
            result["check"] = {"ok": False, "command": command, "error": e.message}
            return
        if run["success"]:
            result["check"] = {"ok": True}
            return
        output, _ = _clip_ends((run["stdout"] + run["stderr"]).strip(), EDIT_CHECK_OUTPUT_BYTES)
        result["check"] = {"ok": False, "command": command, "exit_code": run["exit_code"],
                           "error_type": run["error_type"], "output": output}
        if run["error_type"] == "timeout" and left is not None and left < timeout:
            result["check"]["note"] = (f"stopped after {int(left * 10) / 10:g} s, the time its call had left, not at "
                                       f"its {timeout:g} s timeout")
        for key in ("stdout_path", "stderr_path"):
            if key in run:
                result["check"][key] = run[key]

    def _read_document(self, target, kind, pages, max_chars, offset, line_start, line_end):
        """filesystem read of a PDF, .docx or .pptx (kind from documents.detect): its text by page."""
        if line_start is not None or line_end is not None:
            raise RuntimeFault("invalid_arguments", "line_start and line_end are for text files; use pages for documents")
        if max_chars is not None and int(max_chars) < documents.MIN_CHARS:  # 0 too, not the default
            raise RuntimeFault("invalid_arguments", f"max_chars must be at least {documents.MIN_CHARS}")
        # max_read_chars may be as low as 64; a document needs room for a page marker.
        cap = max(documents.MIN_CHARS, int(self.cfg.max_read_chars))
        wanted = min(int(max_chars), cap) if max_chars is not None else cap
        room, lowered, result, r = self._room(), False, {}, {}
        try:
            size = target.stat().st_size
            if kind == "pdf" and size > MAX_PDF_BYTES:
                raise documents.DocumentError("unsupported", f"{target} is over {MAX_PDF_BYTES // 2**20} MB, "
                                                             "too big to read as a PDF")
            if kind == "pdf":
                logging.getLogger("pypdf").setLevel(logging.ERROR)  # pypdf warns about harmless quirks in many PDFs

            def page(r):
                result = {"path": str(target), "content": r["text"], "format": r["format"], "pages": r["pages"],
                          "pages_total": r["pages_total"], "truncated": r["truncated"], "size": size}
                result.update({key: r[key] for key in ("next_page", "next_offset") if key in r})
                return result
            r = documents.extract(str(target), kind, pages=pages, offset=int(offset or 0), max_chars=wanted)
            result = page(r)
            if room is not None and fit.size(result) > room - READ_REPLY_KEYS and wanted > documents.MIN_CHARS:
                # A direct call: the characters of this text whose JSON fits (JSON is never smaller than the text),
                # in one more extraction.
                fits = fit.head(r["text"], room - READ_REPLY_KEYS - fit.size({**result, "content": ""}))
                wanted, lowered = max(documents.MIN_CHARS, min(wanted, fits)), True
                r = documents.extract(str(target), kind, pages=pages, offset=int(offset or 0), max_chars=wanted)
                result = page(r)
        except OSError as e:
            _fs_error("read", target, e)
        notes = r["notes"] + ([f"One reply holds at most {room} characters, so this read returns at most {wanted} "
                               "(max_chars); next_page continues."] if lowered and r["truncated"] else [])
        if notes:
            result["note"] = " ".join(notes)
        return result

    def _read_image(self, target):
        """A PNG, JPEG, GIF or WebP file as path, mime_type and size, with its
        bytes under IMAGE_KEY; a shrunken copy, with resized and a note, for
        one over IMAGE_MAX_BYTES; None for any other file."""
        with target.open("rb") as handle:
            head = handle.read(12)
            mime = _image_type(head)
            if mime is None:
                return None
            if getattr(self.images, "dropped", False):
                # The caller drops the image (IMAGE_KEY None says so), so it is not read, shrunk or encoded.
                return {"path": str(target), "mime_type": mime, "size": os.fstat(handle.fileno()).st_size,
                        IMAGE_KEY: None}
            data = head + handle.read(IMAGE_MAX_BYTES + 1 - len(head))
        if len(data) > IMAGE_MAX_BYTES:
            shrunk = _shrink_image(target)
            if isinstance(shrunk, str):
                raise RuntimeFault("image_too_large",
                                   f"{target} is a {target.stat().st_size}-byte image, over the {IMAGE_MAX_BYTES}-byte "
                                   "limit for images read returns. Copy it to a folder your client opens itself "
                                   f"to look at it. {shrunk}")
            data, mime, resized = shrunk
            return {"path": str(target), "mime_type": mime, "size": resized["original"]["bytes"], "resized": resized,
                    "note": f"The file is over the {IMAGE_MAX_BYTES}-byte limit for images read returns, so this is "
                            "a smaller re-encoded copy (first frame only); the file on disk is unchanged.",
                    IMAGE_KEY: {"data": base64.b64encode(data).decode("ascii"), "mimeType": mime}}
        return {"path": str(target), "mime_type": mime, "size": len(data),
                IMAGE_KEY: {"data": base64.b64encode(data).decode("ascii"), "mimeType": mime}}

    def _read_outline(self, target, encoding, size):
        """The reply to a plain read of a text file over read_outline_bytes: its outline (when it has one), its
        line count and its first lines, numbered as line mode numbers them: at most OUTLINE_HEAD_LINES lines and
        OUTLINE_HEAD_CHARS characters (OUTLINE_SHORT_HEAD_CHARS with an outline, which is itself cut at
        OUTLINE_CHARS), all counted as JSON, so about 12000 characters in all."""
        room = int(self.cfg.max_read_chars)
        head = self._read_lines(target, encoding, 1, OUTLINE_HEAD_LINES,
                                budget=min(OUTLINE_HEAD_CHARS, room), max_lines=OUTLINE_HEAD_LINES)
        rows = self._outline_rows(target, encoding, size)
        lines = _fit_json(head["content"].split("\n"), min(OUTLINE_SHORT_HEAD_CHARS if rows else OUTLINE_HEAD_CHARS, room))
        total = head.get("total_lines")
        if total is None:
            with target.open("rb") as handle:
                codec = _file_codec(encoding, handle.read(4))
            total = self._count_lines(target, codec)
        lines_left = total is None or len(lines) < total
        line_cut = any(_LINE_CUT_END.search(line) for line in lines)
        result = {"path": str(target), "size": size, "total_lines": total}
        if rows:
            result["outline"] = _fit_outline(rows)
        result.update(content="\n".join(lines), line_start=1, line_end=len(lines), truncated=lines_left or line_cut)
        if lines_left:
            result["next_line"] = len(lines) + 1
        note = f"The file has {size} bytes" + ("." if total is None else f" and {total} lines.")
        note += (f" A plain read of a file over {self.cfg.read_outline_bytes} bytes (read_outline_bytes) shows its "
                 "outline and first lines. For more, pass line_start/line_end (next_line continues after these "
                 "lines), or full: true for the file as a byte-mode read returns it (up to "
                 f"{self.cfg.max_file_read_bytes} bytes).")
        if total is None:
            note += (" The file is too big to count its lines quickly; a negative line_start (-K) reads its last K "
                     "lines.")
        if line_cut and not lines_left:
            note += " A line was cut: line mode cuts long lines too, so the rest of it needs full: true (byte mode)."
        result["note"] = note
        return result

    def _outline_rows(self, target, encoding, size):
        """Outline rows of a file repomap can parse, else None: too big, minified or generated, unparsable."""
        ext = repomap._ext(target.name)
        if ext not in repomap.OUTLINE_EXTS or size > int(self.cfg.repo_map_max_file_bytes):
            return None
        try:
            with target.open("rb") as handle:
                data = handle.read(int(self.cfg.repo_map_max_file_bytes) + 1)
            text, _ = _split_bom(data.decode(_file_codec(encoding, data[:4]), "replace"))
            if repomap.is_minified(len(text), text.count("\n")):
                return None
            return repomap.outline(ext, text)
        except Exception:  # a failed parse is no outline, not an error
            return None

    @staticmethod
    def _count_lines(target, codec):
        # Streams, so a log far bigger than memory is counted too; counts as _read_lines does (LF ends a line).
        # None once it has read OUTLINE_COUNT_CHARS characters: a count that slow is not worth waiting for.
        count, last, read = 0, "", 0
        with target.open("r", encoding=codec, errors="replace", newline="\n") as handle:
            while chunk := handle.read(1 << 20):
                count, last, read = count + chunk.count("\n"), chunk[-1], read + len(chunk)
                if read > OUTLINE_COUNT_CHARS:
                    return None
        return count + (last not in ("", "\n"))

    def _read_lines(self, target, encoding, line_start, line_end, budget=None, max_lines=None):
        """Line-mode read as numbered text, one "N<TAB>line" per line.

        Reads in bounded pieces, so memory stays bounded however long
        a line or the file is, and stops at MAX_READ_LINES lines or
        max_read_chars. next_line says where to continue; total_lines
        appears only when the read reaches the end of the file. A
        line_start past the end returns the file's last lines (up to
        PAST_END_LINES) and a note, instead of nothing. A negative
        line_start -K returns the last K lines (up to MAX_READ_LINES),
        numbered as they are in the file.
        """
        tail = None
        if line_start is not None and int(line_start) < 0:
            if line_end is not None:
                raise RuntimeFault("invalid_arguments",
                                   "line_end cannot be combined with a negative line_start, which reads the last lines")
            tail = min(-int(line_start), MAX_READ_LINES)
        # A tail read keeps its lines in skipped, as start is past any file.
        start = sys.maxsize if tail else max(1, int(line_start or 1))
        last = int(line_end) if line_end is not None else None
        if last is not None and last < start:
            raise RuntimeFault("invalid_arguments", "line_end must be >= line_start")
        budget = int(budget or self.cfg.max_read_chars)
        room = self._room()
        if room is not None:
            # A direct call: lines count as the JSON they become, so the reply fits the room with its other keys.
            budget = max(1, min(budget, room - READ_REPLY_KEYS - fit.chars(str(target))))

        def cost(text):
            return len(text) + 1 if room is None else fit.chars(text) + 2
        max_lines = max_lines or MAX_READ_LINES
        try:
            with target.open("rb") as handle:
                first = handle.read(8192)
            _refuse_binary(first, encoding, "read")
            # -le/-be for plain utf-16/32, whose stream decoder fails on a
            # file without a mark; _split_bom drops one on line 1.
            codec = _file_codec(encoding, first)
            out, used, n, end, more = [], 0, 0, start - 1, False
            # The lines skipped before start, in case it is past the end.
            skipped = deque(maxlen=tail or PAST_END_LINES)
            # newline="\n": only LF ends a line, like ripgrep, so a
            # lone CR stays inside its line.
            with target.open("r", encoding=codec, errors="replace", newline="\n") as handle:
                while True:
                    line = handle.readline(budget + 1)
                    if not line:
                        break
                    n += 1
                    if n == 1:
                        line, _ = _split_bom(line)
                        if not line:
                            # Only a byte order mark: no lines at all.
                            n = 0
                            break
                    length, piece = len(line), line
                    if not line.endswith("\n"):
                        # Over-long line: skip the rest without
                        # holding it in memory, counting its length.
                        while rest := handle.readline(65536):
                            length, piece = length + len(rest), rest
                            if rest.endswith("\n"):
                                break
                    length -= len(piece) - len(piece.rstrip("\r\n"))
                    if n < start:
                        # Only what a numbered line shows: a tail read keeps
                        # up to MAX_READ_LINES of these.
                        skipped.append((n, line.rstrip("\r\n")[:MAX_LINE_CHARS], length))
                        continue
                    text = _numbered(n, line.rstrip("\r\n"), length, budget, room is not None)
                    if out and (len(out) >= max_lines or used + cost(text) > budget):
                        more = True
                        break
                    out.append(text)
                    used += cost(text)
                    end = n
                    if last is not None and n >= last:
                        more = bool(handle.read(1))
                        break
        except OSError as e:
            _fs_error("read", target, e)
        if not more and start > max(n, 1):
            # Show where the file ends, newest lines kept within budget.
            for number, line, length in reversed(skipped):
                text = _numbered(number, line.rstrip("\r\n"), length, budget, room is not None)
                if out and used + cost(text) > budget:
                    break
                out.insert(0, text)
                used += cost(text)
            if tail:
                wanted = min(tail, n)
                result = {"path": str(target), "content": "\n".join(out), "line_start": n - len(out) + 1 if n else 0,
                          "line_end": n, "truncated": len(out) < wanted, "total_lines": n}
                if result["truncated"]:
                    limit = ("one reply (max_reply_chars)" if room is not None and budget < int(self.cfg.max_read_chars)
                             else "max_read_chars")
                    result["note"] = f"Only the last {len(out)} of the {wanted} lines asked for fit in {limit}."
                return result
            return {"path": str(target), "content": "\n".join(out),
                    "line_start": n - len(out) + 1 if n else 0, "line_end": n, "truncated": False, "total_lines": n,
                    "note": f"line_start {start} is past the end; the file has {n} lines."
                            + (f" Showing its last {len(out)}." if out else "")}
        result = {"path": str(target), "content": "\n".join(out), "line_start": start,
                  "line_end": end, "truncated": more}
        if more:
            result["next_line"] = end + 1
        else:
            result["total_lines"] = n
        return result

    @staticmethod
    def _read_text(target, encoding):
        """Read a file as text, line endings untouched, plus its dominant
        ending, whether it starts with a byte order mark (removed), and
        the codec to write it back with (see _file_codec)."""
        raw = target.read_bytes()
        codec = _file_codec(encoding, raw[:4])
        try:
            text, bom = _split_bom(raw.decode(codec))
        except UnicodeDecodeError as e:
            hint = _wide_hint(raw[:4])
            if hint and not hint.endswith(_codec_name(encoding)[:6]):
                raise RuntimeFault("binary_file", f"Binary file edit is not supported{hint}") from None
            if hint or _wide_unit(encoding) > 1:
                # Already the codec the mark names, or a wide one without
                # a mark: the file itself is bad.
                raise RuntimeFault("binary_file", f"File is not valid {encoding}, so it cannot be edited: "
                                                  f"{e.reason} at byte {e.start}") from None
            raise
        return text, _detect_eol(text), bom, codec

    @staticmethod
    def _apply_edits(original, eol, edits, mismatch):
        """Apply (old, new, expected, exact_only) edits in order, all-or-nothing.

        Edit strings arrive with LF line breaks. The LF-normalized view
        is what the agent reads, so matches are found there (exactly, or
        through the fallback tiers of _find_spans) and decide counts and
        errors. Each match is mapped back to the file text as-is and
        replaced there with new_text in the dominant line ending, so
        untouched bytes (mixed endings, stray CRs) stay exact and a
        match never splits a CRLF pair. When that would give a different
        result in the LF view, the normalized result is written back
        with the dominant ending instead.
        Returns (content, counts, tiers, eol_for_write), tiers naming how
        each edit matched; mismatch(index, expected, found, hint) builds
        the error when the LF view does not match. found is a count, or
        the per-tier summary ("0 exact, 2 ignoring typography, ...") when
        a fallback tier found the wrong number; hint is _miss_hint's
        closest lines or _fallback_miss's match lines.
        """
        view, exact = _lf(original), original
        counts, tiers = [], []
        # Line numbers in old_text come from a read taken before the
        # call. An edit that changes the line count shifts the lines
        # from where it starts on; lines above it stay as read. So an
        # old_text that reads as numbered lines reaching the first
        # shifted line is refused, whatever it would match (checking it
        # against the edited text could pick another line). Above it, one
        # whose numbered lines matched the file at the start of the call
        # but no longer do (an earlier edit changed them) is refused too.
        start, shifted = view, None
        for index, (old, new, expected, exact_only) in enumerate(edits):
            numbered = _split_numbered(old) if expected == 1 and not exact_only else None
            if numbered is not None and shifted is not None and numbered[0] + len(numbered[1]) - 1 >= shifted:
                raise RuntimeFault("content_mismatch", f"edits[{index}]: " + NUMBERED_SHIFT_HINT.format(line=shifted))
            if numbered is not None and index and _numbered_span(start, old) and not _numbered_span(view, old):
                raise RuntimeFault("content_mismatch", f"edits[{index}]: " + NUMBERED_CHANGED_HINT)
            spans, tier, tried = _find_spans(view, old, new, expected, exact_only)
            if tier == "numbered_clash":
                found, hint = _clash_miss(view, spans[0], tried[0][1])
                raise RuntimeFault("content_mismatch", ("" if len(edits) == 1 else f"edits[{index}]: ") +
                                   f"old_text matched {found}." + hint)
            if tier is None:
                found = len(spans)
                if any(matches for _, matches in tried):
                    found, hint = _fallback_miss(view, found, tried)
                else:
                    hint = _miss_hint(view, old, new, found, expected)
                if not found and _split_numbered(old, consecutive=False) is not None:
                    hint = NUMBERED_HINT + hint
                raise mismatch(index, expected, found, hint)
            if tier == "line_numbers":
                stripped = _strip_numbers(new)
                if stripped is None:
                    raise RuntimeFault("invalid_arguments", ("" if len(edits) == 1 else f"edits[{index}]: ") +
                                       "old_text matched by its line numbers, so new_text lines must all have "
                                       "the N<TAB> line-number prefix or none")
                new = stripped
            if exact is not None:
                written = new.replace("\n", "\r\n") if eol == "\r\n" else new
                exact = _replace_spans(exact, _source_spans(exact, spans), written)
            before = view
            view = _replace_spans(view, spans, new)
            if view.count("\n") != before.count("\n"):
                line = before.count("\n", 0, spans[0][0]) + 1
                shifted = line if shifted is None else min(shifted, line)
            if exact is not None and _lf(exact) != view:
                exact = None
            counts.append(len(spans))
            tiers.append(tier)
        if exact is not None:
            return exact, counts, tiers, None
        return view, counts, tiers, eol

    @staticmethod
    def _atomic_write(target, data, encoding, eol=None, bom=False):
        """Write data atomically and return the bytes written.

        eol "\n" or "\r\n" normalizes every line ending to it; None
        writes data verbatim. bom puts a byte order mark first. Bytes
        are written directly, so Python never translates LF to the
        platform line ending.
        """
        if eol is not None:
            data = _lf(data)
            if eol == "\r\n":
                data = data.replace("\n", "\r\n")
        if bom:
            data = BOM + data
        name = _codec_name(encoding)
        if name in ("utf-16", "utf-32") and data.startswith(BOM):
            # The plain codec adds a mark of its own; -le writes this one only.
            encoding = f"{name}-le"
        raw = data.encode(encoding)
        fd, temp = tempfile.mkstemp(prefix=".localforge-", dir=target.parent)
        os.close(fd)
        try:
            Path(temp).write_bytes(raw)
            # Antivirus or another program may hold the file for a moment; a real lock still fails fast.
            _replace_retrying(temp, target, WRITE_RETRY_SECONDS, 0.1)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
        return len(raw)

    def search(self, query=None, path=".", glob=None, exclude=None, case_sensitive=False,
               max_results=200, files_only=False, fixed_string=True, context_lines=0,
               include_hidden=False, max_file_size_bytes=1_000_000, cwd=None, count=False, multiline=False,
               offset=None, sort="path", max_per_file=None):
        if int(max_file_size_bytes) <= 0:
            raise RuntimeFault("invalid_arguments", "max_file_size_bytes must be positive")
        if count and files_only:
            raise RuntimeFault("invalid_arguments", "count and files_only do not go together: count lists files with "
                                                    "their match counts, files_only lists files only.")
        if count and max_per_file is not None:
            raise RuntimeFault("invalid_arguments", "count and max_per_file do not go together: count counts every "
                                                    "matching line in each file.")
        if offset is not None and int(offset) < 0:
            raise RuntimeFault("invalid_arguments", "offset must be 0 or more")
        if max_per_file is not None and int(max_per_file) < 1:
            raise RuntimeFault("invalid_arguments", "max_per_file must be 1 or more")
        if sort not in ("path", "mtime"):
            raise RuntimeFault("invalid_arguments", "sort must be path or mtime")
        newest = sort == "mtime"
        if newest and not files_only:
            raise RuntimeFault("invalid_arguments", "sort mtime lists files newest first, so it needs files_only.")
        count = bool(count)
        start = int(offset or 0)
        # Engine options beyond the shared positional ones.
        opts = {"count": count, "multiline": bool(multiline), "per_file": None if max_per_file is None else int(max_per_file)}
        # Path order for offset paging; a single file's matches are in it already.
        ordered = offset is not None and not newest
        context = 0 if count else max(0, min(int(context_lines or 0), 5))
        # files_only with a query lists the files whose content matches, like rg -l: one match per
        # file, so max_results counts files. An empty query counts as none.
        by_content = bool(files_only) and bool(query)
        names_only = bool(files_only) and not by_content
        if names_only:
            query = None
        if by_content:
            context = 0
        applied = list(dict.fromkeys([*(exclude or []), *DEFAULT_EXCLUDES]))
        # Read the cwd once: a parallel set_cwd must not change the
        # base between resolving the root and shortening result paths.
        base = self._call_cwd(cwd)
        root, note = self._resolve_existing(path, "read", retry=True, cwd=base)
        maximum = max(1, min(int(max_results), MAX_SEARCH_RESULTS))
        # Paging: the engine finds the skipped ones too, in path order, then they are cut off;
        # newest first needs every file before it can sort.
        want = sys.maxsize if newest else maximum if offset is None or count else start + maximum
        rg = find_rg()
        if root.is_file():
            if rg:
                out = self._search_rg_file(rg, root, query, case_sensitive, want, names_only, fixed_string, context, applied,
                                           first_only=by_content, **opts)
            else:
                out = self._search_python_file(root, query, case_sensitive, want, names_only, fixed_string, context,
                                               int(max_file_size_bytes), applied, first_only=by_content, **opts)
        elif not root.is_dir():
            raise RuntimeFault("not_directory", f"Not a directory: {root}")
        elif rg:
            out = self._search_rg(rg, root, query, glob or [], applied, case_sensitive, want, names_only, fixed_string,
                                  context, bool(include_hidden), first_only=by_content, ordered=ordered, **opts)
        else:
            out = self._search_python(root, query, glob or [], applied, case_sensitive, want, names_only, fixed_string,
                                      context, int(max_file_size_bytes), bool(include_hidden), first_only=by_content,
                                      ordered=ordered, **opts)
        if count:
            counts = sorted(({"path": p, "count": n} for p, n in out.pop("counts", {}).items()),
                            key=lambda c: (-c["count"], c["path"]))
            out.pop("results", None)
            out.update(counts=counts[start:start + maximum], total=sum(c["count"] for c in counts), files=len(counts),
                       truncated=len(counts) > start + maximum)
        elif newest:
            # Path order breaks ties: ripgrep lists files in no stable order, so equal mtimes could swap between pages.
            found = sorted(out["results"], key=lambda e: (-_mtime(e["path"]), _path_order(e["path"])))
            out.update(results=found[start:start + maximum], truncated=len(found) > start + maximum)
        elif offset is not None:
            out["results"] = out["results"][start:]
        if offset is not None:
            out["offset"] = start  # where this page starts, so a page cut again later can say where the next one does
        if out.get("incomplete") or out.get("exit_code") not in (None, 0, 1, 2):
            # ripgrep stopped early (see error): matches may be missing, so no next page. Exit 2 (files it
            # could not read, see error) skips the same files on every page, so paging still holds, unless
            # it came without the closing summary.
            out["incomplete"] = True
        elif offset is not None and out.get("truncated"):
            out["next_offset"] = start + maximum
        elif out.get("truncated"):
            # A hint, not a note: a note on a cut page means something else (over the cap, rg -l mode).
            unit, order = _page_words(count, files_only, newest)
            out["hint"] = f"Pass offset 0, then each next_offset, to page through every {unit} in {order}."
        if not count and not names_only:
            self._group_by_file(out)
        more = set(out.pop("more_in_file", ()))
        for entry in out.get("results", []):
            if entry["path"] in more:
                entry["more_in_file"] = True
        if int(max_results) > MAX_SEARCH_RESULTS and out.get("truncated"):
            order = ("the files with the most matches" if count else "the newest files" if newest else
                     "the first ones in path order" if offset is not None else
                     "the first ones in file order (spread across files when several match)")
            out = self._noted(out, f"max_results {int(max_results)} is over the cap of {MAX_SEARCH_RESULTS}, so this page "
                                   f"holds {MAX_SEARCH_RESULTS}: {order}. Split the search by path, glob or time range "
                                   "for the rest.")
        if by_content:
            for entry in out["results"]:
                entry.pop("matches", None)
            out = self._noted(out, "files_only with a query lists the files whose content matches, one entry "
                                   "per file (like rg -l).")
        # With require_absolute_paths, edits must name absolute paths; absolute hits keep them the file that was read.
        if not self.cfg.require_absolute_paths:
            out = self._short_paths(base, out)
        # applied_excludes says what was left out: shown for the caller's own exclude, or when nothing was found.
        if not exclude and (out.get("results") or out.get("counts")):
            out.pop("applied_excludes", None)
        room = self._room()
        if room is not None:
            out = self._search_page(out, room - READ_REPLY_KEYS, start, offset is not None,
                                    *_page_words(count, files_only, newest))
        return self._noted(out, note)

    def _search_page(self, out, budget, start, paged, unit, order):
        """out, a search reply, cut to the matches (or files) that fit budget JSON characters, with next_offset or a
        hint for paging them all: a direct call's room, or a multi_search entry's share of it."""
        if fit.size(out) <= budget:
            return out
        key = "counts" if "counts" in out else "results"
        grouped = key == "results" and any("matches" in entry for entry in out["results"])
        items = ([{"path": entry["path"], **match} for entry in out["results"] for match in entry["matches"]]
                 if grouped else out[key])
        more = {entry["path"] for entry in out["results"] if entry.get("more_in_file")} if grouped else set()
        found = out.get("total_matches", out.get("total_matches_at_least", out.get("files", len(items))))

        def page(count):
            if not grouped:
                return items[:count]
            # Spread again over the files, as the page was, unless it is a page in path order.
            picked = items[:count] if paged else _spread_page(items, count, len(items))["results"]
            entries = self._group_by_file({"results": [dict(match) for match in picked]})["results"]
            for entry in entries:
                if entry["path"] in more:
                    entry["more_in_file"] = True
            return entries

        low, high = 1, max(1, len(items) - 1)
        while low < high:
            middle = (low + high + 1) // 2
            if fit.size({**out, key: page(middle)}) <= budget:
                low = middle
            else:
                high = middle - 1
        out = {**out, key: page(low), "truncated": True}
        if grouped and fit.size(out) > budget:
            # Not even one match fits: its context lines, then its text, are cut so the page still moves on.
            entry = out[key][0]
            first = entry["matches"][0]
            entry["matches"] = [fit.cut_match(first, budget - fit.size(out) + fit.size(first))]
        if "match_count" in out:
            out["match_count"] = low
        if grouped and "total_matches" not in out and "total_matches_at_least" not in out:
            out["total_matches"] = len(items)
        if not paged:
            out["hint"] = (f"Pass offset 0, then each next_offset, with max_results {low}, to page through every "
                           f"{unit} in {order}.")
        elif not out.get("incomplete") and (low < len(items) or "next_offset" in out):
            out["next_offset"] = start + low
        room = self._room()
        why = (f"This entry's share of one reply ({room} characters at most) is {budget} characters"
               if room is not None and budget < room - READ_REPLY_KEYS else f"One reply holds at most {room} characters")
        return self._noted(out, f"{why}, so this page has {low} of the "
                                f"{found} {'matches' if unit == 'match' else 'files'} found.")

    @staticmethod
    def _group_by_file(out):
        """One entry per file holding its matches, not the path on every match.

        Saves tokens on files with many hits; match_count is the total.
        """
        grouped = {}
        for entry in out["results"]:
            grouped.setdefault(entry.pop("path"), []).append(entry)
        out["results"] = [{"path": path, "matches": matches} for path, matches in grouped.items()]
        out["match_count"] = sum(len(matches) for matches in grouped.values())
        return out

    @staticmethod
    def _short_paths(base, out):
        """Show result paths relative to the runtime cwd when under it.

        Filesystem tools resolve relative paths against the same cwd,
        so the short form stays usable and saves tokens per match.
        """
        for entry in [*out.get("results", []), *out.get("counts", [])]:
            try:
                entry["path"] = str(Path(entry["path"]).relative_to(base))
            except (KeyError, TypeError, ValueError):
                pass
        return out

    def multi_search(self, searches, invalid=None, ranges=False, range_pad=3, range_gap=5, max_ranges=20, range_text=False):
        """Run several independent searches in parallel within one tool call.

        Clients that issue one tool call per model round-trip use this to
        fan out multiple queries without paying a round-trip per search.
        Each entry takes the same arguments as the search tool plus an
        optional label; failures are isolated per entry. invalid maps an
        entry index to its argument error (found by the server), which
        that entry reports instead of running. ranges merges every entry's
        matches into ranked line ranges (see _ranges).
        """
        if not isinstance(searches, list) or not searches:
            raise RuntimeFault("invalid_arguments",
                               "multi_search requires a non-empty searches array, "
                               "e.g. {\"searches\": [{\"query\": \"todo\"}]}")
        if len(searches) > MAX_BATCH_SEARCHES:
            raise RuntimeFault("invalid_arguments",
                               f"multi_search accepts at most {MAX_BATCH_SEARCHES} searches")
        if not 0 <= int(range_pad) <= 200 or int(range_gap) < 0 or int(max_ranges) < 1:
            raise RuntimeFault("invalid_arguments", "range_pad must be 0 to 200, range_gap 0 or more, max_ranges 1 or more")
        specs = []
        for index, spec in enumerate(searches):
            if not isinstance(spec, dict):
                raise RuntimeFault("invalid_arguments",
                                   f"searches[{index}] must be an object with "
                                   "the search tool's arguments")
            specs.append(dict(spec))
        if ranges:
            # Ranges are made from matched lines, which these entries don't return.
            invalid = {**{index: "count and files_only entries can't make ranges" for index, spec in enumerate(specs)
                          if spec.get("count") or spec.get("files_only")}, **(invalid or {})}
        results: list[dict] = [None] * len(specs)
        bases = [None] * len(specs)

        def run(index, spec):
            label = spec.pop("label", None)
            if index in (invalid or {}):
                # A string is an argument error; a dict is a whole fault payload (relative_path, say).
                error = invalid[index]
                results[index] = {"index": index, "label": label, "error": error if isinstance(error, dict)
                                  else {"code": "invalid_arguments", "message": error}}
                return
            try:
                if ranges:
                    # Read once, as the entry runs: a set_cwd after it must not move where its paths point.
                    base = self._call_cwd(spec.get("cwd"))
                    bases[index] = base
                    spec = {**spec, "cwd": str(base)}
                results[index] = {"index": index, "label": label, **self.search(**spec)}
            except Exception as e:
                payload = e.as_dict() if isinstance(e, RuntimeFault) else {
                    "code": "invalid_arguments", "message": str(e)}
                results[index] = {"index": index, "label": label, "error": payload}

        workers = min(len(specs), BATCH_SEARCH_WORKERS)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run, index, spec) for index, spec in enumerate(specs)]
            for future in futures:
                future.result()
        if ranges:
            return self._ranges(results, bases, int(range_pad), int(range_gap), int(max_ranges), bool(range_text))
        room = self._room()
        if room is not None:
            # The entries share the room: those under the level stay whole, the rest hold the matches that fit it.
            whole, budget = list(results), room - READ_REPLY_KEYS
            for _ in range(4):
                sizes = [fit.size(entry) for entry in whole]
                excess = sum(sizes) + len(whole) - budget
                if excess <= 0:
                    break
                share = fit.level(sizes, excess)
                results = [entry if size <= share or "error" in entry else self._search_page(
                    entry, share, int(spec.get("offset") or 0), spec.get("offset") is not None,
                    *_page_words(spec.get("count"), spec.get("files_only"), spec.get("sort") == "mtime"))
                    for entry, size, spec in zip(whole, sizes, specs)]
                over = fit.size({"results": results}) - (room - READ_REPLY_KEYS)
                if over <= 0:
                    break
                budget -= over + 100
        return {"results": results}

    def _ranges(self, results, bases, pad, gap, most, with_text):
        """multi_search's ranges: every match as [line - pad, end + pad], merged per file when
        they overlap or are at most gap lines apart, ranked by how many searches hit them, then
        hits, path and start. Entries keep only their counts and errors. bases holds the folder
        each entry's relative paths resolve against."""
        spans, names, incomplete = {}, {}, False
        for entry in results:
            # Keyed by real path: one relative path from two cwds is two files, two spellings of one file one.
            for found in entry.get("results") or []:
                file = Path(bases[entry["index"]], found["path"]).resolve()
                names.setdefault(file, found["path"])
                for match in found.get("matches") or []:
                    first, last = max(1, match["line"] - pad), match.get("end_line", match["line"]) + pad
                    spans.setdefault(file, []).append((first, last, entry["index"]))
            # ripgrep stopped early on an entry: ranges may be missing, even when it found none.
            incomplete = incomplete or bool(entry.get("incomplete"))
        merged = []  # (file, range): the file stays out of what the caller gets
        for file, items in spans.items():
            items.sort()
            for first, last, index in items:
                # first - end - 1 lines lie between them: adjacent ranges merge even with range_gap 0.
                if merged and merged[-1][0] == file and first - merged[-1][1]["end"] - 1 <= gap:
                    r = merged[-1][1]
                    r["end"] = max(r["end"], last)
                    r["hits"] += 1
                    r["searches"].add(index)
                else:
                    merged.append((file, {"path": names[file], "start": first, "end": last, "hits": 1, "searches": {index}}))
        merged.sort(key=lambda m: (-len(m[1]["searches"]), -m[1]["hits"], m[1]["path"], m[1]["start"]))
        labels = [entry["label"] for entry in results]
        for _, r in merged:
            r["searches"] = [index if labels[index] is None else labels[index] for index in sorted(r["searches"])]
        shown = merged[:most]
        out = {"ranges": [r for _, r in shown], "total_ranges": len(merged),
               "results": [{key: entry[key] for key in ("index", "label", "match_count", "error", "truncated", "incomplete")
                            if key in entry and (key not in ("truncated", "incomplete") or entry[key])} for entry in results]}
        if incomplete:
            out["incomplete"] = True
        if with_text:
            # One read per file, keeping only the lines its ranges cover.
            room = self._room()
            # A direct call: the text that fits the room with the ranges, counted as JSON.
            budget = RANGE_TEXT_CHARS if room is None else max(
                0, min(RANGE_TEXT_CHARS, room - READ_REPLY_KEYS - fit.size(out) - 12 * len(shown)))
            windows = {}
            for file, r in shown:
                windows.setdefault(file, []).append((r["start"], r["end"]))
            read = {file: _file_lines(file, sorted(wins), budget) for file, wins in windows.items()}
            left, bare = budget, 0
            for file, r in shown:
                got = read[file]
                if got is None or got.get(r["start"], "") is None:
                    # Gone or unreadable since the search, or past what the budget let in: no text rather than
                    # an empty or partial one.
                    bare += 1
                    continue
                lines = [got[n] for n in range(r["start"], r["end"] + 1) if n in got]
                text = "\n".join(f"{n}\t{line}" for n, line in enumerate(lines, r["start"]))
                cost = len(text) if room is None else fit.chars(text)
                if cost > left:
                    # Too long for what is left: a smaller range after it may still fit.
                    bare += 1
                    continue
                r["text"], left = text, left - cost
                if lines:
                    r["end"] = r["start"] + len(lines) - 1  # the file may end before the padding does
            if bare:
                out = self._noted(out, f"{bare} of the ranges came back without text (range_text holds about "
                                       f"{budget} characters in all, or the file could not be read or is binary); "
                                       "read those with filesystem read.")
        return out

    @staticmethod
    def _rg_error(result, cap=500):
        if result.returncode in (0, 1):
            return None
        text = (result.stderr or "").strip()
        return text[:cap] if text else f"ripgrep exited with code {result.returncode}"

    def _run_rg(self, command, cwd=None):
        try:
            result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=RG_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
                                    env=safe_environment(self.cfg))
        except subprocess.TimeoutExpired:
            raise _search_timed_out() from None
        # A bad -g glob stops ripgrep before it searches anything: an argument error, as a bad regex is.
        if (result.returncode == 2 and not result.stdout
                and (result.stderr or "").startswith("rg: error parsing glob '")):
            raise RuntimeFault("invalid_arguments", f"Invalid glob: {self._rg_error(result)}")
        return result

    def _run_rg_regex(self, command, out_note, cwd=None):
        """Run a content search; a regex ripgrep's default engine rejects
        but PCRE2 handles (look-around, backreferences: ripgrep then
        suggests --pcre2) is run again with --pcre2, and out_note gets
        a note saying so. A pattern neither engine compiles is refused
        with invalid_arguments, as the Python engine does. Returns the
        result to report."""
        result = self._run_rg(command, cwd=cwd)
        if result.returncode == 2 and "--pcre2" in (result.stderr or "") and "-F" not in command:
            retry = self._run_rg([command[0], "--pcre2", *command[1:]], cwd=cwd)
            err = retry.stderr or ""
            if "pcre2 is not available" in err.lower():
                out_note.append("The regex needs look-around or backreferences, but this ripgrep build has no "
                                "PCRE2 (PCRE2 unavailable); rewrite it without them.")
            # Exit 2 without a compile error: the search ran, some files could not be read or matched.
            elif not _compile_failed(retry):
                out_note.append("The regex needs look-around or backreferences, so it ran with ripgrep's --pcre2.")
                return retry
            else:
                # PCRE2 failed too: its error names the real cause, not the first engine's "use --pcre2".
                raise RuntimeFault("invalid_arguments", f"Invalid regex: {self._rg_error(retry)} (also tried --pcre2)")
        if _compile_failed(result):
            raise RuntimeFault("invalid_arguments", " ".join([f"Invalid regex: {self._rg_error(result)}", *out_note]))
        return result

    def _run_rg_capped(self, command, query, target, first_only, per_file, multiline, counting, cwd=None):
        """Finish a content search's command with its per-file cap, run it, and parse its --json events.
        Returns (result, notes, events, cut): events is None when counting (--count output), cut the
        paths max_per_file cut."""
        # Never -m with -U: ripgrep 15.1.0's --json then panics and loses every match; _cap_events caps those.
        if multiline:
            command += ["-U", "--multiline-dotall"]
        else:
            # A line ends before its CR too, as in the Python engine: foo$ matches on a CRLF file. Not with -U,
            # where the Python engine's $ ends a line before LF only.
            command.append("--crlf")
            if first_only:
                # One match per file: the caller lists files, like rg -l.
                command += ["-m", "1"]
            elif per_file:
                # One more than the cap: the extra match shows that the file has more (see _cap_events).
                command += ["-m", str(per_file + 1)]
        # -e: a query starting with - (--verbose, -1) is a pattern, not an option.
        command += ["-e", query, str(target)]
        notes = []
        result = self._run_rg_regex(command, notes, cwd=cwd)
        if counting:
            return result, notes, None, set()
        events = []
        for line in result.stdout.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        cut = _cap_events(events, 1 if first_only else per_file)
        # A file list has no more_in_file.
        return result, notes, events, set() if first_only else cut

    def _search_rg(self, rg, root, query, includes, excludes, case_sensitive, maximum, files_only, fixed_string, context, include_hidden,
                   first_only=False, count=False, multiline=False, ordered=False, per_file=None):
        command = [rg]
        if include_hidden:
            command.append("--hidden")
        # A lone / names no file: ripgrep 16 and the Python engine ignore it, but 15.1.0 (Quick's) then lists nothing.
        for pattern in (p for p in includes if p != "/"):
            command += ["-g", pattern]
        for pattern in excludes:
            command += ["-g", "!" + pattern]
        if files_only:
            command += ["--files", str(root)]
            # cwd=root: ripgrep matches globs with a folder against the
            # path relative to its working directory, not the search root.
            result = self._run_rg(command, cwd=str(root))
            paths = result.stdout.splitlines()
            if ordered:
                paths.sort(key=_path_order)
            out = {"engine": "ripgrep", "results": [{"path": p} for p in paths[:maximum]],
                    "exit_code": result.returncode, "truncated": len(paths) > maximum,
                    "applied_excludes": excludes}
            err = self._rg_error(result)
            if err is not None:
                out["error"] = err
            return out
        if query is None:
            raise RuntimeFault("invalid_arguments", "Content search requires query")
        command += ["--count", "-H"] if count and not multiline else ["--json"]
        if fixed_string:
            command.append("-F")
        if not case_sensitive:
            command.append("-i")
        if context > 0:
            command += ["-C", str(context)]
        result, notes, events, cut = self._run_rg_capped(command, query, root, first_only, per_file, multiline,
                                                         count and not multiline, cwd=str(root))
        if count and not multiline:
            return self._rg_counts(result, notes, excludes)
        if count:
            return self._rg_counts(result, notes, excludes, events)
        # Up to max_results per file and SEARCH_SPREAD_FACTOR times that in
        # all, so a cut page can be spread across files; ripgrep's output
        # is read whole, so the total is exact.
        if ordered:
            # ripgrep searches files in parallel: sort the match events into path order, build only the page's.
            page = set(sorted((i for i, event in enumerate(events) if event.get("type") == "match"),
                              key=lambda i: _path_order(_rg_text(events[i]["data"]["path"])))[:maximum])
            matches = sorted(self._rg_matches(events, maximum, context, multiline=multiline, only=page),
                             key=lambda m: _path_order(m["path"]))
        else:
            matches = self._rg_matches(events, maximum * SEARCH_SPREAD_FACTOR, context, per_file=maximum, multiline=multiline)
        total = sum(1 for event in events if event.get("type") == "match")
        out = {"engine": "ripgrep", **_spread_page(matches, maximum, total), "more_in_file": sorted(cut), "exit_code": result.returncode,
               "applied_excludes": excludes}
        if _rg_stopped(result, events):
            out["incomplete"] = True
        if notes:
            out["note"] = notes[0]
        err = self._rg_error(result)
        if err is not None:
            out["error"] = err
        return out

    @staticmethod
    def _rg_counts(result, notes, excludes, events=None):
        """A count search's result: {path: matching lines} from rg --count's path:N lines, or from
        the match events of a multiline search (one per block of consecutive matching lines), where
        --count counts the matches in one block apart but a page shows them as one."""
        counts = {}
        for event in events or []:
            if event.get("type") == "match":
                path = _rg_text(event["data"]["path"])
                counts[path] = counts.get(path, 0) + 1
        for line in result.stdout.splitlines() if events is None else []:
            # rpartition: a Windows path has a colon of its own.
            path, _, number = line.rpartition(":")
            if path and number.isdigit():
                counts[path] = int(number)
        out = {"engine": "ripgrep", "counts": counts, "exit_code": result.returncode, "applied_excludes": excludes}
        if events is not None and _rg_stopped(result, events):
            out["incomplete"] = True
        if notes:
            out["note"] = notes[0]
        err = Capabilities._rg_error(result)
        if err is not None:
            out["error"] = err
        return out

    @staticmethod
    def _rg_matches(events, maximum, context, per_file=None, multiline=False, only=None):
        matches, seen = [], {}
        for i, event in enumerate(events):
            # only: the indexes of the match events to build (an offset page).
            if event.get("type") != "match" or (only is not None and i not in only):
                continue
            data = event["data"]
            path = _rg_text(data["path"])
            seen[path] = seen.get(path, 0) + 1
            if per_file is not None and seen[path] > per_file:
                continue
            text = _rg_lines(data)
            entry = {"path": path, "line": data["line_number"], "text": _cap_line(text)}
            if multiline:
                entry["end_line"] = data["line_number"] + text.count("\n")
            if context > 0:
                entry["before"] = Capabilities._rg_context(events, i, -1, context)
                entry["after"] = Capabilities._rg_context(events, i, 1, context)
            matches.append(entry)
            if len(matches) >= maximum:
                break
        return matches

    @staticmethod
    def _rg_context(events, i, step, limit):
        # Walk neighboring context and match lines, like the Python
        # engine; begin/end events mark a file boundary, so context
        # never bleeds into another file.
        lines, j = [], i + step
        while 0 <= j < len(events) and len(lines) < limit and events[j].get("type") in ("context", "match"):
            data = events[j]["data"]
            # A multiline match seen as context holds several lines: each gets its own number.
            block = [f"{n}\t{_cap_line(line)}" for n, line in enumerate(_rg_lines(data).split("\n"), data["line_number"])]
            lines += block if step > 0 else block[::-1]
            j += step
        lines = lines[:limit]
        return lines[::-1] if step < 0 else lines

    def _search_rg_file(self, rg, target, query, case_sensitive, maximum, files_only, fixed_string, context, applied,
                        first_only=False, count=False, multiline=False, per_file=None):
        if files_only:
            return {"engine": "ripgrep", "results": [{"path": str(target)}], "exit_code": 0, "truncated": False, "applied_excludes": applied}
        if query is None:
            raise RuntimeFault("invalid_arguments", "Content search requires query")
        command = [rg, "--count", "-H"] if count and not multiline else [rg, "--json"]
        if fixed_string:
            command.append("-F")
        if not case_sensitive:
            command.append("-i")
        if context > 0:
            command += ["-C", str(context)]
        result, notes, events, cut = self._run_rg_capped(command, query, target, first_only, per_file, multiline,
                                                         count and not multiline)
        if count and not multiline:
            return self._rg_counts(result, notes, applied)
        if count:
            return self._rg_counts(result, notes, applied, events)
        matches = self._rg_matches(events, maximum, context, multiline=multiline)
        total = sum(1 for event in events if event.get("type") == "match")
        out = {"engine": "ripgrep", **_spread_page(matches, maximum, total), "more_in_file": sorted(cut), "exit_code": result.returncode,
               "applied_excludes": applied}
        if _rg_stopped(result, events):
            out["incomplete"] = True
        if notes:
            out["note"] = notes[0]
        err = self._rg_error(result)
        if err is not None:
            out["error"] = err
        return out

    def _search_python_file(self, target, query, case_sensitive, maximum, files_only, fixed_string, context, max_size, applied,
                            first_only=False, count=False, multiline=False, per_file=None):
        if files_only:
            return {"engine": "python", "results": [{"path": str(target)}], "truncated": False, "applied_excludes": applied}
        if query is None:
            raise RuntimeFault("invalid_arguments", "Content search requires query")
        try:
            if target.stat().st_size > max_size:
                return {"engine": "python", "results": [], "truncated": False, "applied_excludes": applied}
        except OSError:
            return {"engine": "python", "results": [], "truncated": False, "applied_excludes": applied}
        return self._search_python(target, query, [], applied, case_sensitive, maximum, False, fixed_string, context, max_size, True,
                                   first_only=first_only, count=count, multiline=multiline, per_file=per_file)

    @staticmethod
    def _compile_fallback(query, fixed_string, case_sensitive, multiline=False):
        if fixed_string and not multiline:
            return None
        flags = (0 if case_sensitive else re.IGNORECASE) | (re.MULTILINE | re.DOTALL if multiline else 0)
        try:
            return re.compile(re.escape(query) if fixed_string else query, flags)
        except re.error as e:
            raise RuntimeFault("invalid_arguments", f"Invalid regex: {e}") from e

    @staticmethod
    def _python_hits(text, lines, pattern, query, case_sensitive, multiline):
        """(first line, last line, text) per match in a file, like ripgrep's match events."""
        if not multiline:
            for number, line in enumerate(lines, 1):
                if pattern is not None:
                    matched = pattern.search(line) is not None
                elif case_sensitive:
                    matched = query in line
                else:
                    matched = query.lower() in line.lower()
                if matched:
                    yield number, number, line
            return
        # The whole text, CRs kept, as ripgrep -U sees it; line numbers from the LF offsets.
        starts = [0, *(m.end() for m in re.finditer("\n", text))]
        first = last = None
        for m in pattern.finditer(text):
            start = bisect.bisect_right(starts, m.start())
            end = max(start, bisect.bisect_right(starts, m.end() - 1))
            if first is not None and start <= last + 1:
                # Matches on the same or consecutive lines are one block, as ripgrep reports them.
                last = max(last, end)
                continue
            if first is not None:
                yield first, last, "\n".join(lines[first - 1:last])
            first, last = start, end
        if first is not None:
            yield first, last, "\n".join(lines[first - 1:last])

    @staticmethod
    def _search_python(root, query, includes, excludes, case_sensitive, maximum, files_only, fixed_string, context, max_size, include_hidden,
                       first_only=False, count=False, multiline=False, ordered=False, per_file=None):
        results, counts, more = [], {}, set()
        pattern = Capabilities._compile_fallback(query, fixed_string, case_sensitive, multiline) if query is not None else None
        include_res = [r for r in (_glob_regex(p, folders=False) for p in includes) if r is not None]
        excluded = [r for r in (_glob_regex(p) for p in excludes) if r is not None]
        # One combined regex: one match per path instead of one per exclude.
        exclude_re = re.compile("|".join(f"(?:{r.pattern})" for r in excluded)) if excluded else None
        # Content: up to maximum per file, SEARCH_SPREAD_FACTOR times that
        # in all (see _spread_page), every match counted until one would
        # go past that bound (stopped: the total is then a lower bound).
        # Files: one extra marks a cut page.
        limit = maximum + 1 if files_only else maximum if ordered else maximum * SEARCH_SPREAD_FACTOR
        counted, stopped = 0, False
        # Same limit as ripgrep: an unbounded walk outlives Quick's 300 s cutoff.
        deadline = time.monotonic() + RG_TIMEOUT_SECONDS
        def walk():
            # root is a file for a single-file search: read only that file.
            if root.is_file():
                yield root
                return
            # Prune skipped folders instead of walking all of node_modules or
            # .git only to drop every file there. Files are still checked below.
            for folder, dirs, files in os.walk(root):
                base = Path(folder)
                rel = base.relative_to(root).as_posix()
                prefix = "" if rel == "." else rel + "/"
                dirs[:] = [d for d in dirs if (include_hidden or not d.startswith(".")) and not (
                    exclude_re is not None and (exclude_re.fullmatch(prefix + d) or exclude_re.fullmatch(prefix + d + "/")))]
                for name in files:
                    yield base / name

        # Paging sorts the whole walk into path order first; only the file reading stops once the page is full.
        for item in sorted(walk(), key=_path_order) if ordered else walk():
            if time.monotonic() > deadline:
                raise _search_timed_out()
            if not item.is_file():
                continue
            rel = item.name if item == root else item.relative_to(root).as_posix()
            if not include_hidden and any(part.startswith(".") for part in rel.split("/")):
                continue
            try:
                if item.stat().st_size > max_size:
                    continue
            except OSError:
                continue
            # Excludes follow .gitignore: a matching folder hides all it
            # holds. An explicit file path ignores them, as in ripgrep.
            if exclude_re is not None and item != root:
                segments = rel.split("/")
                ancestors = ("/".join(segments[:n]) for n in range(1, len(segments) + 1))
                if any(exclude_re.fullmatch(path) for path in ancestors):
                    continue
            if include_res and not any(r.fullmatch(rel) for r in include_res):
                continue
            if files_only:
                results.append({"path": str(item)})
                if len(results) >= limit:
                    break
            elif query is not None:
                try:
                    with item.open("rb") as handle:
                        head = handle.read(8192)
                        if b"\x00" in head:
                            continue
                        handle.seek(0)
                        data = handle.read(max_size + 1)
                    text = data.decode("utf-8", "replace")
                    # Split on LF only, like ripgrep, so a lone CR or a
                    # form feed does not shift line numbers.
                    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
                    if not text or text.endswith("\n"):
                        lines.pop()
                    kept = in_file = 0
                    hits = iter(Capabilities._python_hits(text, lines, pattern, query, case_sensitive, multiline))
                    for number, end, line in hits:
                        if per_file and in_file >= per_file:
                            more.add(str(item))
                            break
                        in_file += 1
                        counted += 1
                        if count:
                            counts[str(item)] = counts.get(str(item), 0) + 1
                            continue
                        if kept >= maximum:
                            continue
                        # Stopped early only when a match is left out.
                        if len(results) >= limit:
                            stopped = True
                            # ripgrep (-m per_file + 1) still sees this file's match past the cap: look for it too.
                            if per_file and in_file + sum(1 for _ in zip(range(per_file + 1 - in_file), hits)) > per_file:
                                more.add(str(item))
                            break
                        kept += 1
                        entry = {"path": str(item), "line": number, "text": _cap_line(line)}
                        if multiline:
                            entry["end_line"] = end
                        if context > 0:
                            entry["before"] = [f"{n}\t{_cap_line(lines[n - 1])}" for n in range(max(1, number - context), number)]
                            entry["after"] = [f"{n}\t{_cap_line(lines[n - 1])}" for n in range(end + 1, min(len(lines), end + context) + 1)]
                        results.append(entry)
                        if first_only:
                            break
                except OSError:
                    pass
                if stopped:
                    break
        if count:
            return {"engine": "python", "counts": counts, "applied_excludes": excludes}
        if not files_only:
            return {"engine": "python", **_spread_page(results, maximum, counted, not stopped), "more_in_file": sorted(more),
                    "applied_excludes": excludes}
        # Collected up to one extra result: it marks a cut page.
        return {"engine": "python", "results": results[:maximum], "truncated": len(results) > maximum, "applied_excludes": excludes}

    def git(self, action, args=None, cwd=None, include_untracked=False):
        work = self.paths.resolve(cwd or ".", cwd=self.cwd, access="read", must_exist=True)
        if include_untracked and action == "diff":
            return self._diff_untracked(work, list(args or []))
        ignored = None
        if include_untracked and action == "status":
            # Every untracked file, even where status.showUntrackedFiles hides them.
            args = [*(args or []), "--untracked-files=all"]
        elif include_untracked:
            ignored = f"include_untracked only changes diff and status, so it was ignored for {action}."
        presets = {
            "status": ["status", "--porcelain=v2", "--branch"], "diff": ["diff"],
            "log": ["log", "--oneline", "-n", "20"], "show": ["show"],
            "branch": ["branch"], "root": ["rev-parse", "--show-toplevel"],
        }
        if action == "log" and _log_sets_count(args or []):
            presets["log"] = ["log", "--oneline"]
        subcommand = list(args or []) if action == "run" else presets.get(action)
        if subcommand is None:
            raise RuntimeFault("invalid_action", f"Unknown git action: {action}")
        if action == "run" and subcommand and subcommand[0] == "add":
            pathspec = [a for a in subcommand[1:] if not a.startswith("-") or a in {"-A", "."}]
            if any(a in {"-A", "--all", "."} for a in subcommand[1:]):
                raise RuntimeFault("invalid_arguments",
                    "Broad git add blocked (add -A / --all / . stages secrets and scratch dirs). "
                    "Stage explicit files instead, e.g. git add src/app.py.")
            for spec in pathspec:
                lowered = spec.lower()
                if lowered.endswith((".pfx", ".p12", ".pem", ".key")):
                    raise RuntimeFault("secret_file",
                        f"Refusing to stage a likely secret: {spec}. Private keys must never enter git history.")
        # core.quotepath=false: show non-ASCII paths as themselves, not
        # octal escapes like "f\303\251.txt".
        # kill_on_timeout: a git command never outlives default_timeout_seconds; past one call's wait it goes on in
        # the background until then.
        # No idle_timeout default either: that is for commands the agent runs.
        # The presets only read: no optional locks for them.
        return self._noted(self.execute([_git_program(), "-c", "core.quotepath=false", "-C", str(work)] + subcommand + ([] if action == "run" else list(args or [])), cwd=str(work),
                                        env=git_environment(self.cfg, action != "run"), kill_on_timeout=True, idle_timeout=0), ignored)

    def _diff_untracked(self, work, args):
        """git diff that also shows untracked files as added.

        The plain diff runs against the real index, which is never
        touched. The untracked files .gitignore does not hide are then
        added as intent-to-add to a fresh throwaway index
        (GIT_INDEX_FILE) that holds nothing else, and diffed against it
        with the same args, so only they show; the two parts are joined.
        (A copy of the real index would not do: its new mtime makes git
        trust stale stat data and miss a change made in the same second
        as the last index write.) Each new file's part is cut to
        UNTRACKED_DIFF_BYTES, so one huge file cannot flood the reply.
        Only the untracked files under the pathspecs after "--" in args
        are listed (all of them without "--"); nested repositories and
        files over max_file_read_bytes are left out and listed in
        untracked_skipped. untracked_files counts the new files the diff
        shows (its "diff --git" headers, so 0 with --stat and the like);
        when adding them fails, the plain diff comes back with a note.
        """
        # color.diff=never (it beats color.ui): colour from git config would
        # hide the "diff --git" headers new files are counted and cut at. A
        # --color flag beats it, so that is refused below.
        git = [_git_program(), "-c", "core.quotepath=false", "-c", "color.diff=never", "-C", str(work)]
        # Every git command here, both diffs included, runs through run()
        # below, outside execute, under the command policy a plain diff gets.
        self.policy.authorize_command(git + ["diff", *args], work, False)
        env = {**safe_environment(self.cfg), **git_environment(self.cfg, True)}
        started = time.monotonic()

        def run(argv, extra=None):
            try:
                return subprocess.run(git + argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
                                      env={**env, **(extra or {})})
            except subprocess.TimeoutExpired:
                raise RuntimeFault("timeout", f"git {argv[0]} timed out after 60 s") from None

        listed = run(["ls-files", "-z", "--others", "--exclude-standard", "--",
                      *((args[args.index("--") + 1:] if "--" in args else []) or [":/"])])
        if listed.returncode:
            # Not a repository, say: the plain diff says why.
            return self.git("diff", args, str(work))
        new, skipped = [], []
        for name in listed.stdout.decode("utf-8", "replace").split("\0"):
            if not name:
                continue
            if name.endswith("/"):
                # An untracked nested repository: intent-to-add fails on it.
                skipped.append({"path": name, "reason": "nested_repository"})
                continue
            try:
                size = os.lstat(work / name).st_size
            except OSError:
                size = 0
            # git reads each new file whole, and its diff is redacted whole.
            if size > int(self.cfg.max_file_read_bytes):
                skipped.append({"path": name, "reason": "too_large", "bytes": size})
            else:
                new.append(name)
        # The new files are diffed against the working tree: with a staged
        # view or a revision the throwaway index would show every tracked
        # file as deleted.
        # The value of -S, -G, -O or --diff-filter may come as its own
        # argument (-S HEAD); it is not a revision.
        values = ("-S", "-G", "-O", "--diff-filter")
        # An option given as another's value (-S in -O -S HEAD) takes no value itself.
        kept, skip_next = [], False
        for a in args:
            if not skip_next:
                kept.append(a)
            skip_next = a in values and not skip_next
        # Only options count for --cached and colour: not an option's value
        # (-S --cached) or a pathspec after --.
        flags = kept[:kept.index("--")] if "--" in kept else kept
        staged = next((a for a in flags if a in ("--cached", "--staged") or a.startswith("--merge-base")), None)
        revs = run(["rev-parse", "--revs-only", "--no-flags", *kept])
        # Colour codes hide the "diff --git" headers new files are counted and cut at.
        # The last --color/--no-color wins; --color=auto never colours a pipe.
        color = next((a for a in flags if a.startswith("--color-words") or a == "--word-diff=color"), None)
        last = next((a for a in reversed(flags) if a in ("--color", "--no-color") or a.startswith("--color=")), None)
        if color is None and last not in (None, "--no-color") and last.partition("=")[2].lower() not in ("never", "auto"):
            color = last
        if color:
            raise RuntimeFault("invalid_arguments",
                               f"include_untracked counts and cuts new files in plain diff output, so it cannot be "
                               f"combined with {color}; drop it (git diff without include_untracked takes it).")
        if staged or (revs.returncode == 0 and revs.stdout.strip()):
            raise RuntimeFault("invalid_arguments",
                               f"include_untracked diffs new files against the working tree, so it cannot be "
                               f"combined with {staged or 'a revision'}; drop one of them (git diff without "
                               "include_untracked takes any args).")
        command = git + ["diff", *args]
        result = run(["diff", *args])
        out, err = result.stdout, result.stderr
        note, included = None, 0
        fd, index = tempfile.mkstemp(prefix=f"{SPILL_PREFIX}index-")
        os.close(fd)
        names = index + ".paths"
        try:
            # git makes the index itself; an empty file is not one.
            os.unlink(index)
            extra = {"GIT_INDEX_FILE": index}
            # --exit-code and --quiet make git exit 1 when something differs.
            differs = 1 if any(a in ("--exit-code", "--quiet") for a in flags) else 0
            if new and result.returncode in (0, differs):
                first = result.returncode
                Path(names).write_bytes("\0".join(new).encode("utf-8"))
                # Literal: a file named like a glob stages only itself.
                adding = ["add", "--intent-to-add", f"--pathspec-from-file={names}", "--pathspec-file-nul"]
                added = run(adding, {**extra, "GIT_LITERAL_PATHSPECS": "1"})
                if added.returncode:
                    # Keep the plain diff; say why the new files are missing.
                    reason = redact(added.stderr.decode("utf-8", "replace")).strip()[:500]
                    note = f"git add --intent-to-add failed, so only tracked changes are shown: {reason}"
                else:
                    result = run(["diff", *args], extra)
                    if first and not result.returncode:
                        # Tracked files differ even if no new file is shown.
                        result.returncode = first
                    # What the diff shows: a pathspec without "--" or a filter can leave some out.
                    included = sum(1 for line in result.stdout.split(b"\n") if line.startswith(b"diff --git "))
                    out, err = out + result.stdout, err + result.stderr
        finally:
            for leftover in (index, names, index + ".lock"):
                with contextlib.suppress(OSError):
                    os.unlink(leftover)
        # The command is echoed on a failure only: after a success the caller knows what it ran.
        reply = {"success": result.returncode == 0, **({} if result.returncode == 0 else {"command": command}),
                 "cwd": str(work),
                 "exit_code": result.returncode, "stdout": "", "stderr": "",
                 "stdout_truncated": False, "stderr_truncated": False,
                 "duration_ms": int((time.monotonic() - started) * 1000),
                 "error_type": None if result.returncode == 0 else "process_exit", "untracked_files": included}
        if skipped:
            reply["untracked_skipped"] = skipped[:UNTRACKED_SKIPPED_SHOWN]
        if note:
            reply["note"] = note
        (out, out_cut, out_path), (err, err_cut, err_path) = self._inline_streams(
            _cap_new_files(redact(out.decode("utf-8", "replace"))), redact(err.decode("utf-8", "replace")), reply)
        reply.update(stdout=out, stderr=err, stdout_truncated=out_cut, stderr_truncated=err_cut)
        if out_path:
            reply["stdout_path"] = out_path
        if err_path:
            reply["stderr_path"] = err_path
        return reply

    @staticmethod
    def _feed_stdin(proc, data):
        # On a thread: a child that never reads stdin must not block the call.
        try:
            proc.stdin.write(data)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()

    def spill(self, prefix, text, suffix=".log", prune=True):
        """Save text to the spill folder and return the file path.

        Only the newest SPILL_KEEP spill files are kept, so the folder
        stays bounded over long sessions; prune=False leaves that to one
        prune_spill call, as a reply that saves several cut parts makes.
        Raises OSError when there is no usable spill folder.
        """
        if self.spill_dir is None:
            raise OSError("no usable spill_dir")
        fd, name = tempfile.mkstemp(prefix=f"{SPILL_PREFIX}{prefix}-", suffix=suffix, dir=self.spill_dir)
        with os.fdopen(fd, "wb") as handle:
            # "replace": a lone surrogate (possible in Windows file
            # names) has no UTF-8 encoding.
            handle.write(text.encode("utf-8", "replace"))
        if prune:
            self.prune_spill()
        return name

    def prune_spill(self):
        """Delete all but the newest SPILL_KEEP spill files."""
        if self.spill_dir is None:
            return
        # Prune only our own files, and skip any that fail (locked by
        # a reader, or already pruned by a concurrent call).
        saved = []
        for item in self.spill_dir.glob(f"{SPILL_PREFIX}*"):
            try:
                if item.is_file():
                    saved.append((item.stat().st_mtime, str(item)))
            except OSError:
                continue
        saved.sort(reverse=True)
        for _, old in saved[SPILL_KEEP:]:
            try:
                os.unlink(old)
            except OSError:
                continue

    def _inline_output(self, stream, text, chars=None):
        """Clip command output for the reply, saving it whole when cut.

        The reply keeps head and tail (max_inline_output_bytes, and at most chars JSON characters when given); the
        saved log keeps up to max_capture_bytes. Returns (text, truncated, saved_path_or_None).
        """
        full, full_cut = _clip_ends(text, int(self.cfg.max_capture_bytes))
        shown, shown_cut = _clip_ends(full, min(int(self.cfg.max_inline_output_bytes),
                                                int(self.cfg.max_capture_bytes)))
        if chars is not None and fit.chars(shown) > chars:
            shown, shown_cut = _clip_ends_json(full, chars), True
        path = None
        if shown_cut:
            try:
                path = self.spill(f"execute-{stream}", full)
            except OSError:
                pass
        return shown, full_cut or shown_cut, path

    def _inline_streams(self, out, err, reply):
        """_inline_output of stdout and stderr; in a direct call they share what the room leaves beside reply (the
        rest of the reply), each keeping a fair share."""
        room = self._room()
        if room is None:
            return self._inline_output("stdout", out), self._inline_output("stderr", err)
        # The saved paths and the clip markers take room too.
        budget = max(0, room - READ_REPLY_KEYS - fit.size(reply) - 2 * (fit.chars(str(self.spill_dir)) + 80))
        sizes = [fit.chars(out), fit.chars(err)]
        share = fit.level(sizes, sum(sizes) - budget) if sum(sizes) > budget else max(sizes)
        return self._inline_output("stdout", out, share), self._inline_output("stderr", err, share)

    def execute(self, command, cwd=None, timeout=None, shell=False, env=None, input=None,
                kill_on_timeout=False, cancel=None, idle_timeout=None):
        return self._execute(command, cwd, timeout, shell, env, input, kill_on_timeout, cancel, idle_timeout)

    def _execute(self, command, cwd=None, timeout=None, shell=False, env=None, input=None,
                 kill_on_timeout=False, cancel=None, idle_timeout=None, raw_exit=False, foreground=False):
        # raw_exit and foreground (edit checks only, never arguments of the tool): every nonzero exit code fails,
        # even one harmless_exit has a note for; the command never moves to the background, so its timeout is cut to
        # the time its call has left.
        work = self.paths.resolve(cwd or ".", cwd=self.cwd, access="read", must_exist=True)
        command = coerce_command(command)
        stdin_bytes = None
        if input is not None:
            if len(input) > 65536:
                raise RuntimeFault("invalid_arguments", "input exceeds 65536 chars")
            stdin_bytes = input.encode("utf-8")
        shell = bool(shell or isinstance(command, str))
        self.policy.authorize_command(command, work, shell)
        started = time.monotonic()
        # With no timeout given, a command that may move to the background
        # waits execute_background_after_seconds, well inside host and
        # gateway timeouts; one that must stay bounded keeps the old default.
        fallback = self.cfg.default_timeout_seconds if kill_on_timeout else self.cfg.execute_background_after_seconds
        effective_timeout = float(timeout or fallback)
        call_left = self._left()
        if foreground and call_left is not None:
            effective_timeout = min(effective_timeout, call_left)
        # Quick ends a tool call at 300 s, so one call waits at most MAX_WAIT_MS, as process wait does: a command still
        # running then goes on in the background, with kill_on_timeout too (stopped there at its timeout). The calls of
        # one batch share its call's time (short): one waits at most what is left of it.
        waited = min(effective_timeout, MAX_WAIT_MS / 1000)
        short = call_left is not None and call_left < waited
        if short:
            waited = int(call_left * 10) / 10
        capped = waited < effective_timeout
        deadline = started + waited
        try:
            # A process entry, so a command still running at its timeout
            # can keep running and be followed with the process tool.
            # No input: an empty stdin, not a closed pipe, which tools
            # such as rg read as piped input instead of searching the cwd.
            item = self.processes.spawn(command, str(work), shell, env, f"exec-{uuid.uuid4().hex[:10]}",
                                        enforce_limit=False, idle_timeout=idle_timeout,
                                        stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL)
        except OSError as e:
            return {"success": False, "command": command, "cwd": str(work), "exit_code": None,
                    "stdout": "", "stderr": str(e), "duration_ms": int((time.monotonic() - started) * 1000),
                    "error_type": "process_start"}
        proc = item.proc
        if stdin_bytes is not None:
            threading.Thread(target=self._feed_stdin, args=(proc, stdin_bytes), daemon=True).start()
        # In short waits when the call can be cancelled (notifications/cancelled), so a cancel stops the command.
        while True:
            left = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=left if cancel is None else min(left, 0.2))
                break
            except subprocess.TimeoutExpired:
                if cancel is None or cancel.is_set() or not left:
                    break
        cancelled = cancel is not None and cancel.is_set() and (proc.poll() is None or held(item))
        if cancelled:
            try:
                self.processes.stop(item.id, True)
            except subprocess.TimeoutExpired:
                pass

        def drain():
            # Let the readers drain the pipes, both by one deadline (with a
            # second of grace past it, for a command that ended or was
            # stopped right at it): a grandchild that holds them open must
            # not hold up the reply.
            until = max(deadline, time.monotonic() + 1.0)
            for pump in item.pumps:
                pump.join(max(0.0, until - time.monotonic()))

        if proc.poll() is not None:
            drain()
        error_type, hint, stuck = None, None, False
        running = proc.poll() is None
        if cancelled:
            error_type, hint = "cancelled", "The call was cancelled, so its command was stopped."
        elif item.ended == "idle_timeout":
            error_type = "idle_timeout"
            drain()
            # The watcher marks it ended before stopping, and a hung stop can outlast this call:
            # a stop that failed or is still going leaves it running, kept so process stop can end it.
            stuck = bool(item.stop_error) or proc.poll() is None or held(item)
            if item.stop_error:
                hint = (f"no output for {item.idle_timeout:g} s, but stopping it failed (see stop_error): it may still "
                        f"be running, as process {item.id}; `process stop {item.id}` ends it")
            elif stuck:
                hint = (f"no output for {item.idle_timeout:g} s, so it is being stopped, but stopping it is still in "
                        f"progress; `process stop {item.id}` ends it")
            else:
                hint = (f"no output for {item.idle_timeout:g} s: it may be waiting for input; pass `input`, "
                        "or start it with `process start` and answer with `process write`")
        elif running or held(item):
            # Still running, or exited while a process it started holds
            # its output open: either way it can move to the background.
            # active() counts this command either way, so <= leaves it room. An edit check (foreground) never stays.
            may_background = (capped or not kill_on_timeout) and not foreground
            if may_background and self.processes.active() <= int(self.cfg.max_processes):
                error_type = "backgrounded"
                if kill_on_timeout:
                    self.processes.stop_at(item, effective_timeout, since=started)
            else:
                try:
                    self.processes.stop(item.id, True)
                except subprocess.TimeoutExpired:
                    # Still not gone after the forced stop's waits; its
                    # entry is dropped below all the same.
                    pass
                error_type = "timeout"
                drain()
                limit = f"max_processes ({self.cfg.max_processes}) is reached"
                why = (f"its batch had no more time, as its calls share {CALL_SECONDS} s" if short
                       else f"one call waits at most {waited:g} s")
                early = (f" after {waited:g} s, before its {effective_timeout:g} s timeout ({why}: Quick ends a tool "
                         "call at 300 s)")
                if running:
                    if may_background:
                        hint = (f"The command was stopped{early if capped else ' at its timeout'} instead of moving "
                                f"to the background, as {limit}.")
                else:
                    hint = (f"The command exited with code {proc.returncode}, but a process it started "
                            f"still held its output open{early if capped else ' at the timeout'}")
                    if may_background:
                        hint += f"; as {limit}, it was not moved to the background"
                    hint += ("; stopping what it left running was tried, but something still holds its output."
                             if held(item) else ", so what it left running was stopped.")
        elif proc.returncode != 0:
            error_type = "process_exit"
        if error_type != "backgrounded" and not stuck:
            self.processes.discard(item)
        with item.lock:
            chunks, last, dropped = list(item.chunks), item.next_seq - 1, set(item.dropped)
        # Chunks are redacted one read at a time; redacting the whole
        # again also catches a secret split across two reads.
        out, err = (redact("".join(c.text for c in chunks if c.stream == stream)) for stream in ("stdout", "stderr"))
        # Over process_buffer_bytes the oldest output is gone, from
        # either stream or both.
        marker = "...[earlier output dropped: over process_buffer_bytes]...\n"
        if "stdout" in dropped:
            out = marker + out
        if "stderr" in dropped:
            err = marker + err
        # PowerShell 5.1 rejects && and || with this (unlocalized) error id.
        and_or_failed = (shell and isinstance(command, str) and ("&&" in command or "||" in command)
                         and "InvalidEndOfLine" in err)
        # rg finding nothing, robocopy copying: a nonzero code that is no failure.
        note = harmless_exit(command, proc.returncode, not err.strip()) if error_type == "process_exit" and not raw_exit else None
        if note:
            error_type = None
        if not out and not err and error_type not in (None, "backgrounded"):
            err = ("[no output captured on stdout/stderr; the child may have written directly "
                   "to the console or died during startup (e.g. missing environment)]")
        succeeded = (proc.returncode == 0 or note is not None) and error_type is None
        # The command is echoed on a failure only: after a success the caller knows what it ran.
        result = {"success": succeeded, **({} if succeeded else {"command": command}), "cwd": str(work),
                "exit_code": proc.returncode, "stdout": "", "stderr": "",
                "stdout_truncated": False, "stderr_truncated": False,
                "duration_ms": int((time.monotonic() - started) * 1000), "error_type": error_type}
        (out, out_cut, out_path), (err, err_cut, err_path) = self._inline_streams(out, err, result)
        result.update(stdout=out, stderr=err, stdout_truncated=out_cut or "stdout" in dropped,
                      stderr_truncated=err_cut or "stderr" in dropped)
        if out_path:
            result["stdout_path"] = out_path
        if err_path:
            result["stderr_path"] = err_path
        if stuck:
            result["process_id"] = item.id
            if item.stop_error:
                result["stop_error"] = item.stop_error
        if error_type == "backgrounded":
            result["process_id"] = item.id
            result["next_after"] = last
            if running:
                hint = (f"Still running after {waited:g} s, so it keeps running in the background "
                        f"as process {item.id}: process read with that process_id (after={last}, wait_ms) "
                        "shows new output, process stop ends it. Do not start another copy while it runs.")
            else:
                hint = (f"The command exited, but a process it started still held its output open after "
                        f"{waited:g} s, so it is kept as process {item.id}: process read with that "
                        f"process_id (after={last}, wait_ms) shows new output, process stop ends it.")
            if capped and short:
                hint += (f" Its batch had only {waited:g} s left: the calls of one batch share {CALL_SECONDS} s, as "
                         "Quick ends a tool call at 300 s.")
            elif capped and kill_on_timeout:
                hint += f" One call waits at most {waited:g} s: Quick ends a tool call at 300 s."
            elif capped:
                hint += (f" One call waits at most {waited:g} s, not the {effective_timeout:g} s timeout: Quick ends a "
                         "tool call at 300 s.")
            if capped and kill_on_timeout:
                hint += (f" It is stopped at its {effective_timeout:g} s timeout (kill_on_timeout); process status then "
                         "shows ended: timeout.")
        if and_or_failed:
            hint = ("Windows PowerShell 5.1 has no && or ||. Chain with ; "
                    "(or 'if ($?) { ... }'), or make separate calls.")
        if hint:
            result["hint"] = hint
        if note:
            result["note"] = note
        if timeout is not None and effective_timeout > float(self.cfg.default_timeout_seconds):
            result["warning"] = (
                "timeout exceeds the configured default "
                f"({self.cfg.default_timeout_seconds} s); long foreground waits risk "
                "gateway/outpost timeouts and block the server — use the process tool for waits and polling.")
        return result
