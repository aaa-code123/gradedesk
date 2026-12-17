"""全班錯誤分析：分數分布、各評分項目得分率、常見問題。給分析頁和檢討簡報共用。

分數優先用助教確認過的成績，還沒確認的用 AI 建議，並標示各有幾份。
結果只有統計數字和問題標籤，不含學號、姓名，可以直接放進給全班看的簡報。
"""

import json
import statistics
from dataclasses import dataclass, field

from app.db import Database
from app.services.review import issue_groups, matches_rubric
from app.services.rubric import load_rubric

BINS = 10  # 依滿分百分比分成 0–9、10–19 … 90–100


@dataclass
class ItemStat:
    title: str
    max_points: float
    average: float
    count: int

    @property
    def rate(self) -> float:
        return self.average / self.max_points if self.max_points else 0.0


@dataclass
class IssueStat:
    label: str
    count: int
    share: float
    note: str


@dataclass
class ClassAnalysis:
    students: int = 0
    submitted: int = 0
    scored: int = 0
    reviewed: int = 0
    ai_only: int = 0
    max_score: float = 0.0
    mean: float | None = None
    median: float | None = None
    stdev: float | None = None
    highest: float | None = None
    lowest: float | None = None
    histogram: list[dict] = field(default_factory=list)
    items: list[ItemStat] = field(default_factory=list)
    issues: list[IssueStat] = field(default_factory=list)

    @property
    def weakest(self) -> list[ItemStat]:
        """得分率最低的項目（最多 2 個，得分率 80% 以上的不算）。"""
        return [item for item in sorted(self.items, key=lambda i: i.rate) if item.rate < 0.8][:2]


def class_analysis(db: Database, assignment_id: int, top_issues: int = 8) -> ClassAnalysis:
    rubric = load_rubric(db, assignment_id)
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT s.status, g.status AS grade_status, g.total_score AS ai_total, g.max_score AS ai_max,
                   g.items_json AS ai_items, r.total_score AS review_total, r.max_score AS review_max,
                   r.items_json AS review_items
            FROM submissions s
            LEFT JOIN grades g ON g.submission_id = s.id
            LEFT JOIN reviews r ON r.submission_id = s.id
            WHERE s.assignment_id = ?
            """,
            (assignment_id,),
        ).fetchall()

    result = ClassAnalysis(students=len(rows), submitted=sum(1 for row in rows if row["status"] == "已繳"))
    percents, totals = [], []
    item_scores: list[list[float]] = [[] for _ in rubric]
    for row in rows:
        if row["review_total"] is not None:
            total, maximum, items = row["review_total"], row["review_max"], json.loads(row["review_items"])
            result.reviewed += 1
        elif row["grade_status"] == "done":
            total, maximum, items = row["ai_total"], row["ai_max"], json.loads(row["ai_items"])
            result.ai_only += 1
        else:
            continue
        totals.append(total)
        percents.append(total / maximum * 100 if maximum else 0.0)
        if matches_rubric(items, rubric):
            for index, item in enumerate(items):
                item_scores[index].append(item["score"])

    result.scored = len(totals)
    result.max_score = sum(item.max_points for item in rubric)
    if totals:
        result.mean = statistics.fmean(totals)
        result.median = statistics.median(totals)
        result.stdev = statistics.pstdev(totals)
        result.highest, result.lowest = max(totals), min(totals)

    counts = [0] * BINS
    for percent in percents:
        counts[min(int(percent // (100 / BINS)), BINS - 1)] += 1
    step = 100 // BINS
    result.histogram = [
        {"label": f"{i * step}–{i * step + step - 1}" if i < BINS - 1 else f"{i * step}–100", "count": count}
        for i, count in enumerate(counts)
    ]
    result.items = [
        ItemStat(rule.title, rule.max_points, statistics.fmean(scores), len(scores))
        for rule, scores in zip(rubric, item_scores) if scores
    ]

    groups, _ = issue_groups(db, assignment_id)
    graded = sum(1 for row in rows if row["grade_status"] == "done")
    result.issues = [
        IssueStat(group.label, len(group.members), len(group.members) / graded if graded else 0.0, group.note)
        for group in groups[:top_issues]
    ]
    return result
