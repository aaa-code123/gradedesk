import openpyxl
import pytest

from app.services.sample import GRADING_HEADERS, TITLE
from app.services.tronclass import (
    TronClassFormatError,
    locate_root,
    parse_folder_name,
    parse_workbook,
    scan_download,
    title_from_download_dir,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("S11000001_範例學生甲", ("S11000001", "範例學生甲", True)),
        ("S11000004_範例學生丁_無附件", ("S11000004", "範例學生丁", False)),
        ("S11000009_Mary_Jane", ("S11000009", "Mary_Jane", True)),
        ("沒有底線", None),
        ("_沒有學號", None),
        ("S1_", None),
    ],
)
def test_parse_folder_name(name, expected):
    assert parse_folder_name(name) == expected


def test_title_from_download_dir():
    assert title_from_download_dir("20261214171421_Ex. 0 My web pages_67份") == "Ex. 0 My web pages"
    assert title_from_download_dir("隨便的資料夾") is None


def test_parse_sample_workbook(sample_root):
    workbook = parse_workbook(next(sample_root.glob("*.xlsx")))
    assert workbook.title == TITLE
    assert workbook.info["課程名稱"] == "範例課程"
    assert workbook.info["學分"] == "3"
    assert workbook.rubric is None
    assert [row.account for row in workbook.rows][:2] == ["S11000001", "S11000002"]
    third = workbook.rows[2]
    assert third.status == "已繳"
    assert third.content_html.startswith("<p>")
    assert third.final_score == 0.0
    assert third.row_number == 4


def _write_book(path, grading_rows, sheet_name="作業批改", rubric=None):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = sheet_name
    for row in grading_rows:
        sheet.append(row)
    if rubric is not None:
        rubric_sheet = book.create_sheet("Rubrics")
        for line in rubric:
            rubric_sheet.append(line)
    book.save(path)
    return path


def test_header_row_can_be_lower_and_columns_reordered(tmp_path):
    path = _write_book(
        tmp_path / "a.xlsx",
        [
            ("說明文字",),
            (),
            ("姓名", "狀態", "帳號", "最終成績"),
            ("甲", "已繳", 12345, "85"),
            (None, None, None, None),
            ("乙", "未繳", "B2", None),
        ],
        rubric=[("項目", "配分"), ("正確性", 60)],
    )
    workbook = parse_workbook(path)
    assert [(r.account, r.name, r.status, r.final_score) for r in workbook.rows] == [
        ("12345", "甲", "已繳", 85.0),
        ("B2", "乙", "未繳", None),
    ]
    assert workbook.rows[0].row_number == 4
    assert workbook.rubric == "項目\t配分\n正確性\t60"


def test_missing_grading_sheet(tmp_path):
    path = _write_book(tmp_path / "a.xlsx", [GRADING_HEADERS], sheet_name="別的表")
    with pytest.raises(TronClassFormatError, match="缺少「作業批改」"):
        parse_workbook(path)


def test_missing_required_column(tmp_path):
    path = _write_book(tmp_path / "a.xlsx", [("帳號", "姓名")])
    with pytest.raises(TronClassFormatError, match="狀態"):
        parse_workbook(path)


def test_no_header_row(tmp_path):
    path = _write_book(tmp_path / "a.xlsx", [("x",)] * 12)
    with pytest.raises(TronClassFormatError, match="找不到「帳號」"):
        parse_workbook(path)


def test_broken_xlsx(tmp_path):
    path = tmp_path / "broken.xlsx"
    path.write_bytes(b"not really xlsx")
    with pytest.raises(TronClassFormatError, match="無法讀取"):
        parse_workbook(path)


def test_scan_sample_download(sample_root):
    download = scan_download(sample_root)
    assert download.root == sample_root
    assert download.workbook is not None
    assert download.other_entries == []
    folders = {folder.account: folder for folder in download.folders}
    assert len(folders) == 7
    assert folders["S11000004"].has_attachment is False
    assert folders["S11000004"].files == []
    assert sorted(path.name for path in folders["S11000001"].files) == ["index.html", "photo.png"]


def test_locate_root_descends_into_download_folder(tmp_path, sample_root):
    # sample_root（「…_7份」）在 tmp_path/download/ 底下
    assert locate_root(tmp_path / "download") == sample_root
    assert locate_root(sample_root) == sample_root


def test_locate_root_does_not_enter_single_student_folder(tmp_path):
    (tmp_path / "S1_甲").mkdir()
    (tmp_path / "S1_甲" / "a.txt").write_text("x", encoding="utf-8")
    assert locate_root(tmp_path) == tmp_path


def test_scan_ignores_system_files_and_reports_others(tmp_path):
    student = tmp_path / "S1_甲"
    student.mkdir()
    (student / "a.sql").write_text("SELECT 1;", encoding="utf-8")
    (student / "Thumbs.db").write_bytes(b"x")
    (tmp_path / "readme.txt").write_text("x", encoding="utf-8")
    (tmp_path / "__MACOSX").mkdir()
    download = scan_download(tmp_path)
    assert download.workbook is None
    assert [path.name for path in download.folders[0].files] == ["a.sql"]
    assert download.other_entries == ["readme.txt"]


def test_scan_rejects_unrelated_folder(tmp_path):
    (tmp_path / "random.txt").write_text("x", encoding="utf-8")
    with pytest.raises(TronClassFormatError, match="打包下載"):
        scan_download(tmp_path)
