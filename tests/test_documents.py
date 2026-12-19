import os
import re
import sys
import zipfile

import pytest

from agent_runtime import documents
from agent_runtime.documents import DocumentError, detect, extract
from test_runtime import make


@pytest.fixture(autouse=True)
def empty_cache():
    documents._CACHE.clear()


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
CONTENT_TYPES = '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'


def zipped(path, members):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return str(path)


# ---- docx fixtures ----

def wr(text):
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def wp(*runs, style=None, num=None, before=False, extra="", num_id=1):
    ppr = extra
    if style:
        ppr += f'<w:pStyle w:val="{style}"/>'
    if before:
        ppr += "<w:pageBreakBefore/>"
    if num is not None:
        ppr += f'<w:numPr><w:ilvl w:val="{num}"/><w:numId w:val="{num_id}"/></w:numPr>'
    runs = [wr(r) if not r.startswith("<") else r for r in runs]
    return f"<w:p><w:pPr>{ppr}</w:pPr>{''.join(runs)}</w:p>"


def wtable(*rows):
    trs = "".join("<w:tr>" + "".join(f"<w:tc>{wp(c)}</w:tc>" for c in row) + "</w:tr>" for row in rows)
    return f"<w:tbl>{trs}</w:tbl>"


def notes_part(tag, items):
    inner = '<w:{0} w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:{0}>'.format(tag)
    for i, text in items:
        inner += f'<w:{tag} w:id="{i}">{wp(text)}</w:{tag}>'
    return f'<w:{tag}s xmlns:w="{W}">{inner}</w:{tag}s>'


def make_docx(tmp_path, body, footnotes=None, endnotes=None, name="d.docx"):
    members = {
        "[Content_Types].xml": CONTENT_TYPES,
        "word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>',
        "word/header1.xml": f'<w:hdr xmlns:w="{W}">{wp("HEADERTEXT")}</w:hdr>',
        "word/footer1.xml": f'<w:ftr xmlns:w="{W}">{wp("FOOTERTEXT")}</w:ftr>',
    }
    if footnotes:
        members["word/footnotes.xml"] = notes_part("footnote", footnotes)
    if endnotes:
        members["word/endnotes.xml"] = notes_part("endnote", endnotes)
    return zipped(tmp_path / name, members)


PAGE_BREAK = '<w:r><w:br w:type="page"/></w:r>'
RENDERED_BREAK = "<w:r><w:lastRenderedPageBreak/></w:r>"
DRAWING = "<w:r><w:drawing/></w:r>"


def sect_pr(kind=None):
    return "<w:sectPr>" + (f'<w:type w:val="{kind}"/>' if kind else "") + "</w:sectPr>"


def body_of(result):
    """The text without its marker lines."""
    return "\n".join(l for l in result["text"].split("\n") if not re.fullmatch(r"--- (page|slide) \d+.*---", l))


# ---- detect ----

def test_detect_docx_by_content_not_name(tmp_path):
    path = make_docx(tmp_path, wp("hi"), name="renamed.bin")
    assert detect(path) == "docx"


_PPT_ZIP = {".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm"}


@pytest.mark.parametrize("name, first", [("t" + ext, "other/x.xml") for ext in sorted(documents._ZIP_EXT)]
                         + [("t.bin", "customXml/item1.xml")])
def test_detect_office_zip_with_a_custom_xml_first_member_or_a_template_extension(tmp_path, name, first):
    pptx = os.path.splitext(name)[1] in _PPT_ZIP
    main = {"ppt/presentation.xml": "<x/>"} if pptx else {"word/document.xml": "<x/>"}
    path = zipped(tmp_path / name, {first: "<x/>", "[Content_Types].xml": CONTENT_TYPES, **main})
    assert detect(path) == ("pptx" if pptx else "docx")


def test_detect_none_for_a_non_office_zip_with_a_custom_xml_first_member(tmp_path):
    from agent_runtime.errors import RuntimeFault
    zipped(tmp_path / "a.jar", {"customXml/i.xml": "<x/>", "META-INF/MANIFEST.MF": "x"})
    assert detect(str(tmp_path / "a.jar")) is None
    with pytest.raises(RuntimeFault) as fault:  # a plain read still refuses it as binary
        make(tmp_path).cap.filesystem("read", "a.jar")
    assert fault.value.code == "binary_file"


def test_detect_none_for_a_workbook_zip_with_a_custom_xml_first_member(tmp_path):
    path = zipped(tmp_path / "b.jar", {"customXml/i.xml": "<x/>", "[Content_Types].xml": CONTENT_TYPES,
                                       "xl/workbook.xml": "<workbook/>"})
    assert detect(path) is None


def test_detect_pdf_header(tmp_path):
    p = tmp_path / "a.dat"
    p.write_bytes(b"%PDF-1.4\n%%EOF\n")
    assert detect(str(p)) == "pdf"


def test_detect_none_for_plain_zip_xlsx_and_text(tmp_path):
    assert detect(zipped(tmp_path / "a.zip", {"hello.txt": "hi"})) is None
    xlsx = zipped(tmp_path / "b.xlsx", {"[Content_Types].xml": CONTENT_TYPES, "xl/workbook.xml": "<workbook/>"})
    assert detect(xlsx) is None
    t = tmp_path / "c.txt"
    t.write_text("just text")
    assert detect(str(t)) is None
    t.write_text("PKZIP notes, not a zip")
    assert detect(str(t)) is None
    # a zip with a docx part but no content types file is not a docx
    assert detect(zipped(tmp_path / "d.zip", {"word/document.xml": "<x/>"})) is None


def truncate_half(path):
    data = open(path, "rb").read()
    open(path, "wb").write(data[:len(data) // 2])
    return path


def test_detect_truncated_office_zip_is_corrupt(tmp_path):
    for path in (make_docx(tmp_path, wp("x" * 2000), name="t.bin"),  # by its first member
                 zipped(tmp_path / "u.pptx", {"hello.txt": "hi" * 500, "ppt/presentation.xml": "<x/>"})):  # by extension
        with pytest.raises(DocumentError) as e:
            detect(truncate_half(path))
        assert e.value.code == "corrupt" and "zip directory" in e.value.message
    assert detect(truncate_half(zipped(tmp_path / "plain.zip", {"hello.txt": "hi" * 500}))) is None


def test_detect_pdf_marker_after_junk_only_in_a_pdf(tmp_path):
    t = tmp_path / "notes.txt"
    t.write_bytes(b"how to spot a PDF: it starts with %PDF-1.7\n")
    assert detect(str(t)) is None
    p = tmp_path / "j.pdf"
    p.write_bytes(b"0123456789%PDF-1.4\n%%EOF\n")
    assert detect(str(p)) == "pdf"


OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 504


def test_ole_office_file_is_unsupported_with_advice(tmp_path):
    p = tmp_path / "locked.docx"
    p.write_bytes(OLE)
    assert detect(str(p)) == "ole"
    with pytest.raises(DocumentError) as e:
        extract(str(p))
    assert e.value.code == "unsupported" and "(OLE)" in e.value.message and ".xlsx" not in e.value.message
    assert "save it without a password as .docx, .pptx or PDF" in e.value.message
    m = tmp_path / "setup.msi"
    m.write_bytes(OLE)
    assert detect(str(m)) is None


@pytest.mark.parametrize("ext", sorted(documents._ZIP_EXT))
def test_a_password_protected_office_template_gets_the_ole_advice(tmp_path, ext):
    p = tmp_path / ("locked" + ext)
    p.write_bytes(OLE)
    assert detect(str(p)) == "ole"
    with pytest.raises(DocumentError) as e:
        extract(str(p))
    assert e.value.code == "unsupported" and "save it without a password" in e.value.message


@pytest.mark.parametrize("ext", [".dot", ".pot", ".pps"])
def test_a_legacy_office_template_gets_the_ole_advice(tmp_path, ext):
    p = tmp_path / ("locked" + ext)
    p.write_bytes(OLE)
    assert detect(str(p)) == "ole"
    with pytest.raises(DocumentError) as e:
        extract(str(p))
    assert e.value.code == "unsupported" and "save it without a password" in e.value.message


@pytest.mark.parametrize("name", ["a.xls", "a.xlsx", "a.xlsm", "a.xlsb"])
def test_spreadsheets_get_the_spreadsheet_message(tmp_path, name):
    ole = tmp_path / name
    ole.write_bytes(OLE)
    sheet = zipped(tmp_path / ("zip" + name), {"[Content_Types].xml": CONTENT_TYPES, "xl/workbook.xml": "<workbook/>"})
    for path in (str(ole), sheet):
        with pytest.raises(DocumentError) as e:
            extract(path)
        assert e.value.code == "unsupported" and e.value.message == "spreadsheets aren't supported; export it as PDF"


def test_extract_with_kind_skips_detect(tmp_path, monkeypatch):
    path = make_docx(tmp_path, wp("hi"))
    monkeypatch.setattr(documents, "detect", lambda p: pytest.fail("detect ran"))
    assert body_of(extract(path, "docx")) == "hi"
    for kind in ("xlsx", ["docx"]):
        with pytest.raises(DocumentError) as e:
            extract(path, kind)
        assert e.value.code == "invalid_arguments"


def test_extract_unsupported_file(tmp_path):
    t = tmp_path / "c.txt"
    t.write_text("just text")
    with pytest.raises(DocumentError) as e:
        extract(str(t))
    assert e.value.code == "unsupported"


def test_io_errors_are_not_called_corrupt(tmp_path, monkeypatch):
    path = make_docx(tmp_path, wp("x"))

    def locked(*a, **k):
        raise PermissionError("locked")
    monkeypatch.setitem(documents._FORMATS, "docx", locked)
    with pytest.raises(PermissionError):
        extract(path)
    monkeypatch.setattr(documents.zipfile, "ZipFile", locked)
    with pytest.raises(PermissionError):
        detect(path)


@pytest.mark.parametrize("target", ["word/document.xml", "word/_rels/document.xml.rels", "word/rId1.xml",
                                    "word/footnotes.xml"])
def test_member_os_errors_stay_os_errors(tmp_path, monkeypatch, target):
    body = wp("x") + '<w:sectPr><w:headerReference w:type="default" r:id="rId1"/></w:sectPr>'
    path = zipped(tmp_path / "m.docx", {
        "[Content_Types].xml": CONTENT_TYPES,
        "word/_rels/document.xml.rels": f'<Relationships xmlns="{RELS}">{rel("rId1", "header", "rId1.xml")}</Relationships>',
        "word/document.xml": f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}</w:body></w:document>',
        "word/rId1.xml": f'<w:hdr xmlns:w="{W}">{wp("H")}</w:hdr>',
        "word/footnotes.xml": notes_part("footnote", [(1, "n")])})
    real = zipfile.ZipFile.open

    def locked(self, name, *a, **k):
        if getattr(name, "filename", name) == target:
            raise PermissionError("locked")
        return real(self, name, *a, **k)
    monkeypatch.setattr(zipfile.ZipFile, "open", locked)
    with pytest.raises(PermissionError):
        extract(path)


def test_a_damaged_bzip2_member_is_corrupt_not_an_io_error(tmp_path):
    path = tmp_path / "b.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_BZIP2) as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body>{wp("hello " * 50)}</w:body></w:document>')
    _, data_at = local_header(str(path), "word/document.xml")
    set_bytes(str(path), data_at + 4, b"\xff" * 8)  # past "BZh9": the block header
    with pytest.raises(DocumentError) as e:
        extract(str(path))
    assert e.value.code == "corrupt"


def test_unexpected_errors_become_corrupt(tmp_path, monkeypatch):
    def broken(*a):
        raise KeyError("x")
    monkeypatch.setattr(documents, "_docx_walk", broken)
    with pytest.raises(DocumentError) as e:
        extract(make_docx(tmp_path, wp("x")))
    assert e.value.code == "corrupt" and "can't read this docx: KeyError" in e.value.message


def test_corrupt_xml_is_corrupt(tmp_path):
    path = zipped(tmp_path / "bad.docx", {"[Content_Types].xml": CONTENT_TYPES, "word/document.xml": "<w:document"})
    with pytest.raises(DocumentError) as e:
        extract(path)
    assert e.value.code == "corrupt"


def local_header(path, name):
    """Offsets of a zip member's local header and of its data."""
    with zipfile.ZipFile(path) as z:
        h = z.getinfo(name).header_offset
    raw = open(path, "rb").read()
    n, e = int.from_bytes(raw[h + 26:h + 28], "little"), int.from_bytes(raw[h + 28:h + 30], "little")
    return h, h + 30 + n + e


def set_bytes(path, at, new):
    data = bytearray(open(path, "rb").read())
    data[at:at + len(new)] = new
    open(path, "wb").write(bytes(data))


def test_damaged_member_is_corrupt(tmp_path):
    path = make_docx(tmp_path, wp("hello " * 50))
    _, data_at = local_header(path, "word/document.xml")
    set_bytes(path, data_at, b"\x07")  # a deflate block of the reserved type
    with pytest.raises(DocumentError) as e:
        extract(path)
    assert e.value.code == "corrupt"


def test_encrypted_member_is_unsupported(tmp_path):
    path = make_docx(tmp_path, wp("x"))
    h, _ = local_header(path, "word/document.xml")
    raw = open(path, "rb").read()
    central = raw.rfind(b"word/document.xml") - 46
    assert raw[central:central + 4] == b"PK\x01\x02"
    for at in (h + 6, central + 8):  # general purpose flags: bit 0 is "encrypted"
        set_bytes(path, at, bytes([raw[at] | 1]))
    with pytest.raises(DocumentError) as e:
        extract(path)
    assert e.value.code == "unsupported" and "encrypted part" in e.value.message


def test_deep_docx_nesting_is_corrupt(tmp_path):
    body = "<w:sdt><w:sdtContent>" * 3000 + wp("deep") + "</w:sdtContent></w:sdt>" * 3000
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(1000)  # 3000 levels must overflow, whatever limit the runner set
    try:
        with pytest.raises(DocumentError) as e:
            extract(make_docx(tmp_path, body))
    finally:
        sys.setrecursionlimit(old)
    assert e.value.code == "corrupt" and "can't read this docx: RecursionError" in e.value.message


def test_doctype_late_in_a_part_is_refused(tmp_path):
    doc = (f'<?xml version="1.0"?><!--{" " * 4096}--><!DOCTYPE w:document [<!ENTITY e "boom">]>'
           f'<w:document xmlns:w="{W}"><w:body>{wp("&e;")}</w:body></w:document>')
    path = zipped(tmp_path / "late.docx", {"[Content_Types].xml": CONTENT_TYPES, "word/document.xml": doc})
    with pytest.raises(DocumentError) as e:
        extract(path)
    assert e.value.code == "corrupt" and "DOCTYPE" in e.value.message


@pytest.mark.parametrize("declared,codec", [("UTF-16", "utf-16"), ("UTF-16LE", "utf-16-le"),
                                            ("UTF-32", "utf-32"), ("ISO-8859-1", "latin-1")])
def test_part_that_is_not_utf8_is_refused(tmp_path, declared, codec):
    doc = f'<?xml version="1.0" encoding="{declared}"?><w:document xmlns:w="{W}"><w:body>{wp("hi")}</w:body></w:document>'
    path = zipped(tmp_path / "u.docx", {"[Content_Types].xml": CONTENT_TYPES, "word/document.xml": doc.encode(codec)})
    with pytest.raises(DocumentError) as e:
        extract(path)
    assert e.value.code == "unsupported" and e.value.message == "a part of this file isn't UTF-8"


def test_utf8_bom_and_declaration_are_read(tmp_path):
    cafe = wp("caf\u00e9")  # no backslash inside f-string braces: a SyntaxError on 3.11
    doc = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}"><w:body>{cafe}</w:body></w:document>'
    path = zipped(tmp_path / "b.docx", {"[Content_Types].xml": CONTENT_TYPES,
                                        "word/document.xml": b"\xef\xbb\xbf" + doc.encode("utf-8")})
    assert body_of(extract(path)) == "caf\u00e9"


# ---- page selectors (through docx with three pages) ----

@pytest.fixture
def three_pages(tmp_path):
    return make_docx(tmp_path, wp("one") + wp("two", before=True) + wp("three", before=True))


@pytest.mark.parametrize("spec,expected", [("1", [1]), ("2-3", [2, 3]), ("1,3", [1, 3]), ("3,1-2", [1, 2, 3]),
                                           (" 2 , 3 ", [2, 3]), (2, [2]), ("1-", [1, 2, 3]), ("3-", [3]),
                                           (" 2 - ", [2, 3]), ("2-9", [2, 3]), ("1,4", [1])])
def test_valid_selectors(three_pages, spec, expected):
    assert extract(three_pages, pages=spec)["pages"] == expected


def test_pages_past_the_end_in_a_list_get_a_note(three_pages):
    r = extract(three_pages, pages="1,4")
    assert r["pages"] == [1] and r["notes"] == ["left out pages past the end: 4 (the file has 3 pages)"]
    assert extract(three_pages, pages="2,5-6,9-")["notes"] == ["left out pages past the end: 5-6, 9- (the file has 3 pages)"]
    assert extract(three_pages, pages="2-9")["notes"] == []  # a range whose end runs past is clamped quietly


class FakeClock:
    """documents._clock for tests: returns .now, which a slowed get moves on."""

    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now


def slow_pages(monkeypatch, seconds):
    """Each page's get takes `seconds` on a fake clock."""
    clock, real = FakeClock(), documents._load

    def load(*a):
        total, get = real(*a)

        def timed(n):
            clock.now += seconds
            return get(n)
        return total, timed
    monkeypatch.setattr(documents, "_clock", clock)
    monkeypatch.setattr(documents, "_load", load)


def test_time_budget_stops_between_pages(three_pages, monkeypatch):
    slow_pages(monkeypatch, 6)
    r = extract(three_pages)
    assert r["pages"] == [1, 2] and r["next_page"] == 3 and r["truncated"] is True
    assert r["notes"] == ["stopped after 10 s; continue with pages '3-'"]


@pytest.mark.parametrize("spec,seconds,hint", [("1-3", 6, "3-3"), ("1,3,7", 10, "3,7")])
def test_time_budget_hint_covers_only_the_selected_pages_left(tmp_path, monkeypatch, spec, seconds, hint):
    path = make_docx(tmp_path, wp("1") + "".join(wp(str(i), before=True) for i in range(2, 8)))
    slow_pages(monkeypatch, seconds)
    assert extract(path, pages=spec)["notes"] == [f"stopped after 10 s; continue with pages '{hint}'"]


@pytest.mark.parametrize("spec", ["", "0", "a", "3-1", "1,,2", "-3", "-", "1--2", "1.5", "4", "4-", "5-9",
                                  "9" * 5000, "12345678", "1," * 150])
def test_invalid_selectors(three_pages, spec):
    with pytest.raises(DocumentError) as e:
        extract(three_pages, pages=spec)
    assert e.value.code == "invalid_arguments"


@pytest.mark.parametrize("spec,message", [("1," * 150 + "1", "is too long"), ("12345678", "at most 7 digits")])
def test_selector_length_and_digit_caps(three_pages, spec, message):
    with pytest.raises(DocumentError) as e:
        extract(three_pages, pages=spec)
    assert e.value.code == "invalid_arguments" and message in e.value.message


@pytest.mark.parametrize("spec", ["1-21", "1-10,11-21", "1-1000000"])
def test_more_than_20_pages_refused(three_pages, spec):
    with pytest.raises(DocumentError) as e:
        extract(three_pages, pages=spec)
    assert e.value.code == "invalid_arguments"
    assert "20" in e.value.message


def test_bad_max_chars_and_offset(three_pages):
    for kw in ({"max_chars": 5}, {"offset": -1}, {"offset": 10_000}):
        with pytest.raises(DocumentError) as e:
            extract(three_pages, **kw)
        assert e.value.code == "invalid_arguments"


# ---- docx ----

def test_docx_headings_lists_tabs_and_breaks(tmp_path):
    body = (wp("Doc title", style="Title") + wp("Intro", style="Heading1") + wp("Sub", style="Heading2")
            + wp("plain text") + wp("first item", num=0) + wp("nested item", num=1)
            + wp("a", "<w:r><w:tab/></w:r>", "b") + wp("line1", "<w:r><w:br/></w:r>", "line2"))
    r = extract(make_docx(tmp_path, body))
    assert r["format"] == "docx" and r["pages_total"] == 1 and r["pages"] == [1]
    assert r["text"] == ("--- page 1 ---\n# Doc title\n# Intro\n## Sub\nplain text\n- first item\n  - nested item\n"
                         "a\tb\nline1\nline2")
    assert "truncated" in r and r["truncated"] is False and "next_page" not in r


def test_empty_docx_is_one_page_with_a_note(tmp_path):
    r = extract(make_docx(tmp_path, ""))
    assert r["pages_total"] == 1 and r["pages"] == [1] and r["notes"] == ["page 1 has no text"]


def test_docx_num_id_0_is_not_a_list(tmp_path):
    assert body_of(extract(make_docx(tmp_path, wp("plain", num=0, num_id=0) + wp("item", num=0)))) == "plain\n- item"


def test_docx_odd_list_levels(tmp_path):
    body = wp("odd", num="\u00b2") + wp("deep", num="50")
    assert body_of(extract(make_docx(tmp_path, body))) == "- odd\n" + "  " * 8 + "- deep"


def test_docx_table_as_pipe_rows_and_skips_header_footer(tmp_path):
    body = wp("before") + wtable(["a", "b"], ["c", "d|e"]) + wp("after")
    r = extract(make_docx(tmp_path, body))
    assert r["text"] == "--- page 1 ---\nbefore\n| a | b |\n| c | d\\|e |\nafter"
    assert "HEADERTEXT" not in r["text"] and "FOOTERTEXT" not in r["text"]


def test_docx_headers_and_footers_come_first_once(tmp_path):
    begin = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> PAGE </w:instrText></w:r>'
             '<w:r><w:fldChar w:fldCharType="separate"/></w:r>')
    end = '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    simple = '<w:fldSimple w:instr=" NUMPAGES ">' + wr("9") + "</w:fldSimple>"
    refs = '<w:headerReference w:type="default" r:id="rId1"/><w:footerReference w:type="default" r:id="rId2"/>'
    broken = '<w:footerReference w:type="even" r:id="rId3"/>'  # its part is missing
    body = (wp("one", extra=f"<w:sectPr>{refs}</w:sectPr>") + wp("two")
            + f'<w:sectPr><w:type w:val="continuous"/>{refs}{broken}</w:sectPr>')
    rels = (f'<Relationships xmlns="{RELS}">' + rel("rId1", "header", "header1.xml")
            + rel("rId2", "footer", "footer1.xml") + rel("rId3", "footer", "missing.xml") + "</Relationships>")
    path = zipped(tmp_path / "h.docx", {
        "[Content_Types].xml": CONTENT_TYPES, "word/_rels/document.xml.rels": rels,
        "word/document.xml": f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}</w:body></w:document>',
        "word/header1.xml": f'<w:hdr xmlns:w="{W}">{wp("Report ", begin, wr("7"), end)}</w:hdr>',
        "word/footer1.xml": f'<w:ftr xmlns:w="{W}">{wp("Page ", begin, wr("3"), end, " of ", simple)}</w:ftr>'})
    r = extract(path)
    assert r["text"] == "--- page 1 ---\n[header] Report\n[footer] Page of\none\ntwo"
    assert r["notes"] == ["a footer couldn't be read"]


def hdr_ref(rid, kind="header"):
    return f'<w:{kind}Reference w:type="default" r:id="{rid}"/>'


def hdr_docx(tmp_path, body, parts, rels=None):
    """A docx whose body names header/footer parts: parts maps an rId to (kind, part xml), or
    (kind, None) for a missing part; rels replaces document.xml.rels."""
    if rels is None:
        rels = (f'<Relationships xmlns="{RELS}">'
                + "".join(rel(rid, kind, f"{rid}.xml") for rid, (kind, _) in parts.items()) + "</Relationships>")
    members = {"[Content_Types].xml": CONTENT_TYPES, "word/_rels/document.xml.rels": rels,
               "word/document.xml": f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}</w:body></w:document>'}
    for rid, (kind, xml) in parts.items():
        tag = "hdr" if kind == "header" else "ftr"
        if xml is not None:
            members[f"word/{rid}.xml"] = f'<w:{tag} xmlns:w="{W}">{xml}</w:{tag}>'
    return zipped(tmp_path / "h.docx", members)


@pytest.mark.parametrize("rels", ["<Relationships", '<?xml version="1.0"?><x/>'.encode("utf-16")], ids=["bad xml", "utf-16"])
def test_docx_unreadable_rels_part_still_reads_the_body(tmp_path, rels):
    body = wp("body text") + f"<w:sectPr>{hdr_ref('rId1')}</w:sectPr>"
    r = extract(hdr_docx(tmp_path, body, {"rId1": ("header", wp("H"))}, rels=rels))
    assert r["text"] == "--- page 1 ---\nbody text" and r["notes"] == ["headers couldn't be read"]


def test_docx_unreadable_rels_part_is_not_read_when_no_header_is_named(tmp_path, monkeypatch):
    read, real = [], documents._xml
    monkeypatch.setattr(documents, "_xml", lambda zf, name: read.append(name) or real(zf, name))
    r = extract(hdr_docx(tmp_path, wp("body text") + "<w:sectPr/>", {}, rels="<Relationships"))
    assert r["text"] == "--- page 1 ---\nbody text" and r["notes"] == []
    assert "word/_rels/document.xml.rels" not in read


def test_docx_reads_at_most_24_distinct_header_parts(tmp_path, monkeypatch):
    parts = {f"h{i}": ("header", wp(f"H{i}")) for i in range(30)}
    sect = "<w:sectPr>" + "".join(hdr_ref(rid) for rid in parts) + "</w:sectPr>"
    read, real = [], documents._xml
    monkeypatch.setattr(documents, "_xml", lambda zf, name: read.append(name) or real(zf, name))
    r = extract(hdr_docx(tmp_path, wp("body") + sect, parts))
    assert len([n for n in read if re.fullmatch(r"word/h\d+\.xml", n)]) == 24
    assert r["notes"] == ["more headers not read"]


def test_docx_deep_header_gives_a_note_and_the_body(tmp_path):
    deep = "<w:sdt><w:sdtContent>" * 3000 + wp("deep") + "</w:sdtContent></w:sdt>" * 3000
    body = wp("body text") + f"<w:sectPr>{hdr_ref('rId1')}</w:sectPr>"
    r = extract(hdr_docx(tmp_path, body, {"rId1": ("header", deep)}))
    assert r["text"] == "--- page 1 ---\nbody text" and r["notes"] == ["a header couldn't be read"]


def test_docx_shared_header_is_parsed_once_and_missing_parts_noted_once(tmp_path, monkeypatch):
    sect = f'<w:sectPr><w:type w:val="continuous"/>{hdr_ref("rId1")}</w:sectPr>'
    body = "".join(wp(f"s{i}", extra=sect) for i in range(200))
    body += '<w:sectPr><w:type w:val="continuous"/>' + "".join(hdr_ref(f"m{i}", "footer") for i in range(20))
    parts = {"rId1": ("header", wp("Shared")), **{f"m{i}": ("footer", None) for i in range(20)}}
    read, real = [], documents._xml
    monkeypatch.setattr(documents, "_xml", lambda zf, name: read.append(name) or real(zf, name))
    r = extract(hdr_docx(tmp_path, body + "</w:sectPr>", parts))
    assert read.count("word/rId1.xml") == 1
    assert r["notes"] == ["a footer couldn't be read"]
    assert body_of(r).startswith("[header] Shared\ns0\ns1\n")


def test_docx_picture_only_body_with_a_header_has_no_text(tmp_path):
    body = wp(DRAWING) + f"<w:sectPr>{hdr_ref('rId1')}</w:sectPr>"
    r = extract(hdr_docx(tmp_path, body, {"rId1": ("header", wp("H"))}))
    assert r["text"] == "--- page 1 ---\n[header] H" and r["notes"] == ["page 1 has no text"]


def test_docx_broken_header_is_noted_on_page_1(tmp_path):
    body = (wp("one") + wp("two", before=True) + wp("three", before=True)
            + f"<w:sectPr>{hdr_ref('rId1')}</w:sectPr>")
    path = hdr_docx(tmp_path, body, {"rId1": ("header", None)})
    assert extract(path, pages="1")["notes"] == ["a header couldn't be read"]
    assert extract(path, pages="3")["notes"] == []


def test_docx_header_lines_are_cut_deduped_on_full_text_and_capped(tmp_path):
    long = "word " * 100
    parts = {"rId1": ("header", wp(long + "A")), "rId2": ("header", wp(long + "B")),
             **{f"f{i}": ("footer", wp(f"foot {i}")) for i in range(7)}, "f7": ("footer", wp("foot 0"))}
    sect = "<w:sectPr>" + "".join(hdr_ref(rid, kind) for rid, (kind, _) in parts.items()) + "</w:sectPr>"
    r = extract(hdr_docx(tmp_path, wp("body") + sect, parts))
    cut = "[header] " + ("word " * 60).rstrip() + "\u2026"  # A and B differ past the cut: both kept
    assert body_of(r).split("\n") == [cut, cut, "[footer] foot 0", "[footer] foot 1", "[footer] foot 2",
                                      "[footer] foot 3", "(+3 more header/footer lines)", "body"]


def test_docx_header_text_is_collected_only_up_to_the_cut(tmp_path, monkeypatch):
    parts = {"rId1": ("header", "".join(wp(f"para {i}") for i in range(1000)))}
    flat, real = [], documents._flat
    monkeypatch.setattr(documents, "_flat", lambda p: flat.append(1) or real(p))
    r = extract(hdr_docx(tmp_path, wp("body") + f"<w:sectPr>{hdr_ref('rId1')}</w:sectPr>", parts))
    assert body_of(r).startswith("[header] para 0 para 1 ") and body_of(r).endswith("\u2026\nbody")
    assert len(flat) < 100


def test_docx_tracked_changes_keep_insertions_skip_deletions(tmp_path):
    p = ("<w:p>" + wr("keep ") + "<w:ins><w:r><w:t>added</w:t></w:r></w:ins>"
         + '<w:del><w:r><w:delText>gone</w:delText></w:r></w:del>'
         + '<w:moveFrom><w:r><w:t>moved away</w:t></w:r></w:moveFrom></w:p>')
    r = extract(make_docx(tmp_path, p))
    assert body_of(r) == "keep added"


MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def textbox(text):
    """A run with a text box as Word writes it: a DrawingML Choice plus a VML Fallback copy."""
    inner = f"<w:txbxContent>{wp(text)}</w:txbxContent>"
    return (f'<w:r><mc:AlternateContent xmlns:mc="{MC}"><mc:Choice Requires="wps"><w:drawing>'
            f'<wps:wsp xmlns:wps="urn:x-wps"><wps:txbx>{inner}</wps:txbx></wps:wsp></w:drawing></mc:Choice>'
            f'<mc:Fallback><w:pict><v:shape xmlns:v="urn:x-vml"><v:textbox>{inner}</v:textbox></v:shape>'
            f"</w:pict></mc:Fallback></mc:AlternateContent></w:r>")


def omath(text):
    return f'<m:oMath xmlns:m="{M}"><m:r><m:t>{text}</m:t></m:r></m:oMath>'


def sym(font, char):
    return f'<w:r><w:sym w:font="{font}" w:char="{char}"/></w:r>'


def test_docx_text_boxes_are_read_once(tmp_path):
    body = wp("before", textbox("boxed")) + wp("after") + wtable([wr("cell") + textbox("inbox")])
    assert body_of(extract(make_docx(tmp_path, body))) == "before\nboxed\nafter\n| cell inbox |"


def test_docx_deleted_text_boxes_are_skipped(tmp_path):
    gone = "<w:del>" + textbox("gone") + "</w:del><w:moveFrom>" + textbox("away") + "</w:moveFrom>"
    body = wp("a", gone) + wtable([wr("cell") + gone])
    assert body_of(extract(make_docx(tmp_path, body))) == "a\n| cell |"


def sdt(inner):
    return f"<w:sdt><w:sdtContent>{inner}</w:sdtContent></w:sdt>"


def test_docx_rows_and_cells_in_content_controls_are_read(tmp_path):
    body = ("<w:tbl><w:tr><w:tc>" + wp("a") + "</w:tc>" + sdt("<w:tc>" + wp("b") + "</w:tc>") + "</w:tr>"
            + sdt("<w:tr><w:tc>" + wp("c") + "</w:tc></w:tr>") + "</w:tbl>")
    assert body_of(extract(make_docx(tmp_path, body))) == "| a | b |\n| c |"


def test_docx_equations_in_place_and_as_blocks(tmp_path):
    body = wp("so ", omath("x=1"), " holds") + f'<m:oMathPara xmlns:m="{M}">{omath("a+b")}{omath("c")}</m:oMathPara>'
    assert body_of(extract(make_docx(tmp_path, body))) == "so x=1 holds\na+b\nc"


def test_docx_symbols(tmp_path):
    body = wp(sym("Wingdings", "F0FC"), " done ", sym("Wingdings", "F0FB"), " not ", sym("Symbol", "F0B7"),
              sym("Arial", "2192"), sym("Webdings", "F021"), sym("Arial", "zz"))
    assert body_of(extract(make_docx(tmp_path, body))) == "\u2713 done \u2717 not \u2022\u2192[symbol][symbol]"


def test_docx_block_level_insertions_kept_deletions_skipped(tmp_path):
    inner = wp("d", "<w:customXml w:element='y'>" + wr("e") + "</w:customXml>")
    body = (wp("a") + f'<w:ins w:id="1">{wp("b")}</w:ins>' + f'<w:moveTo w:id="2">{wp("c")}</w:moveTo>'
            + f'<w:customXml w:element="x">{inner}</w:customXml>'
            + f'<w:del w:id="3">{wp("gone")}</w:del>' + f'<w:moveFrom w:id="4">{wp("away")}</w:moveFrom>')
    assert body_of(extract(make_docx(tmp_path, body))) == "a\nb\nc\nde"


def test_docx_ruby_reads_the_base_text(tmp_path):
    ruby = "<w:r><w:ruby><w:rubyPr/><w:rt>" + wr("kan") + "</w:rt><w:rubyBase>" + wr("\u6f22") + "</w:rubyBase></w:ruby></w:r>"
    assert body_of(extract(make_docx(tmp_path, wp("a", ruby, "b")))) == "a\u6f22b"


def test_docx_footnotes_and_endnotes_appended(tmp_path):
    path = make_docx(tmp_path, wp("main text"), footnotes=[(1, "first foot"), (2, "second foot")], endnotes=[(1, "an end")])
    r = extract(path)
    assert r["text"] == ("--- page 1 ---\nmain text\n\n--- footnotes ---\n[1] first foot\n[2] second foot"
                         "\n\n--- endnotes ---\n[1] an end")


def test_docx_damaged_footnotes_give_a_note(tmp_path):
    path = zipped(tmp_path / "f.docx", {"[Content_Types].xml": CONTENT_TYPES, "word/footnotes.xml": "<w:footnotes",
                                        "word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{wp("main")}</w:body></w:document>'})
    r = extract(path)
    assert body_of(r) == "main" and r["notes"] == ["footnotes couldn't be read"]


def test_docx_page_breaks_split_pages(tmp_path):
    body = (wp("p1 a") + wp("p1 b", PAGE_BREAK, "p2 a")        # explicit break inside a paragraph
            + wp("p3 a", before=True)                          # pageBreakBefore
            + wp(RENDERED_BREAK, "rest of p4"))                # Word's own layout marker
    r = extract(make_docx(tmp_path, body))
    assert r["pages_total"] == 4
    assert r["text"] == ("--- page 1 ---\np1 a\np1 b\n\n--- page 2 ---\np2 a\n\n--- page 3 ---\np3 a\n\n"
                         "--- page 4 ---\nrest of p4")
    only = extract(make_docx(tmp_path, body), pages="3")
    assert only["text"] == "--- page 3 ---\np3 a" and only["pages"] == [3]


def test_docx_rendered_break_right_after_explicit_break_counts_once(tmp_path):
    body = wp("one", PAGE_BREAK) + wp(RENDERED_BREAK, "two")
    assert extract(make_docx(tmp_path, body))["pages_total"] == 2


def test_docx_two_breaks_make_a_blank_page(tmp_path):
    r = extract(make_docx(tmp_path, wp("a", PAGE_BREAK, PAGE_BREAK, "b")))
    assert r["pages_total"] == 3
    assert r["text"] == "--- page 1 ---\na\n\n--- page 2 ---\n\n\n--- page 3 ---\nb"
    assert r["notes"] == ["page 2 has no text"]


def test_docx_picture_only_page_is_kept_and_noted(tmp_path):
    path = make_docx(tmp_path, wp("a", PAGE_BREAK) + wp(DRAWING) + wp(RENDERED_BREAK, "b"))
    r = extract(path)
    assert r["pages_total"] == 3 and r["notes"] == ["page 2 has no text"]
    assert body_of(extract(path, pages="3")) == "b"


@pytest.mark.parametrize("val", ["0", "false", "off"])
def test_docx_page_break_before_switched_off(tmp_path, val):
    body = wp("a") + wp("b", extra=f'<w:pageBreakBefore w:val="{val}"/>')
    assert extract(make_docx(tmp_path, body))["pages_total"] == 1


def test_docx_page_break_before_on_first_paragraph_adds_no_page(tmp_path):
    assert extract(make_docx(tmp_path, wp("x", before=True) + wp("y")))["pages_total"] == 1


@pytest.mark.parametrize("second,pages", [("nextPage", 2), (None, 2), ("oddPage", 2), ("evenPage", 2),
                                          ("continuous", 1), ("nextColumn", 1)])
def test_docx_section_break_takes_the_next_sections_type(tmp_path, second, pages):
    # section 1's own type (continuous) is how section 1 starts, so it doesn't count here
    body = wp("one", extra=sect_pr("continuous")) + wp("two") + sect_pr(second)
    assert extract(make_docx(tmp_path, body))["pages_total"] == pages


def test_docx_section_breaks_skip_deleted_paragraphs(tmp_path):
    body = (f'<w:del w:id="1">{wp("gone", extra=sect_pr("nextPage"))}</w:del>'
            + wp("one", extra=sect_pr("continuous")) + wp("two") + sect_pr("nextPage"))
    assert extract(make_docx(tmp_path, body))["pages_total"] == 2


def test_docx_table_row_with_rendered_break_starts_a_page(tmp_path):
    def row(*runs):
        return "<w:tr><w:tc>" + wp(*runs) + "</w:tc></w:tr>"
    body = "<w:tbl>" + row("r1") + row("r2") + row(RENDERED_BREAK, "r3") + row("r4") + "</w:tbl>"
    r = extract(make_docx(tmp_path, body))
    assert r["text"] == "--- page 1 ---\n| r1 |\n| r2 |\n\n--- page 2 ---\n| r3 |\n| r4 |"


def test_docx_no_pages_gives_next_page_after_20(tmp_path):
    body = "".join(wp(f"para {i}", before=(i > 0)) for i in range(25))
    r = extract(make_docx(tmp_path, body))
    assert r["pages_total"] == 25 and r["pages"] == list(range(1, 21)) and r["next_page"] == 21
    r2 = extract(make_docx(tmp_path, body), pages="21-25")
    assert r2["pages"] == [21, 22, 23, 24, 25] and "next_page" not in r2


def test_max_chars_cuts_between_pages(tmp_path):
    body = "".join(wp("x" * 100, before=(i > 0)) for i in range(5))
    r = extract(make_docx(tmp_path, body), max_chars=300)
    assert len(r["text"]) <= 300 and r["truncated"] is True
    assert r["pages"] == [1, 2] and r["next_page"] == 3 and "next_offset" not in r


def test_docx_long_page_continues_with_offset(tmp_path):
    words = [f"w{i:03d}" for i in range(400)]
    path = make_docx(tmp_path, wp(" ".join(words)))
    expected = " ".join(words)
    got, offset, calls = "", 0, 0
    while True:
        r = extract(path, max_chars=300, offset=offset)
        calls += 1
        assert len(r["text"]) <= 300
        got += body_of(r)
        if "next_offset" not in r:
            break
        assert r["truncated"] is True and r["next_page"] == 1
        offset = r["next_offset"]
    assert got == expected and calls > 1 and "next_page" not in r


def test_docx_and_pptx_parsed_once_while_unchanged(tmp_path, monkeypatch):
    calls = []
    for kind in ("docx", "pptx"):
        real = documents._FORMATS[kind]
        monkeypatch.setitem(documents._FORMATS, kind, lambda p, s, real=real: calls.append(p) or real(p, s))
    docx = make_docx(tmp_path, wp("one") + wp("two", before=True))
    pptx = make_pptx(tmp_path, [{"shapes": sp("a")}, {"shapes": sp("b")}])
    for path, first, second in ((docx, "one", "two"), (pptx, "a", "b")):
        assert body_of(extract(path, pages="1")) == first and body_of(extract(path, pages="2")) == second
    assert len(calls) == 2
    make_docx(tmp_path, wp("changed text"))  # same path, new size: parsed again
    assert body_of(extract(docx)) == "changed text" and len(calls) == 3
    for i in range(5):
        extract(make_docx(tmp_path, wp("x"), name=f"{i}.docx"))
    assert len(documents._CACHE) == 4


def test_cached_pptx_read_after_chdir(tmp_path, monkeypatch):
    path = make_pptx(tmp_path, [{"shapes": sp("a")}, {"shapes": sp("b")}])
    monkeypatch.chdir(tmp_path)
    assert body_of(extract("d.pptx", pages="1")) == "a"
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    assert body_of(extract(path, pages="2")) == "b"


def test_docx_parsed_again_when_only_mtime_changes(tmp_path):
    path = make_docx(tmp_path, wp("aaa"))
    assert body_of(extract(path)) == "aaa"
    st = os.stat(path)
    make_docx(tmp_path, wp("bbb"))
    assert os.stat(path).st_size == st.st_size  # same size, so only the mtime tells them apart
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5 * 10**9))
    assert body_of(extract(path)) == "bbb"


def test_zip_member_over_50mb_refused(tmp_path):
    big = f'<w:document xmlns:w="{W}"><w:body>{wp("x")}</w:body>' + " " * (51 * 1024 * 1024) + "</w:document>"
    path = zipped(tmp_path / "big.docx", {"[Content_Types].xml": CONTENT_TYPES, "word/document.xml": big})
    with pytest.raises(DocumentError) as e:
        extract(path)
    assert e.value.code == "unsupported" and "50 MB" in e.value.message


# ---- pptx fixtures ----

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
R = documents.R_NS
RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
NS = f'xmlns:a="{A}" xmlns:p="{P}" xmlns:r="{R}"'


def off(x, y):
    return f'<a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="1" cy="1"/></a:xfrm>' if x is not None else ""


def sp(*paras, x=None, y=None, ph=None):
    nv = f'<p:nvPr><p:ph type="{ph}"/></p:nvPr>' if ph else "<p:nvPr/>"
    ps = "".join(f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>" for t in paras)
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="1" name="s"/><p:cNvSpPr/>{nv}</p:nvSpPr>'
            f"<p:spPr>{off(x, y)}</p:spPr><p:txBody><a:bodyPr/>{ps}</p:txBody></p:sp>")


def grp(*children, x, y):
    return (f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="2" name="g"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            f"<p:grpSpPr>{off(x, y)}</p:grpSpPr>{''.join(children)}</p:grpSp>")


def tbl(*rows, x, y):
    trs = "".join("<a:tr>" + "".join(f"<a:tc><a:txBody><a:bodyPr/><a:p><a:r><a:t>{c}</a:t></a:r></a:p></a:txBody></a:tc>"
                                     for c in row) + "</a:tr>" for row in rows)
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="3" name="t"/><p:cNvGraphicFramePr/><p:nvPr/>'
            f'</p:nvGraphicFramePr><p:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="1" cy="1"/></p:xfrm>'
            f"<a:graphic><a:graphicData><a:tbl>{trs}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>")


def make_pptx(tmp_path, slides, order=None, name="d.pptx", extra=None):
    """slides: list of dicts with shapes (str), hidden (bool), notes (str or None) and rels
    (more slide Relationship elements); extra: more zip members."""
    order = order or list(range(1, len(slides) + 1))
    members = {"[Content_Types].xml": CONTENT_TYPES}
    ids = "".join(f'<p:sldId id="{256 + k}" r:id="rId{k + 10}"/>' for k in order)
    members["ppt/presentation.xml"] = f"<p:presentation {NS}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>"
    rels = "".join(f'<Relationship Id="rId{k + 10}" Type="{R}/slide" Target="slides/slide{k}.xml"/>'
                   for k in range(1, len(slides) + 1))
    rels += f'<Relationship Id="rId1" Type="{R}/slideMaster" Target="slideMasters/slideMaster1.xml"/>'
    members["ppt/_rels/presentation.xml.rels"] = f'<Relationships xmlns="{RELS}">{rels}</Relationships>'
    for k, s in enumerate(slides, 1):
        show = f' show="{s.get("show", "0")}"' if s.get("hidden") else ""
        members[f"ppt/slides/slide{k}.xml"] = (f"<p:sld {NS}{show}><p:cSld><p:spTree>{s.get('shapes', '')}</p:spTree></p:cSld></p:sld>")
        srels = f'<Relationship Id="rId1" Type="{R}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        srels += s.get("rels", "")
        if s.get("notes"):
            srels += f'<Relationship Id="rId2" Type="{R}/notesSlide" Target="../notesSlides/notesSlide{k}.xml"/>'
            shapes = sp(ph="sldImg") + sp(s["notes"], ph="body") + sp("NUMBERPLACE", ph="sldNum")
            members[f"ppt/notesSlides/notesSlide{k}.xml"] = (
                f"<p:notes {NS}><p:cSld><p:spTree>{shapes}</p:spTree></p:cSld></p:notes>")
        members[f"ppt/slides/_rels/slide{k}.xml.rels"] = f'<Relationships xmlns="{RELS}">{srels}</Relationships>'
    members.update(extra or {})
    return zipped(tmp_path / name, members)


DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"


def frame(uri, inner, y=0):
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="4" name="f"/><p:cNvGraphicFramePr/><p:nvPr/>'
            f'</p:nvGraphicFramePr><p:xfrm><a:off x="0" y="{y}"/><a:ext cx="1" cy="1"/></p:xfrm>'
            f'<a:graphic><a:graphicData uri="{uri}">{inner}</a:graphicData></a:graphic></p:graphicFrame>')


def rel(rid, kind, target):
    return f'<Relationship Id="{rid}" Type="{R}/{kind}" Target="{target}"/>'


# ---- pptx ----

def test_detect_pptx(tmp_path):
    assert detect(make_pptx(tmp_path, [{"shapes": sp("hi")}], name="x.dat")) == "pptx"


def test_pptx_slides_follow_presentation_order_not_file_order(tmp_path):
    path = make_pptx(tmp_path, [{"shapes": sp("from file one")}, {"shapes": sp("from file two")}], order=[2, 1])
    r = extract(path)
    assert r["format"] == "pptx" and r["pages_total"] == 2
    assert r["text"] == "--- slide 1 ---\nfrom file two\n\n--- slide 2 ---\nfrom file one"


def test_pptx_title_first_then_top_to_bottom_left_to_right(tmp_path):
    shapes = (sp("right", x=500, y=100) + sp("left", x=100, y=100) + sp("top", x=900, y=50)
              + sp("Big title", x=0, y=9000, ph="title") + sp("two", "lines", x=0, y=200))
    r = extract(make_pptx(tmp_path, [{"shapes": shapes}]))
    assert r["text"] == "--- slide 1 ---\n# Big title\ntop\nleft\nright\ntwo\nlines"


def test_pptx_groups_are_recursed_and_tables_are_pipe_rows(tmp_path):
    shapes = (sp("after group", x=0, y=500)
              + grp(sp("inner b", x=50, y=20), sp("inner a", x=10, y=20), x=0, y=100)
              + tbl(["h1", "h2"], ["c1", "c2"], x=0, y=300))
    r = extract(make_pptx(tmp_path, [{"shapes": shapes}]))
    assert r["text"] == "--- slide 1 ---\ninner a\ninner b\n| h1 | h2 |\n| c1 | c2 |\nafter group"


def test_pptx_notes_and_hidden_slide(tmp_path):
    slides = [{"shapes": sp("shown"), "notes": "say this aloud"}, {"shapes": sp("secret"), "hidden": True}]
    r = extract(make_pptx(tmp_path, slides))
    assert r["text"] == "--- slide 1 ---\nshown\n\nNotes:\nsay this aloud\n\n--- slide 2 (hidden) ---\nsecret"
    assert "NUMBERPLACE" not in r["text"]
    assert extract(make_pptx(tmp_path, slides), pages="2")["pages"] == [2]


def test_pptx_damaged_notes_part_costs_a_note_not_the_slide(tmp_path):
    slides = [{"shapes": sp("shown"), "notes": "say this aloud"}]
    path = make_pptx(tmp_path, slides, extra={"ppt/notesSlides/notesSlide1.xml": "<p:notes"})
    r = extract(path)
    assert body_of(r) == "shown" and r["notes"] == ["slide 1 has a notes part that couldn't be read"]


@pytest.mark.parametrize("error, kept", [(RecursionError, False), (PermissionError, True)])
def test_pptx_side_part_errors_follow_the_docx_rule(tmp_path, monkeypatch, error, kept):
    ids = f'<c:chart xmlns:c="{CHART}" r:id="rId5"/>'
    slides = [{"shapes": sp("shown") + frame(CHART, ids, y=100), "notes": "n",
               "rels": rel("rId5", "chart", "../charts/chart1.xml")}]
    path = make_pptx(tmp_path, slides, extra={"ppt/charts/chart1.xml": "<c:chartSpace/>"})
    real = documents._xml

    def failing(zf, name):
        if name in ("ppt/charts/chart1.xml", "ppt/notesSlides/notesSlide1.xml"):
            raise error("x")
        return real(zf, name)
    monkeypatch.setattr(documents, "_xml", failing)
    if kept:  # an I/O error is the caller's to see
        with pytest.raises(PermissionError):
            extract(path)
    else:
        r = extract(path)
        assert body_of(r) == "shown" and r["notes"] == [
            "slide 1 has a chart that couldn't be read; slide 1 has a notes part that couldn't be read"]


def test_pptx_slide_past_the_end(tmp_path):
    with pytest.raises(DocumentError) as e:
        extract(make_pptx(tmp_path, [{"shapes": sp("a")}]), pages="2")
    assert e.value.code == "invalid_arguments" and "slides" in e.value.message


def test_pptx_hidden_slide_show_values(tmp_path):
    slides = [{"shapes": sp(v), "hidden": True, "show": v} for v in ("false", "off", "1", "true")]
    markers = [l for l in extract(make_pptx(tmp_path, slides))["text"].split("\n") if l.startswith("---")]
    assert markers == ["--- slide 1 (hidden) ---", "--- slide 2 (hidden) ---", "--- slide 3 ---", "--- slide 4 ---"]


def test_pptx_with_no_slides(tmp_path):
    path = make_pptx(tmp_path, [])
    r = extract(path)
    assert r == {"format": "pptx", "pages_total": 0, "pages": [], "text": "", "truncated": False,
                 "notes": ["the file has no slides"]}
    with pytest.raises(DocumentError) as e:
        extract(path, pages="1")
    assert e.value.code == "invalid_arguments"


def test_deep_pptx_group_nesting_is_corrupt(tmp_path):
    shapes = "<p:grpSp>" * 1500 + sp("deep") + "</p:grpSp>" * 1500
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(1000)
    try:
        with pytest.raises(DocumentError) as e:
            extract(make_pptx(tmp_path, [{"shapes": shapes}]))
    finally:
        sys.setrecursionlimit(old)
    assert e.value.code == "corrupt" and "RecursionError" in e.value.message


def test_pptx_slide_without_text_gets_a_note(tmp_path):
    pic = '<p:pic><p:nvPicPr><p:cNvPr id="5" name="p"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr></p:pic>'
    r = extract(make_pptx(tmp_path, [{"shapes": ""}, {"shapes": sp("words")}, {"shapes": pic}]))
    assert r["notes"] == ["slide 1 has no text", "slide 3 has no text (pictures only?)"]


def test_pptx_smartart_text_one_line_per_point(tmp_path):
    data = (f'<dgm:dataModel xmlns:dgm="{DGM}" xmlns:a="{A}"><dgm:ptLst>'
            '<dgm:pt modelId="0" type="doc"><dgm:t><a:bodyPr/><a:p/></dgm:t></dgm:pt>'
            '<dgm:pt modelId="1"><dgm:t><a:p><a:r><a:t>Plan</a:t></a:r></a:p></dgm:t></dgm:pt>'
            '<dgm:pt modelId="2" type="parTrans"/>'
            '<dgm:pt modelId="3"><dgm:t><a:p><a:r><a:t>Bu</a:t></a:r><a:r><a:t>ild</a:t></a:r></a:p></dgm:t></dgm:pt>'
            "</dgm:ptLst></dgm:dataModel>")
    ids = f'<dgm:relIds xmlns:dgm="{DGM}" r:dm="rId5" r:lo="rId6" r:qs="rId7" r:cs="rId8"/>'
    shapes = sp("Steps", x=0, y=0) + frame(DGM, ids, y=100)
    path = make_pptx(tmp_path, [{"shapes": shapes, "rels": rel("rId5", "diagramData", "../diagrams/data1.xml")}],
                     extra={"ppt/diagrams/data1.xml": data})
    assert body_of(extract(path)) == "Steps\nPlan\nBuild"


def test_pptx_smartart_without_its_data_part_gets_a_note(tmp_path):
    ids = f'<dgm:relIds xmlns:dgm="{DGM}" r:dm="rId5"/>'
    path = make_pptx(tmp_path, [{"shapes": frame(DGM, ids), "rels": rel("rId5", "diagramData", "../diagrams/data1.xml")}])
    assert extract(path)["notes"] == ["slide 1 has a SmartArt that couldn't be read"]


def test_pptx_chart_titles_and_unreadable_chart(tmp_path):
    titled = (f'<c:chartSpace xmlns:c="{CHART}" xmlns:a="{A}"><c:chart><c:title><c:tx><c:rich><a:bodyPr/>'
              "<a:p><a:r><a:t>Sales </a:t></a:r><a:r><a:t>2026</a:t></a:r></a:p></c:rich></c:tx></c:title>"
              "<c:plotArea><c:valAx><c:title><c:tx><c:rich><a:p><a:r><a:t>Axis</a:t></a:r></a:p></c:rich></c:tx>"
              "</c:title></c:valAx></c:plotArea></c:chart></c:chartSpace>")
    untitled = f'<c:chartSpace xmlns:c="{CHART}"><c:chart><c:plotArea/></c:chart></c:chartSpace>'
    shapes = "".join(frame(CHART, f'<c:chart xmlns:c="{CHART}" r:id="{rid}"/>', y=y)
                     for rid, y in (("rId5", 0), ("rId6", 100), ("rId9", 200)))  # rId9 has no part
    rels = rel("rId5", "chart", "../charts/chart1.xml") + rel("rId6", "chart", "../charts/chart2.xml")
    path = make_pptx(tmp_path, [{"shapes": shapes, "rels": rels}],
                     extra={"ppt/charts/chart1.xml": titled, "ppt/charts/chart2.xml": untitled})
    r = extract(path)
    assert body_of(r) == "[chart: Sales 2026]\n[chart]"
    assert r["notes"] == ["slide 1 has a chart that couldn't be read"]


def test_pptx_alternate_content_and_footer_placeholders(tmp_path):
    alt = (f'<mc:AlternateContent xmlns:mc="{MC}"><mc:Choice Requires="p14">{sp("new", x=0, y=100)}</mc:Choice>'
           f'<mc:Fallback>{sp("old", x=0, y=100)}</mc:Fallback></mc:AlternateContent>')
    shapes = sp("Body", x=0, y=0) + alt + sp("Footer text", ph="ftr") + sp("3", ph="sldNum") + sp("Dec", ph="dt")
    assert body_of(extract(make_pptx(tmp_path, [{"shapes": shapes}]))) == "Body\nnew"


def test_pptx_unknown_graphic_object_gets_a_note(tmp_path):
    shapes = (sp("Body", x=0, y=0) + frame("http://schemas.microsoft.com/office/drawing/2014/chartex", "", y=100)
              + frame("http://schemas.openxmlformats.org/presentationml/2006/ole", "", y=200))
    r = extract(make_pptx(tmp_path, [{"shapes": shapes}]))
    assert body_of(r) == "Body" and r["notes"] == ["slide 1 has a graphic object that couldn't be read"]


# ---- pdf ----

def make_pdf(path, texts):
    """A minimal PDF, one page per string; an empty string is a page with no text."""
    n = len(texts)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n))
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{kids}] /Count {n} >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, t in enumerate(texts):
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>")
        stream = f"BT /F1 12 Tf 72 700 Td ({t}) Tj ET" if t else ""
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(out)
    return str(path)


@pytest.fixture
def pypdf_mod():
    return pytest.importorskip("pypdf")


def pdf_of(tmp_path, count):
    return make_pdf(tmp_path / "n.pdf", [f"Text of page {i}" for i in range(1, count + 1)])


def test_pdf_page_range_and_next_page(tmp_path, pypdf_mod):
    path = pdf_of(tmp_path, 25)
    r = extract(path)
    assert r["format"] == "pdf" and r["pages_total"] == 25
    assert r["pages"] == list(range(1, 21)) and r["next_page"] == 21 and r["truncated"] is True
    assert r["text"].startswith("--- page 1 ---\nText of page 1\n\n--- page 2 ---")
    r = extract(path, pages="3")
    assert r["text"] == "--- page 3 ---\nText of page 3" and "next_page" not in r
    assert extract(path, pages="2,4-5")["pages"] == [2, 4, 5]
    r = extract(path, pages="21-25")
    assert r["pages"] == [21, 22, 23, 24, 25] and "next_page" not in r and r["truncated"] is False


def test_pdf_open_ended_and_clamped_selectors(tmp_path, pypdf_mod):
    path = pdf_of(tmp_path, 25)
    r = extract(path, pages="3-")
    assert r["pages"] == list(range(3, 23)) and r["next_page"] == 23 and r["truncated"] is True
    r = extract(path, pages=f"{r['next_page']}-")
    assert r["pages"] == [23, 24, 25] and "next_page" not in r and r["truncated"] is False
    assert extract(path, pages="1,5-")["pages"] == [1] + list(range(5, 24))
    with pytest.raises(DocumentError) as e:
        extract(path, pages="26-")
    assert e.value.code == "invalid_arguments" and "25 pages" in e.value.message
    assert extract(pdf_of(tmp_path, 5), pages="1-20")["pages"] == [1, 2, 3, 4, 5]


def test_pdf_reads_only_the_requested_pages(tmp_path, pypdf_mod, monkeypatch):
    path = pdf_of(tmp_path, 25)
    calls = []
    real = pypdf_mod.PageObject.extract_text
    monkeypatch.setattr(pypdf_mod.PageObject, "extract_text", lambda self, *a, **k: calls.append(1) or real(self, *a, **k))
    extract(path, pages="7")
    assert len(calls) == 1


def test_pdf_page_past_the_end(tmp_path, pypdf_mod):
    with pytest.raises(DocumentError) as e:
        extract(pdf_of(tmp_path, 3), pages="4")
    assert e.value.code == "invalid_arguments"


def test_pdf_with_no_pages(tmp_path, pypdf_mod):
    r = extract(make_pdf(tmp_path / "z.pdf", []))
    assert r["pages_total"] == 0 and r["pages"] == [] and r["text"] == "" and r["truncated"] is False
    assert r["notes"] == ["the file has no pages"]


def test_pdf_page_without_text_layer_gets_a_note(tmp_path, pypdf_mod):
    path = make_pdf(tmp_path / "s.pdf", ["first", "", "third"])
    r = extract(path)
    assert r["notes"] == ["page 2 has no text layer (scanned image?)"]
    assert r["text"] == "--- page 1 ---\nfirst\n\n--- page 2 ---\n\n\n--- page 3 ---\nthird"
    assert extract(path, pages="1,3")["notes"] == []  # only pages returned are reported


def test_pdf_max_chars_cut_gives_next_page(tmp_path, pypdf_mod):
    path = make_pdf(tmp_path / "w.pdf", [f"Text of page {i} " + "x" * 30 for i in range(1, 11)])
    r = extract(path, max_chars=130)  # each page block is 60 characters
    assert len(r["text"]) <= 130 and r["truncated"] is True
    assert r["pages"] == [1, 2] and r["next_page"] == 3
    again = extract(path, pages="3-4", max_chars=130)
    assert again["pages"] == [3, 4]


def test_pdf_unreadable_page_becomes_a_note(tmp_path, pypdf_mod, monkeypatch):
    def boom(self, *a, **k):
        raise ValueError("bad stream")
    monkeypatch.setattr(pypdf_mod.PageObject, "extract_text", boom)
    r = extract(pdf_of(tmp_path, 2))
    assert r["notes"] == ["page 1 could not be read: bad stream", "page 2 could not be read: bad stream"]


def test_pdf_os_errors_stay_os_errors(tmp_path, pypdf_mod, monkeypatch):
    pdf = pdf_of(tmp_path, 1)

    def locked(*a, **k):
        raise PermissionError("locked")
    monkeypatch.setattr(pypdf_mod.PageObject, "extract_text", locked)
    with pytest.raises(PermissionError):
        extract(pdf)
    monkeypatch.setattr(pypdf_mod, "PdfReader", locked)
    with pytest.raises(PermissionError):
        extract(pdf)


def test_pdf_without_pypdf_is_missing_extra(tmp_path, monkeypatch):
    path = make_pdf(tmp_path / "a.pdf", ["x"])
    monkeypatch.setitem(sys.modules, "pypdf", None)  # makes `import pypdf` fail
    with pytest.raises(DocumentError) as e:
        extract(path)
    assert e.value.code == "missing_extra" and "pypdf" in e.value.message


def encrypted_copy(src, dest, user_password, algorithm=None):
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter()
    for page in PdfReader(src).pages:
        w.add_page(page)
    w.encrypt(user_password, owner_password="owner", algorithm=algorithm)
    with open(dest, "wb") as f:
        w.write(f)
    return str(dest)


def test_pdf_encrypted_needs_password(tmp_path, pypdf_mod):
    src = pdf_of(tmp_path, 2)
    with pytest.raises(DocumentError) as e:
        extract(encrypted_copy(src, tmp_path / "e.pdf", "pw"))
    assert e.value.code == "encrypted"


def test_pdf_encrypted_with_empty_user_password_opens(tmp_path, pypdf_mod):
    src = pdf_of(tmp_path, 2)
    assert "Text of page 2" in extract(encrypted_copy(src, tmp_path / "e.pdf", ""))["text"]


@pytest.mark.parametrize("algorithm", ["AES-128", "AES-256"])
def test_pdf_aes_with_empty_user_password_reads(tmp_path, pypdf_mod, algorithm):
    pytest.importorskip("cryptography")
    r = extract(encrypted_copy(pdf_of(tmp_path, 2), tmp_path / "aes.pdf", "", algorithm))
    assert "Text of page 2" in r["text"] and r["notes"] == []


def test_pdf_aes_without_cryptography_is_missing_extra(tmp_path, pypdf_mod, monkeypatch):
    from pypdf.errors import DependencyError

    def no_crypto(*a, **k):
        raise DependencyError("AES needs a library")
    locked = encrypted_copy(pdf_of(tmp_path, 2), tmp_path / "e.pdf", "", "AES-256")
    plain = make_pdf(tmp_path / "p.pdf", ["x"])
    for cls, name, path in ((pypdf_mod.PdfReader, "decrypt", locked),       # AES-256 fails here
                            (pypdf_mod.PageObject, "extract_text", plain)):  # AES-128 fails here
        with monkeypatch.context() as m:
            m.setattr(cls, name, no_crypto)
            with pytest.raises(DocumentError) as e:
                extract(path)
        assert e.value.code == "missing_extra" and "pip install cryptography" in e.value.message


def test_pdf_garbage_is_corrupt(tmp_path, pypdf_mod):
    p = tmp_path / "bad.pdf"
    p.write_bytes(b"%PDF-1.4\nthis is not a pdf at all\n")
    with pytest.raises(DocumentError) as e:
        extract(str(p))
    assert e.value.code == "corrupt"
