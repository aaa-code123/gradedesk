"""讀取 TronClass「打包下載」的作業：一個作業資料 xlsx，加上每位學生一個資料夾。

格式（2026-12-14 以大同大學 TronClass 的實際下載檔確認）：
- 學生資料夾名稱是「學號_姓名」，沒有附件時多一個「_無附件」後綴；檔案直接放在資料夾內。
- xlsx 有「基本資訊」「Rubrics」「作業批改」三個工作表。基本資訊是兩欄的「項目、值」；
  作業批改的第一列是欄位名稱。
- 「最後一次作業版本內容」是學生在 TronClass 文字編輯器輸入的內容，格式是 HTML。
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl

from app.services.files import is_ignored, is_ignored_name

GRADING_SHEET = "作業批改"
BASIC_SHEET = "基本資訊"
RUBRIC_SHEET = "Rubrics"
NO_RUBRIC = "無Rubric"
NO_ATTACHMENT_SUFFIX = "_無附件"
WORKBOOK_HINT = "作業資料"
# 欄位名稱目前在第 1 列；保留彈性，往下找幾列
HEADER_SEARCH_ROWS = 10
# 打包下載最外層的資料夾名稱，例如「20261214171421_Ex. 0 My web pages_67份」
DOWNLOAD_DIR_PATTERN = re.compile(r"^\d{14}_(?P<title>.+)_\d+份$")

COLUMNS = {
    "account": "帳號",
    "name": "姓名",
    "status": "狀態",
    "late_submitted_at": "補繳時間",
    "content": "最後一次作業版本內容",
    "teacher_score": "最後一次繳交教師評分",
    "final_score": "最終成績",
    "comment": "評語",
}
REQUIRED_COLUMNS = ("account", "name", "status")


class TronClassFormatError(ValueError):
    """檔案不是預期的 TronClass 下載格式。訊息會直接顯示給使用者。"""


@dataclass
class GradingRow:
    row_number: int
    account: str
    name: str
    status: str
    late_submitted_at: str | None = None
    content_html: str | None = None
    teacher_score: float | None = None
    final_score: float | None = None
    comment: str | None = None


@dataclass
class Workbook:
    info: dict[str, str]
    rubric: str | None
    rows: list[GradingRow]

    @property
    def title(self) -> str | None:
        return self.info.get("作業名稱")


@dataclass
class StudentFolder:
    account: str
    name: str
    has_attachment: bool
    path: Path
    files: list[Path] = field(default_factory=list)


@dataclass
class Download:
    root: Path
    workbook_path: Path | None
    workbook: Workbook | None
    folders: list[StudentFolder]
    # 不屬於任何學生的檔案或資料夾名稱
    other_entries: list[str]


def _cell_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


def _cell_number(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _read_info(sheet) -> dict[str, str]:
    info = {}
    for row in sheet.iter_rows(values_only=True):
        if not row:
            continue
        key = _cell_text(row[0])
        value = _cell_text(row[1]) if len(row) > 1 else None
        if key and value:
            info[key] = value
    return info


def _read_rubric(sheet) -> str | None:
    lines = []
    for row in sheet.iter_rows(values_only=True):
        cells = [text for text in (_cell_text(cell) for cell in row) if text]
        if cells:
            lines.append("\t".join(cells))
    text = "\n".join(lines)
    return None if not text or text == NO_RUBRIC else text


def _get(row: tuple, positions: dict[str, int], key: str):
    index = positions.get(key)
    return row[index] if index is not None and index < len(row) else None


def _read_grading(sheet) -> list[GradingRow]:
    rows = sheet.iter_rows(values_only=True)
    header: list[str | None] | None = None
    header_row = 0
    for header_row, row in enumerate(rows, start=1):
        labels = [_cell_text(cell) for cell in row]
        if COLUMNS["account"] in labels:
            header = labels
            break
        if header_row >= HEADER_SEARCH_ROWS:
            break
    if header is None:
        raise TronClassFormatError(f"「{GRADING_SHEET}」工作表找不到「{COLUMNS['account']}」欄位")

    positions = {key: header.index(label) for key, label in COLUMNS.items() if label in header}
    missing = [COLUMNS[key] for key in REQUIRED_COLUMNS if key not in positions]
    if missing:
        raise TronClassFormatError(f"「{GRADING_SHEET}」工作表缺少欄位：{'、'.join(missing)}")

    result = []
    # 接著讀同一個 rows，從欄位名稱的下一列開始
    for number, row in enumerate(rows, start=header_row + 1):
        account = _cell_text(_get(row, positions, "account"))
        if account is None:
            continue
        result.append(
            GradingRow(
                row_number=number,
                account=account,
                name=_cell_text(_get(row, positions, "name")) or "",
                status=_cell_text(_get(row, positions, "status")) or "",
                late_submitted_at=_cell_text(_get(row, positions, "late_submitted_at")),
                content_html=_cell_text(_get(row, positions, "content")),
                teacher_score=_cell_number(_get(row, positions, "teacher_score")),
                final_score=_cell_number(_get(row, positions, "final_score")),
                comment=_cell_text(_get(row, positions, "comment")),
            )
        )
    return result


def parse_workbook(path: Path) -> Workbook:
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as error:  # openpyxl 遇到壞檔會丟出各種不同的例外
        raise TronClassFormatError(f"無法讀取作業資料檔 {path.name}") from error
    try:
        if GRADING_SHEET not in book.sheetnames:
            raise TronClassFormatError(f"作業資料檔 {path.name} 缺少「{GRADING_SHEET}」工作表")
        info = _read_info(book[BASIC_SHEET]) if BASIC_SHEET in book.sheetnames else {}
        rubric = _read_rubric(book[RUBRIC_SHEET]) if RUBRIC_SHEET in book.sheetnames else None
        rows = _read_grading(book[GRADING_SHEET])
    finally:
        book.close()
    return Workbook(info=info, rubric=rubric, rows=rows)


def parse_folder_name(name: str) -> tuple[str, str, bool] | None:
    """「學號_姓名」或「學號_姓名_無附件」→（學號, 姓名, 有沒有附件）；不符合格式回傳 None。"""
    has_attachment = not name.endswith(NO_ATTACHMENT_SUFFIX)
    base = name if has_attachment else name[: -len(NO_ATTACHMENT_SUFFIX)]
    account, separator, student = base.partition("_")
    if not separator or not account.strip() or not student.strip():
        return None
    return account.strip(), student.strip(), has_attachment


def title_from_download_dir(name: str) -> str | None:
    match = DOWNLOAD_DIR_PATTERN.match(name)
    return match.group("title") if match else None


def _workbooks_in(path: Path) -> list[Path]:
    return sorted(
        child for child in path.iterdir()
        if child.is_file() and child.suffix.lower() == ".xlsx" and not is_ignored_name(child.name)
    )


def locate_root(path: Path) -> Path:
    """zip 解開後外面可能多包幾層資料夾（例如「…_67份/」）；往下找到放作業資料 xlsx 的那一層。"""
    current = path
    for _ in range(3):
        if _workbooks_in(current):
            return current
        children = [child for child in current.iterdir() if not is_ignored_name(child.name)]
        if len(children) != 1 or not children[0].is_dir():
            return current
        only = children[0]
        # 只有一個子資料夾時，確定它是打包下載的外層，才往下走；否則它可能就是唯一一位學生的資料夾
        if not (_workbooks_in(only) or DOWNLOAD_DIR_PATTERN.match(only.name)):
            return current
        current = only
    return current


def scan_download(path: Path) -> Download:
    root = locate_root(path)
    workbooks = _workbooks_in(root)
    preferred = [book for book in workbooks if WORKBOOK_HINT in book.name] or workbooks
    workbook_path = preferred[0] if preferred else None
    workbook = parse_workbook(workbook_path) if workbook_path else None

    folders: list[StudentFolder] = []
    others: list[str] = []
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        if child == workbook_path or is_ignored_name(child.name):
            continue
        parsed = parse_folder_name(child.name) if child.is_dir() else None
        if parsed is None:
            others.append(child.name)
            continue
        account, name, has_attachment = parsed
        files = sorted(
            item for item in child.rglob("*")
            if item.is_file() and not is_ignored(item.relative_to(child))
        )
        folders.append(StudentFolder(account, name, has_attachment, child, files))

    if workbook is None and not folders:
        raise TronClassFormatError(
            "找不到作業資料 xlsx，也找不到「學號_姓名」格式的學生資料夾。請確認上傳的是 TronClass 打包下載的檔案。"
        )
    return Download(root=root, workbook_path=workbook_path, workbook=workbook, folders=folders, other_entries=others)
