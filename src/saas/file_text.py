"""Pull readable text out of email attachments and Drive files, in memory (nothing is written to disk).

PDF (pypdf), Word .docx, PowerPoint .pptx and Excel .xlsx (their XML, stdlib zipfile), CSV, HTML and plain text.
Each reader also returns "pages" so the attachment viewer can show a PowerPoint slide by slide.
File content is untrusted data: callers only ever show it as text or pass it to the AI as data.
"""
from __future__ import annotations

import io
import re
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

MAX_TEXT = 40_000          # characters kept per file (enough for the AI to say what it is)
MAX_PAGES = 80

READABLE_EXT = {"pdf", "docx", "pptx", "xlsx", "txt", "md", "csv", "html", "htm", "json", "eml", "ics", "rtf"}


def ext_of(name: str) -> str:
    m = re.search(r"\.([A-Za-z0-9]{1,5})$", name or "")
    return m.group(1).lower() if m else ""


def kind_of(name: str, mime: str = "") -> str:
    e, m = ext_of(name), mime or ""
    if e == "pdf" or "pdf" in m:
        return "pdf"
    if e in ("docx", "doc", "rtf", "odt") or "wordprocessing" in m or m == "text/plain" and e == "":
        return "doc"
    if e in ("pptx", "ppt", "key", "odp") or "presentation" in m:
        return "deck"
    if e in ("xlsx", "xls", "csv", "ods") or "spreadsheet" in m or m == "text/csv":
        return "sheet"
    if m.startswith("image/") or e in ("png", "jpg", "jpeg", "gif", "webp", "heic", "svg"):
        return "image"
    return "file"


def readable(name: str, mime: str = "") -> bool:
    e = ext_of(name)
    return e in READABLE_EXT or mime in ("application/pdf", "text/plain", "text/csv", "text/html")


def _xml_text(data: bytes, tag: str) -> list[str]:
    """Paragraph texts of an OOXML part: every <*:p> joined from its <*:t> runs."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    out = []
    for p in root.iter():
        if p.tag.endswith("}" + tag):
            t = "".join(x.text or "" for x in p.iter() if x.tag.endswith("}t"))
            if t.strip():
                out.append(t.strip())
    return out


def _docx(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return ["\n".join(_xml_text(z.read("word/document.xml"), "p"))]


def _pptx(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = [n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        names.sort(key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        return ["\n".join(_xml_text(z.read(n), "p")) for n in names[:MAX_PAGES]]


def _xlsx(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = _xml_text(z.read("xl/sharedStrings.xml"), "si")
        sheets = sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        pages = []
        for n in sheets[:10]:
            root = ET.fromstring(z.read(n))
            rows = []
            for row in root.iter():
                if not row.tag.endswith("}row"):
                    continue
                cells = []
                for c in row:
                    v = next((x.text for x in c.iter() if x.tag.endswith("}v") or x.tag.endswith("}t")), "") or ""
                    if c.get("t") == "s" and v.isdigit() and int(v) < len(shared):
                        v = shared[int(v)]
                    cells.append(v)
                if any(cells):
                    rows.append(" | ".join(cells))
                if len(rows) >= 300:
                    break
            pages.append("\n".join(rows))
        return pages


def _pdf(data: bytes) -> list[str]:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    return [(p.extract_text() or "").strip() for p in reader.pages[:MAX_PAGES]]


def extract(data: bytes, name: str, mime: str = "") -> dict[str, Any]:
    """{"text", "pages", "error"} for a file's bytes. Never raises."""
    e = ext_of(name)
    try:
        if e == "pdf" or mime == "application/pdf":
            pages = _pdf(data)
        elif e == "docx":
            pages = _docx(data)
        elif e == "pptx":
            pages = _pptx(data)
        elif e == "xlsx":
            pages = _xlsx(data)
        elif e in ("html", "htm") or mime == "text/html":
            from saas.google_client import html_to_text
            pages = [html_to_text(data.decode("utf-8", "replace"))]
        elif readable(name, mime) or mime.startswith("text/"):
            pages = [data.decode("utf-8", "replace")]
        else:
            return {"text": "", "pages": [], "error": "unsupported"}
    except Exception as exc:  # corrupt or encrypted files
        return {"text": "", "pages": [], "error": str(exc)[:200]}
    pages = [re.sub(r"[ \t]+", " ", p).strip() for p in pages]
    text = "\n\n".join(f"[page {i + 1}]\n{p}" if len(pages) > 1 else p for i, p in enumerate(pages) if p)
    return {"text": text[:MAX_TEXT], "pages": pages, "error": "" if text.strip() else "no text found (scanned image?)"}
