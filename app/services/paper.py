"""紙本作業：上傳掃描檔或照片 → 每頁由 AI 轉成文字並讀學號（背景處理）→ 助教確認每頁屬於誰 → 加進學生的作業。

確認後，每位學生會多出：每一頁的圖片，以及一個「紙本辨識文字」檔。之後跟線上作業一樣按「開始 AI 評分」，
AI 會同時看到圖片和轉寫的文字。辨識結果一律要經過助教確認，AI 讀到的學號只當作預設值。
"""

import hashlib
import json
import re
import shutil
import unicodedata
import uuid
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from app.db import Database, now_text
from app.services.content import load_image, render_pdf_pages
from app.services.events import EventLog
from app.services.files import classify

STEP = "紙本作業"
MAX_PAGES = 200
PAGE_MAX_SIDE = 2400          # 存檔用的解析度；送給 AI 時再縮小
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
PAGE_LABELS = {QUEUED: "排隊中", RUNNING: "辨識中", DONE: "完成", FAILED: "失敗"}
MAX_TEXT_CHARS = 20_000


class PaperError(ValueError):
    """上傳的檔案不能用，或確認的內容有問題。"""


def _pages_from(name: str, path: Path, remaining: int):
    suffix = Path(name).suffix.lower()
    try:
        if suffix == ".pdf":
            images, total = render_pdf_pages(path, remaining, PAGE_MAX_SIDE)
            if total > remaining:
                raise PaperError(f"一次最多 {MAX_PAGES} 頁，請分批上傳")
            return images
        if suffix in IMAGE_SUFFIXES:
            return [load_image(path)]
    except PaperError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as error:
        raise PaperError(f"{name} 無法開啟，檔案可能損壞") from error
    except Exception as error:  # pypdfium2 打不開的 PDF 會丟出自己的錯誤類型
        raise PaperError(f"{name} 無法開啟，檔案可能損壞或有密碼") from error
    raise PaperError(f"不支援 {name}：請上傳 PDF，或 JPG、PNG 圖片")


def _taken_at(path: Path) -> str | None:
    """手機照片的拍攝時間（EXIF），讀不到就回傳 None。"""
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            return exif.get_ifd(0x8769).get(36867) or exif.get(306) or None  # DateTimeOriginal、DateTime
    except Exception:
        return None


def _in_shooting_order(files: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    """全部都是有拍攝時間的照片時，依拍攝時間排序：同一位學生連拍的幾頁會排在一起。
    有 PDF 或讀不到時間時保持上傳順序。"""
    if any(Path(name).suffix.lower() not in IMAGE_SUFFIXES for name, _ in files):
        return files
    times = [_taken_at(path) for _, path in files]
    if not all(times):
        return files
    order = sorted(range(len(files)), key=lambda index: (times[index], files[index][0]))
    return [files[index] for index in order]


def create_batch(db: Database, uploads_dir: Path, assignment, files: list[tuple[str, Path]], user_id: int) -> int:
    """把上傳的檔案拆成一頁一張圖存起來，排入 AI 辨識佇列。回傳批次編號。"""
    if not files:
        raise PaperError("請選擇要上傳的檔案")
    files = _in_shooting_order(files)
    storage_dir = uploads_dir / assignment["storage_dir"]
    folder = Path("paper") / uuid.uuid4().hex
    (storage_dir / folder).mkdir(parents=True)
    try:
        pages = []
        for name, path in files:
            for image in _pages_from(name, path, MAX_PAGES - len(pages)):
                if len(pages) >= MAX_PAGES:
                    raise PaperError(f"一次最多 {MAX_PAGES} 頁，請分批上傳")
                rel_path = (folder / f"page-{len(pages) + 1:03d}.jpg").as_posix()
                image.thumbnail((PAGE_MAX_SIDE, PAGE_MAX_SIDE))
                image.save(storage_dir / rel_path, format="JPEG", quality=88)
                pages.append(rel_path)
        if not pages:
            raise PaperError("檔案裡沒有任何頁面")
        source = "、".join(name for name, _ in files)[:200]
        with db.connect() as conn:
            batch_id = conn.execute(
                "INSERT INTO paper_batches (assignment_id, source_name, created_by, created_at) VALUES (?, ?, ?, ?)",
                (assignment["id"], source, user_id, now_text()),
            ).lastrowid
            conn.executemany(
                "INSERT INTO paper_pages (batch_id, page_no, image_path, status, updated_at) VALUES (?, ?, ?, ?, ?)",
                [(batch_id, number, rel_path, QUEUED, now_text()) for number, rel_path in enumerate(pages, start=1)],
            )
            EventLog(conn, assignment["id"], STEP).info(f"上傳紙本作業 {len(pages)} 頁（{source}），排入 AI 辨識")
        return batch_id
    except BaseException:
        shutil.rmtree(storage_dir / folder, ignore_errors=True)
        raise


def list_batches(db: Database, assignment_id: int) -> list:
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT b.*, COUNT(p.id) AS pages,
                   SUM(p.status = 'done') AS done, SUM(p.status = 'failed') AS failed,
                   SUM(p.seconds) AS seconds, COUNT(p.seconds) AS timed
            FROM paper_batches b JOIN paper_pages p ON p.batch_id = b.id
            WHERE b.assignment_id = ? GROUP BY b.id ORDER BY b.id DESC
            """,
            (assignment_id,),
        ).fetchall()


def batch_progress(pages: list[dict]) -> dict:
    """紙本辨識進度：給辨識頁即時顯示。"""
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0}
    for page in pages:
        counts[page["status"]] = counts.get(page["status"], 0) + 1
    timed = [page["seconds"] for page in pages if page["status"] == "done" and page.get("seconds") is not None]
    average = sum(timed) / len(timed) if timed else None
    remaining = counts["queued"] + counts["running"]
    return {"pages": len(pages), "finished": counts["done"] + counts["failed"], "failed": counts["failed"],
            "active": remaining > 0, "eta": average * remaining if average is not None and remaining else None}


def get_batch(db: Database, assignment_id: int, batch_id: int):
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM paper_batches WHERE id = ? AND assignment_id = ?", (batch_id, assignment_id)
        ).fetchone()


def list_pages(db: Database, batch_id: int) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM paper_pages WHERE batch_id = ? ORDER BY page_no", (batch_id,)).fetchall()
    return [dict(row, unclear=json.loads(row["unclear_json"] or "[]"), questions=json.loads(row["questions_json"] or "[]"))
            for row in rows]


def _editable_page(db: Database, assignment, batch_id: int, page_id: int):
    batch = get_batch(db, assignment["id"], batch_id)
    if batch is None:
        raise PaperError("找不到這批紙本作業")
    if batch["confirmed_at"]:
        raise PaperError("這批紙本作業已經確認過，不能再修改")
    with db.connect() as conn:
        page = conn.execute("SELECT * FROM paper_pages WHERE id = ? AND batch_id = ?", (page_id, batch_id)).fetchone()
    if page is None:
        raise PaperError("找不到這一頁")
    return page


def rotate_image_file(path: Path, degrees: int) -> None:
    """把存好的頁面圖片順時針轉 degrees 度（90 的倍數）。"""
    with Image.open(path) as image:
        rotated = image.rotate(-degrees, expand=True)
    rotated.save(path, format="JPEG", quality=88)


def rotate_page(db: Database, uploads_dir: Path, assignment, batch_id: int, page_id: int, degrees: int) -> None:
    """助教手動把一頁轉正（順時針 90、180、270 度）。只轉圖片，要不要重新辨識由助教決定。"""
    if degrees % 360 not in (90, 180, 270):
        raise PaperError("只能轉 90 度的倍數")
    page = _editable_page(db, assignment, batch_id, page_id)
    rotate_image_file(uploads_dir / assignment["storage_dir"] / page["image_path"], degrees % 360)
    with db.connect() as conn:
        conn.execute("UPDATE paper_pages SET rotation = (rotation + ?) % 360, updated_at = ? WHERE id = ?",
                     (degrees % 360, now_text(), page_id))


def reread_page(db: Database, assignment, batch_id: int, page_id: int) -> None:
    """重新排入 AI 辨識（例如助教轉正之後）。不會再自動旋轉，以助教轉的方向為準。"""
    page = _editable_page(db, assignment, batch_id, page_id)
    if page["status"] in (QUEUED, RUNNING):
        raise PaperError("這一頁正在辨識中")
    with db.connect() as conn:
        conn.execute(
            "UPDATE paper_pages SET status = ?, attempts = 0, next_attempt_at = 0, error = NULL, auto_rotated = 1,"
            " seconds = NULL, updated_at = ? WHERE id = ?",
            (QUEUED, now_text(), page_id),
        )


def normalize_id(text: str | None) -> str:
    """學號比對時忽略空白、連字號、全形半形和大小寫。"""
    return "".join(ch for ch in unicodedata.normalize("NFKC", text or "").upper() if ch.isalnum())


def _normalize_name(text: str | None) -> str:
    return "".join(unicodedata.normalize("NFKC", text or "").split())


def _normalize_question(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).lower() if ch.isalnum() or ch == "-")


NO_MATCH_ID = "名單中沒有這個學號：可以在上方「名單裡沒有這些學號」加入，或手動選擇學生。"
NO_MATCH_OTHER = "AI 讀到的班級座號或姓名對不上名單，請手動選擇學生。"
NO_MARK_AMBIGUOUS = "這頁沒寫身分，前後兩位學生都有可能，請確認。"
FIRST_PAGE_BLANK = "這是這批的第一頁、沒寫身分：先選了下一頁的學生，但也可能是上一批最後一頁的背面，請確認。"
FOLLOW_UNKNOWN = "這頁沒寫身分，多半是前一頁的背面，但前一頁還沒選到學生：選好前一頁，這頁會跟著選同一位。"


def _name_core(text: str | None) -> str:
    """姓名去掉空白和 AI 標的 [?]（看不清楚的字）。"""
    return re.sub(r"\[\?\]|[?？]", "", _normalize_name(text))


def _name_fits(read: str | None, roster: str | None) -> bool:
    """AI 讀到的姓名和名單姓名一樣；[?] 可以是任何一個字。"""
    read, roster = _normalize_name(read), _normalize_name(roster)
    if not read or not roster:
        return False
    pattern = ".".join(re.escape(part) for part in re.split(r"\[\?\]|[?？]", read))
    return re.fullmatch(pattern, roster) is not None


def _shared_chars(read: str | None, roster: str | None) -> int:
    return len(set(_name_core(read)) & set(_name_core(roster)))


def _one_digit_apart(a: str, b: str) -> bool:
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1


def _label(row) -> str:
    return f"{_get(row, 'account')} {_get(row, 'name') or ''}".strip()


def identify_detail(page: dict, submissions: list) -> tuple[int | None, bool, str | None]:
    """依 AI 讀到的學號、班級座號、姓名對照名單。

    回傳（學生編號或 None, 這頁有沒有寫任何身分資料, 要請助教確認的原因或 None）。
    學號多半是連號，讀錯一碼常會剛好變成另一位同學，所以有讀到姓名時會拿姓名交叉比對：
    - 學號對得上但姓名完全不像：改選姓名相符的同學（沒有就保留），請助教確認；
    - 學號不在名單上：選姓名相符、或只差一碼的同學（只有一位時），請助教確認。
    """
    if page.get("submission_id") is not None:
        return page["submission_id"], True, None
    student_id, seat, name = page.get("student_id"), page.get("class_seat"), page.get("student_name")
    account = normalize_id(student_id)
    by_account = {normalize_id(_get(row, "account")): row for row in submissions}
    by_seat = {normalize_id(_get(row, "seat")): row for row in submissions if _get(row, "seat")}
    named = [row for row in submissions if name and _name_fits(name, _get(row, "name"))]
    by_name = named[0] if len(named) == 1 else None
    readable_name = len(_name_core(name)) >= 2

    def near_by_id() -> list:
        rows = [row for row in submissions if _one_digit_apart(account, normalize_id(_get(row, "account")))]
        if len(rows) > 1 and readable_name:  # 只差一碼的有好幾位：用姓名挑
            best = max(_shared_chars(name, _get(row, "name")) for row in rows)
            rows = [row for row in rows if best >= 2 and _shared_chars(name, _get(row, "name")) == best]
        return rows

    if account and account in by_account:
        row = by_account[account]
        if not readable_name or not _get(row, "name") or _shared_chars(name, _get(row, "name")):
            return row["id"], True, None
        if by_name is not None:
            return by_name["id"], True, (f"學號 {student_id} 是 {_label(row)}，但姓名讀到「{name}」，"
                                        f"先選姓名相符的 {_label(by_name)}，請看照片確認。")
        near = near_by_id()
        if len(near) == 1:
            return near[0]["id"], True, (f"學號 {student_id} 是 {_label(row)}，但姓名讀到「{name}」；"
                                        f"先選學號只差一碼、姓名較像的 {_label(near[0])}，請看照片確認。")
        return row["id"], True, (f"姓名讀到「{name}」，和名單上的 {_label(row)} 不同，"
                                 f"學號可能讀錯一碼，請看照片確認。")
    if account:
        if by_name is not None:
            return by_name["id"], True, f"名單中沒有學號 {student_id}；先選姓名相符的 {_label(by_name)}，請看照片確認。"
        near = near_by_id()
        if len(near) == 1:
            return near[0]["id"], True, (f"名單中沒有學號 {student_id}；先選只差一碼的 {_label(near[0])}，"
                                        f"請看照片確認（若真的是新同學，改用上方「名單裡沒有這些學號」加入）。")
    if seat and normalize_id(seat) in by_seat:
        return by_seat[normalize_id(seat)]["id"], True, None
    if by_name is not None:
        if not account:
            return by_name["id"], True, None
    if account:
        return None, True, NO_MATCH_ID
    if seat or name:
        return None, True, NO_MATCH_OTHER
    return None, False, None


def identify(page: dict, submissions: list) -> tuple[int | None, bool]:
    student, marked, _ = identify_detail(page, submissions)
    return student, marked


def new_student_candidates(pages: list[dict], submissions: list) -> list[dict]:
    """AI 讀到、但名單裡沒有的學號，讓助教核對後一鍵加成學生。

    同一個學號出現在好幾頁只列一次。AI 可能讀錯數字，所以標出可疑的：位數和多數學號不同、
    和另一個學號只差一碼。可疑的預設不勾選。
    """
    from collections import Counter

    known = {normalize_id(_get(row, "account")) for row in submissions}
    found: dict[str, dict] = {}
    for page in pages:
        if page.get("submission_id") is not None:
            continue
        account = normalize_id(page.get("student_id"))
        if not account or account in known:
            continue
        entry = found.setdefault(account, {"account": account, "names": Counter(), "seats": Counter(), "pages": []})
        if page.get("student_name"):
            entry["names"][_normalize_name(page["student_name"])] += 1
        if page.get("class_seat"):
            entry["seats"][normalize_id(page["class_seat"])] += 1
        entry["pages"].append({"no": page["page_no"], "id": page["id"]})
    everyone = [a for a in known if a] + list(found)
    lengths = Counter(len(a) for a in everyone)
    common_len, common_count = lengths.most_common(1)[0] if lengths else (0, 0)

    one_digit_apart = _one_digit_apart

    result = []
    for account, entry in found.items():
        warnings = []
        if len(account) > 30:
            warnings.append("太長，不像學號")
        if common_count >= 2 and len(account) != common_len:
            warnings.append(f"有 {len(account)} 碼，其他學號多半是 {common_len} 碼")
        near = sorted(other for other in everyone if other != account and one_digit_apart(account, other))
        if near:
            warnings.append(f"和 {'、'.join(near[:3])} 只差一碼，可能是同一人讀錯")
        result.append({
            "account": account[:30],
            "name": entry["names"].most_common(1)[0][0][:50] if entry["names"] else "",
            "seat": entry["seats"].most_common(1)[0][0][:12] if entry["seats"] else "",
            "pages": entry["pages"],
            "warnings": warnings,
            "checked": not warnings,
        })
    return sorted(result, key=lambda c: c["pages"][0]["no"])


def _get(row, key):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _seat_number(seat: str | None) -> str:
    """班級座號最後面的數字（I2B53 → 53，I2B9 → 09）。"""
    found = re.search(r"(\d+)$", normalize_id(seat))
    return found.group(1)[-2:].zfill(2) if found else ""


def seat_rule_holds(examples: list[tuple[str, str]]) -> bool:
    """名單沒有班級座號時，看已確認的例子是不是「座號 = 學號末兩碼」（很多學校這樣編）。
    至少 3 個例子符合、而且 8 成以上符合才用（AI 偶爾會把座號讀錯）。"""
    pairs = [(_seat_number(seat), normalize_id(account)) for seat, account in examples]
    pairs = [(number, account) for number, account in pairs if number and account]
    fits = sum(1 for number, account in pairs if account.endswith(number))
    return fits >= 3 and fits >= 0.8 * len(pairs)


def seat_examples(db: Database, assignment_id: int) -> list[tuple[str, str]]:
    """這份作業已確認過的紙本頁面：（AI 讀到的班級座號, 學生學號）。"""
    with db.connect() as conn:
        rows = conn.execute(
        "SELECT p.class_seat, s.account FROM paper_pages p JOIN paper_batches b ON b.id = p.batch_id "
        "JOIN submissions s ON s.id = p.submission_id "
        "WHERE b.assignment_id = ? AND b.confirmed_at IS NOT NULL AND p.class_seat IS NOT NULL",
        (assignment_id,)).fetchall()
    return [(row["class_seat"], row["account"]) for row in rows]


def _by_seat_number(page: dict, submissions: list) -> tuple[int | None, str | None]:
    """用「座號 = 學號末兩碼」＋姓名推測。姓名至少一個字相同才選；只有座號時要剛好一位。"""
    number = _seat_number(page.get("class_seat"))
    if not number:
        return None, None
    rows = [row for row in submissions if normalize_id(_get(row, "account")).endswith(number)]
    name = page.get("student_name")
    if _name_core(name):
        scored = [(_shared_chars(name, _get(row, "name")), row) for row in rows]
        best = max((score for score, _ in scored), default=0)
        top = [row for score, row in scored if score == best]
        if best == 0 or len(top) != 1:
            return None, None
        row = top[0]
        if best >= 2 or _name_fits(name, _get(row, "name")):
            return row["id"], None
        return row["id"], (f"依班級座號 {page['class_seat']}（學號末兩碼）和姓名「{name}」推測是 {_label(row)}，"
                           f"姓名只有一個字相同，請看照片確認。")
    if len(rows) == 1:
        return rows[0]["id"], f"依班級座號 {page['class_seat']}（學號末兩碼）推測是 {_label(rows[0])}，請看照片確認。"
    return None, None


def suggest_notes(pages: list[dict], submissions: list,
                  examples: list[tuple[str, str]] = ()) -> tuple[dict[int, int | None], dict[int, str]]:
    """每頁預設屬於哪位學生，以及需要助教特別確認的頁面和原因。

    有寫身分（學號、班級座號或姓名）的頁面直接對照名單（見 identify_detail）。
    名單沒有班級座號時：
    - 已確認的例子（examples 加上這批對得很確定的頁面）都是「座號 = 學號末兩碼」，就用座號末兩碼＋姓名推測；
    - 同一批裡寫了同一個班級座號的頁面算同一位學生（另一頁有學號或姓名對上）。
    沒寫身分的頁面多半是前一頁的背面（照片已依拍攝時間排序，通常先拍有名字的正面再翻面）：
    - 預設跟前一頁同一位學生；那位學生已經寫過這幾題時，才改給下一頁的學生；
    - 前一頁寫了身分但對不上名單時，這頁先留空，助教選好前一頁後頁面上會自動跟著選；
    - 前面已經連續 2 頁是這位學生、下一位也可能時，標成需要確認。
    """
    return _suggest(pages, submissions, examples)[:2]


def suggest_follows(pages: list[dict], submissions: list,
                    examples: list[tuple[str, str]] = ()) -> tuple[dict[int, int | None], dict[int, str], set[int]]:
    """同 suggest_notes，另外回傳「跟著前一頁」的頁面（助教改前一頁時，頁面上會一起改）。"""
    return _suggest(pages, submissions, examples)


def _suggest(pages, submissions, examples):
    result: dict[int, int | None] = {}
    marked: dict[int, bool] = {}
    notes: dict[int, str] = {}
    for page in pages:
        result[page["id"]], marked[page["id"]], note = identify_detail(page, submissions)
        if note:
            notes[page["id"]] = note

    by_id = {row["id"]: row for row in submissions}
    sure = [(page["class_seat"], _get(by_id[result[page["id"]]], "account")) for page in pages
            if page.get("class_seat") and result[page["id"]] in by_id and page["id"] not in notes]
    if not any(_get(row, "seat") for row in submissions) and seat_rule_holds(list(examples) + sure):
        for page in pages:
            if result[page["id"]] is None and page.get("class_seat") and not normalize_id(page.get("student_id")):
                student, note = _by_seat_number(page, submissions)
                if student is not None:
                    result[page["id"]] = student
                    notes.pop(page["id"], None)
                    if note:
                        notes[page["id"]] = note

    seat_owner: dict[str, set[int]] = {}
    for page in pages:
        if page.get("class_seat") and result[page["id"]] is not None and page["id"] not in notes:
            seat_owner.setdefault(normalize_id(page["class_seat"]), set()).add(result[page["id"]])
    for page in pages:
        owners = seat_owner.get(normalize_id(page.get("class_seat")), set())
        if result[page["id"]] is None and not normalize_id(page.get("student_id")) and len(owners) == 1:
            owner = next(iter(owners))
            name = page.get("student_name")
            if len(_name_core(name)) >= 2 and not _shared_chars(name, _get(by_id[owner], "name")):
                continue  # 座號一樣但姓名完全不像：可能是座號讀錯，不跟
            result[page["id"]] = owner
            notes.pop(page["id"], None)

    def questions_of(page) -> set[str]:
        return {_normalize_question(q) for q in page.get("questions") or [] if _normalize_question(q)}

    def owned_questions(student: int) -> set[str]:
        return set().union(*(questions_of(p) for p in pages if result[p["id"]] == student))


    follows: set[int] = set()
    for index, page in enumerate(pages):
        if marked[page["id"]]:
            continue
        mine = questions_of(page)
        before = pages[index - 1] if index > 0 else None
        after = pages[index + 1] if index + 1 < len(pages) else None
        prev = result[before["id"]] if before else None
        nxt = result[after["id"]] if after and marked[after["id"]] else None

        def fits(student) -> bool:
            return student is not None and not (mine & owned_questions(student))

        if before is not None and prev is None and (marked[before["id"]] or before["id"] in follows):
            follows.add(page["id"])  # 前一頁寫了身分但還沒對上：這頁多半是它的背面，不交給下一位
            notes[page["id"]] = FOLLOW_UNKNOWN
        elif fits(prev):
            result[page["id"]] = prev
            follows.add(page["id"])
            run = 0  # 緊接在前面、連續屬於這位學生的頁數
            while run < index and result[pages[index - 1 - run]["id"]] == prev:
                run += 1
            if fits(nxt) and nxt != prev and run >= 2:
                notes[page["id"]] = NO_MARK_AMBIGUOUS
        elif fits(nxt):
            result[page["id"]] = nxt
            if before is None:
                notes[page["id"]] = FIRST_PAGE_BLANK
        elif prev is not None or nxt is not None:
            notes[page["id"]] = "這頁沒寫身分，前後的學生都已經寫過這幾題，請手動選擇。"
    return result, notes, follows


def suggest_detail(pages: list[dict], submissions: list) -> tuple[dict[int, int | None], set[int]]:
    result, notes = suggest_notes(pages, submissions)
    return result, set(notes)


def suggest(pages: list[dict], submissions: list) -> dict[int, int | None]:
    return suggest_detail(pages, submissions)[0]


def confirm_batch(db: Database, uploads_dir: Path, assignment, batch_id: int,
                  mapping: dict[int, int | None], texts: dict[int, str], user_id: int) -> dict:
    """把助教確認過的頁面加進各學生的作業。回傳統計。"""
    batch = get_batch(db, assignment["id"], batch_id)
    if batch is None:
        raise PaperError("找不到這批紙本作業")
    if batch["confirmed_at"]:
        raise PaperError("這批紙本作業已經確認過了")
    pages = list_pages(db, batch_id)
    if any(page["status"] in (QUEUED, RUNNING) for page in pages):
        raise PaperError("還有頁面在辨識中，請稍後再確認")
    with db.connect() as conn:
        students = {row["id"]: row for row in conn.execute(
            "SELECT id, account, name, status FROM submissions WHERE assignment_id = ?", (assignment["id"],))}
    for submission_id in mapping.values():
        if submission_id is not None and submission_id not in students:
            raise PaperError("選擇的學生不在這份作業的名單中，請重新整理頁面")
    for text in texts.values():
        if len(text) > MAX_TEXT_CHARS:
            raise PaperError(f"每頁的文字最多 {MAX_TEXT_CHARS} 個字")

    storage_dir = uploads_dir / assignment["storage_dir"]
    folder = Path(pages[0]["image_path"]).parent
    grouped: dict[int, list[dict]] = {}
    for page in pages:
        submission_id = mapping.get(page["id"])
        if submission_id is not None:
            grouped.setdefault(submission_id, []).append(page)

    with db.connect() as conn:
        log = EventLog(conn, assignment["id"], STEP)
        for page in pages:
            conn.execute("UPDATE paper_pages SET submission_id = ?, text = ?, updated_at = ? WHERE id = ?",
                         (mapping.get(page["id"]), texts.get(page["id"], page["text"]), now_text(), page["id"]))
        for submission_id, own_pages in grouped.items():
            student = students[submission_id]
            lines = []
            for page in own_pages:
                text = texts.get(page["id"], page["text"] or "").strip()
                lines.append(f"── 第 {page['page_no']} 頁 ──\n{text or '（沒有辨識出文字）'}")
            # 文字檔放在這批的資料夾，檔名用學號，評分時 AI 會看到「紙本辨識文字」這個檔名
            text_path = (folder / f"{student['account']}_紙本辨識文字.txt").as_posix()
            data = ("\n\n".join(lines) + "\n").encode("utf-8")
            (storage_dir / text_path).write_bytes(data)
            entries = [(text_path, data)] + [(p["image_path"], (storage_dir / p["image_path"]).read_bytes()) for p in own_pages]
            for rel_path, content in entries:
                conn.execute(
                    "INSERT INTO submission_files (submission_id, rel_path, kind, size_bytes, sha256) VALUES (?, ?, ?, ?, ?)",
                    (submission_id, rel_path, classify(rel_path), len(content), hashlib.sha256(content).hexdigest()),
                )
            if student["status"] != "已繳":
                conn.execute("UPDATE submissions SET status = '已繳' WHERE id = ?", (submission_id,))
            numbers = "、".join(str(p["page_no"]) for p in own_pages)
            log.info(f"加入紙本作業 {len(own_pages)} 頁（第 {numbers} 頁）"
                     + (f"；原本狀態是「{student['status']}」，改為已繳" if student["status"] != "已繳" else ""),
                     submission_id)
        skipped = [str(page["page_no"]) for page in pages if mapping.get(page["id"]) is None]
        if skipped:
            log.warning(f"紙本作業第 {'、'.join(skipped)} 頁沒有指定學生，沒有加入")
        conn.execute("UPDATE paper_batches SET confirmed_at = ? WHERE id = ?", (now_text(), batch_id))
    return {"students": len(grouped), "pages": sum(len(v) for v in grouped.values()), "skipped": len(skipped)}


def delete_batch(db: Database, uploads_dir: Path, assignment, batch_id: int) -> None:
    """刪除還沒確認的批次和圖片。已確認的頁面已經是學生作業的一部分，不能刪。"""
    batch = get_batch(db, assignment["id"], batch_id)
    if batch is None:
        raise PaperError("找不到這批紙本作業")
    if batch["confirmed_at"]:
        raise PaperError("已確認的紙本作業已加入學生作業，不能刪除")
    pages = list_pages(db, batch_id)
    with db.connect() as conn:
        conn.execute("DELETE FROM paper_batches WHERE id = ?", (batch_id,))
    if pages:
        shutil.rmtree(uploads_dir / assignment["storage_dir"] / Path(pages[0]["image_path"]).parent, ignore_errors=True)
