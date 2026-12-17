"""從 Excel（.xlsx）或 CSV 讀學生名單，轉成名單框的文字（每行「學號\t姓名\t班級座號」）。

只負責讀檔和找欄位；格式檢查交給 manual.parse_roster，讓助教先看過名單框再儲存。
"""

import csv
import io
from pathlib import PurePath

import openpyxl

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 3000
HEADER_SCAN_ROWS = 10

# 標題列的欄名（比對時去掉空白、轉小寫）；座號要先比，「班級座號」不能被當成學號
_SEAT_NAMES = ("班級座號", "座號", "seat", "座位")
_ACCOUNT_NAMES = ("學號", "帳號", "studentid", "student_id", "account", "id")
_NAME_NAMES = ("姓名", "中文姓名", "名字", "name", "studentname")


class RosterFileError(ValueError):
    pass


# 成績單、點名單常見的非學生列：頁尾「教師簽章:」、合計列、換頁重複的標題列
_SUMMARY_WORDS = ("合計", "總計", "小計", "人數", "總人數", "備註", "說明")


def _is_footer(account: str) -> bool:
    """沒有數字、而且像頁尾或標題的列略過；其他格式不對的學號留著，讓助教看到警告後自己修正。"""
    if any(ch.isdigit() for ch in account):
        return False
    key = account.replace(" ", "").replace("　", "")
    return (key.endswith((":", "：")) or key.startswith(_SUMMARY_WORDS) or _column_kind(key) is not None)


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _rows_from_xlsx(data: bytes) -> list[list[str]]:
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as error:  # openpyxl 遇到壞檔會丟出各種不同的例外
        raise RosterFileError("讀不到這個 Excel 檔，請確認是 .xlsx 格式（舊版 .xls 請先另存成 .xlsx）。") from error
    try:
        sheet = book.worksheets[0]
        rows = []
        for row in sheet.iter_rows(values_only=True):
            rows.append([_text(value) for value in row])
            if len(rows) > MAX_ROWS:
                break
        return rows
    finally:
        book.close()


def _rows_from_csv(data: bytes) -> list[list[str]]:
    # Excel 存的 CSV 在台灣常是 Big5（cp950），新版是 UTF-8 帶 BOM
    for encoding in ("utf-8-sig", "cp950"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise RosterFileError("看不懂這個 CSV 的文字編碼，請在 Excel 另存成「CSV UTF-8」或 .xlsx。")
    rows = []
    for row in csv.reader(io.StringIO(text)):
        rows.append([cell.strip() for cell in row])
        if len(rows) > MAX_ROWS:
            break
    return rows


def _column_kind(cell: str) -> str | None:
    key = cell.replace(" ", "").replace("　", "").lower()
    if not key:
        return None
    if any(name in key for name in _SEAT_NAMES):
        return "seat"
    if any(key == name or (len(name) > 2 and name in key) for name in _ACCOUNT_NAMES):
        return "account"
    if any(key == name or (len(name) > 2 and name in key) for name in _NAME_NAMES):
        return "name"
    return None


def _find_header(rows: list[list[str]]) -> tuple[int, dict[str, int]] | None:
    """前幾列裡找有「學號」和「姓名」的標題列，回傳（列號, {欄位: 第幾欄}）。"""
    for index, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        columns: dict[str, int] = {}
        for position, cell in enumerate(row):
            kind = _column_kind(cell)
            if kind and kind not in columns:
                columns[kind] = position
        if "account" in columns and "name" in columns:
            return index, columns
    return None


def read_roster_file(filename: str, data: bytes) -> tuple[str, int]:
    """回傳（名單文字, 讀到幾位）。找不到標題列時，把第 1、2、3 欄當成學號、姓名、班級座號。"""
    if len(data) > MAX_FILE_BYTES:
        raise RosterFileError("名單檔太大（上限 5 MB）。")
    suffix = PurePath(filename or "").suffix.lower()
    if suffix == ".xlsx":
        rows = _rows_from_xlsx(data)
    elif suffix == ".csv":
        rows = _rows_from_csv(data)
    elif suffix == ".xls":
        raise RosterFileError("舊版 .xls 請先在 Excel 另存成 .xlsx 再上傳。")
    else:
        raise RosterFileError("名單檔請用 .xlsx 或 .csv。")

    header = _find_header(rows)
    if header:
        start, columns = header[0] + 1, header[1]
    else:
        start, columns = 0, {"account": 0, "name": 1, "seat": 2}

    def cell(row: list[str], kind: str) -> str:
        position = columns.get(kind)
        return row[position] if position is not None and position < len(row) else ""

    lines = []
    for row in rows[start:]:
        account = cell(row, "account")
        if not account or _is_footer(account):
            continue  # 空白列、頁尾（「教師簽章:」「合計」）、重複的標題列都略過
        parts = [account, cell(row, "name") or account]
        seat = cell(row, "seat")
        if seat:
            parts.append(seat)
        lines.append("\t".join(part.replace("\t", " ") for part in parts))
    if not lines:
        raise RosterFileError("檔案裡沒有讀到學生。第一個工作表要有「學號」「姓名」欄，或第 1、2 欄是學號和姓名。")
    return "\n".join(lines), len(lines)
