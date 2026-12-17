"""助教在圖片、PDF 頁面上畫記：筆、螢光筆、文字、✓／✗、箭頭、框，可以旋轉頁面。

畫記存成向量資料（不是改原圖），之後可以再編輯；下載批改檔時才把畫記畫到頁面上、輸出成 PDF。
座標是頁面（旋轉後）寬高的比例（0～1），線寬、字級、符號大小是頁面寬度的比例，
所以作業頁、手機和輸出的 PDF 解析度不同也會對齊。網頁上的畫法在 app/static/js/marker.js，兩邊要一致。
"""

import json
import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.db import Database, now_text
from app.services.content import load_image

MARKABLE_KINDS = frozenset({"image", "pdf"})
MAX_SIDE = 2000          # 畫記和輸出的頁面最長邊（像素）
MAX_PDF_PAGES = 50       # PDF 最多批改幾頁
MAX_SHAPES = 2000
MAX_POINTS = 5000        # 一筆最多幾個點
MAX_JSON_BYTES = 3_000_000
MAX_TEXT_CHARS = 500
ROTATIONS = (0, 90, 180, 270)
HIGHLIGHT_ALPHA = 0.35

_COLOR_CHARS = frozenset("0123456789abcdef")
_POINT_KINDS = frozenset({"pen", "highlight"})
_LINE_KINDS = frozenset({"arrow", "rect"})
_MARK_KINDS = frozenset({"check", "cross"})


class MarkError(ValueError):
    pass


@dataclass
class PageMark:
    file_id: int
    page: int
    rotation: int
    shapes: list[dict]


# ---- 驗證：網頁送來的資料不可信，逐一檢查欄位和範圍 ----

def _num(value, low: float = -0.5, high: float = 1.5) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise MarkError("畫記資料格式不對")
    return round(min(max(float(value), low), high), 5)


def _color(value) -> str:
    if not (isinstance(value, str) and len(value) == 7 and value[0] == "#" and set(value[1:].lower()) <= _COLOR_CHARS):
        raise MarkError("顏色格式不對")
    return value.lower()


def clean_shapes(raw: str) -> list[dict]:
    if len(raw.encode("utf-8")) > MAX_JSON_BYTES:
        raise MarkError("畫記太多，請分幾次儲存或刪掉一些")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise MarkError("畫記資料格式不對") from error
    if not isinstance(data, list) or len(data) > MAX_SHAPES:
        raise MarkError("畫記資料格式不對")
    shapes = []
    for item in data:
        if not isinstance(item, dict):
            raise MarkError("畫記資料格式不對")
        kind = item.get("t")
        shape = {"t": kind, "c": _color(item.get("c"))}
        if kind in _POINT_KINDS:
            points = item.get("p")
            if not isinstance(points, list) or not 1 <= len(points) <= MAX_POINTS:
                raise MarkError("畫記資料格式不對")
            shape["p"] = [[_num(p[0]), _num(p[1])] for p in points if isinstance(p, list) and len(p) == 2]
            shape["w"] = _num(item.get("w"), 0.0005, 0.2)
        elif kind in _LINE_KINDS:
            for key in ("x1", "y1", "x2", "y2"):
                shape[key] = _num(item.get(key))
            shape["w"] = _num(item.get("w"), 0.0005, 0.1)
        elif kind in _MARK_KINDS:
            shape.update(x=_num(item.get("x")), y=_num(item.get("y")), s=_num(item.get("s"), 0.005, 0.5))
        elif kind == "text":
            text = item.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
                raise MarkError(f"文字畫記最多 {MAX_TEXT_CHARS} 字")
            shape.update(x=_num(item.get("x")), y=_num(item.get("y")), s=_num(item.get("s"), 0.005, 0.3),
                         text=text.replace("\r\n", "\n"))
        else:
            raise MarkError("畫記資料格式不對")
        shapes.append(shape)
    return shapes


# ---- 資料庫 ----

def _file_row(conn, submission_id: int, file_id: int):
    row = conn.execute("SELECT id, rel_path, kind FROM submission_files WHERE id = ? AND submission_id = ?",
                       (file_id, submission_id)).fetchone()
    if row is None or row["kind"] not in MARKABLE_KINDS:
        raise MarkError("這個檔案不能畫記")
    return row


def save_marks(db: Database, submission_id: int, file_id: int, page: int, rotation: int, raw_shapes: str,
               page_count: int) -> None:
    if rotation not in ROTATIONS:
        raise MarkError("旋轉角度不對")
    if not 1 <= page <= page_count:
        raise MarkError("頁碼不對")
    shapes = clean_shapes(raw_shapes)
    with db.connect() as conn:
        _file_row(conn, submission_id, file_id)
        if not shapes and rotation == 0:  # 全部清掉就刪除，這一頁回到沒有批改
            conn.execute("DELETE FROM page_marks WHERE file_id = ? AND page = ?", (file_id, page))
            return
        conn.execute(
            "INSERT INTO page_marks (submission_id, file_id, page, rotation, shapes_json, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (file_id, page) DO UPDATE SET rotation = excluded.rotation,"
            " shapes_json = excluded.shapes_json, updated_at = excluded.updated_at",
            (submission_id, file_id, page, rotation, json.dumps(shapes, ensure_ascii=False), now_text()),
        )


def list_marks(db: Database, submission_id: int) -> dict[int, dict[int, PageMark]]:
    """{檔案 id: {頁碼: 畫記}}"""
    with db.connect() as conn:
        rows = conn.execute("SELECT file_id, page, rotation, shapes_json FROM page_marks WHERE submission_id = ?",
                            (submission_id,)).fetchall()
    result: dict[int, dict[int, PageMark]] = {}
    for row in rows:
        result.setdefault(row["file_id"], {})[row["page"]] = PageMark(
            row["file_id"], row["page"], row["rotation"], json.loads(row["shapes_json"]))
    return result


# ---- 頁面圖片 ----

def page_count(path: Path, kind: str) -> int:
    if kind != "pdf":
        return 1
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(path)
    try:
        return min(len(document), MAX_PDF_PAGES)
    finally:
        document.close()


def base_image(path: Path, kind: str, page: int) -> Image.Image:
    """還沒旋轉、還沒畫記的頁面，最長邊不超過 MAX_SIDE。"""
    if kind == "pdf":
        import pypdfium2 as pdfium

        document = pdfium.PdfDocument(path)
        try:
            pdf_page = document[page - 1]
            try:
                width, height = pdf_page.get_size()
                image = pdf_page.render(scale=MAX_SIDE / max(width, height, 1)).to_pil().convert("RGB")
            finally:
                pdf_page.close()
        finally:
            document.close()
    else:
        image = load_image(path)
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    return image


def _font(size: int):
    from app.services.pdf_fonts import find_fonts

    fonts = find_fonts()
    if fonts is not None:
        try:
            return ImageFont.truetype(fonts.cjk.path, size, index=fonts.cjk.index)
        except OSError:
            pass
    return ImageFont.load_default(size)


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _polyline(draw: ImageDraw.ImageDraw, points: list[tuple[float, float]], fill, width: int) -> None:
    if len(points) == 1:
        points = points * 2
    draw.line(points, fill=fill, width=width, joint="curve")
    radius = width / 2
    for x, y in (points[0], points[-1]):  # 圓頭，和網頁上的 lineCap=round 一樣
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=fill)


def render(base: Image.Image, rotation: int, shapes: list[dict]) -> Image.Image:
    """旋轉頁面、畫上畫記。"""
    image = base.rotate(-rotation, expand=True) if rotation else base.copy()
    width, height = image.size

    def xy(x: float, y: float) -> tuple[float, float]:
        return x * width, y * height

    highlight = Image.new("RGBA", image.size, (0, 0, 0, 0))
    high_draw = ImageDraw.Draw(highlight)
    image = image.convert("RGBA")
    draw = ImageDraw.Draw(image)
    for shape in shapes:
        kind, color = shape["t"], _rgb(shape["c"])
        if kind == "highlight":
            # 先畫在透明圖層，同一筆重疊的地方不會越疊越深
            _polyline(high_draw, [xy(*p) for p in shape["p"]], color + (255,), max(1, round(shape["w"] * width)))
            continue
        # 前面的螢光筆先疊上去，後面的畫記才會蓋在螢光筆上面
        if highlight.getbbox():
            image = _blend(image, highlight)
            draw = ImageDraw.Draw(image)
            highlight = Image.new("RGBA", image.size, (0, 0, 0, 0))
            high_draw = ImageDraw.Draw(highlight)
        if kind == "pen":
            _polyline(draw, [xy(*p) for p in shape["p"]], color, max(1, round(shape["w"] * width)))
        elif kind in ("arrow", "rect"):
            line_width = max(1, round(shape["w"] * width))
            (x1, y1), (x2, y2) = xy(shape["x1"], shape["y1"]), xy(shape["x2"], shape["y2"])
            if kind == "rect":
                draw.rectangle((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)), outline=color, width=line_width)
            else:
                _polyline(draw, [(x1, y1), (x2, y2)], color, line_width)
                angle = math.atan2(y2 - y1, x2 - x1)
                head = max(4 * line_width, 0.02 * width)
                for side in (-1, 1):
                    end = (x2 - head * math.cos(angle + side * math.pi / 7), y2 - head * math.sin(angle + side * math.pi / 7))
                    _polyline(draw, [(x2, y2), end], color, line_width)
        elif kind in ("check", "cross"):
            x, y = xy(shape["x"], shape["y"])
            size = shape["s"] * width
            line_width = max(2, round(size * 0.14))
            if kind == "check":
                _polyline(draw, [(x - 0.5 * size, y), (x - 0.15 * size, y + 0.4 * size), (x + 0.6 * size, y - 0.5 * size)],
                          color, line_width)
            else:
                half = 0.45 * size
                _polyline(draw, [(x - half, y - half), (x + half, y + half)], color, line_width)
                _polyline(draw, [(x + half, y - half), (x - half, y + half)], color, line_width)
        elif kind == "text":
            size = max(6, round(shape["s"] * width))
            x, y = xy(shape["x"], shape["y"])
            font = _font(size)
            for number, line in enumerate(shape["text"].split("\n")):
                draw.text((x, y + number * size * 1.25), line, fill=color, font=font)
    if highlight.getbbox():
        image = _blend(image, highlight)
    return image.convert("RGB")


def _blend(image: Image.Image, layer: Image.Image) -> Image.Image:
    alpha = layer.getchannel("A").point(lambda value: round(value * HIGHLIGHT_ALPHA))
    layer.putalpha(alpha)
    return Image.alpha_composite(image, layer)


@dataclass
class MarkedPage:
    rel_path: str
    page: int
    total: int
    image: Image.Image


def marked_pages(rows, marks: dict[int, dict[int, PageMark]], storage_dir: Path) -> list[MarkedPage]:
    """有畫記的檔案：圖片只輸出那一張；PDF 輸出整份（沒畫記的頁也放，學生才看得到完整內容）。"""
    pages = []
    for row in rows:
        file_marks = marks.get(row["id"])
        path = storage_dir / row["rel_path"]
        if not file_marks or row["kind"] not in MARKABLE_KINDS or not path.is_file():
            continue
        total = page_count(path, row["kind"])
        for number in range(1, total + 1):
            mark = file_marks.get(number)
            base = base_image(path, row["kind"], number)
            image = render(base, mark.rotation, mark.shapes) if mark else base
            pages.append(MarkedPage(row["rel_path"], number, total, image))
    return pages
