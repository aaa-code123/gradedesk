"""個人錯誤紀錄：跨作業追蹤每位學生，找出反覆出現的問題。

學生用學號對應（TronClass 的「帳號」），只看目前使用者自己匯入的作業。
分數用助教確認的定案；還沒確認的用 AI 建議並標示。
同一個問題（寫法差異歸為同一個，見 review.issue_key）出現在 2 份以上作業就算「反覆出現」。
"""

import json
from collections import defaultdict
from dataclasses import dataclass, field

from app.db import Database
from app.services.review import issue_key

RECURRING_MIN = 2
WEAK_RATE = 0.6  # 某個評分項目得分率低於 60% 就列為弱項


@dataclass
class Work:
    assignment_id: int
    submission_id: int
    title: str
    course: str
    due_at: str | None
    status: str
    score: float | None = None
    max_score: float | None = None
    confirmed: bool = False
    issues: list[str] = field(default_factory=list)
    weak_items: list[str] = field(default_factory=list)

    @property
    def percent(self) -> float | None:
        return self.score / self.max_score * 100 if self.score is not None and self.max_score else None


@dataclass
class Recurring:
    label: str
    titles: list[str]


@dataclass
class StudentRecord:
    account: str
    name: str
    works: list[Work]
    recurring: list[Recurring]

    @property
    def submitted(self) -> int:
        return sum(1 for work in self.works if work.status == "已繳")

    @property
    def missing(self) -> int:
        return len(self.works) - self.submitted

    @property
    def average_percent(self) -> float | None:
        values = [work.percent for work in self.works if work.percent is not None]
        return sum(values) / len(values) if values else None


def _rows(db: Database, owner_id: int, account: str | None = None, course: tuple[str, str] | None = None):
    query = """
        SELECT s.id AS submission_id, s.account, s.name, s.status, a.id AS assignment_id, a.title,
               COALESCE(a.course_name, '') AS course, a.due_at,
               g.status AS grade_status, g.total_score AS ai_total, g.max_score AS ai_max, g.items_json AS ai_items,
               g.issues_json, r.total_score AS review_total, r.max_score AS review_max, r.items_json AS review_items
        FROM submissions s
        JOIN assignments a ON a.id = s.assignment_id
        LEFT JOIN grades g ON g.submission_id = s.id
        LEFT JOIN reviews r ON r.submission_id = s.id
        WHERE a.owner_id = ?
    """
    params: list = [owner_id]
    if account is not None:
        query += " AND s.account = ?"
        params.append(account)
    if course is not None:
        query += " AND COALESCE(a.course_name, '') = ? AND COALESCE(a.term, '') = ?"
        params.extend(course)
    query += " ORDER BY s.account, a.course_name, a.due_at, a.id"
    with db.connect() as conn:
        return conn.execute(query, params).fetchall()


def _work(row) -> Work:
    work = Work(row["assignment_id"], row["submission_id"], row["title"], row["course"], row["due_at"], row["status"])
    if row["review_total"] is not None:
        work.score, work.max_score, items = row["review_total"], row["review_max"], json.loads(row["review_items"])
        work.confirmed = True
    elif row["grade_status"] == "done":
        work.score, work.max_score, items = row["ai_total"], row["ai_max"], json.loads(row["ai_items"] or "[]")
    else:
        items = []
    work.weak_items = [item["title"] for item in items
                       if item.get("max_points") and item["score"] / item["max_points"] < WEAK_RATE]
    if row["grade_status"] == "done":
        work.issues = json.loads(row["issues_json"] or "[]")
    return work


def _record(account: str, rows) -> StudentRecord:
    works = [_work(row) for row in rows]
    seen: dict[str, dict] = defaultdict(lambda: {"label": "", "titles": [], "ids": set()})
    for work in works:
        for label in dict.fromkeys(work.issues):
            entry = seen[issue_key(label)]
            entry["label"] = entry["label"] or label
            if work.assignment_id not in entry["ids"]:  # 不同作業可能同名，用編號算
                entry["ids"].add(work.assignment_id)
                entry["titles"].append(work.title)
    recurring = sorted(
        (Recurring(entry["label"], entry["titles"]) for entry in seen.values() if len(entry["titles"]) >= RECURRING_MIN),
        key=lambda r: (-len(r.titles), r.label),
    )
    # 同一個學號在不同作業的姓名可能不同（例如改名），用最後一份的
    return StudentRecord(account, rows[-1]["name"], works, recurring)


def student_record(db: Database, owner_id: int, account: str) -> StudentRecord | None:
    rows = _rows(db, owner_id, account)
    return _record(account, rows) if rows else None


def course_options(db: Database, owner_id: int) -> list[tuple[str, str]]:
    """有作業的課程（課程名稱, 學期），給學生紀錄依課程篩選；沒填課程的是空字串。"""
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT COALESCE(course_name, '') AS name, COALESCE(term, '') AS term
            FROM assignments WHERE owner_id = ?
            ORDER BY name = '', term DESC, name
            """,
            (owner_id,),
        ).fetchall()
    return [(row["name"], row["term"]) for row in rows]


def all_students(db: Database, owner_id: int, course: tuple[str, str] | None = None) -> list[StudentRecord]:
    """反覆出現的問題多、缺交多的排前面。course 有值時只看那門課的作業。"""
    grouped: dict[str, list] = defaultdict(list)
    for row in _rows(db, owner_id, course=course):
        grouped[row["account"]].append(row)
    records = [_record(account, rows) for account, rows in grouped.items()]
    return sorted(records, key=lambda r: (-len(r.recurring), -r.missing, r.account))
