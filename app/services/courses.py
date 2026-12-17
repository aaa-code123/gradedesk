"""課程：可以先建立沒有作業的課程，也可以改名或刪除。

作業用 course_name、term 兩個欄位記錄所屬課程；courses 資料表只是讓沒有作業的課程也能出現。
課程改名時一併更新底下所有作業。課程可以存一份學生名單（course_students），
在課程裡新增作業時直接帶入，也會補到這門課已有的作業。
"""

import sqlite3

from app.db import Database, now_text
from app.services.queries import UNCATEGORIZED

MAX_NAME = 100
MAX_TERM = 20


class CourseError(ValueError):
    """訊息會直接顯示給使用者。"""


def clean(name: str, term: str) -> tuple[str, str]:
    name = " ".join((name or "").split())
    term = " ".join((term or "").split())
    if not name:
        raise CourseError("請輸入課程名稱。")
    if len(name) > MAX_NAME:
        raise CourseError(f"課程名稱最多 {MAX_NAME} 個字。")
    if len(term) > MAX_TERM:
        raise CourseError(f"學期最多 {MAX_TERM} 個字。")
    if name == UNCATEGORIZED:
        raise CourseError(f"「{UNCATEGORIZED}」是系統保留的名稱，請換一個。")
    return name, term


def _assignment_count(conn: sqlite3.Connection, owner_id: int, name: str, term: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM assignments WHERE owner_id = ? AND course_name = ? AND COALESCE(term, '') = ?",
        (owner_id, name, term)).fetchone()[0]


def _exists(conn: sqlite3.Connection, owner_id: int, name: str, term: str) -> bool:
    row = conn.execute("SELECT 1 FROM courses WHERE owner_id = ? AND name = ? AND term = ?",
                       (owner_id, name, term)).fetchone()
    return bool(row) or _assignment_count(conn, owner_id, name, term) > 0


def add_course(db: Database, owner_id: int, name: str, term: str,
               roster: list[tuple[str, str, str]] = ()) -> tuple[str, str]:
    name, term = clean(name, term)
    with db.connect() as conn:
        if _exists(conn, owner_id, name, term):
            raise CourseError(f"已經有「{name}{' ' + term if term else ''}」這門課。")
        conn.execute("INSERT INTO courses (owner_id, name, term, created_at) VALUES (?, ?, ?, ?)",
                     (owner_id, name, term, now_text()))
        _replace_roster(conn, owner_id, name, term, roster)
    return name, term


# ── 課程名單 ────────────────────────────────────────────

def _replace_roster(conn, owner_id: int, name: str, term: str, roster) -> None:
    conn.execute("DELETE FROM course_students WHERE owner_id = ? AND course_name = ? AND term = ?", (owner_id, name, term))
    conn.executemany(
        "INSERT OR IGNORE INTO course_students (owner_id, course_name, term, account, name, seat) VALUES (?, ?, ?, ?, ?, ?)",
        [(owner_id, name, term, account, student_name, seat or None) for account, student_name, seat in roster])


def get_roster(db: Database, owner_id: int, name: str, term: str) -> list[sqlite3.Row]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT account, name, seat FROM course_students WHERE owner_id = ? AND course_name = ? AND term = ?"
            " ORDER BY account", (owner_id, (name or "").strip(), (term or "").strip())).fetchall()


def roster_counts(db: Database, owner_id: int) -> dict[tuple[str, str], int]:
    """每門課名單有幾位學生，首頁用。"""
    with db.connect() as conn:
        return {(row[0], row[1]): row[2] for row in conn.execute(
            "SELECT course_name, term, COUNT(*) FROM course_students WHERE owner_id = ? GROUP BY course_name, term",
            (owner_id,))}


def roster_text(rows) -> str:
    """名單轉回可以編輯的文字：每行「學號 姓名 班級座號」，用 Tab 分欄。"""
    return "\n".join("\t".join(part for part in (row["account"], row["name"], row["seat"] or "") if part) for row in rows)


def save_roster(db: Database, owner_id: int, name: str, term: str, roster: list[tuple[str, str, str]],
                apply_to_assignments: bool = True) -> int:
    """換成新的課程名單。apply_to_assignments 時，這門課已有的作業會補上名單裡新的學生和班級座號
    （不會刪除作業裡的學生，已有的成績和檔案都保留）。回傳補進幾份作業。"""
    from app.services.manual import insert_students

    name, term = (name or "").strip(), (term or "").strip()
    with db.connect() as conn:
        if not _exists(conn, owner_id, name, term):
            raise CourseError("找不到這門課。")
        conn.execute("INSERT OR IGNORE INTO courses (owner_id, name, term, created_at) VALUES (?, ?, ?, ?)",
                     (owner_id, name, term, now_text()))
        _replace_roster(conn, owner_id, name, term, roster)
        if not apply_to_assignments or not roster:
            return 0
        assignment_ids = [row[0] for row in conn.execute(
            "SELECT id FROM assignments WHERE owner_id = ? AND course_name = ? AND COALESCE(term, '') = ?",
            (owner_id, name, term))]
        for assignment_id in assignment_ids:
            insert_students(conn, assignment_id, roster)
    return len(assignment_ids)


def fill_from_course(db: Database, owner_id: int, assignment_id: int, add_missing: bool) -> int:
    """作業所屬課程有名單時：補上學生的班級座號；add_missing 時也把名單上還沒有的學生加進作業。
    回傳新增幾位學生。"""
    from app.services.manual import insert_students

    with db.connect() as conn:
        assignment = conn.execute("SELECT course_name, term FROM assignments WHERE id = ? AND owner_id = ?",
                                  (assignment_id, owner_id)).fetchone()
        if assignment is None or not assignment["course_name"]:
            return 0
        rows = conn.execute(
            "SELECT account, name, seat FROM course_students WHERE owner_id = ? AND course_name = ? AND term = ?",
            (owner_id, assignment["course_name"], assignment["term"] or "")).fetchall()
        if not rows:
            return 0
        if add_missing:
            return insert_students(conn, assignment_id, [(r["account"], r["name"], r["seat"] or "") for r in rows])[0]
        for row in rows:
            if row["seat"]:
                conn.execute("UPDATE submissions SET seat = ? WHERE assignment_id = ? AND account = ?",
                             (row["seat"], assignment_id, row["account"]))
        return 0


def list_courses(db: Database, owner_id: int) -> list[sqlite3.Row]:
    with db.connect() as conn:
        return conn.execute("SELECT name, term FROM courses WHERE owner_id = ? ORDER BY id DESC", (owner_id,)).fetchall()


def rename_course(db: Database, owner_id: int, old_name: str, old_term: str, name: str, term: str) -> tuple[str, str]:
    """改課程名稱或學期，底下的作業一起搬過去。新名稱已經存在時就合併成同一門課。"""
    name, term = clean(name, term)
    old_name, old_term = (old_name or "").strip(), (old_term or "").strip()
    if old_name == UNCATEGORIZED or not old_name:
        raise CourseError("「未分類」不是課程，請到作業頁修改各作業的課程。")
    with db.connect() as conn:
        if not _exists(conn, owner_id, old_name, old_term):
            raise CourseError("找不到這門課。")
        if (name, term) == (old_name, old_term):
            return name, term
        conn.execute(
            "UPDATE assignments SET course_name = ?, term = ? WHERE owner_id = ? AND course_name = ? AND COALESCE(term, '') = ?",
            (name, term or None, owner_id, old_name, old_term))
        conn.execute("DELETE FROM courses WHERE owner_id = ? AND name = ? AND term = ?", (owner_id, old_name, old_term))
        conn.execute("INSERT OR IGNORE INTO courses (owner_id, name, term, created_at) VALUES (?, ?, ?, ?)",
                     (owner_id, name, term, now_text()))
        # 名單一起搬；合併到既有課程時，同學號以既有課程的為準
        conn.execute("UPDATE OR IGNORE course_students SET course_name = ?, term = ? WHERE owner_id = ? AND course_name = ? AND term = ?",
                     (name, term, owner_id, old_name, old_term))
        conn.execute("DELETE FROM course_students WHERE owner_id = ? AND course_name = ? AND term = ?",
                     (owner_id, old_name, old_term))
    return name, term


def delete_course(db: Database, owner_id: int, name: str, term: str, uploads_dir=None) -> int:
    """刪除課程和它的學生名單，回傳一起刪掉的作業數。

    有作業的課程要傳 uploads_dir（助教在畫面上勾選「連同作業一起刪除」）才會連作業和學生檔案一起刪，
    否則拒絕，避免不小心把作業一起刪掉。
    """
    name, term = (name or "").strip(), (term or "").strip()
    if not name or name == UNCATEGORIZED:
        raise CourseError("找不到這門課程。")
    with db.connect() as conn:
        ids = [row["id"] for row in conn.execute(
            "SELECT id FROM assignments WHERE owner_id = ? AND course_name = ? AND COALESCE(term, '') = ?",
            (owner_id, name, term))]
    if ids and uploads_dir is None:
        raise CourseError("這門課還有作業，要一起刪除請勾選「連同作業一起刪除」。")
    from app.services.importer import delete_assignment  # importer 載入較多模組，用到時才載入

    for assignment_id in ids:
        delete_assignment(db, uploads_dir, assignment_id)
    with db.connect() as conn:
        conn.execute("DELETE FROM courses WHERE owner_id = ? AND name = ? AND term = ?", (owner_id, name, term))
        conn.execute("DELETE FROM course_students WHERE owner_id = ? AND course_name = ? AND term = ?", (owner_id, name, term))
    return len(ids)
