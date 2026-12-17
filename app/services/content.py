"""把一位學生的作業整理成 AI 讀得懂的內容：文字依序排好，圖片縮小後附上。

無法讀取或超過上限的部分會記在 notes，同時告訴 AI 和助教。
"""

import base64
import hashlib
import io
import json
import math
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from PIL import Image, ImageOps, UnidentifiedImageError

from app.services.files import KIND_LABELS, TEXT_KINDS, read_text
from app.services.links import submission_links

# PDF 擷取到的文字少於這個字數，視為掃描檔或截圖 PDF，改成把頁面轉成圖片
MIN_PDF_TEXT_CHARS = 20
MAX_PDF_IMAGE_PAGES = 10


@dataclass
class Part:
    type: str  # "text" 或 "image"
    text: str = ""
    data: bytes = b""
    mime: str = ""


@dataclass
class SubmissionContent:
    parts: list[Part] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        for part in self.parts:
            digest.update(part.type.encode())
            digest.update(part.text.encode("utf-8"))
            digest.update(part.data)
        for note in self.notes:
            digest.update(note.encode("utf-8"))
        return digest.hexdigest()

    @property
    def image_count(self) -> int:
        return sum(1 for part in self.parts if part.type == "image")


def _pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(path)
    pages = []
    for number, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"（第 {number} 頁）\n{text}")
    return "\n\n".join(pages)


def _docx_text(path: Path) -> str:
    import docx

    document = docx.Document(path)
    lines = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    for table in document.tables:
        for row in table.rows:
            lines.append("\t".join(cell.text.strip() for cell in row.cells))
    return "\n".join(lines)


def _xlsx_cell(formula, value) -> str:
    """有公式的儲存格寫成「公式（=計算結果）」：作業常要求用公式，只看數字分不出是不是手打的。"""
    if isinstance(formula, str) and formula.startswith("="):
        return formula if value is None else f"{formula}（={value}）"
    return "" if value is None else str(value)


def _xlsx_text(path: Path) -> str:
    import openpyxl

    # 讀兩次：一次拿公式，一次拿 Excel 存檔時算好的值（程式產生的檔案可能沒有算好的值）
    formulas = openpyxl.load_workbook(path, read_only=True, data_only=False)
    values = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        lines = []
        for formula_sheet, value_sheet in zip(formulas.worksheets, values.worksheets):
            lines.append(f"（工作表：{formula_sheet.title}）")
            for formula_row, value_row in zip(formula_sheet.iter_rows(values_only=True),
                                              value_sheet.iter_rows(values_only=True)):
                cells = [_xlsx_cell(f, v) for f, v in zip(formula_row, value_row)]
                if any(cells):
                    lines.append("\t".join(cells).rstrip())
        return "\n".join(lines)
    finally:
        formulas.close()
        values.close()


# notebook 輸出的圖表最多取幾張
MAX_NOTEBOOK_IMAGES = 3


def notebook_text(data: bytes) -> tuple[str, list[Image.Image], int]:
    """把 Jupyter notebook 整理成依儲存格的文字；輸出的圖表另外回傳。回傳（文字, 圖片, 沒取用的圖片數）。"""
    notebook = json.loads(data.decode("utf-8-sig"))
    lines, images, skipped = [], [], 0

    def joined(value) -> str:
        return "".join(value) if isinstance(value, list) else str(value or "")

    for number, cell in enumerate(notebook.get("cells", []), start=1):
        kind = cell.get("cell_type")
        lines.append(f"（第 {number} 格：{'程式碼' if kind == 'code' else 'Markdown' if kind == 'markdown' else kind}）")
        lines.append(joined(cell.get("source")).rstrip())
        for output in cell.get("outputs", []) if kind == "code" else []:
            text = joined(output.get("text")) or joined((output.get("data") or {}).get("text/plain"))
            if output.get("output_type") == "error":
                text = f"{output.get('ename')}: {output.get('evalue')}"
            png_data = (output.get("data") or {}).get("image/png")
            if png_data:
                if len(images) < MAX_NOTEBOOK_IMAGES:
                    images.append(Image.open(io.BytesIO(base64.b64decode(joined(png_data)))))
                else:
                    skipped += 1
                text = text or "（圖表）"
            if text.strip():
                lines.append("（輸出）\n" + text.rstrip())
    return "\n".join(lines), images, skipped


def _pptx_text(path: Path) -> str:
    from pptx import Presentation

    lines = []
    for number, slide in enumerate(Presentation(path).slides, start=1):
        lines.append(f"（第 {number} 張投影片）")
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                lines.append(shape.text_frame.text.strip())
    return "\n".join(lines)


_EXTRACTORS = {"pdf": _pdf_text, "word": _docx_text, "spreadsheet": _xlsx_text, "slides": _pptx_text}
# 舊版格式只能用副檔名判斷，函式庫讀不了
_UNREADABLE_SUFFIXES = {".xls", ".ods", ".ppt"}


# 圖片超過服務的張數上限時，把多張拼成一張；一張最多拼幾張（再多就太小看不清楚）
MAX_TILES_PER_IMAGE = 9
_TILE_GAP = 8


def load_image(path: Path) -> Image.Image:
    """開啟圖片，依手機照片的方向資訊轉正，透明背景補成白色，轉成 RGB。"""
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened)
        image.load()
    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", image.size, "white")
        background.paste(rgba, mask=rgba.split()[-1])
        return background
    return image.convert("RGB")


# 有些服務拒收太小的圖片（Groq 要求每邊至少 32 像素）
MIN_IMAGE_SIDE = 32


def _encode_jpeg(image: Image.Image, max_side: int) -> bytes:
    image = image.copy()
    image.thumbnail((max_side, max_side))
    if min(image.size) < MIN_IMAGE_SIDE:
        # 補白邊而不是放大：細長的圖放大後會超過最長邊限制
        canvas = Image.new("RGB", (max(image.width, MIN_IMAGE_SIDE), max(image.height, MIN_IMAGE_SIDE)), "white")
        canvas.paste(image, ((canvas.width - image.width) // 2, (canvas.height - image.height) // 2))
        image = canvas
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=85)
    return output.getvalue()


def prepare_image(path: Path, max_side: int) -> tuple[bytes, str]:
    """縮小到最長邊 max_side，存成 JPEG。"""
    return _encode_jpeg(load_image(path), max_side), "image/jpeg"


def render_pdf_pages(path: Path, max_pages: int, max_side: int) -> tuple[list[Image.Image], int]:
    """把 PDF 前 max_pages 頁轉成圖片，最長邊約 max_side。回傳（圖片, 總頁數）。"""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(path)
    try:
        total = len(document)
        pages = []
        for index in range(min(total, max_pages)):
            page = document[index]
            try:
                width, height = page.get_size()
                scale = max_side / max(width, height, 1)
                pages.append(page.render(scale=scale).to_pil().convert("RGB"))
            finally:
                page.close()
        return pages, total
    finally:
        document.close()


def combine_images(images: list[Image.Image], max_side: int) -> bytes:
    """把多張圖片排成方格（由左到右、由上到下）拼成一張 JPEG。"""
    columns = math.ceil(math.sqrt(len(images)))
    rows = math.ceil(len(images) / columns)
    cell_w = (max_side - _TILE_GAP * (columns - 1)) // columns
    cell_h = (max_side - _TILE_GAP * (rows - 1)) // rows
    sheet = Image.new("RGB", (cell_w * columns + _TILE_GAP * (columns - 1), cell_h * rows + _TILE_GAP * (rows - 1)), "#cccccc")
    for position, image in enumerate(images):
        tile = image.copy()
        tile.thumbnail((cell_w, cell_h))
        cell = Image.new("RGB", (cell_w, cell_h), "white")
        cell.paste(tile, ((cell_w - tile.width) // 2, (cell_h - tile.height) // 2))
        row, column = divmod(position, columns)
        sheet.paste(cell, (column * (cell_w + _TILE_GAP), row * (cell_h + _TILE_GAP)))
    return _encode_jpeg(sheet, max_side)


def _split_evenly(items: list, groups: int) -> list[list]:
    """分成 groups 組，每組數量相差最多 1，保持原本順序。"""
    size, extra = divmod(len(items), groups)
    result, start = [], 0
    for index in range(groups):
        end = start + size + (1 if index < extra else 0)
        result.append(items[start:end])
        start = end
    return [group for group in result if group]


class _Builder:
    def __init__(self, max_images: int, max_chars: int, image_max_side: int, label: str = "附件"):
        self.content = SubmissionContent()
        self.label = label
        self.max_images = max_images
        self.chars_left = max_chars
        self.image_max_side = image_max_side
        # （檔名, 圖片）；所有檔案讀完再決定要不要拼圖
        self.images: list[tuple[str, Image.Image]] = []

    def add_text(self, label: str, text: str) -> None:
        if self.chars_left <= 0:
            self.content.notes.append(f"{label}：作業內容已超過長度上限，未提供給 AI")
            return
        if len(text) > self.chars_left:
            text = text[: self.chars_left]
            self.content.notes.append(f"{label}：內容太長，只提供前 {self.chars_left} 字")
        self.chars_left -= len(text)
        self.content.parts.append(Part("text", text=f"【{label}】\n{text}"))

    def add_image(self, name: str, label: str, path: Path) -> None:
        try:
            self.images.append((name, load_image(path)))
        except (UnidentifiedImageError, OSError, ValueError) as error:
            self.content.notes.append(f"{label}：圖片無法開啟（{type(error).__name__}）")

    def finish_images(self) -> None:
        """圖片不超過上限就一張一張附上；超過時平均分組，每組拼成一張，讓 AI 每張圖都看得到。"""
        images = self.images
        capacity = self.max_images * MAX_TILES_PER_IMAGE
        if len(images) > capacity:
            self.content.notes.append(
                f"圖片共 {len(images)} 張，超過可以提供的 {capacity} 張，最後 {len(images) - capacity} 張未提供給 AI"
            )
            images = images[:capacity]
        groups = [[image] for image in images] if len(images) <= self.max_images else _split_evenly(images, self.max_images)
        for group in groups:
            names = "、".join(name for name, _ in group)
            if len(group) == 1:
                text = f"【{self.label}：{names}（圖片）】（圖片如下）"
                data = _encode_jpeg(group[0][1], self.image_max_side)
            else:
                text = f"【{self.label}：{names}（{len(group)} 張圖片拼成一張，由左到右、由上到下）】（圖片如下）"
                data = combine_images([image for _, image in group], self.image_max_side)
            self.content.parts.append(Part("text", text=text))
            self.content.parts.append(Part("image", data=data, mime="image/jpeg"))


def build_content(
    content_text: str | None,
    files: list[tuple[str, str]],
    storage_dir: Path,
    *,
    max_images: int,
    max_chars: int,
    image_max_side: int,
    label: str = "附件",
) -> SubmissionContent:
    """files 是（相對路徑, 類型）的清單，路徑相對於 storage_dir。label 是每個檔案前面的標示，例如「附件」「老師附件」。"""
    builder = _Builder(max_images, max_chars, image_max_side, label)
    if content_text:
        builder.add_text("TronClass 文字內容", content_text)

    for rel_path, kind in sorted(files):
        name = PurePosixPath(rel_path).name
        label = f"{builder.label}：{name}（{KIND_LABELS.get(kind, kind)}）"
        path = storage_dir / rel_path
        if not path.is_file():
            builder.content.notes.append(f"{label}：檔案不見了")
            continue
        if kind in TEXT_KINDS:
            if builder.chars_left <= 0:
                builder.add_text(label, "")  # 只會記下「超過長度上限」
                continue
            if path.suffix.lower() == ".ipynb":
                try:
                    text, charts, skipped = notebook_text(path.read_bytes())
                except Exception:  # 不是正常的 notebook：當一般文字檔讀
                    pass
                else:
                    for index, chart in enumerate(charts, start=1):
                        builder.images.append((f"{name} 的輸出圖表 {index}", chart.convert("RGB")))
                    if skipped:
                        builder.content.notes.append(f"{label}：還有 {skipped} 張輸出圖表沒有提供")
                    truncated = len(text) > builder.chars_left
                    text = text[:builder.chars_left]
                    builder.add_text(label, text)
                    if truncated:
                        builder.content.notes.append(f"{label}：檔案太長，只提供前 {len(text)} 字")
                    continue
            text, _, truncated = read_text(path, builder.chars_left)
            builder.add_text(label, text)
            if truncated:
                builder.content.notes.append(f"{label}：檔案太長，只提供前 {len(text)} 字")
        elif kind == "image":
            builder.add_image(name, label, path)
        elif kind == "video":
            builder.content.notes.append(f"{label}：影片無法提供給 AI，請助教在作業頁觀看")
        elif kind == "link":
            pass  # 網址在下面統一列出
        elif kind in _EXTRACTORS and path.suffix.lower() not in _UNREADABLE_SUFFIXES:
            try:
                text = _EXTRACTORS[kind](path)
            except Exception as error:  # 各種文件函式庫遇到壞檔時的例外類型都不同
                builder.content.notes.append(f"{label}：無法讀取（{type(error).__name__}）")
                continue
            if kind == "pdf" and len(text.strip()) < MIN_PDF_TEXT_CHARS:
                # 截圖或掃描存成的 PDF：每頁轉成圖片
                try:
                    pages, total = render_pdf_pages(path, MAX_PDF_IMAGE_PAGES, image_max_side)
                except Exception as error:  # pdfium 遇到壞檔的例外類型不固定
                    builder.content.notes.append(f"{label}：PDF 沒有文字，也無法轉成圖片（{type(error).__name__}）")
                    continue
                for number, page in enumerate(pages, start=1):
                    builder.images.append((f"{name} 第 {number} 頁", page))
                if total > len(pages):
                    builder.content.notes.append(f"{label}：共 {total} 頁，只把前 {len(pages)} 頁轉成圖片")
                continue
            builder.add_text(label, text)
        else:
            builder.content.notes.append(f"{label}：這種檔案系統無法讀取，未提供給 AI")

    urls = submission_links(content_text, files, storage_dir)
    if urls:
        builder.content.notes.append(
            f"{builder.label}或文字內容裡有 {len(urls)} 個網址，系統沒有開啟，AI 看不到網址裡的內容：" + "、".join(urls)
        )

    builder.finish_images()
    return builder.content
