"""Related email, Drive files and attachments for a meeting (no network, no AI: a fake Google client)."""
import base64
import io
import zipfile

from saas import file_text, meeting_context
from saas.google_client import parse_gmail_message, thread_id_from_url

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, c in files.items():
            z.writestr(n, c)
    return buf.getvalue()


def _docx(*paras: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    return _zip({"word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'})


def _pptx(*slides: str) -> bytes:
    return _zip({f"ppt/slides/slide{i}.xml": f'<p:sld xmlns:p="x" xmlns:a="{A}"><a:p><a:r><a:t>{t}</a:t></a:r></a:p></p:sld>'
                 for i, t in enumerate(slides, 1)})


def _pdf(text: str) -> bytes:
    """A minimal one-page PDF with a text line (enough for pypdf to extract)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>stream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % x for x in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    return bytes(out)


def test_extract_office_and_pdf():
    assert "Budget is 40k" in file_text.extract(_docx("Scope", "Budget is 40k"), "plan.docx")["text"]
    deck = file_text.extract(_pptx("Intro", "Timeline Q2"), "deck.pptx")
    assert deck["pages"] == ["Intro", "Timeline Q2"]
    assert "Go-live March" in file_text.extract(_pdf("Go-live March"), "spec.pdf")["text"]
    assert file_text.extract(b"\x00\x01", "photo.png")["error"] == "unsupported"
    assert file_text.extract(b"not a zip", "broken.docx")["error"]   # corrupt file: no exception


def test_build_queries_uses_title_words_people_and_window():
    gq, dq = meeting_context.build_queries(
        {"title": "Acme Checkout Redesign - weekly sync", "meeting_date": "2026-12-17",
         "attendees": [{"email": "me@example.com"}, {"email": "dana@acme.example"}]}, "me@example.com")
    assert any('"Acme Checkout Redesign"' in q for q in gq)
    assert all("after:2026/11/26 before:2026/12/24" in q for q in gq)
    assert any("from:dana@acme.example" in q for q in gq) and not any("me@example.com" in q for q in gq)
    assert dq[0] == "Acme Checkout Redesign"


def _b(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode()


def _gmail_msg(mid, tid, subject, body, atts=()):
    parts = [{"partId": "0", "mimeType": "text/plain", "body": {"data": _b(body)}}]
    parts += [{"partId": str(i), "mimeType": m, "filename": n, "body": {"attachmentId": "x", "size": sz}}
              for i, (n, m, sz) in enumerate(atts, 1)]
    return {"id": mid, "threadId": tid, "snippet": body[:50], "payload": {
        "headers": [{"name": "Subject", "value": subject}, {"name": "From", "value": "Dana <dana@acme.example>"},
                    {"name": "Date", "value": "Wed, 16 Dec 2026 10:58:00 +0400"}], "parts": parts}}


class FakeClient:
    def __init__(self):
        self.msgs = {
            "t1": [_gmail_msg("m1", "t1", "Checkout spec", "Spec attached, can you confirm by Friday? https://docs.google.com/document/d/DOCIDDOCIDDOCIDDOCID123/edit",
                              [("spec.pdf", "application/pdf", 2000), ("image001.png", "image/png", 300), ("huge.zip", "application/zip", 50_000_000)])],
            "t2": [_gmail_msg("m2", "t2", "Newsletter", "Unrelated news")],
        }

    def search_thread_ids(self, q, limit=8):
        return ["t1", "t2"]

    def get_thread(self, tid):
        msgs = [parse_gmail_message(m) for m in self.msgs[tid]]
        return {"thread_id": tid, "subject": msgs[0]["subject"], "thread_url": "", "messages": msgs}

    def get_attachment(self, mid, part):
        return _pdf("Total cost 12000"), "spec.pdf", "application/pdf"

    def search_drive_files(self, q, limit=8):
        return [{"id": "F1", "name": "Checkout plan", "mimeType": "application/vnd.google-apps.document", "webViewLink": "https://docs.google.com/document/d/F1/edit"}]

    def drive_file(self, fid):
        return {"id": fid, "name": "Linked doc", "mimeType": "application/vnd.google-apps.document", "webViewLink": f"https://docs.google.com/document/d/{fid}/edit"}

    def drive_bytes(self, fid, mime, max_bytes=0):
        return b"Plan text", "text/plain"


SCOPES = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/drive.readonly"]
MEETING = {"id": "mtg-1", "title": "Acme Checkout", "meeting_date": "2026-12-17", "attendees": []}


def test_gather_reads_threads_files_and_attachments():
    g = meeting_context.gather(FakeClient(), MEETING, "me@example.com", SCOPES)
    assert [t["thread_id"] for t in g["threads"]] == ["t1", "t2"]
    names = {a["filename"]: a for a in g["atts"]}
    assert "image001.png" not in names                          # signature image skipped
    assert "Total cost 12000" in names["spec.pdf"]["_text"]     # PDF downloaded and read
    assert names["huge.zip"]["status"] == "too_large"
    assert {d["id"] for d in g["docs"]} == {"F1", "DOCIDDOCIDDOCIDDOCID123"}   # search + linked in the email


def test_shape_applies_ai_verdict_and_links_attachments():
    g = meeting_context.gather(FakeClient(), MEETING, "me@example.com", SCOPES)
    verdict = {"threads": [{"id": "E1", "keep": True, "why": "The spec to approve", "kind": "action_needed"},
                           {"id": "E2", "keep": False, "why": "", "kind": "fyi"}],
               "docs": [{"id": "D1", "keep": True, "why": "The plan"}],
               "attachments": [{"id": "A1", "kind": "spec", "relevance": "high", "summary": "Checkout spec", "points": ["Cost 12000"]}],
               "context": ["Spec is ready"], "open_asks": [{"who": "You", "ask": "Confirm the spec by Friday"}]}
    c = meeting_context.shape(MEETING, g, verdict)
    assert [t["subject"] for t in c["threads"]] == ["Checkout spec"]     # the newsletter is dropped
    t = c["threads"][0]
    assert t["kind"] == "action_needed" and t["date"] == "2026/12/16"
    spec = next(a for a in t["attachments"] if a["filename"] == "spec.pdf")
    assert spec["saved"]["url"] == "/att/m1/1/spec.pdf" and spec["saved"]["kind"] == "spec"
    assert "url" not in next(a for a in t["attachments"] if a["filename"] == "huge.zip")["saved"]
    assert c["open_asks"][0]["ask"].startswith("Confirm") and c["judged"]


def test_shape_without_ai_keeps_everything_with_snippets():
    c = meeting_context.shape(MEETING, meeting_context.gather(FakeClient(), MEETING, "", SCOPES), None)
    assert len(c["threads"]) == 2 and c["threads"][0]["why"].startswith("Spec attached") and not c["judged"]


def test_thread_id_from_url():
    assert thread_id_from_url("https://mail.google.com/mail/u/0/#all/18c2f3a9b0d4e5f6") == "18c2f3a9b0d4e5f6"
    assert thread_id_from_url("https://example.com/x") == ""


def test_pages_html_escapes_content():
    html = meeting_context.render_pages_html("a.pptx", ["<script>x</script>"])
    assert "<script>x" not in html and "&lt;script&gt;" in html and 'class="slide"' in html
