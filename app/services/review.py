"""助教確認：錯誤分群、整群評語、逐份確認或修改分數，以及修改紀錄。

AI 建議（grades）和助教定案的成績（reviews）分開存：AI 重新評分不會蓋掉助教確認過的成績，
只會提示「AI 在確認後重新評分過」。每次確認、修改、取消確認都記在 review_history。
"""

import json
import math
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

from app.db import Database, now_text
from app.services.grading.prompt import CONFIDENCE_LABELS, INJECTION_ISSUE
from app.services.rubric import RubricItem

ACCEPTED, MODIFIED, MANUAL = "accepted", "modified", "manual"
REVIEW_LABELS = {ACCEPTED: "已確認", MODIFIED: "已修改", MANUAL: "人工評分"}
ACTION_LABELS = {
    ACCEPTED: "接受 AI 建議",
    MODIFIED: "修改後確認",
    MANUAL: "人工評分",
    "group_accept": "整群接受 AI 建議",
    "triage_accept": "接受建議直接通過的作業",
    "reopen": "取消確認",
}
MAX_FEEDBACK_CHARS = 3000
MAX_NOTE_CHARS = 1000


class ReviewError(ValueError):
    """助教輸入的分數或評語不正確，或沒有可以接受的 AI 建議。"""


# ── 錯誤分群 ────────────────────────────────────────────

def issue_key(label: str) -> str:
    """同一個問題的不同寫法（全形半形、大小寫、空白、標點）歸為同一群。"""
    text = unicodedata.normalize("NFKC", label).casefold()
    key = "".join(ch for ch in text if ch.isalnum())
    return key or text.strip()


@dataclass
class IssueGroup:
    key: str
    label: str
    members: list = field(default_factory=list)
    note: str = ""

    @property
    def pending(self) -> int:
        return sum(1 for member in self.members if member["review_status"] is None)


def get_notes(db: Database, assignment_id: int) -> dict[str, str]:
    with db.connect() as conn:
        rows = conn.execute("SELECT issue_key, note FROM issue_notes WHERE assignment_id = ?", (assignment_id,))
        return {row["issue_key"]: row["note"] for row in rows}


def issue_groups(db: Database, assignment_id: int) -> tuple[list[IssueGroup], list]:
    """依 AI 的問題標籤分群；回傳（各群, 沒有問題標籤的作業）。一份作業可以屬於好幾群。"""
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.account, s.name, g.total_score, g.max_score, g.confidence, g.issues_json,
                   r.status AS review_status, r.total_score AS review_total
            FROM submissions s
            JOIN grades g ON g.submission_id = s.id AND g.status = 'done'
            LEFT JOIN reviews r ON r.submission_id = s.id
            WHERE s.assignment_id = ?
            ORDER BY s.id
            """,
            (assignment_id,),
        ).fetchall()
    notes = get_notes(db, assignment_id)
    groups: dict[str, IssueGroup] = {}
    labels: dict[str, Counter] = {}
    no_issues = []
    for row in rows:
        keys = []
        for label in json.loads(row["issues_json"] or "[]"):
            key = issue_key(label)
            if key in keys:
                continue
            keys.append(key)
            groups.setdefault(key, IssueGroup(key, label, note=notes.get(key, ""))).members.append(row)
            labels.setdefault(key, Counter())[label] += 1
        if not keys:
            no_issues.append(row)
    for key, group in groups.items():
        group.label = labels[key].most_common(1)[0][0]  # 用最多作業使用的寫法當名稱
    return sorted(groups.values(), key=lambda g: (-len(g.members), g.label)), no_issues


def save_group_note(db: Database, assignment_id: int, key: str, label: str, note: str, user_id: int) -> None:
    note = note.strip()
    if len(note) > MAX_NOTE_CHARS:
        raise ReviewError(f"評語最多 {MAX_NOTE_CHARS} 個字")
    with db.connect() as conn:
        if not note:
            conn.execute("DELETE FROM issue_notes WHERE assignment_id = ? AND issue_key = ?", (assignment_id, key))
            return
        conn.execute(
            """
            INSERT INTO issue_notes (assignment_id, issue_key, label, note, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (assignment_id, issue_key) DO UPDATE SET
                label = excluded.label, note = excluded.note,
                updated_by = excluded.updated_by, updated_at = excluded.updated_at
            """,
            (assignment_id, key, label, note, user_id, now_text()),
        )


def suggested_feedback(grade: dict | None, notes: dict[str, str]) -> str:
    """預設評語：AI 的評語，再接上這份作業所屬各群的整群評語。"""
    parts = [grade["feedback"].strip()] if grade and grade.get("status") == "done" and grade.get("feedback") else []
    for label in (grade or {}).get("issues") or []:
        note = notes.get(issue_key(label))
        if note and note not in parts:
            parts.append(note)
    return "\n\n".join(parts).replace("\r\n", "\n")


# ── 確認與修改 ──────────────────────────────────────────

def matches_rubric(items: list[dict], rubric: list[RubricItem]) -> bool:
    return len(items) == len(rubric) and all(
        item["title"] == rule.title and math.isclose(item["max_points"], rule.max_points)
        for item, rule in zip(items, rubric)
    )


def parse_scores(rubric: list[RubricItem], values: list[str]) -> list[float]:
    """檢查助教輸入的每項分數。"""
    if len(values) != len(rubric):
        raise ReviewError("分數欄位數量和評分標準不符，請重新整理頁面")
    scores = []
    for index, (rule, value) in enumerate(zip(rubric, values), start=1):
        value = value.strip()
        if not value:
            raise ReviewError(f"第 {index} 項「{rule.title}」還沒填分數")
        try:
            score = float(value)
        except ValueError:
            raise ReviewError(f"第 {index} 項「{rule.title}」的分數不是數字") from None
        if not math.isfinite(score) or not 0 <= score <= rule.max_points:
            raise ReviewError(f"第 {index} 項「{rule.title}」的分數要在 0～{rule.max_points:g} 之間")
        scores.append(score)
    return scores


def _write(conn, submission_id: int, user_id: int | None, action: str, status: str, rubric: list[RubricItem],
           scores: list[float], feedback: str, grade: dict | None) -> None:
    items = [{"title": r.title, "max_points": r.max_points, "score": s} for r, s in zip(rubric, scores)]
    items_json = json.dumps(items, ensure_ascii=False)
    total = sum(scores)
    done = grade is not None and grade["status"] == "done"
    now = now_text()
    level = triage(grade, _warning_count(conn, submission_id))[0] if done else None
    conn.execute(
        """
        INSERT INTO reviews (submission_id, status, total_score, max_score, items_json, feedback,
                             ai_total_score, ai_updated_at, triage, reviewed_by, reviewed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (submission_id) DO UPDATE SET
            status = excluded.status, total_score = excluded.total_score, max_score = excluded.max_score,
            items_json = excluded.items_json, feedback = excluded.feedback,
            ai_total_score = excluded.ai_total_score, ai_updated_at = excluded.ai_updated_at,
            triage = excluded.triage, reviewed_by = excluded.reviewed_by, reviewed_at = excluded.reviewed_at
        """,
        (submission_id, status, total, sum(r.max_points for r in rubric), items_json, feedback,
         grade["total_score"] if done else None, grade["updated_at"] if done else None, level, user_id, now),
    )
    conn.execute(
        "INSERT INTO review_history (submission_id, user_id, action, total_score, items_json, feedback, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (submission_id, user_id, action, total, items_json, feedback, now),
    )


def _check_feedback(feedback: str) -> str:
    feedback = feedback.replace("\r\n", "\n").strip()
    if len(feedback) > MAX_FEEDBACK_CHARS:
        raise ReviewError(f"評語最多 {MAX_FEEDBACK_CHARS} 個字")
    return feedback


def save_review(db: Database, submission_id: int, user_id: int, rubric: list[RubricItem], scores: list[float],
                feedback: str, grade: dict | None, notes: dict[str, str]) -> str:
    """助教按「儲存」：分數和評語都跟 AI 建議一樣算「已確認」，否則算「已修改」；沒有 AI 建議算「人工評分」。"""
    if not rubric:
        raise ReviewError("請先設定評分標準")
    feedback = _check_feedback(feedback)
    if grade is None or grade["status"] != "done":
        status = MANUAL
    elif (matches_rubric(grade["items"], rubric)
          and all(math.isclose(item["score"], score) for item, score in zip(grade["items"], scores))
          and feedback == suggested_feedback(grade, notes)):
        status = ACCEPTED
    else:
        status = MODIFIED
    with db.connect() as conn:
        _write(conn, submission_id, user_id, status, status, rubric, scores, feedback, grade)
    return status


def _accept(conn, submission_id: int, user_id: int, rubric: list[RubricItem], grade: dict | None,
            notes: dict[str, str], action: str) -> None:
    if grade is None or grade["status"] != "done":
        raise ReviewError("這份作業還沒有 AI 建議可以接受")
    if not matches_rubric(grade["items"], rubric):
        raise ReviewError("AI 建議是用舊的評分標準評的，請重新評分或直接輸入分數")
    scores = [item["score"] for item in grade["items"]]
    _write(conn, submission_id, user_id, action, ACCEPTED, rubric, scores, suggested_feedback(grade, notes), grade)


def accept_ai(db: Database, submission_id: int, user_id: int, rubric: list[RubricItem], grade: dict | None,
              notes: dict[str, str]) -> None:
    with db.connect() as conn:
        _accept(conn, submission_id, user_id, rubric, grade, notes, ACCEPTED)


def accept_group(db: Database, assignment_id: int, key: str, user_id: int, rubric: list[RubricItem]) -> tuple[int, int]:
    """整群接受 AI 建議（只處理還沒確認的）；回傳（接受數, 因評分標準不同而略過的數量）。"""
    from app.services.queries import get_grade

    groups, _ = issue_groups(db, assignment_id)
    group = next((g for g in groups if g.key == key), None)
    if group is None:
        raise ReviewError("找不到這個問題分群")
    notes = get_notes(db, assignment_id)
    accepted = skipped = 0
    for member in group.members:
        if member["review_status"] is not None:
            continue
        grade = get_grade(db, member["id"])
        if not matches_rubric(grade["items"], rubric):
            skipped += 1
            continue
        with db.connect() as conn:
            _accept(conn, member["id"], user_id, rubric, grade, notes, "group_accept")
        accepted += 1
    return accepted, skipped


def reopen(db: Database, submission_id: int, user_id: int) -> bool:
    """取消確認：成績回到未確認，修改紀錄保留。"""
    with db.connect() as conn:
        deleted = conn.execute("DELETE FROM reviews WHERE submission_id = ?", (submission_id,)).rowcount
        if deleted:
            conn.execute(
                "INSERT INTO review_history (submission_id, user_id, action, created_at) VALUES (?, ?, 'reopen', ?)",
                (submission_id, user_id, now_text()),
            )
    return bool(deleted)


# ── 查詢 ────────────────────────────────────────────────

def get_review(db: Database, submission_id: int) -> dict | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT r.*, u.username FROM reviews r LEFT JOIN users u ON u.id = r.reviewed_by WHERE r.submission_id = ?",
            (submission_id,),
        ).fetchone()
    if row is None:
        return None
    review = dict(row)
    review["items"] = json.loads(review["items_json"])
    return review


def history(db: Database, submission_id: int) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT h.*, u.username FROM review_history h LEFT JOIN users u ON u.id = h.user_id"
            " WHERE h.submission_id = ? ORDER BY h.id DESC",
            (submission_id,),
        ).fetchall()
    return [dict(row, items=json.loads(row["items_json"]) if row["items_json"] else []) for row in rows]


def stale_reasons(review: dict | None, rubric: list[RubricItem], grade: dict | None) -> list[str]:
    """確認之後又有變動，需要再看一次的原因。"""
    if review is None:
        return []
    reasons = []
    if not matches_rubric(review["items"], rubric):
        reasons.append("評分標準在確認後改過，請重新確認分數")
    if grade and grade["status"] == "done" and grade["updated_at"] != review["ai_updated_at"]:
        reasons.append("AI 在確認後重新評分過，可以看一下新的建議")
    return reasons


def review_counts(db: Database, assignment_id: int) -> dict[str, int]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT r.status, COUNT(*) AS total FROM reviews r JOIN submissions s ON s.id = r.submission_id"
            " WHERE s.assignment_id = ? GROUP BY r.status",
            (assignment_id,),
        )
        return {row["status"]: row["total"] for row in rows}


# ── 信心分流 ────────────────────────────────────────────

PASS, CHECK = "pass", "check"
TRIAGE_LABELS = {PASS: "建議直接通過", CHECK: "優先人工檢查"}


def _warning_count(conn, submission_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM events WHERE submission_id = ? AND level != 'info'", (submission_id,)
    ).fetchone()[0]


def triage(grade: dict, warning_count: int) -> tuple[str, list[str]]:
    """AI 有把握、內容完整、沒有異常的作業建議直接通過；其他列為優先人工檢查，並說明原因。"""
    reasons = []
    if grade.get("confidence") != "high":
        reason = f"AI 信心{CONFIDENCE_LABELS.get(grade.get('confidence'), '不明')}"
        if grade.get("confidence_reason"):
            reason += f"：{grade['confidence_reason']}"
        reasons.append(reason)
    notes = grade.get("notes")
    if notes is None:
        notes = json.loads(grade.get("notes_json") or "[]")
    if notes:
        reasons.append("有部分內容沒有提供給 AI")
    issues = grade.get("issues")
    if issues is None:
        issues = json.loads(grade.get("issues_json") or "[]")
    if INJECTION_ISSUE in issues:
        reasons.append("作業內含對評分者的指示")
    if warning_count:
        reasons.append(f"有 {warning_count} 個需注意的項目")
    return (CHECK if reasons else PASS), reasons


def _pending(db: Database, assignment_id: int) -> list[dict]:
    """有 AI 建議但還沒確認的作業，附上分流結果；優先檢查的排前面。"""
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.account, g.confidence, g.confidence_reason, g.notes_json, g.issues_json,
                   (SELECT COUNT(*) FROM events e WHERE e.submission_id = s.id AND e.level != 'info') AS warning_count
            FROM submissions s
            JOIN grades g ON g.submission_id = s.id AND g.status = 'done'
            LEFT JOIN reviews r ON r.submission_id = s.id
            WHERE s.assignment_id = ? AND r.submission_id IS NULL
            ORDER BY s.id
            """,
            (assignment_id,),
        ).fetchall()
    result = []
    for row in rows:
        level, reasons = triage(dict(row), row["warning_count"])
        result.append({"id": row["id"], "account": row["account"], "triage": level, "reasons": reasons})
    return sorted(result, key=lambda item: item["triage"] == PASS)


def triage_map(db: Database, assignment_id: int) -> dict[int, dict]:
    """待確認作業的分流結果，key 是學生作業編號。"""
    return {item["id"]: item for item in _pending(db, assignment_id)}


def next_pending(db: Database, assignment_id: int, after_id: int = 0) -> int | None:
    """下一份待確認的作業：先看優先人工檢查的，再看建議直接通過的；到最後一份就從頭找。"""
    order = [item["id"] for item in _pending(db, assignment_id)]
    if after_id in order:
        position = order.index(after_id)
        order = order[position + 1:] + order[:position]
    return order[0] if order else None


def accept_triaged(db: Database, assignment_id: int, user_id: int, rubric: list[RubricItem]) -> tuple[int, int]:
    """一次接受所有「建議直接通過」的作業；回傳（接受數, 因評分標準不同而略過的數量）。"""
    from app.services.queries import get_grade

    notes = get_notes(db, assignment_id)
    accepted = skipped = 0
    for item in _pending(db, assignment_id):
        if item["triage"] != PASS:
            continue
        grade = get_grade(db, item["id"])
        if not matches_rubric(grade["items"], rubric):
            skipped += 1
            continue
        with db.connect() as conn:
            _accept(conn, item["id"], user_id, rubric, grade, notes, "triage_accept")
        accepted += 1
    return accepted, skipped


def triage_stats(db: Database, assignment_id: int) -> dict:
    """驗證信心分流用：確認時被列為「建議直接通過」的作業中，助教改了分數的有幾份。"""
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT r.triage, r.total_score, r.ai_total_score FROM reviews r
            JOIN submissions s ON s.id = r.submission_id
            WHERE s.assignment_id = ? AND r.triage IS NOT NULL
            """,
            (assignment_id,),
        ).fetchall()
    stats = {level: {"reviewed": 0, "changed": 0} for level in TRIAGE_LABELS}
    for row in rows:
        stats[row["triage"]]["reviewed"] += 1
        if not math.isclose(row["total_score"], row["ai_total_score"]):
            stats[row["triage"]]["changed"] += 1
    return stats
