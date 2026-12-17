"""老師提供的作業附件：題目附件（例如題目 PDF、範例網頁、資料表定義）和只給 AI 看的參考答案。

評分、草擬評分標準和出口試題目時，附件會放在 <assignment_materials> 區塊交給 AI，跟學生作業分開。
為了留空間給學生作業，附件最多佔一張圖片和 MAX_CHARS 個字。
"""

import hashlib
import shutil
import uuid
from pathlib import Path, PurePath

from app.db import Database, now_text
from app.services import legacy_office
from app.services.content import SubmissionContent, build_content
from app.services.files import KIND_LABELS, classify
from app.services.zipsafe import _safe_part

ROLES = {"handout": "題目附件", "answer": "參考答案（只給 AI）"}
CONTENT_LABELS = {"handout": "老師提供的題目附件", "answer": "老師提供的參考答案"}
ALLOWED_KINDS = frozenset({"text", "code", "web", "image", "pdf", "word", "spreadsheet", "slides"})
MAX_FILES = 10
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_CHARS = 15_000
MAX_IMAGES = 1


class MaterialError(ValueError):
    """上傳的附件不能用。"""


def add_materials(db: Database, uploads_dir: Path, assignment, files: list[tuple[str, Path]], role: str) -> int:
    """存下附件，回傳新增的數量。檔案都檢查過才存，任何一個不行就全部不存。"""
    if role not in ROLES:
        raise MaterialError("請選擇附件類型")
    if not files:
        raise MaterialError("請選擇要上傳的檔案")
    if len(list_materials(db, assignment["id"])) + len(files) > MAX_FILES:
        raise MaterialError(f"每份作業最多 {MAX_FILES} 個附件")
    soffice = None
    if any(legacy_office.needs_conversion(PurePath(name)) for name, _ in files):
        soffice = legacy_office.find_soffice()
    for name, path in files:
        kind = classify(name)
        if legacy_office.needs_conversion(PurePath(name)):
            if soffice is None:
                new = legacy_office.TARGETS[PurePath(name).suffix.lower()]
                raise MaterialError(f"{name} 是舊版格式，請用 Office 開啟後「另存新檔」成 .{new} 再上傳（伺服器沒有 LibreOffice 可以轉檔）")
            kind = "word"  # 會先轉成新版格式
        if kind not in ALLOWED_KINDS:
            raise MaterialError(f"不支援 {name}：請上傳文字、程式碼、網頁、圖片、PDF、Word、Excel 或 PowerPoint 檔")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise MaterialError(f"{name} 超過 {MAX_FILE_BYTES // (1024 * 1024)} MB")

    storage_dir = uploads_dir / assignment["storage_dir"]
    created = []
    try:
        rows = []
        for name, path in files:
            # 每個檔案一個資料夾，保留原本的檔名（AI 會看到檔名）
            rel_path = (PurePath("materials") / uuid.uuid4().hex / _safe_part(PurePath(name).name)).as_posix()
            target = storage_dir / rel_path
            target.parent.mkdir(parents=True)
            created.append(target.parent)
            shutil.copyfile(path, target)
            stored_name = PurePath(name).name
            if legacy_office.needs_conversion(target):
                try:
                    converted = legacy_office.convert(target, soffice)
                except legacy_office.ConversionError as error:
                    raise MaterialError(f"{name} 轉檔失敗：{error}；請用 Office 另存成新版格式再上傳") from error
                target.unlink()
                target, stored_name = converted, converted.name
                rel_path = (PurePath(rel_path).parent / converted.name).as_posix()
            data = target.read_bytes()
            rows.append((assignment["id"], role, rel_path, stored_name, classify(stored_name), len(data),
                         hashlib.sha256(data).hexdigest(), now_text()))
        with db.connect() as conn:
            conn.executemany(
                "INSERT INTO assignment_materials (assignment_id, role, rel_path, original_name, kind, size_bytes,"
                " sha256, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
    except BaseException:
        for folder in created:
            shutil.rmtree(folder, ignore_errors=True)
        raise
    return len(rows)


def list_materials(db: Database, assignment_id: int) -> list:
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM assignment_materials WHERE assignment_id = ? ORDER BY role DESC, id", (assignment_id,)
        ).fetchall()


def get_material(db: Database, assignment_id: int, material_id: int):
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM assignment_materials WHERE id = ? AND assignment_id = ?", (material_id, assignment_id)
        ).fetchone()


def delete_material(db: Database, uploads_dir: Path, assignment, material_id: int) -> bool:
    material = get_material(db, assignment["id"], material_id)
    if material is None:
        return False
    with db.connect() as conn:
        conn.execute("DELETE FROM assignment_materials WHERE id = ?", (material_id,))
    shutil.rmtree((uploads_dir / assignment["storage_dir"] / material["rel_path"]).parent, ignore_errors=True)
    return True


def build_materials(db: Database, storage_dir: Path, assignment_id: int, *, max_images: int, image_max_side: int,
                    roles: tuple[str, ...] = ("handout", "answer")) -> SubmissionContent:
    """把附件整理成給 AI 的內容；題目附件在前、參考答案在後，各自標示。"""
    rows = list_materials(db, assignment_id)
    result = SubmissionContent()
    images_left, chars_left = min(max_images, MAX_IMAGES), MAX_CHARS
    for role in ("handout", "answer"):
        files = [(row["rel_path"], row["kind"]) for row in rows if row["role"] == role]
        if role not in roles or not files:
            continue
        content = build_content(None, files, storage_dir, max_images=images_left, max_chars=chars_left,
                                image_max_side=image_max_side, label=CONTENT_LABELS[role])
        result.parts.extend(content.parts)
        result.notes.extend(content.notes)
        images_left -= content.image_count
        chars_left -= sum(len(part.text) for part in content.parts if part.type == "text")
    return result


def describe(row) -> str:
    return f"{row['original_name']}（{KIND_LABELS.get(row['kind'], row['kind'])}）"
