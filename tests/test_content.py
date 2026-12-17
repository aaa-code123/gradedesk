import io

import docx
import openpyxl
from PIL import Image
from pptx import Presentation

from app.services.content import build_content, prepare_image
from app.services.sample import make_pdf, make_png

LIMITS = {"max_images": 2, "max_chars": 10_000, "image_max_side": 100}


def _texts(content):
    return [part.text for part in content.parts if part.type == "text"]


def test_text_files_and_tronclass_content(tmp_path):
    (tmp_path / "q.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "說明.txt").write_bytes("Big5 說明".encode("cp950"))
    content = build_content("老師好", [("說明.txt", "text"), ("q.sql", "code")], tmp_path, **LIMITS)
    assert _texts(content) == [
        "【TronClass 文字內容】\n老師好",
        "【附件：q.sql（程式碼）】\nSELECT 1;",
        "【附件：說明.txt（文字）】\nBig5 說明",
    ]
    assert content.notes == []


def _sizes(content):
    sizes = []
    for part in content.parts:
        if part.type == "image":
            assert part.mime == "image/jpeg"
            with Image.open(io.BytesIO(part.data)) as image:
                sizes.append(image.size)
    return sizes


def test_images_within_limit_are_resized(tmp_path):
    for name in ("a.png", "b.png"):
        (tmp_path / name).write_bytes(make_png(400, 200, (10, 20, 30)))
    content = build_content(None, [("a.png", "image"), ("b.png", "image")], tmp_path, **LIMITS)
    assert _sizes(content) == [(100, 50), (100, 50)]
    assert _texts(content)[0] == "【附件：a.png（圖片）】（圖片如下）"
    assert content.notes == []


def test_images_over_limit_are_combined(tmp_path):
    names = ["a.png", "b.png", "c.png"]
    for name in names:
        (tmp_path / name).write_bytes(make_png(400, 200, (10, 20, 30)))
    content = build_content(None, [(n, "image") for n in names], tmp_path, **LIMITS)
    # 上限 2 張：前兩張拼成一張，第三張單獨
    assert len(_sizes(content)) == 2
    texts = _texts(content)
    assert texts[0] == "【附件：a.png、b.png（2 張圖片拼成一張，由左到右、由上到下）】（圖片如下）"
    assert texts[1] == "【附件：c.png（圖片）】（圖片如下）"
    assert content.notes == []


def test_too_many_images_even_for_combining(tmp_path):
    names = [f"{index:02d}.png" for index in range(11)]
    for name in names:
        (tmp_path / name).write_bytes(make_png(50, 50, (200, 0, 0)))
    content = build_content(None, [(n, "image") for n in names], tmp_path, **{**LIMITS, "max_images": 1})
    assert len(_sizes(content)) == 1
    assert "9 張圖片拼成一張" in _texts(content)[0]
    assert content.notes == ["圖片共 11 張，超過可以提供的 9 張，最後 2 張未提供給 AI"]


def test_transparent_png_and_broken_image(tmp_path):
    Image.new("RGBA", (10, 10), (255, 0, 0, 0)).save(tmp_path / "t.png")
    (tmp_path / "bad.png").write_bytes(b"not an image")
    data, mime = prepare_image(tmp_path / "t.png", 100)
    assert mime == "image/jpeg" and data[:2] == b"\xff\xd8"
    content = build_content(None, [("bad.png", "image")], tmp_path, **LIMITS)
    assert content.notes == ["附件：bad.png（圖片）：圖片無法開啟（UnidentifiedImageError）"]


def test_pdf_docx_xlsx_pptx(tmp_path):
    (tmp_path / "r.pdf").write_bytes(make_pdf("Hello database report with enough text"))
    document = docx.Document()
    document.add_paragraph("Word 段落")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "欄1", "欄2"
    document.save(tmp_path / "w.docx")
    book = openpyxl.Workbook()
    book.active.append(("學號", "分數"))
    book.save(tmp_path / "s.xlsx")
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "投影片標題"
    deck.save(tmp_path / "p.pptx")

    files = [("r.pdf", "pdf"), ("w.docx", "word"), ("s.xlsx", "spreadsheet"), ("p.pptx", "slides")]
    joined = "\n".join(_texts(build_content(None, files, tmp_path, **LIMITS)))
    assert "Hello database report" in joined
    assert "Word 段落" in joined and "欄1\t欄2" in joined
    assert "學號\t分數" in joined
    assert "投影片標題" in joined


def test_unreadable_files_become_notes(tmp_path):
    (tmp_path / "scan.pdf").write_bytes(make_pdf(" "))
    (tmp_path / "broken.docx").write_bytes(b"nope")
    (tmp_path / "old.doc").write_bytes(b"x")
    (tmp_path / "old.xls").write_bytes(b"x")
    files = [("broken.docx", "word"), ("old.doc", "word_legacy"), ("old.xls", "spreadsheet"), ("gone.txt", "text")]
    content = build_content(None, files, tmp_path, **LIMITS)
    assert content.parts == []
    notes = "\n".join(content.notes)
    assert "broken.docx（Word）：無法讀取" in notes
    assert "old.doc（舊版 Word）：這種檔案系統無法讀取" in notes
    assert "old.xls（試算表）：這種檔案系統無法讀取" in notes
    assert "gone.txt（文字）：檔案不見了" in notes


def test_pdf_without_text_becomes_page_images(tmp_path):
    (tmp_path / "scan.pdf").write_bytes(make_pdf(" "))
    content = build_content(None, [("scan.pdf", "pdf")], tmp_path, **LIMITS)
    assert content.notes == []
    assert _texts(content) == ["【附件：scan.pdf 第 1 頁（圖片）】（圖片如下）"]
    (width, height), = _sizes(content)
    assert max(width, height) == 100


def test_pdf_page_limit_and_broken_pdf(tmp_path, monkeypatch):
    from app.services import content as content_module

    monkeypatch.setattr(content_module, "MAX_PDF_IMAGE_PAGES", 0)
    (tmp_path / "scan.pdf").write_bytes(make_pdf(" "))
    notes = build_content(None, [("scan.pdf", "pdf")], tmp_path, **LIMITS).notes
    assert notes == ["附件：scan.pdf（PDF）：共 1 頁，只把前 0 頁轉成圖片"]

    (tmp_path / "bad.pdf").write_bytes(b"%PDF-1.4 broken")
    notes = build_content(None, [("bad.pdf", "pdf")], tmp_path, **LIMITS).notes
    assert len(notes) == 1 and "bad.pdf（PDF）：" in notes[0]


def test_total_text_limit(tmp_path):
    (tmp_path / "a.txt").write_text("一" * 30, encoding="utf-8")
    (tmp_path / "b.txt").write_text("二" * 30, encoding="utf-8")
    content = build_content("前言", [("a.txt", "text"), ("b.txt", "text")], tmp_path, **{**LIMITS, "max_chars": 20})
    texts = _texts(content)
    assert texts[0] == "【TronClass 文字內容】\n前言"
    assert texts[1] == "【附件：a.txt（文字）】\n" + "一" * 18
    assert len(texts) == 2
    assert "附件：a.txt（文字）：檔案太長，只提供前 18 字" in content.notes
    assert "附件：b.txt（文字）：作業內容已超過長度上限，未提供給 AI" in content.notes


def test_fingerprint_changes_with_content(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    first = build_content(None, [("a.txt", "text")], tmp_path, **LIMITS).fingerprint()
    assert build_content(None, [("a.txt", "text")], tmp_path, **LIMITS).fingerprint() == first
    (tmp_path / "a.txt").write_text("y", encoding="utf-8")
    assert build_content(None, [("a.txt", "text")], tmp_path, **LIMITS).fingerprint() != first


def test_tiny_images_are_padded_to_minimum_size(tmp_path):
    path = tmp_path / "tiny.png"
    path.write_bytes(make_png(40, 10, (200, 0, 0)))
    data, _ = prepare_image(path, 1600)
    assert Image.open(io.BytesIO(data)).size == (40, 32)


def test_xlsx_shows_formulas_with_values(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["期中", "期末", "總分"])
    sheet.append([80, 90, "=A2*0.4+B2*0.6"])
    path = tmp_path / "score.xlsx"
    book.save(path)
    content = build_content(None, [("score.xlsx", "spreadsheet")], tmp_path, max_images=3, max_chars=5000,
                            image_max_side=800)
    text = "".join(part.text for part in content.parts)
    assert "80\t90\t=A2*0.4+B2*0.6" in text  # 程式產生的檔案沒有算好的值，只顯示公式


def test_xlsx_cell_formats():
    from app.services.content import _xlsx_cell

    assert _xlsx_cell("=SUM(A1:A3)", 6) == "=SUM(A1:A3)（=6）"
    assert _xlsx_cell(5, 5) == "5" and _xlsx_cell(None, None) == ""


def test_notebook_is_read_by_cell_with_charts(tmp_path):
    import base64
    import json

    chart = base64.b64encode(make_png(40, 40, (0, 0, 255))).decode()
    notebook = {"cells": [
        {"cell_type": "markdown", "source": ["# 標題"]},
        {"cell_type": "code", "source": ["print(1)"], "outputs": [{"output_type": "stream", "text": ["1\n"]}]},
        {"cell_type": "code", "source": "plot()", "outputs": [
            {"output_type": "display_data", "data": {"image/png": chart, "text/plain": "<Figure>"}},
            {"output_type": "error", "ename": "ValueError", "evalue": "壞掉了"}]},
    ]}
    (tmp_path / "hw.ipynb").write_text(json.dumps(notebook), encoding="utf-8")
    (tmp_path / "bad.ipynb").write_text("not json", encoding="utf-8")
    content = build_content(None, [("hw.ipynb", "code"), ("bad.ipynb", "code")], tmp_path, max_images=3,
                            max_chars=5000, image_max_side=800)
    text = "".join(part.text for part in content.parts if part.type == "text")
    assert "（第 1 格：Markdown）\n# 標題" in text and "（輸出）\n1" in text
    assert "ValueError: 壞掉了" in text and "image/png" not in text
    assert content.image_count == 1
    assert "not json" in text  # 壞掉的 notebook 當一般文字讀
