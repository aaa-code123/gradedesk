"""不經過 TronClass 打包下載的作業：手動建立作業、貼上學生名單、幫學生上傳檔案、上傳整個資料夾、修改作業資訊。

手動建立的作業和匯入的作業用同一套資料表，之後的評分、確認、批改、匯出都一樣。
學生檔案放在作業資料夾裡的「學號_姓名」資料夾（和 TronClass 打包下載的格式相同），
上傳的 zip 會自動解開、舊版 Office 檔會轉檔，和匯入時的處理一樣。
"""

import re
import shutil
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app import config
from app.db import Database, now_text
from app.services import files as file_types
from app.services import legacy_office
from app.services.events import EventLog
from app.services.importer import SUBMITTED, _convert_legacy, _expand_archives, _new_storage_dir, import_download
from app.services.zipsafe import ArchiveError, safe_extract, safe_parts

STEP = "手動新增"
MAX_TITLE = 100
MAX_COURSE = 100
MAX_TERM = 20
MAX_ROSTER = 500
NOT_SUBMITTED = "未繳"
MANUAL_SOURCE = "手動建立"
_ACCOUNT = re.compile(r"[A-Za-z0-9_-]{1,30}")
_SEPARATORS = re.compile(r"[\t,，、\s]+")
_FIELD_SEPARATORS = re.compile(r"[\t,，、]+")
# 班級座號：英文字母和數字，至少有一個數字，例如 I2B14、3-12、B07
_SEAT = re.compile(r"(?=[A-Za-z0-9-]*\d)[A-Za-z0-9-]{1,12}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?")


class ManualError(ValueError):
    pass


@dataclass
class Info:
    title: str
    course_name: str | None
    term: str | None
    due_at: str | None


def clean_info(title: str, course_name: str, term: str, due_at: str) -> Info:
    title, course_name, term, due_at = (value.strip() for value in (title, course_name, term, due_at))
    if not title:
        raise ManualError("請輸入作業名稱")
    if len(title) > MAX_TITLE or len(course_name) > MAX_COURSE or len(term) > MAX_TERM:
        raise ManualError(f"作業名稱、課程最多 {MAX_TITLE} 字，學期最多 {MAX_TERM} 字")
    if due_at and not _DATE.fullmatch(due_at):
        raise ManualError("截止時間格式不對")
    return Info(title, course_name or None, term or None, due_at.replace("T", " ") if due_at else None)


def _split_line(line: str) -> tuple[str, str, str]:
    """拆成（學號, 姓名, 班級座號）。用 Tab 或逗號分欄時照欄位拆；只用空白分隔時，
    最後一段像班級座號（英數字、有數字）才當成座號，所以「林 大 同」這種有空白的姓名不受影響。"""
    if _FIELD_SEPARATORS.search(line):
        fields = [field.strip() for field in _FIELD_SEPARATORS.split(line)]
        return fields[0], " ".join(fields[1:2]), fields[2] if len(fields) > 2 else ""
    parts = _SEPARATORS.split(line, maxsplit=1)
    account, rest = parts[0], (parts[1].strip() if len(parts) > 1 else "")
    words = rest.split()
    if len(words) >= 2 and _SEAT.fullmatch(words[-1]):
        return account, " ".join(words[:-1]), words[-1]
    return account, rest, ""


def parse_roster(text: str) -> list[tuple[str, str, str]]:
    """每行「學號 姓名」，可以再加第三欄班級座號；欄位之間用空白、Tab 或逗號隔開（從 Excel 複製就是 Tab）。
    第一行如果是「學號 姓名」這類標題會略過。回傳（學號, 姓名, 班級座號），沒有座號就是空字串。"""
    students: list[tuple[str, str, str]] = []
    seen = set()
    errors = []
    for number, line in enumerate((text or "").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        account, name, seat = _split_line(line)
        if number == 1 and ("學號" in account or account.lower() in ("id", "account")):
            continue
        if not _ACCOUNT.fullmatch(account):
            errors.append(f"第 {number} 行「{line[:20]}」")
            continue
        if account in seen:
            continue
        seen.add(account)
        students.append((account, name[:50] or account, seat if _SEAT.fullmatch(seat) else ""))
    if errors:
        raise ManualError("這幾行的學號格式不對（學號只能有英文、數字、- 和 _）：" + "、".join(errors[:5]))
    if len(students) > MAX_ROSTER:
        raise ManualError(f"名單最多 {MAX_ROSTER} 位學生")
    return students


def create_assignment(db: Database, uploads_dir: Path, owner_id: int, info: Info, roster: list[tuple[str, ...]]) -> int:
    storage_dir = _new_storage_dir(uploads_dir)
    try:
        with db.connect() as conn:
            assignment_id = conn.execute(
                "INSERT INTO assignments (owner_id, title, course_name, term, due_at, source_name, storage_dir, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (owner_id, info.title, info.course_name, info.term, info.due_at, MANUAL_SOURCE, storage_dir.name, now_text()),
            ).lastrowid
            log = EventLog(conn, assignment_id, STEP)
            log.info(f"手動建立作業，名單 {len(roster)} 位學生")
            insert_students(conn, assignment_id, roster)
        return assignment_id
    except BaseException:
        shutil.rmtree(storage_dir, ignore_errors=True)
        raise


def insert_students(conn, assignment_id: int, roster: list[tuple[str, ...]]) -> tuple[int, int]:
    """把名單加進作業：已在名單裡的學號略過（有班級座號時補上）。回傳（新增幾位, 略過幾位）。"""
    existing = {row[0] for row in conn.execute("SELECT account FROM submissions WHERE assignment_id = ?", (assignment_id,))}
    added = 0
    for account, name, *rest in roster:
        seat = (rest[0] if rest else "") or None
        if account in existing:
            if seat:  # 已在名單裡：只補上班級座號
                conn.execute("UPDATE submissions SET seat = ? WHERE assignment_id = ? AND account = ?",
                             (seat, assignment_id, account))
            continue
        conn.execute(
            "INSERT INTO submissions (assignment_id, account, name, status, folder_name, in_workbook, seat)"
            " VALUES (?, ?, ?, ?, ?, 0, ?)",
            (assignment_id, account, name, NOT_SUBMITTED, None, seat),
        )
        added += 1
    return added, len(roster) - added


def add_students(db: Database, assignment_id: int, roster: list[tuple[str, ...]]) -> tuple[int, int]:
    """回傳（新增幾位, 已經在名單裡而略過幾位）。"""
    if not roster:
        raise ManualError("請貼上學生名單")
    with db.connect() as conn:
        added, skipped = insert_students(conn, assignment_id, roster)
        if added:
            EventLog(conn, assignment_id, STEP).info(f"新增 {added} 位學生到名單")
    return added, skipped


def update_info(db: Database, assignment_id: int, info: Info) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE assignments SET title = ?, course_name = ?, term = ?, due_at = ? WHERE id = ?",
                     (info.title, info.course_name, info.term, info.due_at, assignment_id))


def _unique(path: Path) -> Path:
    candidate, counter = path, 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
        counter += 1
    return candidate


def student_folder_name(account: str, name: str) -> str:
    return "".join("_" if ch in '\\/:*?"<>|' or ord(ch) < 32 else ch for ch in f"{account}_{name}").strip(". ")


def add_student_files(db: Database, uploads_dir: Path, assignment, submission, uploads: list[tuple[str, Path]],
                      keep_dirs: bool = False) -> int:
    """uploads 是（原始檔名, 暫存路徑）。檔案搬進學生資料夾，zip 解開、舊格式轉檔。回傳加入幾個檔案。

    keep_dirs 為 True 時保留檔名裡的子資料夾（批次上傳整個資料夾時，網頁的 css、圖片路徑才不會斷掉）。"""
    storage_dir = uploads_dir / assignment["storage_dir"]
    folder = storage_dir / (submission["folder_name"] or student_folder_name(submission["account"], submission["name"]))
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for original, temp_path in uploads:
        name = original.replace("\\", "/") if keep_dirs else PurePosixPath(original.replace("\\", "/")).name
        try:
            parts = safe_parts(name)
        except ArchiveError as error:
            raise ManualError(f"檔名不安全：{name}") from error
        if not parts or any(file_types.is_ignored_name(part) for part in parts):
            continue
        target = _unique(folder.joinpath(*parts))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(temp_path, target)
        paths.append(target)
    if not paths:
        raise ManualError("沒有可以加入的檔案")
    notes: list[tuple[str, str]] = []
    paths = _expand_archives(paths, notes)
    paths = _convert_legacy(paths, notes, legacy_office.find_soffice())
    with db.connect() as conn:
        log = EventLog(conn, assignment["id"], STEP)
        for level, message in notes:
            getattr(log, level)(message, submission["id"])
        for path in paths:
            conn.execute(
                "INSERT INTO submission_files (submission_id, rel_path, kind, size_bytes, sha256) VALUES (?, ?, ?, ?, ?)",
                (submission["id"], path.relative_to(storage_dir).as_posix(), file_types.classify(path.name),
                 path.stat().st_size, file_types.sha256_file(path)),
            )
        if submission["folder_name"] is None:
            conn.execute("UPDATE submissions SET folder_name = ? WHERE id = ?", (folder.name, submission["id"]))
        changed = submission["status"] != SUBMITTED
        if changed:
            conn.execute("UPDATE submissions SET status = ? WHERE id = ?", (SUBMITTED, submission["id"]))
        log.info(f"助教上傳 {len(paths)} 個檔案：" + "、".join(p.name for p in paths[:10])
                 + (f"；狀態從「{submission['status']}」改為已繳" if changed else ""), submission["id"])
    return len(paths)


# ── 批次上傳：已經建立的作業，一次上傳多位學生的檔案，依檔名或資料夾名稱的學號對應 ──

@dataclass
class BatchResult:
    students: int = 0                                  # 加了檔案的學生數
    files: int = 0                                     # 加入的檔案數
    unmatched: list[str] = None                        # 對不到學生而略過的檔案
    errors: list[str] = None                           # 某位學生的檔案加入失敗的原因
    leftovers: list = None                             # 對不到的檔案（相對路徑, 暫存路徑），可以再交給紙本辨識

    def __post_init__(self):
        self.unmatched = self.unmatched or []
        self.errors = self.errors or []
        self.leftovers = self.leftovers or []


def _token(text: str) -> re.Pattern:
    # 學號、座號要是完整的一段：前後不能緊接著英文字母或數字（410000001 不會對到 4100000012）
    return re.compile(r"(?<![0-9A-Za-z])" + re.escape(text) + r"(?![0-9A-Za-z])", re.IGNORECASE)


class _Matcher:
    """依路徑每一段（資料夾、檔名）找學生：先比學號，再比班級座號，最後比姓名；同一段對到兩位以上就不算。"""

    def __init__(self, submissions):
        self.rules = []
        for kind in ("account", "seat", "name"):
            entries = [(s, s[kind]) for s in submissions if s[kind] and len(str(s[kind]).strip()) >= 2]
            self.rules.append([(s, _token(str(v).strip()) if kind != "name" else str(v).strip()) for s, v in entries])

    def match(self, parts: tuple[str, ...]):
        """回傳（學生, 對到的是第幾段）；對不到回傳 (None, -1)。從最外層往內找，外層資料夾通常就是學生。"""
        for index, part in enumerate(parts):
            stem = PurePosixPath(part).stem if index == len(parts) - 1 else part
            for rule in self.rules:
                hits = {s["id"]: s for s, key in rule
                        if (key.search(stem) if isinstance(key, re.Pattern) else key in stem)}
                if len(hits) == 1:
                    return next(iter(hits.values())), index
                if len(hits) > 1:
                    break  # 這一段同時對到好幾位學生（例如共用的資料夾名稱）：不猜，改看路徑的下一段
        return None, -1


def batch_add_files(db: Database, uploads_dir: Path, assignment, uploads: list[tuple[str, Path]], work_dir: Path) -> BatchResult:
    """uploads 是（相對路徑或檔名, 暫存路徑）。對不到學生的 zip 會先解開再逐一比對（例如整包的打包下載）；
    對到學生的 zip 整個交給那位學生（加入時會自動解開）。work_dir 是解 zip 用的暫存資料夾，呼叫的一方負責清掉。"""
    from app.services import queries

    submissions = queries.list_submissions(db, assignment["id"])
    if not submissions:
        raise ManualError("這份作業還沒有學生名單，請先新增學生")
    matcher = _Matcher(submissions)
    result = BatchResult()
    groups: dict[int, list[tuple[str, Path]]] = {}
    by_id = {s["id"]: s for s in submissions}
    queue = list(uploads)
    extracted = 0
    while queue:
        relative, path = queue.pop(0)
        try:
            parts = safe_parts(relative.replace("\\", "/"))
        except ArchiveError:
            result.unmatched.append(relative)
            continue
        if not parts or any(file_types.is_ignored_name(part) for part in parts):
            continue
        student, index = matcher.match(parts)
        if student is None and parts[-1].lower().endswith(".zip") and extracted < 20:
            extracted += 1
            target = work_dir / f"zip{extracted}"
            try:
                files = safe_extract(path, target, max_entries=config.MAX_ARCHIVE_ENTRIES,
                                     max_total_bytes=config.MAX_EXTRACTED_BYTES, max_entry_bytes=config.MAX_ENTRY_BYTES)
            except ArchiveError as error:
                result.errors.append(f"{relative}：{error}")
                continue
            prefix = "/".join(parts[:-1] + (PurePosixPath(parts[-1]).stem,))
            queue.extend((f"{prefix}/{f.relative_to(target).as_posix()}", f) for f in files if f.is_file())
            continue
        if student is None:
            result.unmatched.append("/".join(parts))
            result.leftovers.append(("/".join(parts), path))
            continue
        # 對到的是資料夾：保留那一層底下的子資料夾；對到的是檔名：只留檔名
        inner = "/".join(parts[index + 1:]) if index < len(parts) - 1 else parts[-1]
        groups.setdefault(student["id"], []).append((inner, path))
    for submission_id, files in groups.items():
        try:
            submission = queries.get_submission(db, assignment["id"], submission_id)  # 要完整欄位（folder_name）
            added = add_student_files(db, uploads_dir, assignment, submission, files, keep_dirs=True)
        except ManualError as error:
            result.errors.append(f"{by_id[submission_id]['account']}：{error}")
            continue
        result.students += 1
        result.files += added
    return result


def import_folder(db: Database, uploads_dir: Path, uploads: list[tuple[str, Path]], owner_id: int) -> int:
    """上傳整個資料夾（瀏覽器的資料夾選擇）：依相對路徑放回原本的結構，再當成 TronClass 打包下載匯入。"""
    storage_dir = _new_storage_dir(uploads_dir)
    try:
        total = 0
        if len(uploads) > config.MAX_ARCHIVE_ENTRIES:
            raise ManualError(f"檔案太多（最多 {config.MAX_ARCHIVE_ENTRIES} 個）")
        roots = set()
        for relative, temp_path in uploads:
            try:
                parts = safe_parts(relative.replace("\\", "/"))
            except ArchiveError as error:
                raise ManualError(f"路徑不安全：{relative}") from error
            if not parts:
                continue
            roots.add(parts[0])
            total += temp_path.stat().st_size
            if total > config.MAX_EXTRACTED_BYTES:
                raise ManualError("資料夾太大")
            target = storage_dir.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(temp_path, target)
        source = next(iter(roots)) if len(roots) == 1 else "上傳的資料夾"
        return import_download(db, storage_dir, source, owner_id)
    except BaseException:
        shutil.rmtree(storage_dir, ignore_errors=True)
        raise

