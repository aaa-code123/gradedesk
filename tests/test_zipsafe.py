import zipfile

import pytest

from app.services.zipsafe import ArchiveError, decode_name, safe_extract, safe_parts

LIMITS = {"max_entries": 100, "max_total_bytes": 10_000, "max_entry_bytes": 5_000}


def _zip(path, entries: dict[str, bytes]):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def _big5_zip(path, name: str, data: bytes):
    """模擬 Windows 舊壓縮程式：檔名用 Big5 存、沒有標示 UTF-8。

    zipfile 寫入非 ASCII 檔名時一定用 UTF-8，所以先用等長的 ASCII 檔名寫入，再把檔名的位元組換掉。
    """
    encoded = name.encode("cp950")
    placeholder = b"Q" * len(encoded)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr(placeholder.decode("ascii"), data)
    raw = path.read_bytes()
    # 檔名在本地檔頭和中央目錄各出現一次
    assert raw.count(placeholder) == 2
    path.write_bytes(raw.replace(placeholder, encoded))
    return path


def test_extracts_files_and_keeps_folders(tmp_path):
    zip_path = _zip(tmp_path / "a.zip", {"top/S1_甲/index.html": b"<p>hi</p>", "top/S1_甲/sub/a.txt": b"x"})
    dest = tmp_path / "out"
    dest.mkdir()
    extracted = safe_extract(zip_path, dest, **LIMITS)
    assert (dest / "top" / "S1_甲" / "index.html").read_bytes() == b"<p>hi</p>"
    assert len(extracted) == 2


def test_big5_file_names_are_restored(tmp_path):
    zip_path = _big5_zip(tmp_path / "a.zip", "S1_範例學生/說明.txt", b"x")
    with zipfile.ZipFile(zip_path) as archive:
        assert decode_name(archive.infolist()[0]) == "S1_範例學生/說明.txt"
    dest = tmp_path / "out"
    dest.mkdir()
    safe_extract(zip_path, dest, **LIMITS)
    assert (dest / "S1_範例學生" / "說明.txt").exists()


def test_utf8_file_names_are_kept(tmp_path):
    zip_path = _zip(tmp_path / "a.zip", {"資料夾/檔案.txt": b"x"})
    with zipfile.ZipFile(zip_path) as archive:
        assert decode_name(archive.infolist()[0]) == "資料夾/檔案.txt"


@pytest.mark.parametrize("name", ["../evil.txt", "a/../../evil.txt", "/etc/passwd", "C:/Windows/evil.txt", "..\\evil.txt"])
def test_rejects_unsafe_paths(name):
    with pytest.raises(ArchiveError):
        safe_parts(name)


def test_cleans_characters_windows_does_not_allow():
    assert safe_parts("ab:c/d?.txt") == ("ab_c", "d_.txt")
    assert safe_parts("CON/aux.txt") == ("_CON", "_aux.txt")
    assert safe_parts("./a/./b.txt") == ("a", "b.txt")


def test_rejects_path_traversal_entry(tmp_path):
    zip_path = _zip(tmp_path / "a.zip", {"../evil.txt": b"x"})
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(ArchiveError):
        safe_extract(zip_path, dest, **LIMITS)
    assert not (tmp_path / "evil.txt").exists()


def test_rejects_too_many_entries(tmp_path):
    zip_path = _zip(tmp_path / "a.zip", {f"{i}.txt": b"x" for i in range(5)})
    with pytest.raises(ArchiveError, match="太多"):
        safe_extract(zip_path, tmp_path, **{**LIMITS, "max_entries": 4})


def test_rejects_entry_larger_than_limit(tmp_path):
    zip_path = _zip(tmp_path / "a.zip", {"big.txt": b"0" * 6_000})
    with pytest.raises(ArchiveError, match="太大"):
        safe_extract(zip_path, tmp_path / "out", **LIMITS)


def test_rejects_total_larger_than_limit(tmp_path):
    zip_path = _zip(tmp_path / "a.zip", {f"{i}.txt": b"0" * 4_000 for i in range(3)})
    with pytest.raises(ArchiveError, match="解開後太大"):
        safe_extract(zip_path, tmp_path / "out", **LIMITS)


def test_rejects_file_that_is_not_zip(tmp_path):
    path = tmp_path / "fake.zip"
    path.write_bytes(b"not a zip")
    with pytest.raises(ArchiveError, match="不是有效的 zip"):
        safe_extract(path, tmp_path / "out", **LIMITS)


def test_empty_folders_are_created(tmp_path):
    """沒有附件的學生只有空資料夾，解壓縮後也要在，才不會被當成異常。"""
    zip_path = _zip(tmp_path / "a.zip", {"top/S1_甲/a.txt": b"x", "top/S2_乙_無附件/": b""})
    dest = tmp_path / "out"
    dest.mkdir()
    safe_extract(zip_path, dest, **LIMITS)
    assert (dest / "top" / "S2_乙_無附件").is_dir()

    # 不安全的資料夾路徑和檔案一樣整包拒絕
    with pytest.raises(ArchiveError):
        safe_extract(_zip(tmp_path / "b.zip", {"../evil/": b""}), dest, **LIMITS)
    assert not (tmp_path / "evil").exists()
