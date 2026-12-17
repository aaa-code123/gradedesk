"""頁面用到的查詢。"""

import json
import sqlite3

from app.db import Database


def list_assignments(db: Database, owner_id: int) -> list[sqlite3.Row]:
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT a.*,
                   (SELECT COUNT(*) FROM submissions s WHERE s.assignment_id = a.id) AS student_count,
                   (SELECT COUNT(*) FROM submissions s WHERE s.assignment_id = a.id AND s.status = '已繳') AS submitted_count,
                   (SELECT COUNT(*) FROM events e WHERE e.assignment_id = a.id AND e.level != 'info') AS warning_count
            FROM assignments a
            WHERE a.owner_id = ?
            ORDER BY a.id DESC
            """,
            (owner_id,),
        ).fetchall()


def get_assignment(db: Database, assignment_id: int) -> sqlite3.Row | None:
    with db.connect() as conn:
        return conn.execute("SELECT * FROM assignments WHERE id = ?", (assignment_id,)).fetchone()


def list_submissions(db: Database, assignment_id: int) -> list[sqlite3.Row]:
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT s.id, s.account, s.name, s.seat, s.status, s.late_submitted_at, s.final_score,
                   LENGTH(s.content_text) AS content_length,
                   (SELECT COUNT(*) FROM submission_files f WHERE f.submission_id = s.id) AS file_count,
                   (SELECT GROUP_CONCAT(kind) FROM (SELECT DISTINCT kind FROM submission_files f
                        WHERE f.submission_id = s.id)) AS kinds,
                   (SELECT COUNT(*) FROM events e WHERE e.submission_id = s.id AND e.level != 'info') AS warning_count,
                   g.status AS grade_status, g.total_score, g.max_score, g.confidence, g.error AS grade_error,
                   r.status AS review_status, r.total_score AS review_total, r.max_score AS review_max
            FROM submissions s
            LEFT JOIN grades g ON g.submission_id = s.id
            LEFT JOIN reviews r ON r.submission_id = s.id
            WHERE s.assignment_id = ?
            ORDER BY s.id
            """,
            (assignment_id,),
        ).fetchall()


def kind_counts(db: Database, assignment_id: int) -> list[sqlite3.Row]:
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT f.kind, COUNT(*) AS total
            FROM submission_files f JOIN submissions s ON s.id = f.submission_id
            WHERE s.assignment_id = ?
            GROUP BY f.kind
            ORDER BY total DESC, f.kind
            """,
            (assignment_id,),
        ).fetchall()


def grade_counts(db: Database, assignment_id: int) -> dict[str, int]:
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT g.status, COUNT(*) AS total
            FROM grades g JOIN submissions s ON s.id = g.submission_id
            WHERE s.assignment_id = ?
            GROUP BY g.status
            """,
            (assignment_id,),
        ).fetchall()
    return {row["status"]: row["total"] for row in rows}


def grading_progress(db: Database, assignment_id: int, now: float) -> dict:
    """AI 評分進度：給作業頁即時顯示。now 是 time.time()，用來算重試還要等多久、目前這份跑了多久。

    進度以「這次排入的份數」計算：略過（沒有內容）的不算在內。
    """
    from datetime import datetime

    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT g.status, g.error, g.next_attempt_at, g.updated_at, g.total_score, g.max_score, g.seconds,
                   s.id AS submission_id, s.account, s.name
            FROM grades g JOIN submissions s ON s.id = g.submission_id
            WHERE s.assignment_id = ? AND g.status != 'skipped'
            ORDER BY g.updated_at DESC, g.id DESC
            """,
            (assignment_id,),
        ).fetchall()
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0}
    running, waiting, recent = [], [], []
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
        who = {"id": row["submission_id"], "account": row["account"], "name": row["name"] or ""}
        if row["status"] == "running":
            try:
                started = datetime.fromisoformat(row["updated_at"]).timestamp()
            except ValueError:
                started = now
            running.append({**who, "elapsed": max(0, round(now - started))})
        elif row["status"] == "queued" and row["error"] and row["next_attempt_at"] > now:
            waiting.append({**who, "wait": round(row["next_attempt_at"] - now), "error": row["error"]})
        elif row["status"] in ("done", "failed") and len(recent) < 5:
            recent.append({**who, "status": row["status"], "score": row["total_score"], "max": row["max_score"],
                           "seconds": row["seconds"], "error": row["error"] if row["status"] == "failed" else None})
    timed = [r["seconds"] for r in rows if r["status"] == "done" and r["seconds"] is not None]
    average = sum(timed) / len(timed) if timed else None
    remaining = counts["queued"] + counts["running"]
    return {
        "counts": counts,
        "total": sum(counts.values()),
        "finished": counts["done"] + counts["failed"],
        "active": remaining > 0,
        "running": running,
        "waiting": sorted(waiting, key=lambda w: w["wait"]),
        "recent": recent,
        "average": average,
        "eta": average * remaining if average is not None and remaining else None,
    }


def grade_timing(db: Database, assignment_id: int) -> dict:
    """AI 評分花的時間：有計時的份數、合計和平均秒數（預先寫好的範例結果沒有計時）。"""
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT COUNT(g.seconds) AS timed, COALESCE(SUM(g.seconds), 0) AS total
            FROM grades g JOIN submissions s ON s.id = g.submission_id
            WHERE s.assignment_id = ? AND g.status = 'done'
            """,
            (assignment_id,),
        ).fetchone()
    timed, total = row["timed"], row["total"]
    return {"timed": timed, "total": total, "average": total / timed if timed else None}


def get_grade(db: Database, submission_id: int) -> dict | None:
    """AI 評分結果；JSON 欄位會轉回清單。"""
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM grades WHERE submission_id = ?", (submission_id,)).fetchone()
    if row is None:
        return None
    grade = dict(row)
    for key in ("issues_json", "items_json", "notes_json"):
        grade[key.removesuffix("_json")] = json.loads(grade[key]) if grade[key] else []
    return grade


def get_submission(db: Database, assignment_id: int, submission_id: int) -> sqlite3.Row | None:
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM submissions WHERE id = ? AND assignment_id = ?", (submission_id, assignment_id)
        ).fetchone()


def list_files(db: Database, submission_id: int) -> list[sqlite3.Row]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM submission_files WHERE submission_id = ? ORDER BY rel_path", (submission_id,)
        ).fetchall()


def list_events(db: Database, assignment_id: int, submission_id: int | None = None) -> list[sqlite3.Row]:
    sql = """
        SELECT e.*, s.account, s.name
        FROM events e LEFT JOIN submissions s ON s.id = e.submission_id
        WHERE e.assignment_id = ?
    """
    params: tuple = (assignment_id,)
    if submission_id is not None:
        sql += " AND e.submission_id = ?"
        params += (submission_id,)
    with db.connect() as conn:
        return conn.execute(sql + " ORDER BY e.id", params).fetchall()


UNCATEGORIZED = "未分類"


def course_key(row) -> tuple[str, str]:
    return (row["course_name"] or UNCATEGORIZED, row["term"] or "")


def group_by_course(rows, courses=()) -> list[dict]:
    """依（課程, 學期）分組，學期新的在前；同一組裡作業新的在前。未分類放最後。

    courses 是另外建立的課程（name, term），還沒有作業也會列出來。
    """
    groups: dict[tuple[str, str], dict] = {}
    for course in courses:
        key = (course["name"], course["term"] or "")
        groups.setdefault(key, {"course": key[0], "term": key[1], "assignments": []})
    for row in rows:
        key = course_key(row)
        groups.setdefault(key, {"course": key[0], "term": key[1], "assignments": []})["assignments"].append(row)
    return sorted(groups.values(), key=lambda g: (g["course"] == UNCATEGORIZED, _neg(g["term"]), g["course"]))


def _neg(term: str) -> str:
    # 學期字串（例如 115-1）新的排前面：把每個字元反轉排序
    return "".join(chr(0x10FFFF - ord(ch)) for ch in term)


def nav_assignments(db: Database, owner_id: int) -> list[sqlite3.Row]:
    """側邊選單用：只要名稱和課程。"""
    with db.connect() as conn:
        return conn.execute("SELECT id, title, course_name, term FROM assignments WHERE owner_id = ? ORDER BY id DESC",
                            (owner_id,)).fetchall()


def assignment_progress(db: Database, owner_id: int) -> list[sqlite3.Row]:
    """首頁用：每份作業的學生數、已繳、AI 評完、助教確認、評分中、需注意。"""
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT a.id, a.title, a.course_name, a.term, a.due_at, a.source_name, a.created_at,
                   COUNT(s.id) AS student_count,
                   SUM(s.status = '已繳') AS submitted_count,
                   SUM(g.status = 'done') AS graded_count,
                   SUM(g.status IN ('queued', 'running')) AS grading_count,
                   SUM(r.submission_id IS NOT NULL) AS reviewed_count,
                   SUM(g.status = 'done' AND r.submission_id IS NULL) AS to_review_count,
                   (SELECT COUNT(*) FROM events e WHERE e.assignment_id = a.id AND e.level != 'info') AS warning_count,
                   (SELECT COUNT(*) FROM paper_pages p JOIN paper_batches b ON b.id = p.batch_id
                    WHERE b.assignment_id = a.id AND b.confirmed_at IS NULL) AS paper_pending
            FROM assignments a
            LEFT JOIN submissions s ON s.assignment_id = a.id
            LEFT JOIN grades g ON g.submission_id = s.id
            LEFT JOIN reviews r ON r.submission_id = s.id
            WHERE a.owner_id = ?
            GROUP BY a.id
            ORDER BY a.id DESC
            """,
            (owner_id,),
        ).fetchall()


def course_names(db: Database, owner_id: int) -> list[str]:
    with db.connect() as conn:
        return [row[0] for row in conn.execute(
            "SELECT course_name FROM assignments WHERE owner_id = ? AND course_name IS NOT NULL"
            " UNION SELECT name FROM courses WHERE owner_id = ? ORDER BY 1",
            (owner_id, owner_id))]


def extra_courses(db: Database, owner_id: int) -> list[sqlite3.Row]:
    """另外建立的課程（可能還沒有作業）。"""
    with db.connect() as conn:
        return conn.execute("SELECT name, term FROM courses WHERE owner_id = ? ORDER BY id DESC", (owner_id,)).fetchall()
