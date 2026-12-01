"""Turns a homework attachment (a file's bytes and its content type) into what an agent can read: text, and page
pictures when there is no text (a scanned PDF, a photo of a worksheet).

Used by classroom.py's classroom_read_attachment. Everything here works on bytes already downloaded and capped in
size; nothing is executed: PDFs go through PDFium (text + rendering only), Word/PowerPoint files are read as zip + XML
text with a cap on what is unpacked, web pages through the stdlib HTML parser (script/style dropped).
"""

from __future__ import annotations

import html
import io
import re
import struct
import threading
import zipfile
import zlib
from html.parser import HTMLParser

MAX_TEXT = 60_000
MAX_PAGES_SHOWN = 4               # page pictures per answer
PAGE_WIDTH = 1100                 # pixels; enough to read a worksheet, small enough for an agent
MAX_UNZIPPED = 30 * 1024 * 1024
MAX_IMAGE = 4 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
TEXT_TYPES = ("text/plain", "text/csv", "text/markdown", "application/json", "text/tab-separated-values")
_pdfium = threading.Lock()        # PDFium is not thread-safe


class DocError(Exception):
    """A readable reason for the agent."""


def ctype_of(headers: dict, data: bytes) -> str:
    """The content type, trusting the bytes' magic over the header for the types we open."""
    if data[:5] == b"%PDF-":
        return "application/pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    ct = str(headers.get("content-type", "")).split(";")[0].strip().lower()
    return ct or "application/octet-stream"


def charset_of(headers: dict) -> str:
    m = re.search(r"charset=([\w-]+)", str(headers.get("content-type", "")), re.I)
    return m.group(1) if m else "utf-8"


def read(data: bytes, ctype: str, charset: str = "utf-8", pages: str = "", as_images: bool = False) -> dict:
    """{kind, text?, pages?, shown_pages?, truncated?, _images?: [{data: bytes, mimeType}], note?}."""
    if ctype == "application/pdf":
        return read_pdf(data, pages, as_images)
    if ctype in IMAGE_TYPES:
        if len(data) > MAX_IMAGE:
            raise DocError("the picture is too large to show (over 4 MB)")
        return {"kind": "image", "_images": [{"data": data, "mimeType": ctype}]}
    if ctype in ("text/html", "application/xhtml+xml"):
        return _text_out("web page", html_text(data.decode(charset, "replace")))
    if ctype.startswith(TEXT_TYPES) or ctype.startswith("text/"):
        return _text_out("text", data.decode(charset, "replace"))
    if ctype == DOCX or (ctype in ("application/zip", "application/octet-stream") and _zip_has(data, "word/document.xml")):
        return _text_out("Word document", office_text(data, "docx"))
    if ctype == PPTX or (ctype in ("application/zip", "application/octet-stream") and _zip_has(data, "ppt/presentation.xml")):
        return _text_out("PowerPoint", office_text(data, "pptx"))
    raise DocError(f"this kind of file cannot be read ({ctype[:80]})")


def _text_out(kind: str, text: str) -> dict:
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n")).strip()
    out = {"kind": kind, "text": text[:MAX_TEXT]}
    if len(text) > MAX_TEXT:
        out["truncated"] = True
    return out


# -- PDF -----------------------------------------------------------------------------------------------------------
def page_range(sel: str, n: int) -> list[int]:
    """'' = all; '3' or '2-5' or '1,4-6' (1-based) -> 0-based indexes within the document."""
    sel = str(sel or "").strip()
    if not sel:
        return list(range(n))
    out: list[int] = []
    for part in sel.split(","):
        m = re.fullmatch(r"\s*(\d{1,4})\s*(?:-\s*(\d{1,4}))?\s*", part)
        if not m:
            raise DocError("pages: like 3, 2-5 or 1,4-6")
        a, b = int(m[1]), int(m[2] or m[1])
        if a < 1 or b < a:
            raise DocError("pages: like 3, 2-5 or 1,4-6")
        out.extend(i - 1 for i in range(a, min(b, n) + 1) if i - 1 not in out)
    if not out:
        raise DocError(f"the document has {n} page{'s' * (n != 1)}")
    return out


def read_pdf(data: bytes, pages: str = "", as_images: bool = False) -> dict:
    import pypdfium2 as pdfium

    with _pdfium:
        try:
            doc = pdfium.PdfDocument(data)
        except Exception as e:
            raise DocError("the PDF could not be opened (damaged or password-protected)") from e
        try:
            n = len(doc)
            want = page_range(pages, n)
            parts, chars = [], 0
            for i in want:
                page = doc[i]
                try:
                    tp = page.get_textpage()
                    t = tp.get_text_range().replace("\r\n", "\n").strip()
                    tp.close()
                finally:
                    page.close()
                chars += len(t)
                parts.append(f"--- page {i + 1} ---\n{t}")
            scanned = chars < 40 * len(want)          # (almost) no text layer: pictures of pages
            out: dict = {"kind": "PDF", "pages": n}
            text = "\n\n".join(parts)
            if chars:
                out["text"] = text[:MAX_TEXT]
                if len(text) > MAX_TEXT:
                    out["truncated"] = True
            if as_images or scanned:
                shown = want[:MAX_PAGES_SHOWN]
                out["_images"] = [{"data": _render(doc, i), "mimeType": "image/png"} for i in shown]
                out["shown_pages"] = [i + 1 for i in shown]
                if len(want) > len(shown):
                    out["note"] = (f"pictures of pages {shown[0] + 1}-{shown[-1] + 1} only; ask for more with "
                                   f"pages (e.g. '{shown[-1] + 2}-{min(n, shown[-1] + 1 + MAX_PAGES_SHOWN)}')")
                if scanned:
                    out["note"] = ("scanned PDF (no text layer): read the page pictures. " + out.get("note", "")).strip()
            return out
        finally:
            doc.close()


def _render(doc, i: int) -> bytes:
    page = doc[i]
    try:
        w = page.get_width() or 612
        scale = max(0.3, min(4.0, PAGE_WIDTH / w))
        bm = page.render(scale=scale, grayscale=True)
        a = bm.to_numpy()
        if a.ndim == 3:                       # some builds give BGR(A) even when asked for grey
            a = a[..., :3].mean(axis=2).astype("uint8")
        return png_gray(a.shape[1], a.shape[0], a.tobytes(), a.strides[0])
    finally:
        page.close()


def png_gray(w: int, h: int, pix: bytes, stride: int | None = None) -> bytes:
    """A minimal 8-bit greyscale PNG (no Pillow needed)."""
    stride = stride or w
    raw = b"".join(b"\x00" + pix[y * stride:y * stride + w] for y in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# -- Word / PowerPoint ---------------------------------------------------------------------------------------------
def _zip_has(data: bytes, name: str) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return name in z.namelist()
    except Exception:
        return False


def _unzip(z: zipfile.ZipFile, name: str, budget: list[int]) -> str:
    info = z.getinfo(name)
    if info.file_size > budget[0]:
        raise DocError("the file unpacks to too much data")
    budget[0] -= info.file_size
    with z.open(info) as f:
        return f.read(info.file_size + 1)[:info.file_size].decode("utf-8", "replace")


def _xml_text(xml: str, para: str, run: str) -> str:
    lines = []
    for p in re.findall(rf"<{para}[\s>].*?</{para}>|<{para}/>", xml, re.S):
        p = re.sub(r"<w:tab/>|<a:tab/>", "\t", p)
        p = re.sub(r"<w:br/>|<a:br/>", "\n", p)
        lines.append("".join(html.unescape(t) for t in re.findall(rf"<{run}(?:\s[^>]*)?>(.*?)</{run}>", p, re.S)))
    return "\n".join(lines)


def office_text(data: bytes, kind: str) -> str:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:
        raise DocError("the file could not be opened") from e
    budget = [MAX_UNZIPPED]
    with z:
        names = z.namelist()
        if kind == "docx":
            return _xml_text(_unzip(z, "word/document.xml", budget), "w:p", "w:t")
        slides = sorted((n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1])[1]))
        out = []
        for i, n in enumerate(slides[:300], 1):
            out.append(f"--- slide {i} ---\n" + _xml_text(_unzip(z, n, budget), "a:p", "a:t"))
        return "\n\n".join(out)


# -- web pages -----------------------------------------------------------------------------------------------------
class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table",
             "ul", "ol", "header", "footer", "form", "label", "option", "title", "blockquote", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title and not self.title:
            self.title = data.strip()[:300]
        if not self.skip:
            self.out.append(data)


def html_text(doc: str) -> str:
    p = _Text()
    try:
        p.feed(doc[:5_000_000])
        p.close()
    except Exception:
        pass
    text = "".join(p.out)
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text).strip()
    return (p.title + "\n\n" + text).strip() if p.title and not text.startswith(p.title) else text
