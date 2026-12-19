"""Read text from PDF, Word (.docx) and PowerPoint (.pptx) files.

Standalone: stdlib only at import time (pypdf is imported inside the PDF
path). detect() sorts files by content; extract() returns one result dict:

    format        "pdf" | "docx" | "pptx"
    pages_total   pages (slides for pptx), as a viewer counts them; a docx is split at
                  page breaks and has at least 1 page, even when empty
    pages         the page numbers whose text is in `text` (a cut page counts)
    text          the pages, each after a "--- page N ---" / "--- slide N ---" line
    truncated     True when more remains, that is when next_page is set
    notes         one-line strings (e.g. a page with no text layer)
    next_page     where to continue: pass pages=f"{next_page}-"
    next_offset   only when a page itself was cut: pass it as offset= together
                  with pages=str(next_page) to continue inside that page

Errors raise DocumentError(code, message) with code unsupported,
missing_extra, encrypted, invalid_arguments or corrupt.
"""
import os
import posixpath
import re
import threading
import time
import zipfile
import zlib
import xml.etree.ElementTree as ET
from contextlib import ExitStack

from .errors import RuntimeFault

MAX_PAGES = 20                       # most pages (slides) one call returns
MAX_MEMBER_BYTES = 50 * 1024 * 1024  # largest uncompressed zip member we read
MIN_CHARS = 100                      # smallest max_chars; room for a marker plus text
TIME_BUDGET_SECONDS = 10             # a call stops between pages once it has run this long
HEADER_CHARS, HEADER_LINES = 300, 6  # a docx header/footer line's length, and how many come before page 1
MAX_HEADER_PARTS = 24                # distinct header/footer parts read from one docx
_clock = time.monotonic              # tests swap in a fake clock


class DocumentError(RuntimeFault):
    """code: unsupported, missing_extra, encrypted, invalid_arguments or corrupt."""


def _bad(message):
    return DocumentError("invalid_arguments", message)


# ---- detection ----

_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SHEET_EXT = {".xls", ".xlsx", ".xlsm", ".xlsb"}
_ZIP_EXT = {".docx", ".docm", ".dotx", ".dotm", ".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm"}
_OLE_EXT = {".doc", ".dot", ".ppt", ".pot", ".pps"} | _ZIP_EXT | _SHEET_EXT
_OLE_MESSAGE = ("a password-protected or legacy Office file (OLE); "
                "save it without a password as .docx, .pptx or PDF")
_SHEET_MESSAGE = "spreadsheets aren't supported; export it as PDF"
# First zip members that mark an Office file whatever its name.
_OFFICE_FIRST = (b"_rels/", b"word/", b"ppt/", b"docProps/", b"customXml/")


def detect(path):
    """Return "pdf", "docx", "pptx", "ole" (an Office file extract refuses) or None, by
    content; the extension only settles unclear cases. Reads the first 1 KB, and the zip
    directory of a zip that looks like Office (by extension or first member name). Raises
    DocumentError("corrupt") for a damaged Office zip."""
    ext = os.path.splitext(str(path))[1].lower()
    with open(path, "rb") as f:
        head = f.read(1024)
    # Readers accept junk before the header, up to 1 KB; trust that only in a .pdf.
    if head.startswith(b"%PDF-") or (ext == ".pdf" and b"%PDF-" in head):
        return "pdf"
    if head.startswith(_OLE):
        return "ole" if ext in _OLE_EXT else None
    if not head.startswith(b"PK"):
        return None
    first = head[30:30 + int.from_bytes(head[26:28], "little")]  # the first local header's name
    if not (ext in _ZIP_EXT or head.startswith(b"PK\x03\x04") and (
            first == b"[Content_Types].xml" or first.startswith(_OFFICE_FIRST))):
        return None  # a plain zip: its directory, maybe huge, isn't read
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
    except (zipfile.BadZipFile, ValueError, EOFError):
        raise DocumentError("corrupt", "this file is damaged: its zip directory can't be read") from None
    if "[Content_Types].xml" in names:
        if "word/document.xml" in names:
            return "docx"
        if "ppt/presentation.xml" in names:
            return "pptx"
    return None


# ---- page selector ----

_TOO_MANY = f"Pages {{!r}} is more than {MAX_PAGES} pages; ask for at most {MAX_PAGES} per call"


def _parse_pages(spec):
    """"3", "1-5", "2,4,7-9" or an open "5-" as [(first, last or None)], 1-based. The
    closed parts may cover MAX_PAGES pages at most; an open one is capped by _select."""
    spec = str(spec)
    if len(spec) > 200:
        raise _bad(f"Bad pages: {len(spec)} characters is too long; ask for at most {MAX_PAGES} pages per call")
    ranges, closed = [], set()
    for part in spec.split(","):
        m = re.fullmatch(r"\s*(\d{1,7})\s*(?:(-)\s*(\d{1,7})?\s*)?", part)
        if not m:
            raise _bad(f"Bad pages {spec!r}: use a number (at most 7 digits), a range or a list, "
                       "such as 3, 1-5 or 2,4,7-9")
        first = int(m[1])
        last = int(m[3]) if m[3] else (None if m[2] else first)
        if first < 1 or (last is not None and last < first):
            raise _bad(f"Bad pages {spec!r}: numbers start at 1 and a range must go up")
        if last is not None:
            if last - first + 1 > MAX_PAGES:
                raise _bad(_TOO_MANY.format(spec))
            closed.update(range(first, last + 1))
            if len(closed) > MAX_PAGES:
                raise _bad(_TOO_MANY.format(spec))
        ranges.append((first, last))
    return ranges


def _select(ranges, total):
    """(page numbers, next page left out or None) for a file of total pages. Ranges past
    the end are clamped; with an open range the result stops after MAX_PAGES pages."""
    nums = sorted({n for a, b in ranges  # an open range needs one page past the cap at most
                   for n in range(a, min(total, a + MAX_PAGES if b is None else b) + 1)})
    if any(b is None for _, b in ranges) and len(nums) > MAX_PAGES:
        return nums[:MAX_PAGES], nums[MAX_PAGES]
    return nums, None


# ---- zip and XML helpers ----

def _member(zf, name):
    """Bytes of a zip member, refusing one over MAX_MEMBER_BYTES uncompressed."""
    try:
        with zf.open(name) as f:
            data = f.read(MAX_MEMBER_BYTES + 1)
    except KeyError:
        raise DocumentError("corrupt", f"The file has no {name}") from None
    except (zipfile.BadZipFile, EOFError, NotImplementedError, zlib.error) as e:
        raise DocumentError("corrupt", f"Cannot read {name}: {e}") from None
    except OSError as e:  # a real I/O error has an errno; a damaged bzip2 stream raises a bare OSError
        if type(e) is OSError and e.errno is None:
            raise DocumentError("corrupt", f"Cannot read {name}: {e}") from None
        raise
    except RuntimeError:  # zipfile's "password required"
        raise DocumentError("unsupported", f"{name} is an encrypted part, which this reader can't open") from None
    if len(data) > MAX_MEMBER_BYTES:
        raise DocumentError("unsupported", f"{name} is over 50 MB uncompressed, too big to read")
    return data


_XML_ENCODING = re.compile(rb"<\?xml[^>]*?encoding\s*=\s*[\"']([A-Za-z0-9._-]+)")


def _xml(zf, name):
    data = _member(zf, name)
    # UTF-8 only, so the DOCTYPE check below can't be dodged by another encoding.
    head = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
    m = _XML_ENCODING.match(head[:200])
    if head[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in head[:4] or (
            m and m[1].lower() not in (b"utf-8", b"utf8", b"us-ascii", b"ascii")):
        raise DocumentError("unsupported", "a part of this file isn't UTF-8")
    # Office files have no DOCTYPE; refusing one rules out entity tricks.
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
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

_BREAK = object()  # an explicit page break in a stream of paragraph text
_SOFT = object()   # Word's rendered page break: a new page only if this one has something on it
_PIC = object()    # a picture: content on the page, though not text
_CONTAINERS = ("sdt", "sdtContent", "customXml", "ins", "moveTo")  # walked through; never del or moveFrom
_WRAP = set(_CONTAINERS) | {"hyperlink", "smartTag", "fldSimple"}
_SKIP = ("Fallback", "del", "moveFrom")  # mc:Fallback copies the Choice; the others are deleted text
_BLOCK = ("body",) + _CONTAINERS
# Symbol-font glyphs in the private use area, by (font, char)
_SYMBOLS = {("wingdings", 0xF0FC): "\u2713", ("wingdings", 0xF0FB): "\u2717", ("symbol", 0xF0B7): "\u2022"}
_STYLE = re.compile(r"heading\s*([1-9])", re.I)


def _flow(el):
    """Text pieces of a paragraph in order, with _BREAK, _SOFT and _PIC markers.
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
                elif t == "sym":
                    yield _symbol(part)
                elif t == "noBreakHyphen":
                    yield "-"
                elif t == "ruby":  # the base text, not the reading set above it
                    yield from (x for b in part if _local(b) == "rubyBase" for x in _flow(b))
                elif t == "cr" or (t == "br" and _attr(part, "type") in (None, "textWrapping", "column")):
                    yield "\n"
                elif t == "lastRenderedPageBreak":
                    yield _SOFT
                elif t == "br" and _attr(part, "type") == "page":
                    yield _BREAK
                elif t in ("drawing", "pict", "object", "AlternateContent"):
                    yield _PIC
        elif tag in ("oMath", "oMathPara"):
            yield _math(child)
        elif tag in _WRAP:
            yield from _flow(child)


def _symbol(el):
    """A w:sym: its char when that is real Unicode, else a known symbol-font glyph."""
    try:
        code = int(_attr(el, "char") or "", 16)
        if not 0xE000 <= code <= 0xF8FF:
            return chr(code)
    except (ValueError, OverflowError):
        return "[symbol]"
    return _SYMBOLS.get(((_attr(el, "font") or "").lower(), code), "[symbol]")


def _math(el):
    """m:oMath as its joined m:t texts; m:oMathPara gives one equation per line."""
    if _local(el) == "oMathPara":
        return "\n".join(_math(o) for o in el if _local(o) == "oMath")
    return "".join(t.text or "" for t in el.iter() if _local(t) == "t")


def _textboxes(el):
    for c in el:
        t = _local(c)
        if t in _SKIP:
            continue
        if t == "txbxContent":
            yield c
        else:
            yield from _textboxes(c)


def _cell_paras(el):
    """Paragraphs under el in order, each text box's right after its anchor, each once."""
    for c in el:
        t = _local(c)
        if t == "p":
            yield c
            for box in _textboxes(c):
                yield from _cell_paras(box)
        elif t not in _SKIP:
            yield from _cell_paras(c)


def _children(el, tag):
    """el's children called tag, also those inside content controls and insertions."""
    for c in el:
        t = _local(c)
        if t == tag:
            yield c
        elif t in _CONTAINERS:
            yield from _children(c, tag)


def _sectprs(parent):
    """Paragraph sectPrs in the order _docx_walk meets them, so section numbers line up."""
    for el in parent:
        t = _local(el)
        if t == "p":
            yield from (c for ppr in el if _local(ppr) == "pPr" for c in ppr if _local(c) == "sectPr")
            for box in _textboxes(el):
                yield from _sectprs(box)
        elif t in _BLOCK:
            yield from _sectprs(el)


def _paragraph_prefix(p):
    ppr = next((c for c in p if _local(c) == "pPr"), None)
    if ppr is None:
        return "", False
    style = num = before = None
    for c in ppr:
        t = _local(c)
        if t == "pStyle":
            style = _attr(c, "val") or ""
        elif t == "numPr" and next((_attr(i, "val") for i in c if _local(i) == "numId"), None) != "0":
            num = next((_attr(i, "val") for i in c if _local(i) == "ilvl"), "0")  # numId 0: numbering off
        elif t == "pageBreakBefore":
            # shortcut: a pageBreakBefore set by the style in styles.xml isn't read.
            before = _attr(c, "val") not in ("0", "false", "off")
    # shortcut: only the built-in style names; a custom style based on Heading is plain text.
    m = _STYLE.fullmatch(style or "")
    if style == "Title" or m:
        return "#" * (int(m[1]) if m else 1) + " ", bool(before)
    if num is not None:
        return "  " * (min(int(num), 8) if re.fullmatch(r"[0-9]{1,2}", num or "") else 0) + "- ", bool(before)
    return "", bool(before)


class _Pages:
    """Lines grouped into pages. `fresh` is True while the page has nothing on it (no text,
    picture or table), so a soft break there (Word's rendered marker right after an
    explicit break, a pageBreakBefore on page 1) makes no empty page.
    shortcut: a docx not saved by Word has no rendered markers and splits only at explicit breaks."""

    def __init__(self, sections):
        self.pages, self.lines, self.fresh = [], [], True
        self.sections, self.section = sections, 0  # w:type of each sectPr, in document order

    def line(self, text):
        self.lines.append(text)
        self.fresh = False

    def new_page(self, soft=False):
        if not (soft and self.fresh):
            self.pages.append("\n".join(self.lines))
            self.lines, self.fresh = [], True

    def end_section(self):
        """A paragraph holding a sectPr ends a section; the next section's type says how it starts.
        shortcut: odd/even starts don't add Word's blank padding page."""
        self.section += 1
        if self.section < len(self.sections) and self.sections[self.section] in (
                None, "nextPage", "oddPage", "evenPage"):
            self.new_page()

    def finish(self):
        self.pages.append("\n".join(self.lines))
        return self.pages


def _docx_walk(parent, out):
    for el in parent:
        tag = _local(el)
        if tag == "p":
            prefix, before = _paragraph_prefix(el)
            if before:
                out.new_page(soft=True)
            buf = ""

            def flush():
                nonlocal buf, prefix
                text = buf.strip()
                buf = ""
                if text:
                    out.line(prefix + text)
                    prefix = ""  # only the first line of a paragraph is a heading or item
            for piece in _flow(el):
                if piece is _BREAK or piece is _SOFT:
                    flush()
                    out.new_page(soft=piece is _SOFT)
                elif piece is _PIC:
                    out.fresh = False
                else:
                    buf += piece
            flush()
            for box in _textboxes(el):
                _docx_walk(box, out)
            ppr = next((c for c in el if _local(c) == "pPr"), None)
            if ppr is not None and any(_local(c) == "sectPr" for c in ppr):
                out.end_section()
        elif tag == "tbl":
            for tr in _children(el, "tr"):
                # Word's marker (or a break) in a row: the row starts the next page
                if any(_local(x) == "lastRenderedPageBreak" or (_local(x) == "br" and _attr(x, "type") == "page")
                       for x in tr.iter()):
                    out.new_page(soft=True)
                cells = [_cell(" ".join(_flat(p) for p in _cell_paras(tc))) for tc in _children(tr, "tc")]
                if cells:
                    out.line("| " + " | ".join(cells) + " |")
        elif tag in ("oMath", "oMathPara"):
            text = _math(el).strip()
            if text:
                out.line(text)
        elif tag in _BLOCK:
            _docx_walk(el, out)


def _flat(p):
    return "".join(x for x in _flow(p) if isinstance(x, str))


def _docx_notes(zf, part, tag, heading):
    if part not in zf.namelist():
        return ""
    root = _xml(zf, part)
    items = []
    for n in root:
        if _local(n) != tag or _attr(n, "type") not in (None, "normal"):
            continue
        text = " ".join(t for t in (_flat(p).strip() for p in _cell_paras(n)) if t)
        if text:
            items.append(f"[{_attr(n, 'id')}] {text}")
    return f"\n\n--- {heading} ---\n" + "\n".join(items) if items else ""


def _part_text(zf, part):
    """(text, cut): a header or footer part's text on one line, its field results dropped,
    collected paragraph by paragraph only until it passes HEADER_CHARS (cut is then True)."""
    root = _xml(zf, part)
    for parent in list(root.iter()):
        inside = False  # between a complex field's separate and end: its result
        for c in list(parent):
            chars = [_attr(x, "fldCharType") for x in c if _local(x) == "fldChar"]
            inside = "separate" in chars or (inside and "end" not in chars)
            if _local(c) == "fldSimple" or (inside and not chars):
                parent.remove(c)
    text = ""
    for p in _cell_paras(root):
        text = re.sub(r"\s+", " ", text + " " + _flat(p)).strip()
        if len(text) > HEADER_CHARS:
            return text, True
    return text, False


_HF = {"headerReference": "header", "footerReference": "footer"}


def _header_lines(zf, sects, bad):
    """"[header] ..." and "[footer] ..." lines from the parts the sectPrs name, each distinct text once.
    shortcut: every field result is dropped (PAGE and NUMPAGES, but also DATE or STYLEREF)."""
    lines = []
    refs = [(_HF[_local(ref)], _attr(ref, "id")) for s in sects for ref in s if _local(ref) in _HF]
    if not refs:  # nothing to read: the rels part may be damaged without costing a note
        return lines
    try:
        rels = _rels(zf, "word/document.xml")
    except OSError:
        raise
    except Exception:  # side parts: damage (RecursionError too) costs a note, not the body
        bad.append("headers couldn't be read")
        return lines
    parts, seen = {}, set()  # parts: (kind, part) once each, in order: sections often share one header
    for kind, rid in refs:
        rel = rels.get(rid)
        if rel is not None and (kind, rel[1]) not in parts:
            if len(parts) == MAX_HEADER_PARTS:  # each part costs a parse: 100 big ones took seconds
                bad.append("more headers not read")
                break
            parts[(kind, rel[1])] = None
    for kind, part in parts:
        try:
            text, cut = _part_text(zf, part)
        except OSError:
            raise
        except Exception:
            bad.append(f"a {kind} couldn't be read")
            continue
        if text and (kind, text) not in seen:  # the text as collected, before the cut
            seen.add((kind, text))
            lines.append(f"[{kind}] " + (text[:HEADER_CHARS].rstrip() + "\u2026" if cut else text))
    if len(lines) > HEADER_LINES:
        lines[HEADER_LINES:] = [f"(+{len(lines) - HEADER_LINES} more header/footer lines)"]
    return lines


def _docx(path, stack):
    zf = stack.enter_context(_open_zip(path))
    root = _xml(zf, "word/document.xml")
    body = next((c for c in root if _local(c) == "body"), root)
    sects = list(_sectprs(root))
    sects += [c for c in body if _local(c) == "sectPr"]
    out = _Pages([next((_attr(t, "val") for t in s if _local(t) == "type"), None) for s in sects])
    _docx_walk(root, out)
    pages = out.finish()
    empty = [not p.strip() for p in pages]  # the body's own text, before header lines and notes
    head_notes = []  # header parts that couldn't be read: noted on page 1, where their lines go
    head = _header_lines(zf, sects, head_notes)
    head_notes = list(dict.fromkeys(head_notes))
    if head:  # once, before page 1
        pages[0] = "\n".join(head + ([pages[0]] if pages[0] else []))
    bad = []  # footnotes or endnotes that couldn't be read: noted on the last page; the body still is
    for part, tag, heading in (("word/footnotes.xml", "footnote", "footnotes"),
                               ("word/endnotes.xml", "endnote", "endnotes")):
        try:
            pages[-1] += _docx_notes(zf, part, tag, heading)
        except OSError:
            raise
        except Exception:
            bad.append(f"{heading} couldn't be read")

    def get(n):
        notes = ([f"page {n} has no text"] if empty[n - 1] else []) + (head_notes if n == 1 else []) + (
            bad if n == len(pages) else [])
        return f"--- page {n} ---", pages[n - 1], "; ".join(notes) or None
    return len(pages), get


def _open_zip(path):
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise DocumentError("corrupt", f"Not a valid zip file: {e}") from None


# ---- pptx ----

R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _rels(zf, part):
    """{relationship id: (type, target part)} for a part; targets are resolved to zip names."""
    folder, base = posixpath.split(part)
    name = f"{folder}/_rels/{base}.rels"
    if name not in zf.namelist():
        return {}
    out = {}
    for rel in _xml(zf, name):
        target = rel.get("Target") or ""
        if rel.get("TargetMode") == "External":
            continue
        full = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id")] = ((rel.get("Type") or "").rsplit("/", 1)[-1], full)
    return out


def _yx(el):
    """(y, x) of a shape from its a:off; (0, 0) when it has none (it inherits from the layout).
    shortcut: layout positions are not resolved, so such a shape sorts first."""
    for c in el:
        if _local(c) in ("spPr", "grpSpPr", "xfrm"):
            xfrm = c if _local(c) == "xfrm" else next((i for i in c if _local(i) == "xfrm"), None)
            o = next((i for i in xfrm if _local(i) == "off"), None) if xfrm is not None else None
            if o is not None:
                try:
                    return int(o.get("y")), int(o.get("x"))
                except (TypeError, ValueError):
                    return 0, 0
    return 0, 0


def _paragraph_lines(txbody):
    lines = []
    for p in txbody:
        if _local(p) != "p":
            continue
        text = ""
        for c in p:
            t = _local(c)
            if t == "r" or (t == "fld" and not (c.get("type") or "").startswith("slidenum")):
                text += "".join(x.text or "" for x in c if _local(x) == "t")
            elif t == "br":
                text += "\n"
        if text.strip():
            lines.append(text.strip())
    return lines


def _tc_text(tc):
    tb = next((c for c in tc if _local(c) == "txBody"), None)
    return _cell(" ".join(_paragraph_lines(tb))) if tb is not None else ""


def _placeholder(sp):
    for el in sp.iter():
        if _local(el) == "ph":
            return el.get("type") or "body"
    return None


def _frame_lines(frame, zf, rels, bad):
    """A graphicFrame's lines: table rows, "[chart: title]", or SmartArt text one line per point.
    A chart or SmartArt whose part can't be read, or any other graphic object, adds its kind to bad."""
    data = next((c for c in frame.iter() if _local(c) == "graphicData"), None)
    uri = (data.get("uri") or "") if data is not None else ""
    kind = "chart" if uri.endswith("/chart") else "SmartArt" if uri.endswith("/diagram") else None
    if kind is None:
        rows = ["| " + " | ".join(_tc_text(tc) for tc in tr if _local(tc) == "tc") + " |"
                for t in frame.iter() if _local(t) == "tbl" for tr in t if _local(tr) == "tr"]
        if not rows and not uri.endswith("/table"):  # chartex, OLE and the like
            bad.append("graphic object")
        return rows
    ref = next((c for c in data if _local(c) in ("chart", "relIds")), None)
    rel = rels.get(_attr(ref, "dm" if kind == "SmartArt" else "id")) if ref is not None else None
    try:
        root = _xml(zf, rel[1]) if rel is not None else None
    except OSError:
        raise
    except Exception:  # a side part: damage (RecursionError too) costs a note, not the slide
        root = None
    if root is None:
        bad.append(kind)
        return []
    if kind == "SmartArt":
        return [" ".join(ls) for pt in root.iter() if _local(pt) == "pt"
                for t in pt if _local(t) == "t" for ls in [_paragraph_lines(t)] if ls]
    chart = next((c for c in root if _local(c) == "chart"), root)
    title = next((c for c in chart if _local(c) == "title"), None)  # not an axis title
    text = ""
    if title is not None:
        rich = next((c for c in title.iter() if _local(c) == "rich"), None)
        text = " ".join(_paragraph_lines(rich) if rich is not None else
                        [v.text.strip() for v in title.iter() if _local(v) == "v" and (v.text or "").strip()])
    return [f"[chart: {text}]" if text else "[chart]"]


def _shape_items(tree, ctx):
    """[(position, lines, is_title)] for the shapes under tree, groups flattened into one item.
    ctx is (zip, slide rels, list collecting unreadable chart/SmartArt kinds)."""
    items = []
    for el in tree:
        tag = _local(el)
        title = False
        if tag == "sp":
            ph = _placeholder(el)
            if ph in ("ftr", "dt", "sldNum"):
                continue
            body = next((c for c in el if _local(c) == "txBody"), None)
            lines = _paragraph_lines(body) if body is not None else []
            title = ph in ("title", "ctrTitle")
        elif tag == "grpSp":
            lines = [line for _, ls, _ in sorted(_shape_items(el, ctx), key=lambda i: i[0]) for line in ls]
        elif tag == "graphicFrame":
            lines = _frame_lines(el, *ctx)
        elif tag == "AlternateContent":  # the Choice; the Fallback is a copy
            choice = next((c for c in el if _local(c) == "Choice"), None)
            items += _shape_items(choice, ctx) if choice is not None else []
            continue
        else:
            continue
        if lines:
            items.append((_yx(el), lines, title))
    return items


def _slide_text(zf, part):
    root = _xml(zf, part)
    rels, bad = _rels(zf, part), []
    tree = next((c for c in root.iter() if _local(c) == "spTree"), None)
    items = _shape_items(tree, (zf, rels, bad)) if tree is not None else []
    lines = ["# " + " ".join(ls) for _, ls, title in items if title]
    lines += [line for _, ls, title in sorted((i for i in items if not i[2]), key=lambda i: i[0]) for line in ls]
    body = "\n".join(lines)
    notes_part = next((t for kind, t in rels.values() if kind == "notesSlide"), None)
    if notes_part and notes_part in zf.namelist():
        try:
            notes_tree = next((c for c in _xml(zf, notes_part).iter() if _local(c) == "spTree"), [])
            notes = [line for sp in notes_tree if _local(sp) == "sp" and _placeholder(sp) == "body"
                     for tb in sp if _local(tb) == "txBody" for line in _paragraph_lines(tb)]
        except OSError:
            raise
        except Exception:  # the same rule as a docx side part: a note, and the slide stays
            notes = []
            bad.append("notes part")
        if notes:
            body = (body + "\n\n" if body else "") + "Notes:\n" + "\n".join(notes)
    pics = tree is not None and any(_local(e) == "pic" for e in tree.iter())
    return body, root.get("show") in ("0", "false", "off"), bad, pics


def _pptx(path, stack):
    with _open_zip(path) as zf:
        rels = _rels(zf, "ppt/presentation.xml")
        ids = [i for i in _xml(zf, "ppt/presentation.xml").iter() if _local(i) == "sldId"]
    slides = []
    for i in ids:
        rel = rels.get(i.get(f"{{{R_NS}}}id"))
        if rel is None or rel[0] != "slide":
            raise DocumentError("corrupt", "A slide in ppt/presentation.xml has no matching relationship")
        slides.append(rel[1])
    memo = {}  # cached with get, so each slide is parsed once

    def get(n):
        if n not in memo:
            with _open_zip(path) as zf:  # its own handle: a cached get outlives the first call
                body, hidden, bad, pics = _slide_text(zf, slides[n - 1])
            notes = [f"slide {n} has a {kind} that couldn't be read" for kind in dict.fromkeys(bad)]
            if not body and not bad:
                notes.append(f"slide {n} has no text" + (" (pictures only?)" if pics else ""))
            memo[n] = f"--- slide {n}{' (hidden)' if hidden else ''} ---", body, "; ".join(notes) or None
        return memo[n]
    return len(slides), get


# ---- pdf ----

_AES_MESSAGE = "this PDF is AES-encrypted: install cryptography (pip install cryptography), or the pdf extra"


def _pdf(path, stack):
    try:
        import pypdf
        from pypdf import errors
    except ImportError:
        raise DocumentError("missing_extra", "install the pdf extra (pypdf) to read PDF text") from None
    # A file handle, so pypdf reads pages on demand and not the whole file.
    handle = stack.enter_context(open(path, "rb"))
    try:
        reader = pypdf.PdfReader(handle)
        if reader.is_encrypted and not reader.decrypt(""):
            raise DocumentError("encrypted", "The PDF is password protected")
        total = len(reader.pages)
    except DocumentError:
        raise
    except errors.DependencyError:  # AES-256 fails in decrypt
        raise DocumentError("missing_extra", _AES_MESSAGE) from None
    except OSError:
        raise
    except Exception as e:
        raise DocumentError("corrupt", f"Cannot read the PDF: {e}") from None

    def get(n):
        marker = f"--- page {n} ---"
        try:
            text = (reader.pages[n - 1].extract_text() or "").strip()
        except errors.DependencyError:  # AES-128 decrypts without it, then fails here
            raise DocumentError("missing_extra", _AES_MESSAGE) from None
        except OSError:
            raise
        except Exception as e:
            return marker, "", f"page {n} could not be read: {e}"
        return marker, text, None if text else f"page {n} has no text layer (scanned image?)"
    return total, get


# ---- assembling the result ----

_FORMATS = {"docx": _docx, "pptx": _pptx, "pdf": _pdf}
_CACHE, _CACHE_LOCK = {}, threading.Lock()  # (kind, path, mtime_ns, size) -> (total, get)


def _load(kind, path, stack):
    """(total, get) for the file. docx and pptx stay cached for the 4 latest files, so
    paging through a big one parses it once; pypdf already reads pages on demand."""
    if kind == "pdf":
        return _pdf(path, stack)
    path = os.path.abspath(path)  # a cached pptx get reopens it, maybe after a chdir
    st = os.stat(path)
    key = (kind, path, st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _CACHE.pop(key, None)
    if hit is None:
        hit = _FORMATS[kind](path, stack)
    with _CACHE_LOCK:
        _CACHE[key] = hit  # newest last
        while len(_CACHE) > 4:
            del _CACHE[next(iter(_CACHE))]
    return hit


def extract(path, kind=None, *, pages=None, max_chars=100_000, offset=0):
    """Text of a PDF, .docx or .pptx file. See the module docstring for the result.

    pages selects pages (slides) by number, at most MAX_PAGES: "3", "1-5", "2,4,7-9",
    or "5-" for page 5 on; ranges past the end are clamped. Without it, "1-": the
    result runs from page 1 until max_chars or MAX_PAGES. offset skips that many
    characters of the first returned page (to continue a cut page). kind is what
    detect returned, so the file isn't sniffed twice; None runs detect.
    """
    start = _clock()
    if kind is None:
        kind = detect(path)
    if kind in ("ole", None) and os.path.splitext(str(path))[1].lower() in _SHEET_EXT:
        raise DocumentError("unsupported", _SHEET_MESSAGE)
    if kind == "ole":
        raise DocumentError("unsupported", _OLE_MESSAGE)
    if kind is None:
        raise DocumentError("unsupported", "Not a PDF, .docx or .pptx file")
    if not isinstance(kind, str) or kind not in _FORMATS:
        raise _bad(f"kind must be pdf, docx, pptx or None, not {kind!r}")
    if not isinstance(max_chars, int) or max_chars < MIN_CHARS:
        raise _bad(f"max_chars must be an integer of at least {MIN_CHARS}")
    if not isinstance(offset, int) or offset < 0:
        raise _bad("offset must be an integer of 0 or more")
    ranges = _parse_pages("1-" if pages is None else pages)
    with ExitStack() as stack:
        try:
            total, get = _load(kind, path, stack)
            unit = "slides" if kind == "pptx" else "pages"
            if total == 0 and pages is None:
                return {"format": kind, "pages_total": 0, "pages": [], "text": "", "truncated": False,
                        "notes": [f"the file has no {unit}"]}
            nums, more = _select(ranges, total)
            if not nums:
                raise _bad(f"Pages {pages!r} are past the end: the file has {total} {unit}")
            result = _assemble(nums, get, max_chars, offset, start, any(b is None for _, b in ranges))
            past = [str(a) if a == b else f"{a}-{b or ''}" for a, b in ranges if a > total]
            if past:  # a range only ending past the end is clamped quietly: "1-20" means "up to 20"
                result["notes"].append(f"left out {unit} past the end: {', '.join(past)} (the file has {total} {unit})")
        except (DocumentError, OSError):  # OSError: the caller's usual file error, not damage
            raise
        except Exception as e:  # RecursionError, ValueError, zlib.error, ET.ParseError...: a damaged file
            raise DocumentError("corrupt", f"can't read this {kind}: {type(e).__name__}: {e}") from None
    if more and "next_page" not in result:
        result["next_page"] = more
    result["truncated"] = "next_page" in result
    return {"format": kind, "pages_total": total, **result}


def _assemble(nums, get, max_chars, offset, start, open_ended=False):
    """Join pages, whole while they fit; the first one is cut if it alone is too long.
    Stops before a page once TIME_BUDGET_SECONDS have passed since start; the note's hint
    covers only the selected pages left (open_ended: the selection had an open "N-")."""
    parts, returned, notes, used = [], [], [], 0
    result = {}
    for i, n in enumerate(nums):
        if parts and _clock() - start >= TIME_BUDGET_SECONDS:
            result["next_page"] = n
            rest = nums[i:]
            if rest == list(range(n, rest[-1] + 1)):
                hint = f"{n}-" if open_ended else f"{n}-{rest[-1]}"
            else:
                hint = ",".join(map(str, rest)) + ("-" if open_ended else "")
            notes.append(f"stopped after {TIME_BUDGET_SECONDS} s; continue with pages '{hint}'")
            break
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
