"""filesystem read on PDF, .docx and .pptx files, through the server."""
import json
import logging
import os

import pytest

from agent_runtime import capabilities, documents
from agent_runtime.errors import RuntimeFault
from test_documents import OLE, make_docx, make_pdf, make_pptx, sp, truncate_half, wp, zipped
from test_runtime import make


def read(server, path, **args):
    return server.call("filesystem", {"action": "read", "path": str(path), **args})


def test_read_returns_docx_and_pptx_text_by_page(tmp_path):
    server = make(tmp_path)
    docx = make_docx(tmp_path, wp("one") + wp("two", before=True))
    r = read(server, docx, pages="2")
    assert r["content"] == "--- page 2 ---\ntwo" and r["format"] == "docx" and r["pages"] == [2]
    assert r["pages_total"] == 2 and r["truncated"] is False and r["size"] == os.path.getsize(docx)
    assert r["path"] == docx and "next_page" not in r and "note" not in r
    pptx = make_pptx(tmp_path, [{"shapes": sp("slide text")}, {"shapes": ""}])
    r = read(server, pptx)
    assert r["content"] == "--- slide 1 ---\nslide text\n\n--- slide 2 ---\n" and r["format"] == "pptx"
    assert r["note"] == "slide 2 has no text"


def test_read_pdf_by_page_and_continue(tmp_path):
    pytest.importorskip("pypdf")
    server = make(tmp_path)
    pdf = make_pdf(tmp_path / "a.pdf", [f"Text of page {i}" for i in range(1, 26)])
    r = read(server, pdf)
    assert r["format"] == "pdf" and r["pages"] == list(range(1, 21)) and r["next_page"] == 21 and r["truncated"]
    r = read(server, pdf, pages=f"{r['next_page']}-")
    assert r["pages"] == [21, 22, 23, 24, 25] and "next_page" not in r and r["truncated"] is False


def test_line_ranges_on_a_document_are_refused(tmp_path):
    server = make(tmp_path)
    docx = make_docx(tmp_path, wp("x"))
    for args in ({"line_start": 1}, {"line_end": 3}):
        with pytest.raises(RuntimeFault) as e:
            read(server, docx, **args)
        assert e.value.code == "invalid_arguments" and "use pages for documents" in e.value.message


def test_pages_and_max_chars_on_a_text_file_are_refused(tmp_path):
    server = make(tmp_path)
    (tmp_path / "t.txt").write_text("hi")
    for args in ({"pages": "1"}, {"max_chars": 500}):
        with pytest.raises(RuntimeFault) as e:
            read(server, tmp_path / "t.txt", **args)
        assert e.value.code == "invalid_arguments" and "PDF, .docx and .pptx" in e.value.message
    assert read(server, tmp_path / "t.txt")["content"] == "hi"


def test_document_read_in_batch_and_program(tmp_path):
    server = make(tmp_path)
    docx = make_docx(tmp_path, wp("batched"))
    call = {"tool": "filesystem", "arguments": {"action": "read", "path": docx, "pages": "1"}}
    out = server.call("batch", {"calls": [call]})
    assert out["results"][0]["result"]["content"] == "--- page 1 ---\nbatched"
    body = server.call("program", {"code": f"return lf.filesystem(action='read', path={docx!r})['content']"})
    assert body["ok"] is True and body["value"] == "--- page 1 ---\nbatched"


def test_max_read_chars_caps_document_reads(tmp_path):
    docx = make_docx(tmp_path, wp("x" * 1000))
    server = make(tmp_path, max_read_chars=200)
    r = read(server, docx)
    assert len(r["content"]) == 200 and r["truncated"] is True and r["next_page"] == 1
    assert len(read(server, docx, max_chars=150)["content"]) == 150
    assert len(read(server, docx, max_chars=5000)["content"]) == 200
    rest = read(server, docx, pages="1", offset=r["next_offset"])
    assert rest["content"].startswith(f"--- page 1 (from char {r['next_offset']}) ---\n")
    with pytest.raises(RuntimeFault) as e:
        read(server, docx, max_chars=50)
    assert e.value.code == "invalid_arguments"
    # The config allows 64; a document read still gets the 100 it needs.
    assert len(read(make(tmp_path, max_read_chars=64), docx)["content"]) == 100


def test_max_chars_under_100_is_refused(tmp_path):
    server = make(tmp_path)
    docx = make_docx(tmp_path, wp("x" * 300))
    for n in (0, 99):
        with pytest.raises(RuntimeFault) as e:
            read(server, docx, max_chars=n)
        assert e.value.code == "invalid_arguments" and "max_chars must be at least 100" in e.value.message
    assert len(read(server, docx, max_chars=100)["content"]) == 100


def test_document_os_errors_are_the_usual_read_errors(tmp_path, monkeypatch):
    server = make(tmp_path)
    docx = make_docx(tmp_path, wp("x"))

    def locked(*a, **k):
        raise PermissionError(13, "locked")
    monkeypatch.setattr(documents, "extract", locked)
    with pytest.raises(RuntimeFault) as e:
        read(server, docx)
    assert e.value.code == "permission_denied"
    monkeypatch.setattr(documents, "detect", locked)
    with pytest.raises(RuntimeFault) as e:
        read(server, docx)
    assert e.value.code == "permission_denied"
    with pytest.raises(RuntimeFault) as e:
        read(server, tmp_path / "missing.docx")
    assert e.value.code == "path_not_found"


def test_ole_and_damaged_office_files_get_their_messages(tmp_path):
    server = make(tmp_path)
    (tmp_path / "old.doc").write_bytes(OLE)
    with pytest.raises(RuntimeFault) as e:
        read(server, tmp_path / "old.doc")
    assert e.value.code == "unsupported" and "(OLE)" in e.value.message
    damaged = truncate_half(make_docx(tmp_path, wp("x" * 2000), name="t.docx"))
    with pytest.raises(RuntimeFault) as e:
        read(server, damaged)
    assert e.value.code == "corrupt"


def test_plain_zip_is_not_parsed_and_stays_binary(tmp_path, monkeypatch):
    server = make(tmp_path)
    path = zipped(tmp_path / "a.zip", {"readme.txt": "hi"})
    monkeypatch.setattr(documents.zipfile, "ZipFile", lambda *a, **k: pytest.fail("zip directory read"))
    with pytest.raises(RuntimeFault) as e:
        read(server, path)
    assert e.value.code == "binary_file"


def test_cut_preview_of_a_document_read_has_no_next_page(tmp_path):
    # The max_result_bytes preview: what a reply gets with the reply cap off.
    server = make(tmp_path, max_result_bytes=20000, max_reply_chars=0)
    docx = make_docx(tmp_path, wp("\U0001F600" * 50000) + "".join(wp(f"p{i}", before=True) for i in range(2, 26)))
    value = server.cap.filesystem("read", docx)
    assert value["next_page"] == 21
    fitted, _ = server._fit_result("filesystem", value, json.dumps(value))
    assert fitted["result_too_large"] and "[cut:" in fitted["content"]
    assert "next_page" not in fitted and fitted["truncated"] is True


def test_big_pdf_is_refused(tmp_path, monkeypatch):
    server = make(tmp_path)
    pdf = make_pdf(tmp_path / "a.pdf", ["x"])
    monkeypatch.setattr(capabilities, "MAX_PDF_BYTES", 10)
    with pytest.raises(RuntimeFault) as e:
        read(server, pdf)
    assert e.value.code == "unsupported" and "too big" in e.value.message


def test_pypdf_warnings_are_quiet_for_pdf_reads_only(tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    server = make(tmp_path)
    monkeypatch.setattr(logging.getLogger("pypdf"), "level", logging.NOTSET)
    read(server, make_docx(tmp_path, wp("x")))
    assert logging.getLogger("pypdf").level == logging.NOTSET
    read(server, make_pdf(tmp_path / "a.pdf", ["x"]))
    assert logging.getLogger("pypdf").level == logging.ERROR
