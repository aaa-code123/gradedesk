"""助教在程式碼、文字檔上的逐行註解，以及批改檔的輸出。

TronClass 的線上批註只支援 PDF、Word、PPT 和圖片，程式碼和文字檔要在這裡批改。輸出兩種（可以都要）：
- PDF：程式碼加行號，註解用助教選的顏色接在那一行後面。TronClass 可以線上預覽。
- 原檔加註解：依語言插入註解行（// 、# 、-- 、<!-- --> 等），註解放在那一行上面、縮排對齊；
  檔案編碼和換行符號維持原樣，學生下載後可以直接執行。JSON、notebook、CSV 沒有註解語法，只能輸出 PDF。
"""

import io
import logging
import re
import sqlite3
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.db import Database, now_text
from app.services.files import TEXT_KINDS, decode_text

MAX_COMMENT_CHARS = 2000
MAX_FILE_BYTES = 2_000_000  # 輸出時最多讀這麼大的檔案（作業頁也只顯示前段）
TAB_SPACES = 4

# 預設顏色：深色，印出來或投影都看得清楚
PRESET_COLORS = {
    "#d32f2f": "紅",
    "#1565c0": "藍",
    "#2e7d32": "綠",
    "#e65100": "橘",
    "#6a1b9a": "紫",
    "#212121": "黑",
}
DEFAULT_COLOR = "#d32f2f"
_HEX = re.compile(r"#[0-9a-fA-F]{6}")

FORMATS = {"pdf": "PDF", "source": "原檔加註解", "both": "兩種都要"}

PREFIX = "【助教】"
_LINE_STYLES = {
    **dict.fromkeys((".js", ".ts", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".go", ".kt", ".swift"), ("// ", "")),
    **dict.fromkeys((".py", ".rb", ".r", ".sh", ".yml", ".yaml", ".ps1"), ("# ", "")),
    ".sql": ("-- ", ""),
    ".m": ("% ", ""),
    ".bat": ("REM ", ""),
    **dict.fromkeys((".html", ".htm", ".xml"), ("<!-- ", " -->")),
    ".css": ("/* ", " */"),
    **dict.fromkeys((".txt", ".md", ".log"), ("", "")),
}
_PHP_TOKEN = re.compile(r"<\?(?:php|=)?|\?>", re.IGNORECASE)


# fontTools 子集化時遇到用不到的表格會印警告（例如 MERG），不影響輸出
logging.getLogger("fontTools.subset").setLevel(logging.ERROR)


class AnnotationError(ValueError):
    pass


@dataclass
class Comment:
    id: int
    file_id: int
    line: int
    color: str
    body: str


def split_lines(text: str) -> list[str]:
    """作業頁和輸出共用，行號才會一致。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) > 1 and lines[-1] == "":
        lines.pop()
    return lines


def normalize_color(value: str | None) -> str:
    value = (value or "").strip()
    if not _HEX.fullmatch(value):
        raise AnnotationError("顏色格式不對")
    return value.lower()


def _file_row(conn: sqlite3.Connection, submission_id: int, file_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, rel_path, kind FROM submission_files WHERE id = ? AND submission_id = ?", (file_id, submission_id)
    ).fetchone()
    if row is None or row["kind"] not in TEXT_KINDS:
        raise AnnotationError("這個檔案不能加逐行註解")
    return row


def _clean_body(body: str | None) -> str:
    body = (body or "").replace("\r\n", "\n").strip()
    if not body:
        raise AnnotationError("請輸入註解內容")
    if len(body) > MAX_COMMENT_CHARS:
        raise AnnotationError(f"註解最多 {MAX_COMMENT_CHARS} 字")
    return body


def add_comment(db: Database, submission_id: int, file_id: int, line: int, color: str, body: str,
                line_count: int) -> int:
    color, body = normalize_color(color), _clean_body(body)
    if not 1 <= line <= max(line_count, 1):
        raise AnnotationError(f"行號要在 1 到 {line_count} 之間")
    now = now_text()
    with db.connect() as conn:
        _file_row(conn, submission_id, file_id)
        cursor = conn.execute(
            "INSERT INTO line_comments (submission_id, file_id, line, color, body, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (submission_id, file_id, line, color, body, now, now),
        )
        return cursor.lastrowid


def update_comment(db: Database, submission_id: int, comment_id: int, color: str, body: str) -> int:
    """回傳註解所在的檔案 id；找不到回傳 0。"""
    color, body = normalize_color(color), _clean_body(body)
    with db.connect() as conn:
        row = conn.execute("SELECT file_id FROM line_comments WHERE id = ? AND submission_id = ?",
                           (comment_id, submission_id)).fetchone()
        if row is None:
            return 0
        conn.execute("UPDATE line_comments SET color = ?, body = ?, updated_at = ? WHERE id = ?",
                     (color, body, now_text(), comment_id))
        return row["file_id"]


def delete_comment(db: Database, submission_id: int, comment_id: int) -> bool:
    with db.connect() as conn:
        return conn.execute("DELETE FROM line_comments WHERE id = ? AND submission_id = ?",
                            (comment_id, submission_id)).rowcount > 0


def list_comments(db: Database, submission_id: int) -> dict[int, dict[int, list[Comment]]]:
    """{檔案 id: {行號: [註解]}}，同一行依新增順序。"""
    result: dict[int, dict[int, list[Comment]]] = {}
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, file_id, line, color, body FROM line_comments WHERE submission_id = ? ORDER BY line, id",
            (submission_id,),
        ).fetchall()
    for row in rows:
        result.setdefault(row["file_id"], {}).setdefault(row["line"], []).append(Comment(**dict(row)))
    return result


def submissions_with_comments(db: Database, assignment_id: int) -> list[int]:
    """有逐行註解或畫記的作業。"""
    with db.connect() as conn:
        return [row[0] for row in conn.execute(
            "SELECT s.id FROM submissions s WHERE s.assignment_id = ? AND (EXISTS (SELECT 1 FROM line_comments c"
            " WHERE c.submission_id = s.id) OR EXISTS (SELECT 1 FROM page_marks m WHERE m.submission_id = s.id))"
            " ORDER BY s.account", (assignment_id,))]


# ---- 原檔加註解 ----

def comment_style(rel_path: str) -> tuple[str, str] | str | None:
    """回傳（開頭, 結尾）；"php" 表示要看那一行在不在 <?php ?> 裡面；None 表示沒有註解語法。"""
    suffix = PurePosixPath(rel_path).suffix.lower()
    if suffix == ".php":
        return "php"
    return _LINE_STYLES.get(suffix)


def supports_source(rel_path: str) -> bool:
    return comment_style(rel_path) is not None


def _php_states(lines: list[str]) -> list[bool]:
    """每一行開頭是不是在 <?php ?> 裡面。不理會字串裡的 ?>，學生作業夠用。"""
    states, inside = [], False
    for line in lines:
        states.append(inside)
        for token in _PHP_TOKEN.findall(line):
            inside = token != "?>"
    return states


def _safe_text(text: str, start: str, end: str) -> str:
    """註解內容不能提早結束註解：把結尾符號換成全形。"""
    if end.strip() == "-->":
        text = text.replace("-->", "--＞")
    if end.strip() == "*/":
        text = text.replace("*/", "*／")
    if start.strip() == "//":
        text = text.replace("?>", "?＞")  # PHP 的 // 註解遇到 ?> 就結束
    return text


def _comment_lines(comments: list[Comment], indent: str, start: str, end: str) -> list[str]:
    output = []
    for comment in comments:
        for number, part in enumerate(comment.body.split("\n")):
            label = PREFIX if number == 0 else "　" * len(PREFIX)
            output.append(f"{indent}{start}{label}{_safe_text(part, start, end)}{end}")
    return output


def annotated_source(data: bytes, rel_path: str, comments: dict[int, list[Comment]]) -> bytes | None:
    """回傳加了註解的檔案內容；沒有註解語法或讀不出原本的編碼時回傳 None。"""
    style = comment_style(rel_path)
    text, encoding = decode_text(data)
    if style is None or encoding not in ("utf-8-sig", "cp950"):
        return None
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = split_lines(text)
    states = _php_states(lines) if style == "php" else None
    output = []
    for number, line in enumerate(lines, start=1):
        if number in comments:
            if style == "php":
                start, end = ("// ", "") if states[number - 1] else ("<!-- ", " -->")
            else:
                start, end = style
            indent = line[: len(line) - len(line.lstrip(" \t"))]
            output.extend(_comment_lines(comments[number], indent, start, end))
        output.append(line)
    # 行號超過檔案長度（理論上不會）就接在最後
    for number in sorted(n for n in comments if n > len(lines)):
        start, end = ("<!-- ", " -->") if style == "php" else style
        output.extend(_comment_lines(comments[number], "", start, end))
    result = newline.join(output) + (newline if text.endswith(("\n", "\r")) else "")
    if encoding == "cp950":
        try:
            return result.encode("cp950")
        except UnicodeEncodeError:
            return None
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    return bom + result.encode("utf-8")


# ---- PDF ----

class FontsMissing(AnnotationError):
    pass


def _hex_rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _printable(text: str) -> str:
    text = text.expandtabs(TAB_SPACES)
    return "".join(ch if ch >= " " or ch == "\n" else " " for ch in text)


@dataclass
class PdfFile:
    rel_path: str
    lines: list[str]
    comments: dict[int, list[Comment]]


def _images_only_pdf(pages) -> bytes:
    """沒有中文字型時，只有畫記頁的 PDF 用 Pillow 直接存（沒有標題文字）。"""
    buffer = io.BytesIO()
    images = [page.image for page in pages]
    images[0].save(buffer, format="PDF", save_all=True, append_images=images[1:], resolution=150)
    return buffer.getvalue()


def annotated_pdf(title: str, student: str, files: list[PdfFile], pages=()) -> bytes:
    """files 是逐行註解的程式碼；pages 是畫記過的圖片、PDF 頁面（app.services.marks.MarkedPage）。"""
    from fpdf import FPDF

    from app.services.pdf_fonts import find_fonts

    fonts = find_fonts()
    if fonts is None and pages and not files:
        return _images_only_pdf(pages)
    if fonts is None:
        raise FontsMissing("找不到中文字型，無法產生 PDF；請改選「原檔加註解」，或設定 PDF_FONT_PATH（見 README）")
    pdf = FPDF(format="A4")
    pdf.set_margins(15, 15, 15)
    pdf.set_auto_page_break(True, margin=15)
    pdf.add_font("cjk", fname=fonts.cjk.path, collection_font_number=fonts.cjk.index)
    if fonts.mono:
        pdf.add_font("mono", fname=fonts.mono.path, collection_font_number=fonts.mono.index)
    code_font = "mono" if fonts.mono else "cjk"
    pdf.set_fallback_fonts(["cjk"])  # 程式碼裡的中文字串、註解
    pdf.set_title(f"{title} {student} 批改")
    pdf.add_page()
    pdf.set_font("cjk", size=14)
    pdf.multi_cell(0, 8, _printable(f"{title}\n{student}　助教批改"), align="L", new_x="LMARGIN", new_y="NEXT")
    number_width, line_height = 11, 4.4
    text_width = pdf.epw - number_width
    for file in files:
        pdf.ln(3)
        pdf.set_font("cjk", size=11)
        pdf.set_text_color(0, 0, 0)
        pdf.multi_cell(0, 7, _printable(f"檔案：{file.rel_path}"), align="L", new_x="LMARGIN", new_y="NEXT",
                       border="B")
        pdf.ln(1)
        for number, line in enumerate(file.lines, start=1):
            pdf.set_font(code_font, size=8.5)
            height = pdf.multi_cell(text_width, line_height, _printable(line) or " ", align="L", dry_run=True,
                                    output="HEIGHT")
            if pdf.get_y() + min(height, 40) > pdf.page_break_trigger:
                pdf.add_page()
            y = pdf.get_y()
            pdf.set_text_color(150, 150, 150)
            pdf.cell(number_width - 2, line_height, str(number), align="R")
            pdf.set_xy(pdf.l_margin + number_width, y)
            pdf.set_text_color(30, 30, 30)
            pdf.multi_cell(text_width, line_height, _printable(line) or " ", align="L", new_x="LMARGIN", new_y="NEXT")
            for comment in file.comments.get(number, []):
                _pdf_comment(pdf, comment, number_width, text_width)
        extra = [c for n in sorted(file.comments) if n > len(file.lines) for c in file.comments[n]]
        for comment in extra:
            _pdf_comment(pdf, comment, number_width, text_width)
    for index, page in enumerate(pages):
        _pdf_image_page(pdf, page, first=index == 0 and not files)
    return bytes(pdf.output())


def _pdf_image_page(pdf, page, first: bool) -> None:
    """畫記過的頁面：橫的圖用橫向頁面，圖片等比例縮到頁面內。"""
    width, height = page.image.size
    if not first:
        pdf.add_page(orientation="L" if width > height else "P")
    pdf.set_font("cjk", size=9)
    pdf.set_text_color(100, 100, 100)
    caption = f"檔案：{page.rel_path}" + (f"（第 {page.page}／{page.total} 頁）" if page.total > 1 else "")
    pdf.multi_cell(0, 5, _printable(caption), align="L", new_x="LMARGIN", new_y="NEXT")
    top = pdf.get_y() + 1
    box_w, box_h = pdf.epw, pdf.h - pdf.b_margin - top
    scale = min(box_w / width, box_h / height)
    buffer = io.BytesIO()
    page.image.save(buffer, format="JPEG", quality=85)
    pdf.image(buffer, x=pdf.l_margin + (box_w - width * scale) / 2, y=top, w=width * scale, h=height * scale)


def _pdf_comment(pdf, comment: Comment, number_width: float, text_width: float) -> None:
    pdf.set_font("cjk", size=9.5)
    text = _printable(f"{PREFIX}{comment.body}")
    inner = text_width - 4
    height = pdf.multi_cell(inner, 5, text, align="L", dry_run=True, output="HEIGHT") + 2
    if pdf.get_y() + height > pdf.page_break_trigger:
        pdf.add_page()
    x, y = pdf.l_margin + number_width, pdf.get_y() + 0.5
    pdf.set_fill_color(*_hex_rgb(comment.color))
    pdf.rect(x, y, 1.2, height - 1, style="F")
    pdf.set_fill_color(247, 247, 247)
    pdf.rect(x + 1.2, y, text_width - 1.2, height - 1, style="F")
    pdf.set_xy(x + 3, y + 0.5)
    pdf.set_text_color(*_hex_rgb(comment.color))
    pdf.multi_cell(inner, 5, text, align="L", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(y + height)


# ---- 下載 ----

def _safe_name(value: str) -> str:
    return "".join("_" if ch in '\\/:*?"<>|' or ord(ch) < 32 else ch for ch in value).strip() or "_"


def student_label(submission) -> str:
    return _safe_name(f"{submission['account']}_{submission['name']}")


def _read(path: Path) -> bytes:
    with open(path, "rb") as file:
        return file.read(MAX_FILE_BYTES)


@dataclass
class Bundle:
    files: list[tuple[str, bytes]]  # （檔名, 內容）
    skipped: list[str]              # 沒有註解語法、只放在 PDF 裡的檔案


def student_bundle(db: Database, assignment, submission, storage_dir: Path, fmt: str) -> Bundle | None:
    """這位學生的批改檔；沒有任何註解和畫記回傳 None。畫記過的圖片、PDF 不管選哪種格式都放在 PDF 裡。"""
    from app.services import marks as page_marks

    if fmt not in FORMATS:
        raise AnnotationError("不支援的格式")
    comments = list_comments(db, submission["id"])
    file_marks = page_marks.list_marks(db, submission["id"])
    if not comments and not file_marks:
        return None
    with db.connect() as conn:
        rows = {row["id"]: row for row in conn.execute(
            "SELECT id, rel_path, kind FROM submission_files WHERE submission_id = ? ORDER BY rel_path",
            (submission["id"],))}
    label = student_label(submission)
    pdf_files, output, skipped = [], [], []
    for file_id, row in rows.items():
        if file_id not in comments:
            continue
        path = storage_dir / row["rel_path"]
        if not path.is_file():
            continue
        data = _read(path)
        if fmt in ("pdf", "both"):
            text, _ = decode_text(data, truncated=len(data) >= MAX_FILE_BYTES)
            pdf_files.append(PdfFile(row["rel_path"], split_lines(text), comments[file_id]))
        if fmt in ("source", "both"):
            annotated = annotated_source(data, row["rel_path"], comments[file_id])
            name = PurePosixPath(row["rel_path"]).name
            if annotated is None:
                skipped.append(name)
            else:
                output.append((f"{label}_批改_{_safe_name(name)}", annotated))
    if fmt == "source" and skipped:
        # 沒有註解語法的檔案至少要有 PDF，不然那些註解就不見了
        fmt_pdf = [PdfFile(row["rel_path"], split_lines(decode_text(_read(storage_dir / row["rel_path"]))[0]),
                           comments[file_id])
                   for file_id, row in rows.items()
                   if file_id in comments and PurePosixPath(row["rel_path"]).name in skipped
                   and (storage_dir / row["rel_path"]).is_file()]
        pdf_files = fmt_pdf
    marked = page_marks.marked_pages(list(rows.values()), file_marks, storage_dir)
    if pdf_files or marked:
        pdf = annotated_pdf(assignment["title"], f"{submission['account']} {submission['name']}", pdf_files, marked)
        output.insert(0, (f"{label}_批改.pdf", pdf))
    return Bundle(output, skipped)


def zip_files(files: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        used = set()
        for name, data in files:
            unique, counter = name, 2
            while unique in used:
                stem, dot, suffix = name.rpartition(".")
                unique = f"{stem}_{counter}.{suffix}" if dot else f"{name}_{counter}"
                counter += 1
            used.add(unique)
            archive.writestr(unique, data)
    return buffer.getvalue()
