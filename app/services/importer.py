"""把 TronClass 下載的作業寫進資料庫，並記錄每位學生的匯入結果與異常。"""

import shutil
import sqlite3
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from app import config
from app.db import Database, now_text
from app.services import files as file_types
from app.services import legacy_office
from app.services.events import EventLog
from app.services.sample import build_sample_download
from app.services.tronclass import (
    Download,
    GradingRow,
    StudentFolder,
    scan_download,
    title_from_download_dir,
)
from app.services.zipsafe import ArchiveError, safe_extract

STEP = "匯入"
SUBMITTED = "已繳"
NOT_SUBMITTED = "未繳"
UNKNOWN_STATUS = "未知"

# 學生附件裡的 zip：自動解開（作業裡又包 zip 很常見），最多兩層；限制比整包下載小
NESTED_ZIP_DEPTH = 2
NESTED_MAX_ENTRIES = 1000
NESTED_MAX_BYTES = 300 * 1024 * 1024


@dataclass
class _Student:
    account: str
    row: GradingRow | None = None
    folder: StudentFolder | None = None


def _merge(download: Download) -> list[_Student]:
    """以學號對應 xlsx 的每一列和學生資料夾。順序依 xlsx，只有資料夾的學生排在最後。"""
    students: dict[str, _Student] = {}
    if download.workbook:
        for row in download.workbook.rows:
            # 同一個學號出現兩次時保留第一列；匯入時會記錄警告
            students.setdefault(row.account, _Student(row.account, row=row))
    for folder in download.folders:
        student = students.setdefault(folder.account, _Student(folder.account))
        if student.folder is None:
            student.folder = folder
    return list(students.values())


def _same_name(first: str, second: str) -> bool:
    """TronClass 的 xlsx 會在兩個字的姓名中間補全形空白（例如「王　明」），資料夾名稱則沒有，所以比較時忽略空白。"""
    return "".join(first.split()) == "".join(second.split())


def _kinds_summary(kinds: list[str]) -> str:
    counts = Counter(kinds)
    return "、".join(f"{file_types.KIND_LABELS[kind]} {count}" for kind, count in counts.most_common())


def _unzip_folder(zip_path: Path) -> Path:
    """解開到 zip 旁邊的「檔名_解壓縮」資料夾；撞名就加編號。"""
    folder = zip_path.with_name(f"{zip_path.stem}_解壓縮")
    number = 2
    while folder.exists():
        folder = zip_path.with_name(f"{zip_path.stem}_解壓縮{number}")
        number += 1
    return folder


def _expand_archives(paths: list[Path], notes: list[tuple[str, str]], depth: int = 0) -> list[Path]:
    """把學生附件裡的 zip 換成解開後的檔案；解不開的保留原本的 zip 並記下原因。"""
    result = []
    for path in paths:
        if path.suffix.lower() != ".zip":
            result.append(path)
            continue
        if depth >= NESTED_ZIP_DEPTH:
            notes.append(("warning", f"{path.name} 是壓縮檔裡的壓縮檔，系統只解開 {NESTED_ZIP_DEPTH} 層，這個沒有解開"))
            result.append(path)
            continue
        folder = _unzip_folder(path)
        try:
            extracted = safe_extract(path, folder, max_entries=NESTED_MAX_ENTRIES, max_total_bytes=NESTED_MAX_BYTES,
                                     max_entry_bytes=config.MAX_ENTRY_BYTES)
        except ArchiveError as error:
            shutil.rmtree(folder, ignore_errors=True)
            notes.append(("warning", f"{path.name} 無法解開：{error}"))
            result.append(path)
            continue
        # 略過 __MACOSX、.DS_Store 這類系統自動產生的檔案
        files = sorted(item for item in extracted
                       if not any(file_types.is_ignored_name(part) for part in item.relative_to(folder).parts))
        if not files:
            notes.append(("warning", f"{path.name} 裡面沒有檔案"))
            result.append(path)
            continue
        notes.append(("info", f"已解開 {path.name}：{len(files)} 個檔案"))
        result.extend(_expand_archives(files, notes, depth + 1))
    return result


def _convert_legacy(paths: list[Path], notes: list[tuple[str, str]], soffice: str | None) -> list[Path]:
    """舊版 .doc／.xls／.ppt：有 LibreOffice 就轉成新版並改用轉好的檔案；不行就保留原檔並提示。"""
    result = []
    for path in paths:
        if not legacy_office.needs_conversion(path):
            result.append(path)
            continue
        new = legacy_office.TARGETS[path.suffix.lower()]
        hint = f"請學生用 Office 開啟後「另存新檔」成 .{new} 再交"
        if soffice is None:
            notes.append(("warning", f"{path.name} 是舊版格式，系統讀不到（沒有安裝 LibreOffice 無法轉檔）；{hint}"))
            result.append(path)
            continue
        try:
            converted = legacy_office.convert(path, soffice)
        except legacy_office.ConversionError as error:
            notes.append(("warning", f"{path.name} 轉檔失敗：{error}；{hint}"))
            result.append(path)
            continue
        notes.append(("info", f"已用 LibreOffice 把 {path.name} 轉成 {converted.name}"))
        result.append(converted)
    return result


def _prepare_files(folder: StudentFolder | None, soffice: str | None) -> tuple[list[Path], list[tuple[str, str]]]:
    """解開 zip、轉換舊版 Office 檔。很花時間，所以在寫資料庫之前做，不要長時間鎖住資料庫。"""
    notes: list[tuple[str, str]] = []
    if folder is None:
        return [], notes
    return _convert_legacy(_expand_archives(list(folder.files), notes), notes, soffice), notes


def _import_student(
    conn: sqlite3.Connection,
    log: EventLog,
    assignment_id: int,
    storage_dir: Path,
    student: _Student,
    has_workbook: bool,
    prepared: tuple[list[Path], list[tuple[str, str]]] | None = None,
) -> tuple[str, int]:
    row, folder = student.row, student.folder
    name = row.name if row else folder.name
    status = row.status if row and row.status else UNKNOWN_STATUS
    content_html = row.content_html if row else None
    content_text = file_types.html_to_text(content_html) if content_html else None

    submission_id = conn.execute(
        "INSERT INTO submissions (assignment_id, account, name, status, late_submitted_at, content_html,"
        " content_text, folder_name, teacher_score, final_score, comment, in_workbook)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            assignment_id, student.account, name, status,
            row.late_submitted_at if row else None,
            content_html, content_text,
            folder.path.name if folder else None,
            row.teacher_score if row else None,
            row.final_score if row else None,
            row.comment if row else None,
            int(row is not None),
        ),
    ).lastrowid

    if row is None and has_workbook:
        log.warning("有這位學生的資料夾，但作業資料 xlsx 中沒有這位學生", submission_id)
    if folder is None:
        log.warning("作業資料 xlsx 有這位學生，但找不到對應的資料夾", submission_id)
    elif row is not None and not _same_name(folder.name, row.name):
        log.warning(f"資料夾的姓名「{folder.name}」和 xlsx 的姓名「{row.name}」不同", submission_id)

    kinds: list[str] = []
    paths, notes = prepared if prepared is not None else _prepare_files(folder, None)
    for level, message in notes:
        getattr(log, level)(message, submission_id)
    for path in paths:
        kind = file_types.classify(path.name)
        kinds.append(kind)
        conn.execute(
            "INSERT INTO submission_files (submission_id, rel_path, kind, size_bytes, sha256) VALUES (?, ?, ?, ?, ?)",
            (
                submission_id,
                path.relative_to(storage_dir).as_posix(),
                kind,
                path.stat().st_size,
                file_types.sha256_file(path),
            ),
        )
        if kind == "archive" and path.suffix.lower() != ".zip":  # zip 解不開的原因已經記過
            log.warning(f"{path.name} 是 {path.suffix[1:].upper()} 壓縮檔，系統只會自動解開 zip，請學生改交 zip", submission_id)
        elif kind == "other":
            log.warning(f"{path.name} 的檔案類型無法辨識", submission_id)

    if folder is not None:
        if folder.has_attachment and not folder.files:
            log.warning("資料夾沒有標示「無附件」，但裡面沒有檔案", submission_id)
        elif not folder.has_attachment and folder.files:
            log.warning("資料夾標示「無附件」，但裡面有檔案", submission_id)

    has_work = bool(kinds or content_text)
    if status == SUBMITTED and not has_work:
        log.warning("狀態是已繳，但沒有附件也沒有文字內容", submission_id)
    elif status == NOT_SUBMITTED and has_work:
        log.warning("狀態是未繳，但有附件或文字內容", submission_id)

    if has_work:
        parts = []
        if kinds:
            parts.append(f"附件 {len(kinds)} 個（{_kinds_summary(kinds)}）")
        if content_text:
            parts.append(f"文字內容 {len(content_text)} 字")
        log.info("匯入：" + "，".join(parts), submission_id)
    else:
        log.info("匯入：沒有附件和文字內容", submission_id)
    return status, len(kinds)


def import_download(db: Database, storage_dir: Path, source_name: str, owner_id: int | None = None) -> int:
    """匯入已經放在 storage_dir（上傳資料夾內）的打包下載，回傳作業編號。"""
    download = scan_download(storage_dir)
    workbook = download.workbook
    info = workbook.info if workbook else {}
    title = (workbook.title if workbook else None) or title_from_download_dir(download.root.name) or source_name
    students = _merge(download)
    soffice = legacy_office.find_soffice()
    prepared = [_prepare_files(student.folder, soffice) for student in students]

    with db.connect() as conn:
        assignment_id = conn.execute(
            "INSERT INTO assignments (owner_id, title, course_name, term, teacher, opened_at, due_at, exported_at,"
            " rubric_text, source_name, storage_dir, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                owner_id, title, info.get("課程名稱"), info.get("學年學期"), info.get("授課老師"),
                info.get("開放時間"), info.get("繳交截止時間"), info.get("匯出時間"),
                workbook.rubric if workbook else None,
                source_name, storage_dir.name, now_text(),
            ),
        ).lastrowid
        log = EventLog(conn, assignment_id, STEP)

        if workbook is None:
            log.warning("找不到作業資料 xlsx：只依資料夾匯入，沒有繳交狀態、文字內容和原本的成績")
        else:
            duplicates = [account for account, count in Counter(row.account for row in workbook.rows).items() if count > 1]
            for account in duplicates:
                log.warning(f"作業資料 xlsx 中學號 {account} 出現不只一次，只使用第一列")
        for name in download.other_entries:
            log.warning(f"略過不屬於任何學生的項目：{name}")

        statuses: Counter[str] = Counter()
        file_count = 0
        for student, files in zip(students, prepared):
            status, count = _import_student(conn, log, assignment_id, storage_dir, student, workbook is not None, files)
            statuses[status] += 1
            file_count += count

        summary = "、".join(f"{status} {count}" for status, count in statuses.most_common())
        log.info(f"匯入完成：共 {len(students)} 位學生（{summary}），附件 {file_count} 個")
    return assignment_id


def _new_storage_dir(uploads_dir: Path) -> Path:
    path = uploads_dir / uuid.uuid4().hex
    path.mkdir(parents=True)
    return path


def import_zip(db: Database, zip_path: Path, uploads_dir: Path, source_name: str, owner_id: int | None = None) -> int:
    """解開上傳的 zip 並匯入。任何一步失敗都會刪掉已解開的檔案，不留下半套資料。"""
    storage_dir = _new_storage_dir(uploads_dir)
    try:
        safe_extract(
            zip_path,
            storage_dir,
            max_entries=config.MAX_ARCHIVE_ENTRIES,
            max_total_bytes=config.MAX_EXTRACTED_BYTES,
            max_entry_bytes=config.MAX_ENTRY_BYTES,
        )
        return import_download(db, storage_dir, source_name, owner_id)
    except BaseException:
        shutil.rmtree(storage_dir, ignore_errors=True)
        raise


def import_sample(db: Database, uploads_dir: Path, owner_id: int | None = None) -> int:
    """載入範例作業（學號、姓名、內容都是虛構的），展示和測試用。"""
    storage_dir = _new_storage_dir(uploads_dir)
    try:
        build_sample_download(storage_dir)
        return import_download(db, storage_dir, "範例資料", owner_id)
    except BaseException:
        shutil.rmtree(storage_dir, ignore_errors=True)
        raise


def delete_assignment(db: Database, uploads_dir: Path, assignment_id: int) -> bool:
    """刪除作業和它的所有學生檔案。找不到作業時回傳 False。"""
    with db.connect() as conn:
        row = conn.execute("SELECT storage_dir FROM assignments WHERE id = ?", (assignment_id,)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM assignments WHERE id = ?", (assignment_id,))
    storage_dir = (uploads_dir / row["storage_dir"]).resolve()
    # 只刪除上傳資料夾裡面的子資料夾，資料庫內容異常時也不會刪到別的地方
    if storage_dir.parent == uploads_dir.resolve() and storage_dir.is_dir():
        shutil.rmtree(storage_dir, ignore_errors=True)
    return True
