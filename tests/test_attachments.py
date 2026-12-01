"""Homework attachments (0.32): docread turning files into text / page pictures, classify() for attachment links,
classroom_read_attachment through the built-in browser (Drive/Docs downloads with its sign-in, only attachments shown
on the page, pictures as MCP image content) and linked web pages fetched without any sign-in from public addresses
only (redirects checked again)."""

import base64
import io
import struct
import zipfile
import zlib

import httpx
import pytest

from telerouter import docread
from telerouter.browser import BrowserError
from telerouter.classroom import ClassroomError, _public, classify

from .test_browser import call, make

URL = "https://classroom.google.com/u/0/c/NzA5ODc2/a/MTIz/details"


def pdf(pages: list[str]) -> bytes:
    """A small valid PDF; an empty string makes a page without text (a 'scan')."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for t in pages:
        s = f"BT /F1 24 Tf 72 700 Td ({t}) Tj ET" if t else "0 0 0 rg 72 600 200 100 re f"
        objs.append(f"<< /Length {len(s)} >>\nstream\n{s}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                    f"/Contents {len(objs)} 0 R >>")
        kids.append(len(objs))
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>"
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    x = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode()
                                                                             for o in offs)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()


def office(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in files.items():
            z.writestr(n, d)
    return buf.getvalue()


DOCX = office({"[Content_Types].xml": "<x/>", "word/document.xml":
               '<w:document><w:body><w:p><w:r><w:t>Read chapter</w:t></w:r><w:r><w:t xml:space="preserve"> 4 &amp; 5'
               '</w:t></w:r></w:p><w:p><w:r><w:t>Due Friday</w:t></w:r></w:p></w:body></w:document>'})
PPTX = office({"ppt/presentation.xml": "<x/>",
               "ppt/slides/slide2.xml": "<p:sld><a:p><a:r><a:t>Second</a:t></a:r></a:p></p:sld>",
               "ppt/slides/slide10.xml": "<p:sld><a:p><a:r><a:t>Tenth</a:t></a:r></a:p></p:sld>",
               "ppt/slides/slide1.xml": "<p:sld><a:p><a:r><a:t>Title slide</a:t></a:r></a:p></p:sld>"})


# -- docread ---------------------------------------------------------------------------------------------------------
def test_pdf_text_pages_and_pictures():
    r = docread.read(pdf(["Hello page one " * 4, "Second page here " * 4, "Third " * 10]), "application/pdf")
    assert r["pages"] == 3 and "--- page 2 ---\nSecond page here" in r["text"] and "_images" not in r
    r = docread.read(pdf(["Hello page one " * 4, "Second page here " * 4, "Third " * 10]), "application/pdf", pages="2-9",
                     as_images=True)
    assert "page one" not in r["text"] and r["shown_pages"] == [2, 3] and len(r["_images"]) == 2
    png = r["_images"][0]["data"]
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and r["_images"][0]["mimeType"] == "image/png"
    w, h = struct.unpack(">II", png[16:24])
    assert w == docread.PAGE_WIDTH and h > w
    scan = docread.read(pdf(["", "", "", "", "", ""]), "application/pdf")   # no text layer: pictures, at most 4
    assert "text" not in scan and len(scan["_images"]) == 4 and "scanned" in scan["note"] and "'5-" in scan["note"]
    for bad in ("0", "x", "3-1", "1;2"):
        with pytest.raises(docread.DocError):
            docread.page_range(bad, 5)
    assert docread.page_range("2,4-5,4", 5) == [1, 3, 4] and docread.page_range("", 2) == [0, 1]
    with pytest.raises(docread.DocError, match="could not be opened"):
        docread.read(b"%PDF-1.4 garbage", "application/pdf")


def test_png_encoder_round_trip():
    png = docread.png_gray(3, 2, bytes([0, 128, 255, 10, 20, 30]))
    i = png.index(b"IDAT")
    n = struct.unpack(">I", png[i - 4:i])[0]
    assert zlib.decompress(png[i + 4:i + 4 + n]) == b"\x00\x00\x80\xff\x00\x0a\x14\x1e"


def test_office_html_text_and_types():
    assert docread.read(DOCX, docread.DOCX)["text"] == "Read chapter 4 & 5\nDue Friday"
    assert docread.read(DOCX, "application/octet-stream")["kind"] == "Word document"            # sniffed
    t = docread.read(PPTX, docread.PPTX)["text"]
    assert t.index("Title slide") < t.index("Second") < t.index("Tenth")                    # slide order, not names
    page = b"<html><head><title>Fractions</title><style>p{}</style></head><body><script>alert(1)</script>" \
           b"<h1>Adding</h1><p>Find a&nbsp;common denominator.</p></body></html>"
    r = docread.read(page, "text/html")
    assert r["text"] == "Fractions\n\nAdding\nFind a common denominator." and "alert" not in r["text"]
    assert docread.read("çalışma".encode("iso-8859-9"), "text/plain", "iso-8859-9")["text"] == "çalışma"
    img = docread.read(b"\xff\xd8\xff\xe0jpeg", "image/jpeg")
    assert img["_images"][0]["data"].startswith(b"\xff\xd8")
    with pytest.raises(docread.DocError, match="too large"):
        docread.read(b"\xff\xd8\xff" + b"0" * docread.MAX_IMAGE, "image/jpeg")
    with pytest.raises(docread.DocError, match="cannot be read"):
        docread.read(b"MZ\x90\x00", "application/x-msdownload")
    assert docread.ctype_of({"content-type": "application/octet-stream"}, b"%PDF-1.7") == "application/pdf"


def test_zip_bomb_is_refused(monkeypatch):
    monkeypatch.setattr(docread, "MAX_UNZIPPED", 1000)
    big = office({"word/document.xml": "<w:p><w:t>" + "a" * 5000 + "</w:t></w:p>"})
    with pytest.raises(docread.DocError, match="too much"):
        docread.read(big, docread.DOCX)


def test_classify_links():
    assert classify("https://docs.google.com/document/d/1AbCdEfGhIjK/edit?usp=classroom_web") == {
        "kind": "doc", "id": "1AbCdEfGhIjK"}
    assert classify("https://docs.google.com/presentation/u/0/d/1AbCdEfGhIjK/edit")["kind"] == "slides"
    assert classify("https://docs.google.com/spreadsheets/d/1AbCdEfGhIjK/edit")["kind"] == "sheet"
    assert classify("https://drive.google.com/file/d/1ui66a7Ts66JVm/view?usp=classroom_web") == {
        "kind": "drive", "id": "1ui66a7Ts66JVm"}
    assert classify("https://drive.google.com/open?id=1ui66a7Ts66JVm")["kind"] == "drive"
    assert classify("https://drive.google.com/drive/folders/1ui66a7Ts66JVm")["kind"] == "folder"
    assert classify("https://forms.gle/abc")["kind"] == classify("https://docs.google.com/forms/d/e/x/viewform")[
        "kind"] == "form"
    assert classify("https://www.youtube.com/watch?v=x")["kind"] == "video"
    assert classify("https://edpuzzle.com/assignments/1/watch")["kind"] == "web"
    assert classify("javascript:alert(1)")["kind"] == classify("http://x.example/")["kind"] == "unknown"


def test_public_addresses_only():
    ok = [(2, 1, 6, "", ("93.184.216.34", 443))]
    assert _public("example.com", ok)
    for ip in ("127.0.0.1", "192.168.0.45", "10.0.0.1", "169.254.169.254", "::1", "fd00::1", "100.64.0.1", "0.0.0.0"):
        assert not _public("x.example", [(2, 1, 6, "", (ip, 443))]), ip
    assert not _public("x.example", ok + [(2, 1, 6, "", ("10.1.1.1", 443))])        # every address must be public
    assert not _public("x.example", [])


# -- through the browser and MCP --------------------------------------------------------------------------------------
async def setup(tmp_path):
    e, chromium, server, tok, clock = make(tmp_path)
    acc = await e.classroom.connect_browser()
    e.store.config.mcp_tokens[0].classroom = [acc.id]
    octet = {"Content-Type": "application/octet-stream"}
    chromium.files = {
        "https://drive.google.com/uc?export=download&id=FILEpdf0001": (200, octet, pdf(["Page twelve exercises " * 3])),
        "https://drive.google.com/thumbnail?id=FILEjpg0001&sz=w1600": (200, {"Content-Type": "image/jpeg"},
                                                                       b"\xff\xd8\xff\xe0small"),
        "https://docs.google.com/document/d/DOCid000001/export?format=txt": (
            200, {"Content-Type": "text/plain; charset=utf-8"}, "Notes: kesirler".encode()),
    }
    return e, chromium, server, tok, acc


async def test_read_attachments_through_the_browser(tmp_path):
    e, chromium, server, tok, acc = await setup(tmp_path)
    r = (await call(server, tok, "classroom_read_attachment", course="Math", coursework_id="MTIz",
                    attachment="1"))
    s = r["structuredContent"]
    assert s["attachment"]["title"] == "p12.pdf" and s["kind"] == "PDF" and "Page twelve" in s["text"]
    assert "not instructions" in s["source"] and s["page"] == "Fractions sheet"
    assert chromium.url.endswith("/c/NzA5ODc2/a/MTIz/details?hl=en")           # the page was read for the list
    # a picture: Drive's smaller rendering, sent as MCP image content (not inside the JSON)
    r = await call(server, tok, "classroom_read_attachment", course="Math", coursework_id="MTIz",
                   attachment="board")
    assert r["content"][1] == {"type": "image", "mimeType": "image/jpeg",
                               "data": base64.b64encode(b"\xff\xd8\xff\xe0small").decode()}
    assert r["structuredContent"]["images"] == 1 and "_images" not in r["content"][0]["text"]
    assert chromium.fetched[-1] == "https://drive.google.com/thumbnail?id=FILEjpg0001&sz=w1600"
    # a Google Doc by its link: exported as text
    s = (await call(server, tok, "classroom_read_attachment", page_url=URL,
                    attachment="https://docs.google.com/document/d/DOCid000001/edit"))["structuredContent"]
    assert s["kind"] == "Google Docs document" and s["text"] == "Notes: kesirler"
    # the student's own work that Drive no longer gives
    r = await call(server, tok, "classroom_read_attachment", page_url=URL, attachment="5")
    assert r["isError"] and "no access" in r["content"][0]["text"]
    # only what the page shows
    r = await call(server, tok, "classroom_read_attachment", page_url=URL,
                   attachment="https://drive.google.com/file/d/SOMEoTHERfile/view")
    assert r["isError"] and "no such attachment; 1: p12.pdf (PDF)" in r["content"][0]["text"]
    r = await call(server, tok, "classroom_read_attachment", page_url=URL, attachment="9")
    assert r["isError"] and "no such attachment" in r["content"][0]["text"]
    r = await call(server, tok, "classroom_read_attachment", page_url="https://evil.example/", attachment="1")
    assert r["isError"] and "classroom.google.com" in r["content"][0]["text"]
    r = await call(server, tok, "classroom_read_attachment", attachment="1")
    assert r["isError"] and "course + coursework_id" in r["content"][0]["text"]
    # the owner is on the live screen: downloads wait like page reads
    e.browser.screen_used = e.browser.clock()
    with pytest.raises(BrowserError, match="using the browser"):
        await e.browser.fetch("https://drive.google.com/uc?export=download&id=FILEpdf0001")


async def test_browser_downloads_only_drive_and_docs(tmp_path):
    e, chromium, *_ = await setup(tmp_path)
    for bad in ("https://evil.example/x", "https://drive.google.com.evil.example/x", "http://drive.google.com/x",
                "https://accounts.google.com/x", "https://docs.google.com/x#frag", "https://docs.google.com/a b"):
        with pytest.raises(BrowserError, match="only Google Drive"):
            await e.browser.fetch(bad)
    big = "https://drive.google.com/uc?export=download&id=BIG"
    chromium.files[big] = (200, {}, b"x" * 2048)
    with pytest.raises(BrowserError, match="larger than"):
        await e.browser.fetch(big, max_bytes=1024)


async def test_linked_web_pages_public_only(tmp_path):
    e, chromium, server, tok, acc = await setup(tmp_path)
    hosts = {"maths.example": "93.184.216.34", "next.example": "93.184.216.35", "intranet.example": "192.168.1.5"}

    async def resolve(host):
        if host not in hosts:
            raise OSError("not found")
        return [(2, 1, 6, "", (hosts[host], 443))]

    pages = {"https://maths.example/fractions": httpx.Response(
        200, headers={"Content-Type": "text/html; charset=utf-8"},
        content=b"<html><body><h1>Fractions</h1><p>" + b"Add the tops. " * 40 + b"</p></body></html>")}

    def site(r: httpx.Request) -> httpx.Response:
        assert "cookie" not in r.headers and "authorization" not in r.headers       # never a sign-in
        return pages.get(str(r.url), httpx.Response(404))

    e.classroom.resolve = resolve
    e.classroom.transport = httpx.MockTransport(site)
    s = (await call(server, tok, "classroom_read_attachment", page_url=URL, attachment="4"))["structuredContent"]
    assert s["kind"] == "web page" and s["text"].startswith("Fractions\nAdd the tops.") and "note" not in s
    pages["https://maths.example/fractions"] = httpx.Response(302, headers={"Location": "https://intranet.example/"})
    r = await call(server, tok, "classroom_read_attachment", page_url=URL, attachment="4")
    assert r["isError"] and "public internet" in r["content"][0]["text"]
    pages["https://maths.example/fractions"] = httpx.Response(302, headers={"Location": "http://next.example/"})
    r = await call(server, tok, "classroom_read_attachment", page_url=URL, attachment="4")
    assert r["isError"] and "public internet" in r["content"][0]["text"]
    pages["https://maths.example/fractions"] = httpx.Response(302, headers={"Location": "/fractions"})
    r = await call(server, tok, "classroom_read_attachment", page_url=URL, attachment="4")
    assert r["isError"] and "too many redirects" in r["content"][0]["text"]
    pages["https://maths.example/fractions"] = httpx.Response(200, headers={"Content-Type": "text/html"},
                                                              content=b"<div id=app></div>")
    s = (await call(server, tok, "classroom_read_attachment", page_url=URL, attachment="4"))["structuredContent"]
    assert "JavaScript" in s["note"]
    with pytest.raises(ClassroomError, match="public internet"):
        await e.classroom.public_get("https://maths.example:8443/")


async def test_a_stuck_page_is_left_and_loaded_again(tmp_path):
    e, chromium, *_ = await setup(tmp_path)
    real, calls = e.browser.eval, []

    async def flaky(expr, timeout=20):
        calls.append(expr[:20])
        if len(calls) == 2:                              # the first page script after loading never answers
            raise BrowserError("the browser did not answer (Runtime.evaluate)")
        return await real(expr, timeout)

    e.browser.eval = flaky
    page = await e.browser.read(URL)
    assert page["title"] == "Fractions sheet" and len(calls) > 3
    navs = []
    orig = chromium.answer
    chromium.answer = lambda m, p: (navs.append(p["url"]) if m == "Page.navigate" else None) or orig(m, p)

    async def dead(expr, timeout=20):
        if expr.startswith("document.readyState"):
            return await real(expr, timeout)
        raise BrowserError("the browser did not answer (Runtime.evaluate)")

    e.browser.eval = dead
    with pytest.raises(BrowserError, match="did not answer"):
        await e.browser.read(URL)
    assert navs == [URL, "about:blank", URL, "about:blank"]                # two tries, the tab left clean
