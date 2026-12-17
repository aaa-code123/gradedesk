import io
import json
import posixpath
import zipfile

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter

from app import config
from app.services import marks, queries
from app.services.files import classify
from app.services.marks import MarkError, clean_shapes, render
from app.services.sample import make_pdf


def test_clean_shapes_validates_and_clamps():
    raw = json.dumps([
        {"t": "pen", "c": "#D32F2F", "w": 0.006, "p": [[0.1, 0.2], [2.5, -1]], "extra": "ignored"},
        {"t": "text", "c": "#1565c0", "x": 0.5, "y": 0.5, "s": 0.03, "text": "第一行\r\n第二行"},
        {"t": "check", "c": "#2e7d32", "x": 0.3, "y": 0.3, "s": 0.04},
        {"t": "rect", "c": "#000000", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "w": 0.003},
    ])
    shapes = clean_shapes(raw)
    assert shapes[0] == {"t": "pen", "c": "#d32f2f", "w": 0.006, "p": [[0.1, 0.2], [1.5, -0.5]]}
    assert shapes[1]["text"] == "第一行\n第二行"
    for bad in ('{"t": "pen"}', '[{"t": "svg", "c": "#000000"}]', '[{"t": "check", "c": "red", "x": 0, "y": 0, "s": 0.1}]',
                '[{"t": "check", "c": "#000000", "x": "1", "y": 0, "s": 0.1}]', '[{"t": "text", "c": "#000000", "x": 0, "y": 0, "s": 0.1, "text": " "}]',
                "not json", '[{"t": "pen", "c": "#000000", "w": 0.01, "p": []}]'):
        with pytest.raises(MarkError):
            clean_shapes(bad)
    with pytest.raises(MarkError):
        clean_shapes(json.dumps([{"t": "check", "c": "#000000", "x": 0, "y": 0, "s": 0.1}] * (marks.MAX_SHAPES + 1)))


def test_render_draws_at_relative_positions_and_rotates():
    base = Image.new("RGB", (200, 100), "white")
    pen = {"t": "pen", "c": "#ff0000", "w": 0.05, "p": [[0.25, 0.5], [0.75, 0.5]]}
    out = render(base, 0, [pen])
    assert out.getpixel((100, 50)) == (255, 0, 0) and out.getpixel((100, 10)) == (255, 255, 255)
    turned = render(base, 90, [pen])
    assert turned.size == (100, 200) and turned.getpixel((50, 100)) == (255, 0, 0)
    # 螢光筆半透明：疊在白底上會是淺色，兩筆重疊也不會變深
    highlight = {"t": "highlight", "c": "#0000ff", "w": 0.1, "p": [[0.1, 0.5], [0.9, 0.5]]}
    lighter = render(base, 0, [highlight, dict(highlight)])
    r, g, b = lighter.getpixel((100, 50))
    assert b == 255 and 150 < r < 175 and r == g
    # 各種畫記都畫得出來，中文字也可以
    others = [{"t": "arrow", "c": "#00ff00", "w": 0.01, "x1": 0.1, "y1": 0.1, "x2": 0.9, "y2": 0.9},
              {"t": "cross", "c": "#000000", "x": 0.5, "y": 0.5, "s": 0.1},
              {"t": "text", "c": "#000000", "x": 0.1, "y": 0.1, "s": 0.1, "text": "很好\n第二行"}]
    assert render(base, 180, others).size == (200, 100)


def _two_page_pdf() -> bytes:
    writer = PdfWriter()
    for text in ("page one", "page two"):
        writer.append(PdfReader(io.BytesIO(make_pdf(text))))
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _sample(client, db, data_dir):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    subs = {row["account"]: row["id"] for row in queries.list_submissions(db, assignment_id)}
    submission_id = subs["S11000001"]
    rows = queries.list_files(db, submission_id)
    folder = posixpath.dirname(rows[0]["rel_path"])
    with db.connect() as conn:
        storage = conn.execute("SELECT storage_dir FROM assignments WHERE id = ?", (assignment_id,)).fetchone()[0]
        rel = posixpath.join(folder, "報告.pdf")
        data = _two_page_pdf()
        (data_dir / config.UPLOADS_DIRNAME / storage / rel).write_bytes(data)
        conn.execute("INSERT INTO submission_files (submission_id, rel_path, kind, size_bytes, sha256)"
                     " VALUES (?, ?, ?, ?, '')", (submission_id, rel, classify(rel), len(data)))
    files = {posixpath.basename(r["rel_path"]): r["id"] for r in queries.list_files(db, submission_id)}
    return assignment_id, submission_id, files, subs


SHAPES = json.dumps([{"t": "check", "c": "#d32f2f", "x": 0.5, "y": 0.5, "s": 0.05}])


def test_mark_editor_save_and_download(client, db, data_dir):
    assignment_id, submission_id, files, subs = _sample(client, db, data_dir)
    base = f"/assignments/{assignment_id}/submissions/{submission_id}"
    page = client.get(base).text
    assert f'href="{base}/mark/{files["photo.png"]}"' in page and f'href="{base}/mark/{files["報告.pdf"]}"' in page

    editor = client.get(f"{base}/mark/{files['報告.pdf']}?page=2")
    assert editor.status_code == 200 and "第 2／2 頁" in editor.text and "marker.js" in editor.text
    image = client.get(f"{base}/mark/{files['報告.pdf']}/2/base.jpg")
    assert image.headers["content-type"] == "image/jpeg" and Image.open(io.BytesIO(image.content)).size[1] == marks.MAX_SIDE
    assert client.get(f"{base}/mark/{files['報告.pdf']}/3/base.jpg").status_code == 404
    assert client.get(f"{base}/mark/{files['index.html']}").status_code == 404  # 網頁不能畫記

    response = client.post(f"{base}/mark/{files['報告.pdf']}/2", data={"shapes": SHAPES, "rotation": 90, "go": "1"},
                           follow_redirects=False)
    assert response.status_code == 303 and "page=1" in response.headers["location"]
    saved = marks.list_marks(db, submission_id)[files["報告.pdf"]][2]
    assert saved.rotation == 90 and saved.shapes[0]["t"] == "check"
    response = client.post(f"{base}/mark/{files['photo.png']}/1", data={"shapes": SHAPES, "go": "back"},
                           follow_redirects=False)
    assert response.headers["location"].endswith(f"#file-{files['photo.png']}")
    assert "已畫記第 2 頁" in client.get(base).text

    # 錯誤：格式不對、旋轉角度、頁碼、別份作業的檔案
    bad = client.post(f"{base}/mark/{files['photo.png']}/1", data={"shapes": "[{}]"}, follow_redirects=False)
    assert "格式不對" in client.get(bad.headers["location"]).text
    bad = client.post(f"{base}/mark/{files['photo.png']}/1", data={"shapes": "[]", "rotation": 45}, follow_redirects=False)
    assert "旋轉角度" in client.get(bad.headers["location"]).text
    assert "頁碼" in client.get(client.post(f"{base}/mark/{files['photo.png']}/2", data={"shapes": "[]"},
                                           follow_redirects=False).headers["location"]).text
    other = f"/assignments/{assignment_id}/submissions/{subs['S11000006']}"
    assert client.post(f"{other}/mark/{files['photo.png']}/1", data={"shapes": SHAPES}).status_code == 404

    # 下載：PDF 有 1 頁標題（含圖片）＋ PDF 兩頁；選「原檔加註解」也會給 PDF（畫記只能放 PDF）
    pdf = client.get(f"{base}/annotated?format=pdf")
    assert pdf.headers["content-type"] == "application/pdf"
    assert len(PdfReader(io.BytesIO(pdf.content)).pages) == 3
    source = client.get(f"{base}/annotated?format=source")
    assert source.headers["content-type"] == "application/pdf"
    whole = client.get(f"/assignments/{assignment_id}/annotated.zip")
    assert zipfile.ZipFile(io.BytesIO(whole.content)).namelist() == ["S11000001_範例學生甲_批改.pdf"]

    # 清空又沒旋轉 → 這頁回到沒畫記
    client.post(f"{base}/mark/{files['photo.png']}/1", data={"shapes": "[]"})
    assert files["photo.png"] not in marks.list_marks(db, submission_id)


def test_images_only_pdf_without_fonts(client, db, data_dir, monkeypatch):
    assignment_id, submission_id, files, _ = _sample(client, db, data_dir)
    base = f"/assignments/{assignment_id}/submissions/{submission_id}"
    client.post(f"{base}/mark/{files['photo.png']}/1", data={"shapes": SHAPES})
    monkeypatch.setattr("app.services.pdf_fonts.find_fonts", lambda: None)
    pdf = client.get(f"{base}/annotated?format=pdf")
    assert pdf.headers["content-type"] == "application/pdf" and len(PdfReader(io.BytesIO(pdf.content)).pages) == 1
