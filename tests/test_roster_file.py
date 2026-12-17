"""名單檔匯入：.xlsx／.csv 讀出學號、姓名、班級座號，填進名單框。"""

import io

import openpyxl
import pytest

from app.services.manual import parse_roster
from app.services.roster_file import RosterFileError, read_roster_file


def _xlsx(rows) -> bytes:
    book = openpyxl.Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_xlsx_with_header_in_any_order():
    data = _xlsx([["資料庫系統 點名單"], [], ["序號", "班級座號", "姓名", "學號", "備註"],
                  [1, "I2B14", "王小明", 410000001, ""], [2, None, "陳小華", "410000002", "轉系"], [3, None, None, None, None]])
    text, count = read_roster_file("名單.xlsx", data)
    assert count == 2
    assert text == "410000001\t王小明\tI2B14\n410000002\t陳小華"
    assert parse_roster(text) == [("410000001", "王小明", "I2B14"), ("410000002", "陳小華", "")]


def test_grade_sheet_footer_and_repeated_header_are_skipped():
    """學校的課程成績單：上面有標題、下面有「教師簽章:」頁尾，換頁時還會重複標題列。"""
    data = _xlsx([[None, None, "課程成績單"], ["學號", "班級座號", "姓名"],
                  ["410000001", "I2B14A", "王小明"], ["學號", "班級座號", "姓名"], ["410000002", "I2B15A", "陳小華"],
                  [], ["教師簽章:", "教師簽章:"], ["合計", "2 人"]])
    text, count = read_roster_file("成績單.xlsx", data)
    assert count == 2
    assert [a for a, _, _ in parse_roster(text)] == ["410000001", "410000002"]


def test_xlsx_without_header_uses_first_columns():
    text, count = read_roster_file("a.xlsx", _xlsx([[410000001.0, "王小明", "I2B14"], ["410000002", "陳小華"]]))
    assert count == 2 and text.splitlines()[0] == "410000001\t王小明\tI2B14"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp950"])
def test_csv_encodings(encoding):
    data = "學號,姓名,座號\n410000001,王小明,I2B14\n".encode(encoding)
    assert read_roster_file("名單.CSV", data) == ("410000001\t王小明\tI2B14", 1)


def test_bad_files():
    with pytest.raises(RosterFileError, match="xlsx"):
        read_roster_file("old.xls", b"x")
    with pytest.raises(RosterFileError):
        read_roster_file("a.txt", b"x")
    with pytest.raises(RosterFileError, match="讀不到"):
        read_roster_file("broken.xlsx", b"not a zip")
    with pytest.raises(RosterFileError, match="沒有讀到"):
        read_roster_file("empty.xlsx", _xlsx([["學號", "姓名"]]))


def test_extract_route(client):
    data = _xlsx([["學號", "姓名"], ["410000001", "王小明"], ["學號有空白 x", "陳小華"]])
    response = client.post("/roster/extract", files={"file": ("名單.xlsx", data)})
    body = response.json()
    assert response.status_code == 200 and body["count"] == 2 and "學號格式不對" in body["warning"]
    bad = client.post("/roster/extract", files={"file": ("a.xls", b"x")})
    assert bad.status_code == 400 and "xlsx" in bad.json()["error"]
    # 名單框旁都有匯入按鈕
    assert "data-roster-import" in client.get("/").text
    assert "data-roster-import" in client.get("/assignments/new", params={"mode": "manual"}).text


def test_extract_requires_login(anon):
    response = anon.post("/roster/extract", files={"file": ("a.csv", b"1,2")}, follow_redirects=False)
    assert response.status_code in (302, 303, 401, 403)
