import plistlib
import posixpath

from app import config
from app.services import queries
from app.services.content import build_content
from app.services.files import classify
from app.services.links import MAX_LINKS, find_urls, shortcut_url, submission_links

LIMITS = {"max_images": 2, "max_chars": 10_000, "image_max_side": 100}


def test_find_urls_stops_at_chinese_punctuation():
    text = "我的網站：https://example.com/a?b=1，影片在（https://youtu.be/xyz）。另見 http://x.tw/p. 和 https://example.com/a?b=1"
    assert find_urls(text) == ["https://example.com/a?b=1", "https://youtu.be/xyz", "http://x.tw/p"]
    assert find_urls("沒有網址 https:// 也不算") == []
    assert find_urls(None) == []


def test_shortcut_files(tmp_path):
    url_file = tmp_path / "作業.url"
    url_file.write_text("[InternetShortcut]\r\nURL=https://example.com/hw\r\n", encoding="utf-8")
    webloc = tmp_path / "作業.webloc"
    webloc.write_bytes(plistlib.dumps({"URL": "https://example.com/mac"}))
    bad = tmp_path / "壞掉.webloc"
    bad.write_bytes(b"not a plist")
    script = tmp_path / "惡意.url"
    script.write_text("[InternetShortcut]\nURL=file:///C:/Windows/system32/calc.exe\n", encoding="utf-8")
    assert shortcut_url(url_file) == "https://example.com/hw"
    assert shortcut_url(webloc) == "https://example.com/mac"
    assert shortcut_url(bad) is None
    assert shortcut_url(script) is None  # 只收 http(s)


def test_submission_links_skips_code_and_limits_count(tmp_path):
    (tmp_path / "readme.txt").write_text("demo: https://a.example/1", encoding="utf-8")
    (tmp_path / "index.html").write_text('<a href="https://cdn.example/x">', encoding="utf-8")
    (tmp_path / "go.url").write_text("[InternetShortcut]\nURL=https://b.example/2\n", encoding="utf-8")
    files = [("readme.txt", "text"), ("index.html", "web"), ("go.url", "link"), ("gone.txt", "text")]
    assert submission_links("看 https://a.example/1", files, tmp_path) == ["https://a.example/1", "https://b.example/2"]
    many = " ".join(f"https://x.example/{i}" for i in range(20))
    assert len(submission_links(many, [], tmp_path)) == MAX_LINKS


def test_video_and_link_kinds():
    assert classify("demo.MP4") == "video" and classify("a.mkv") == "video"
    assert classify("a.url") == "link" and classify("a.webloc") == "link"


def test_content_notes_for_video_and_links(tmp_path):
    (tmp_path / "demo.mp4").write_bytes(b"\x00" * 10)
    (tmp_path / "go.url").write_text("[InternetShortcut]\nURL=https://b.example/2\n", encoding="utf-8")
    content = build_content("成果在 https://a.example/1", [("demo.mp4", "video"), ("go.url", "link")], tmp_path, **LIMITS)
    notes = "\n".join(content.notes)
    assert "demo.mp4（影片）：影片無法提供給 AI，請助教在作業頁觀看" in notes
    assert "有 2 個網址，系統沒有開啟，AI 看不到網址裡的內容" in notes
    assert "https://a.example/1" in notes and "https://b.example/2" in notes
    assert all("go.url" not in part.text for part in content.parts if part.type == "text")


def _sample_with_files(client, db, data_dir, extra):
    """在範例作業甲的資料夾放進額外檔案並登記。"""
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    subs = {row["account"]: row["id"] for row in queries.list_submissions(db, assignment_id)}
    submission_id = subs["S11000001"]
    rows = queries.list_files(db, submission_id)
    folder = posixpath.dirname(rows[0]["rel_path"])
    with db.connect() as conn:
        storage = conn.execute("SELECT storage_dir FROM assignments WHERE id = ?", (assignment_id,)).fetchone()[0]
        base = data_dir / config.UPLOADS_DIRNAME / storage
        for name, data in extra.items():
            rel = posixpath.join(folder, name)
            (base / rel).write_bytes(data)
            conn.execute(
                "INSERT INTO submission_files (submission_id, rel_path, kind, size_bytes, sha256) VALUES (?, ?, ?, ?, '')",
                (submission_id, rel, classify(name), len(data)),
            )
    return assignment_id, submission_id


def test_video_is_streamed_or_downloaded(client, db, data_dir):
    video = bytes(range(256)) * 40
    assignment_id, submission_id = _sample_with_files(
        client, db, data_dir, {"demo.mp4": video, "old.avi": b"avi", "go.url": b"[InternetShortcut]\nURL=https://b.example/2\n"}
    )
    base = f"/assignments/{assignment_id}/submissions/{submission_id}"
    full = client.get(f"{base}/view/demo.mp4")
    assert full.status_code == 200 and full.headers["content-type"] == "video/mp4"
    assert full.headers["content-security-policy"].startswith("sandbox")
    part = client.get(f"{base}/view/demo.mp4", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == video[100:200]
    avi = client.get(f"{base}/view/old.avi")
    assert avi.status_code == 200 and avi.headers["content-disposition"].startswith("attachment")
    assert client.get(f"{base}/view/go.url").status_code == 404

    page = client.get(base).text
    assert f'<video class="attachment" controls preload="metadata" src="{base}/view/demo.mp4"' in page
    assert "old.avi" in page and "瀏覽器不能播放這種格式" in page
    assert 'href="https://b.example/2"' in page and 'rel="noopener noreferrer nofollow"' in page


def _pdf_with_link(text, url):
    import io

    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject

    from app.services.sample import make_pdf

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf(text))))
    writer.add_annotation(page_number=0, annotation=DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Link"),
        NameObject("/Rect"): ArrayObject([FloatObject(v) for v in (72, 760, 200, 780)]),
        NameObject("/A"): DictionaryObject({NameObject("/S"): NameObject("/URI"), NameObject("/URI"): TextStringObject(url)}),
    }))
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def test_document_urls_in_office_and_pdf(tmp_path):
    import zipfile

    import docx
    import openpyxl
    from docx.opc.constants import RELATIONSHIP_TYPE
    from pptx import Presentation

    from app.services.links import document_urls

    document = docx.Document()
    document.add_paragraph("作品網址：https://w.example/visible，請參考")
    document.part.relate_to("https://w.example/hidden", RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    document.save(tmp_path / "a.docx")

    book = openpyxl.Workbook()
    book.active["A1"] = "我的作品"
    book.active["A1"].hyperlink = "https://x.example/cell"
    book.active["B1"] = '=HYPERLINK("https://x.example/formula","連結")'
    book.save(tmp_path / "a.xlsx")

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    run = slide.shapes.title.text_frame.paragraphs[0].add_run()
    run.text = "點我"
    run.hyperlink.address = "https://p.example/slide"
    deck.save(tmp_path / "a.pptx")

    (tmp_path / "a.pdf").write_bytes(_pdf_with_link("see https://f.example/text", "https://f.example/annot"))

    with zipfile.ZipFile(tmp_path / "a.ods", "w") as archive:
        archive.writestr("content.xml", '<office:document-content><text:a xlink:href="https://o.example/ods">'
                         "連結</text:a></office:document-content>")

    assert sorted(document_urls(tmp_path / "a.docx", "word")) == ["https://w.example/hidden", "https://w.example/visible"]
    assert sorted(document_urls(tmp_path / "a.xlsx", "spreadsheet")) == ["https://x.example/cell", "https://x.example/formula"]
    assert document_urls(tmp_path / "a.pptx", "slides") == ["https://p.example/slide"]
    assert sorted(document_urls(tmp_path / "a.pdf", "pdf")) == ["https://f.example/annot", "https://f.example/text"]
    assert document_urls(tmp_path / "a.ods", "spreadsheet") == ["https://o.example/ods"]

    (tmp_path / "broken.docx").write_bytes(b"nope")
    (tmp_path / "old.xls").write_bytes(b"\xd0\xcf\x11\xe0")
    assert document_urls(tmp_path / "broken.docx", "word") == []
    assert document_urls(tmp_path / "old.xls", "spreadsheet") == []

    files = [("a.docx", "word"), ("a.pdf", "pdf")]
    assert "https://f.example/annot" in submission_links(None, files, tmp_path)
