import shutil

import pytest

from app.services import queries
from app.services.importer import delete_assignment, import_download, import_sample, import_zip
from app.services.sample import TITLE
from app.services.tronclass import TronClassFormatError
from app.services.zipsafe import ArchiveError
from tests.conftest import zip_folder


def _messages(db, assignment_id, level=None):
    return [e["message"] for e in queries.list_events(db, assignment_id) if level is None or e["level"] == level]


def _submission(db, assignment_id, account):
    return next(s for s in queries.list_submissions(db, assignment_id) if s["account"] == account)


def test_import_sample(db, uploads_dir):
    assignment_id = import_sample(db, uploads_dir)
    assignment = queries.get_assignment(db, assignment_id)
    assert assignment["title"] == TITLE
    assert assignment["course_name"] == "範例課程"
    assert assignment["source_name"] == "範例資料"
    assert (uploads_dir / assignment["storage_dir"]).is_dir()

    submissions = queries.list_submissions(db, assignment_id)
    assert len(submissions) == 7
    assert sum(1 for s in submissions if s["status"] == "已繳") == 6

    first = _submission(db, assignment_id, "S11000001")
    assert first["file_count"] == 2
    assert set(first["kinds"].split(",")) == {"web", "image"}

    text_only = queries.get_submission(db, assignment_id, _submission(db, assignment_id, "S11000003")["id"])
    assert text_only["content_text"].startswith("老師好")
    assert "<p>" in text_only["content_html"]

    kinds = {row["kind"]: row["total"] for row in queries.kind_counts(db, assignment_id)}
    assert kinds == {"web": 2, "image": 2, "pdf": 1, "code": 1, "text": 1, "word_legacy": 1}


def test_import_logs_problems_per_student(db, uploads_dir):
    assignment_id = import_sample(db, uploads_dir)
    warnings = _messages(db, assignment_id, "warning")
    assert "作業.doc 是舊版格式，系統讀不到（沒有安裝 LibreOffice 無法轉檔）；請學生用 Office 開啟後「另存新檔」成 .docx 再交" in warnings
    assert "狀態是已繳，但沒有附件也沒有文字內容" in warnings
    assert len(warnings) == 2

    empty = _submission(db, assignment_id, "S11000007")
    assert empty["warning_count"] == 1
    infos = _messages(db, assignment_id, "info")
    assert infos[-1] == "匯入完成：共 7 位學生（已繳 6、未繳 1），附件 8 個"


def test_file_paths_are_relative_to_storage(db, uploads_dir):
    assignment_id = import_sample(db, uploads_dir)
    assignment = queries.get_assignment(db, assignment_id)
    first = _submission(db, assignment_id, "S11000001")
    for row in queries.list_files(db, first["id"]):
        path = uploads_dir / assignment["storage_dir"] / row["rel_path"]
        assert path.is_file()
        assert path.stat().st_size == row["size_bytes"]
        assert len(row["sha256"]) == 64


def test_mismatches_between_workbook_and_folders(db, uploads_dir, sample_root):
    storage = uploads_dir / "manual"
    shutil.copytree(sample_root.parent, storage)
    root = storage / sample_root.name
    # 多一位 xlsx 沒有的學生；刪掉一位學生的資料夾；改掉一位學生資料夾的姓名
    (root / "S19999999_多出來的學生").mkdir()
    (root / "S19999999_多出來的學生" / "a.txt").write_text("x", encoding="utf-8")
    shutil.rmtree(root / "S11000004_範例學生丁_無附件")
    (root / "S11000002_範例學生乙").rename(root / "S11000002_改過的名字")
    (root / "其他檔案.txt").write_text("x", encoding="utf-8")

    assignment_id = import_download(db, storage, "manual.zip")
    warnings = _messages(db, assignment_id, "warning")
    assert "有這位學生的資料夾，但作業資料 xlsx 中沒有這位學生" in warnings
    assert "作業資料 xlsx 有這位學生，但找不到對應的資料夾" in warnings
    assert "資料夾的姓名「改過的名字」和 xlsx 的姓名「範例學生乙」不同" in warnings
    assert "略過不屬於任何學生的項目：其他檔案.txt" in warnings
    extra = _submission(db, assignment_id, "S19999999")
    assert extra["status"] == "未知"
    assert extra["name"] == "多出來的學生"


def test_full_width_space_in_xlsx_name_is_not_a_mismatch():
    from app.services.importer import _same_name

    assert _same_name("王明", "王　明")
    assert _same_name("Mary Jane", "Mary  Jane")
    assert not _same_name("王明", "王小明")


def test_import_without_workbook(db, uploads_dir, sample_root):
    storage = uploads_dir / "no-book"
    shutil.copytree(sample_root.parent, storage)
    next((storage / sample_root.name).glob("*.xlsx")).unlink()
    assignment_id = import_download(db, storage, "no-book.zip")
    assert queries.get_assignment(db, assignment_id)["title"] == TITLE  # 從外層資料夾名稱取得
    assert any("找不到作業資料 xlsx" in m for m in _messages(db, assignment_id, "warning"))
    assert {s["status"] for s in queries.list_submissions(db, assignment_id)} == {"未知"}


def test_import_zip_and_delete(db, uploads_dir, sample_zip):
    assignment_id = import_zip(db, sample_zip, uploads_dir, "sample.zip")
    storage = uploads_dir / queries.get_assignment(db, assignment_id)["storage_dir"]
    assert storage.is_dir()

    assert delete_assignment(db, uploads_dir, assignment_id) is True
    assert queries.get_assignment(db, assignment_id) is None
    assert not storage.exists()
    with db.connect() as conn:
        for table in ("submissions", "submission_files", "events"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert delete_assignment(db, uploads_dir, assignment_id) is False


def test_failed_import_leaves_nothing_behind(db, uploads_dir, tmp_path):
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"nope")
    with pytest.raises(ArchiveError):
        import_zip(db, bad, uploads_dir, "bad.zip")

    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "a.txt").write_text("x", encoding="utf-8")
    with pytest.raises(TronClassFormatError):
        import_zip(db, zip_folder(unrelated, tmp_path / "unrelated.zip", base=unrelated), uploads_dir, "u.zip")

    assert list(uploads_dir.iterdir()) == []
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0] == 0


def _zip_bytes(entries: dict) -> bytes:
    import io
    import zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_zip_inside_submission_is_extracted(db, uploads_dir, sample_root):
    storage = uploads_dir / "nested"
    shutil.copytree(sample_root.parent, storage)
    folder = storage / sample_root.name / "S11000002_範例學生乙"
    innermost = _zip_bytes({"deep.txt": "第三層"})
    inner = _zip_bytes({"lib/util.py": "print('hi')", "third.zip": innermost})
    (folder / "作業.zip").write_bytes(_zip_bytes({
        "作業/index.html": "<h1>我的網頁</h1>",
        "作業/me.png": (sample_root / "S11000001_範例學生甲" / "photo.png").read_bytes(),
        "__MACOSX/作業/._index.html": "junk",
        "作業/.DS_Store": "junk",
        "作業/程式.zip": inner,
    }))
    (folder / "壞掉.zip").write_bytes(b"not a zip")
    (folder / "備份.rar").write_bytes(b"Rar!")

    assignment_id = import_download(db, storage, "nested.zip")
    student = _submission(db, assignment_id, "S11000002")
    paths = {f["rel_path"].split("S11000002_範例學生乙/", 1)[1]: f["kind"] for f in queries.list_files(db, student["id"])}
    assert paths["作業_解壓縮/作業/index.html"] == "web"
    assert paths["作業_解壓縮/作業/me.png"] == "image"
    assert paths["作業_解壓縮/作業/程式_解壓縮/lib/util.py"] == "code"  # 第二層也解開
    assert paths["作業_解壓縮/作業/程式_解壓縮/third.zip"] == "archive"  # 第三層不解
    assert "作業.zip" not in paths and not any("MACOSX" in p or "DS_Store" in p for p in paths)
    assert paths["壞掉.zip"] == "archive" and paths["備份.rar"] == "archive"

    messages = _messages(db, assignment_id)
    assert "已解開 作業.zip：3 個檔案" in messages
    assert "已解開 程式.zip：2 個檔案" in messages
    assert any(m.startswith("third.zip 是壓縮檔裡的壓縮檔") for m in messages)
    assert any(m.startswith("壞掉.zip 無法解開：") for m in messages)
    assert "備份.rar 是 RAR 壓縮檔，系統只會自動解開 zip，請學生改交 zip" in messages


def test_extracted_files_are_graded_and_previewed(client, db, uploads_dir, sample_root):
    from app.services.content import build_content
    storage = uploads_dir / "nested2"
    shutil.copytree(sample_root.parent, storage)
    folder = storage / sample_root.name / "S11000002_範例學生乙"
    (folder / "site.zip").write_bytes(_zip_bytes({"index.html": "<a href='b.html'>下一頁</a>", "b.html": "<p>第二頁</p>"}))
    assignment_id = import_download(db, storage, "nested2.zip")
    student = _submission(db, assignment_id, "S11000002")
    files = [(f["rel_path"], f["kind"]) for f in queries.list_files(db, student["id"])]
    content = build_content(None, files, storage, max_images=5, max_chars=10000, image_max_side=800)
    assert "第二頁" in "\n".join(p.text for p in content.parts if p.type == "text")


def test_legacy_office_files_are_converted_when_libreoffice_exists(db, uploads_dir, sample_root, monkeypatch):
    from app.services import legacy_office

    def fake_convert(path, soffice):
        if path.name == "壞.xls":
            raise legacy_office.ConversionError("LibreOffice 無法轉換這個檔案")
        target = legacy_office.converted_path(path)
        target.write_bytes(b"converted")
        return target

    monkeypatch.setattr(legacy_office, "find_soffice", lambda: "soffice")
    monkeypatch.setattr(legacy_office, "convert", fake_convert)
    storage = uploads_dir / "legacy"
    shutil.copytree(sample_root.parent, storage)
    (storage / sample_root.name / "S11000002_範例學生乙" / "壞.xls").write_bytes(b"x")
    assignment_id = import_download(db, storage, "legacy.zip")

    files = {f["rel_path"].rsplit("/", 1)[1]: f["kind"] for s in queries.list_submissions(db, assignment_id)
             for f in queries.list_files(db, s["id"])}
    assert files["作業（轉檔）.docx"] == "word" and "作業.doc" not in files
    assert files["壞.xls"] == "spreadsheet"  # 轉不了保留原檔
    messages = _messages(db, assignment_id)
    assert "已用 LibreOffice 把 作業.doc 轉成 作業（轉檔）.docx" in messages
    assert "壞.xls 轉檔失敗：LibreOffice 無法轉換這個檔案；請學生用 Office 開啟後「另存新檔」成 .xlsx 再交" in messages
