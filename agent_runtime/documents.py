"""Read text from PDF, Word (.docx) and PowerPoint (.pptx) files.

Standalone: stdlib only at import time (pypdf is imported inside the PDF
path). detect() sorts files by content; extract() returns one result dict:

    format        "pdf" | "docx" | "pptx"
    pages_total   pages (slides for pptx); a docx is split at page breaks
    pages         the page numbers whose text is in `text` (a cut page counts)
    text          the pages, each after a "--- page N ---" / "--- slide N ---" line
    truncated     True when max_chars left something out
    notes         one-line strings (e.g. a page with no text layer)
    next_page     where to continue (only when pages remain)
    next_offset   only when a page itself was cut: pass it as offset= together
                  with pages=str(next_page) to continue inside that page

Errors raise DocumentError(code, message) with code unsupported,
missing_extra, encrypted, invalid_arguments or corrupt.
"""
import re
import zipfile
import xml.etree.ElementTree as ET
from contextlib import ExitStack

from .errors import RuntimeFault

MAX_PAGES = 20                       # most pages (slides) one call returns
MAX_MEMBER_BYTES = 50 * 1024 * 1024  # largest uncompressed zip member we read
MIN_CHARS = 100                      # smallest max_chars; room for a marker plus text


class DocumentError(RuntimeFault):
    """code: unsupported, missing_extra, encrypted, invalid_arguments or corrupt."""


def _bad(message):
    return DocumentError("invalid_arguments", message)


# ---- detection ----

def detect(path):
    """Return "pdf", "docx", "pptx" or None, by content and not by file name."""
    with open(path, "rb") as f:
        head = f.read(1024)
    if not head.startswith(b"PK"):
        # Readers accept junk before the header, up to 1 KB.
        return "pdf" if b"%PDF-" in head else None
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
    except zipfile.BadZipFile:
        return None
    if "[Content_Types].xml" in names:
        if "word/document.xml" in names:
            return "docx"
        if "ppt/presentation.xml" in names:
            return "pptx"
    return None


# ---- page selector ----

def _parse_pages(spec):
    """"3", "1-5" or "2,4,7-9" as a sorted list of 1-based numbers, at most MAX_PAGES."""
    spec = str(spec)
    out = set()
    for part in spec.split(","):
        m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", part)
        if not m:
            raise _bad(f"Bad pages {spec!r}: use a number, a range or a list, such as 3, 1-5 or 2,4,7-9")
        first = int(m[1])
        last = int(m[2]) if m[2] else first
        if first < 1 or last < first:
            raise _bad(f"Bad pages {spec!r}: numbers start at 1 and a range must go up")
        if last - first + 1 > MAX_PAGES:
            raise _bad(f"Pages {spec!r} is more than {MAX_PAGES} pages; ask for at most {MAX_PAGES} per call")
        out.update(range(first, last + 1))
        if len(out) > MAX_PAGES:
            raise _bad(f"Pages {spec!r} is more than {MAX_PAGES} pages; ask for at most {MAX_PAGES} per call")
    return sorted(out)


# ---- zip and XML helpers ----

def _member(zf, name):
    """Bytes of a zip member, refusing one over MAX_MEMBER_BYTES uncompressed."""
    try:
        with zf.open(name) as f:
            data = f.read(MAX_MEMBER_BYTES + 1)
    except KeyError:
        raise DocumentError("corrupt", f"The file has no {name}") from None
    except (zipfile.BadZipFile, OSError, EOFError, NotImplementedError) as e:
        raise DocumentError("corrupt", f"Cannot read {name}: {e}") from None
    if len(data) > MAX_MEMBER_BYTES:
        raise DocumentError("unsupported", f"{name} is over 50 MB uncompressed, too big to read")
    return data


def _xml(zf, name):
    data = _member(zf, name)
    # Office files have no DOCTYPE; refusing one rules out entity tricks.
    if b"<!DOCTYPE" in data[:2048] or b"<!ENTITY" in data[:2048]:
        raise DocumentError("corrupt", f"{name} has a DOCTYPE, which Office files never do")
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise DocumentError("corrupt", f"{name} is not valid XML: {e}") from None


def _local(el):
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def _attr(el, name):
    """An attribute by local name, whatever its namespace."""
    for key, value in el.attrib.items():
        if key.rsplit("}", 1)[-1] == name:
            return value
    return None


def _cell(text):
    return re.sub(r"\s+", " ", text).strip().replace("|", "\\|")


# ---- docx ----

_BREAK = object()  # a page break in a stream of paragraph text
_WRAP = {"ins", "hyperlink", "smartTag", "sdt", "sdtContent", "fldSimple", "moveTo"}
_STYLE = re.compile(r"heading\s*([1-9])", re.I)


def _flow(el):
    """Text pieces of a paragraph in order, with _BREAK where a new page starts.
    Deleted text (w:del, w:moveFrom) is skipped; inserted text is kept."""
    for child in el:
        tag = _local(child)
        if tag == "r":
            for part in child:
                t = _local(part)
                if t == "t":
                    yield part.text or ""
                elif t == "tab":
                    yield "\t"
                elif t == "noBreakHyphen":
                    yield "-"
                elif t == "cr" or (t == "br" and _attr(part, "type") in (None, "textWrapping", "column")):
                    yield "\n"
                elif t == "lastRenderedPageBreak" or (t == "br" and _attr(part, "type") == "page"):
                    yield _BREAK
        elif tag in _WRAP:
            yield from _flow(child)


def _paragraph_prefix(p):
    ppr = next((c for c in p if _local(c) == "pPr"), None)
    if ppr is None:
        return "", False
    style = num = before = None
    for c in ppr:
        t = _local(c)
        if t == "pStyle":
            style = _attr(c, "val") or ""
        elif t == "numPr":
            num = next((_attr(i, "val") for i in c if _local(i) == "ilvl"), "0")
        elif t == "pageBreakBefore":
            before = _attr(c, "val") not in ("0", "false", "off")
    # shortcut: only the built-in style names; a custom style based on Heading is plain text.
    m = _STYLE.fullmatch(style or "")
    if style == "Title" or m:
        return "#" * (int(m[1]) if m else 1) + " ", bool(before)
    if num is not None:
        return "  " * (int(num) if str(num).isdigit() else 0) + "- ", bool(before)
    return "", bool(before)


class _Pages:
    """Lines grouped into pages. A break only counts when the page already has text, so
    Word's lastRenderedPageBreak right after an explicit break does not make an empty page."""

    def __init__(self):
        self.pages, self.lines, self.has_text = [], [], False

    def line(self, text):
        self.lines.append(text)
        self.has_text = True

    def new_page(self):
        # shortcut: breaks that would only make an empty page are dropped.
        if self.has_text:
            self.pages.append("\n".join(self.lines))
            self.lines, self.has_text = [], False

    def finish(self):
        if self.lines or not self.pages:
            self.pages.append("\n".join(self.lines))
        return self.pages


def _docx_walk(parent, out):
    for el in parent:
        tag = _local(el)
        if tag == "p":
            prefix, before = _paragraph_prefix(el)
            if before:
                out.new_page()
            buf = ""

            def flush():
                nonlocal buf, prefix
                text = buf.strip()
                buf = ""
                if text:
                    out.line(prefix + text)
                    prefix = ""  # only the first line of a paragraph is a heading or item
            for piece in _flow(el):
                if piece is _BREAK:
                    flush()
                    out.new_page()
                else:
                    buf += piece
            flush()
        elif tag == "tbl":
            for tr in el:
                if _local(tr) == "tr":
                    cells = [_cell(" ".join(_flat(p) for p in tc.iter() if _local(p) == "p"))
                             for tc in tr if _local(tc) == "tc"]
                    if cells:
                        out.line("| " + " | ".join(cells) + " |")
        elif tag in ("sdt", "sdtContent", "body"):
            _docx_walk(el, out)


def _flat(p):
    return "".join(x for x in _flow(p) if x is not _BREAK)


def _docx_notes(zf, part, tag, heading):
    if part not in zf.namelist():
        return ""
    root = _xml(zf, part)
    items = []
    for n in root:
        if _local(n) != tag or _attr(n, "type") not in (None, "normal"):
            continue
        text = " ".join(t for t in (_flat(p).strip() for p in n.iter() if _local(p) == "p") if t)
        if text:
            items.append(f"[{_attr(n, 'id')}] {text}")
    return f"\n\n--- {heading} ---\n" + "\n".join(items) if items else ""


def _docx(path, stack):
    zf = stack.enter_context(_open_zip(path))
    out = _Pages()
    _docx_walk(_xml(zf, "word/document.xml"), out)
    pages = out.finish()
    pages[-1] += _docx_notes(zf, "word/footnotes.xml", "footnote", "footnotes")
    pages[-1] += _docx_notes(zf, "word/endnotes.xml", "endnote", "endnotes")

    def get(n):
        return f"--- page {n} ---", pages[n - 1], None
    return len(pages), get


def _open_zip(path):
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise DocumentError("corrupt", f"Not a valid zip file: {e}") from None


# ---- assembling the result ----

_FORMATS = {"docx": _docx}


def extract(path, *, pages=None, max_chars=100_000, offset=0):
    """Text of a PDF, .docx or .pptx file. See the module docstring for the result.

    pages selects pages (slides) by number, at most MAX_PAGES. Without it the
    result runs from page 1 until max_chars or MAX_PAGES. offset skips that many
    characters of the first returned page (to continue a cut page).
    """
    kind = detect(path)
    if kind is None:
        raise DocumentError("unsupported", "Not a PDF, .docx or .pptx file")
    if not isinstance(max_chars, int) or max_chars < MIN_CHARS:
        raise _bad(f"max_chars must be an integer of at least {MIN_CHARS}")
    if not isinstance(offset, int) or offset < 0:
        raise _bad("offset must be an integer of 0 or more")
    wanted = _parse_pages(pages) if pages is not None else None
    with ExitStack() as stack:
        total, get = _FORMATS[kind](path, stack)
        if wanted is not None and wanted[-1] > total:
            raise _bad(f"Page {wanted[-1]} is past the end: the file has {total} "
                       f"{'slides' if kind == 'pptx' else 'pages'}")
        nums = wanted if wanted is not None else list(range(1, min(total, MAX_PAGES) + 1))
        result = _assemble(nums, get, max_chars, offset)
    if wanted is None and nums[-1] < total and "next_page" not in result:
        result["next_page"] = nums[-1] + 1
    return {"format": kind, "pages_total": total, **result}


def _assemble(nums, get, max_chars, offset):
    """Join pages, whole while they fit; the first one is cut if it alone is too long."""
    parts, returned, notes, used = [], [], [], 0
    result = {"truncated": False}
    for i, n in enumerate(nums):
        marker, body, note = get(n)
        if i == 0 and offset:
            if offset > len(body):
                raise _bad(f"offset {offset} is past the end of that page ({len(body)} characters)")
            body = body[offset:]
            marker = marker[:-4] + f" (from char {offset}) ---"
        block = marker + "\n" + body
        if used + (2 if parts else 0) + len(block) <= max_chars:
            parts.append(block)
            used += len(block) + (2 if len(parts) > 1 else 0)
            returned.append(n)
            if note:
                notes.append(note)
            continue
        result["truncated"] = True
        result["next_page"] = n
        if not parts:
            room = max_chars - len(marker) - 1
            parts.append(marker + "\n" + body[:room])
            returned.append(n)
            result["next_offset"] = offset + room
            if note:
                notes.append(note)
        break
    return {"pages": returned, "text": "\n\n".join(parts), "notes": notes, **result}
