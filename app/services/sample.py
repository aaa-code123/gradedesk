"""產生假的 TronClass 打包下載，用於展示和測試。學號、姓名和作業內容全部是虛構的。

結構與 2026-12-14 確認的實際下載檔相同（見 tronclass.py），並刻意放入幾種需要助教注意的情況。
"""

import struct
import zlib
from pathlib import Path

import openpyxl

TITLE = "範例作業 My web pages"
TIMESTAMP = "20261214090000"
GRADING_HEADERS = (
    "帳號", "姓名", "狀態", "補繳截止", "補繳時間", "最後一次作業版本內容", "已評份數 / 被評份數",
    "互評平均分", "最後一次繳交教師評分", "原始成績", "未完成互評扣分", "最終成績", "評語", "備註(不公開)",
)


def make_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """單色 PNG，只用標準函式庫產生。"""
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def make_pdf(text: str) -> bytes:
    """一頁的 PDF，內容是一行英文字。"""
    content = f"BT /F1 14 Tf 72 770 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(output)
    output += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    output += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    output += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(output)


_PAGE_OK = """<!DOCTYPE html>
<html lang="zh-Hant">
<head><meta charset="utf-8"><title>我的網頁</title></head>
<body>
  <h1>關於我</h1>
  <p>我是資工系的學生，喜歡資料庫。</p>
  <img src="photo.png" alt="我的照片">
  <ul><li>興趣：打球</li><li>專長：SQL</li></ul>
</body>
</html>
"""

_PAGE_BROKEN = """<html>
<body>
  <h1>我的網頁
  <p>還沒做完
"""

_SQL = """-- 查詢每個系的學生人數
SELECT dept, COUNT(*) AS total
FROM student
GROUP BY dept
ORDER BY total DESC;
"""

_EDITOR_CONTENT = "<p>老師好，我的網頁放在學校的個人空間：</p><p><a href=\"https://example.invalid/~s11000003/\">我的網頁</a></p>"


def _student_files() -> list[dict]:
    """每位虛構學生：學號、姓名、狀態、附件、在 TronClass 文字編輯器輸入的內容。"""
    return [
        {"account": "S11000001", "name": "範例學生甲", "status": "已繳",
         "files": {"index.html": _PAGE_OK.encode("utf-8"), "photo.png": make_png(40, 30, (70, 130, 180))}},
        {"account": "S11000002", "name": "範例學生乙", "status": "已繳",
         "files": {"report.pdf": make_pdf("My web page report"), "截圖.png": make_png(60, 40, (200, 120, 60))}},
        {"account": "S11000003", "name": "範例學生丙", "status": "已繳", "content": _EDITOR_CONTENT},
        {"account": "S11000004", "name": "範例學生丁", "status": "未繳"},
        # 舊程式存的 Big5 文字檔
        {"account": "S11000005", "name": "範例學生戊", "status": "已繳",
         "files": {"query.sql": _SQL.encode("utf-8"), "說明.txt": "這是用 Big5 存的說明檔。".encode("cp950")}},
        # 需要助教注意：舊版 Word、沒寫完的網頁
        {"account": "S11000006", "name": "範例學生己", "status": "已繳",
         "files": {"作業.doc": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64, "index.html": _PAGE_BROKEN.encode("utf-8")}},
        # 需要助教注意：已繳但什麼都沒有
        {"account": "S11000007", "name": "範例學生庚", "status": "已繳"},
    ]


def _write_workbook(path: Path, students: list[dict], title: str = TITLE, course: str = "範例課程",
                    term: str = "115 1151") -> None:
    book = openpyxl.Workbook()
    info = book.active
    info.title = "基本資訊"
    for key, value in (
        ("課程名稱", course), ("學年學期", term), ("學分", 3), ("授課老師", "範例老師"),
        ("院系", "資訊工程學系"), ("年級", None), ("班級", None), (None, None),
        ("作業名稱", title), ("成績比率", "0.00%"), ("開放時間", "2026-12-01 09:00"),
        ("繳交截止時間", "2026-12-08 23:59"), ("匯出時間", "2026-12-14 09:00"), ("作業形式", "個人作業"),
    ):
        info.append((key, value))
    book.create_sheet("Rubrics").append(("無Rubric",))
    grading = book.create_sheet("作業批改")
    grading.append(GRADING_HEADERS)
    for student in students:
        grading.append((
            student["account"], student["name"], student["status"], None, None, student.get("content"),
            "0 / 0", None, None, None, None, 0, None, None,
        ))
    book.save(path)


def build_sample_download(dest: Path, students: list[dict] | None = None, title: str = TITLE,
                          course: str = "範例課程", term: str = "115 1151") -> Path:
    """在 dest 底下建立和 TronClass 打包下載相同結構的資料夾，回傳該資料夾。"""
    students = _student_files() if students is None else students
    root = dest / f"{TIMESTAMP}_{title}_{len(students)}份"
    root.mkdir(parents=True)
    _write_workbook(root / f"個人作業_{title}_作業資料_{TIMESTAMP}.xlsx", students, title, course, term)
    for student in students:
        files = student.get("files", {})
        suffix = "" if files else "_無附件"
        folder = root / f"{student['account']}_{student['name']}{suffix}"
        folder.mkdir()
        for name, data in files.items():
            (folder / name).write_bytes(data)
    return root
