"""評分一致性檢查：找出「同樣的問題卻扣了不同分數」的地方。

只比較問題標籤組合完全相同的作業（寫法差異歸為同一個，見 review.issue_key），
例如兩份都只有「缺少主鍵底線」，或兩份都沒標出問題。這樣的作業在同一個評分項目的扣分應該差不多，
差距達到配分的 SPREAD_SHARE 就列出來給助教看。

不比較問題組合不同的作業：一份作業還有其他問題時，扣分本來就可能比較多
（用虛構測試資料試過，比較「有同一個問題」的作業時，大部分列出的都是這種情況）。
已確認的作業用助教定案的分數，其餘用 AI 建議。系統只提示，不自動改分數。
"""

import json
from collections import Counter
from dataclasses import dataclass, field

from app.db import Database
from app.services.review import issue_key, matches_rubric
from app.services.rubric import RubricItem

SPREAD_SHARE = 0.25  # 扣分差距達到配分的 25% 才列出


@dataclass
class Member:
    id: int
    account: str
    name: str
    deduction: float
    confirmed: bool


@dataclass
class Inconsistency:
    labels: list[str]  # 這組作業共同的問題標籤；空的代表都沒標出問題
    item_title: str
    item_max: float
    members: list[Member] = field(default_factory=list)

    @property
    def lowest(self) -> float:
        return min(member.deduction for member in self.members)

    @property
    def highest(self) -> float:
        return max(member.deduction for member in self.members)

    @property
    def spread(self) -> float:
        return self.highest - self.lowest


def _scored_submissions(db: Database, assignment_id: int, rubric: list[RubricItem]) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.account, s.name, g.issues_json, g.items_json AS ai_items, r.items_json AS review_items
            FROM submissions s
            JOIN grades g ON g.submission_id = s.id AND g.status = 'done'
            LEFT JOIN reviews r ON r.submission_id = s.id
            WHERE s.assignment_id = ?
            ORDER BY s.id
            """,
            (assignment_id,),
        ).fetchall()
    result = []
    for row in rows:
        confirmed = row["review_items"] is not None
        items = json.loads(row["review_items"] if confirmed else row["ai_items"] or "[]")
        if not matches_rubric(items, rubric):
            continue  # 評分標準改過、還沒重評的作業不比
        labels = {}
        for label in json.loads(row["issues_json"] or "[]"):
            labels.setdefault(issue_key(label), label)
        result.append({
            "id": row["id"], "account": row["account"], "name": row["name"], "confirmed": confirmed, "labels": labels,
            "deductions": [round(rule.max_points - item["score"], 2) for rule, item in zip(rubric, items)],
        })
    return result


def find_inconsistencies(db: Database, assignment_id: int, rubric: list[RubricItem]) -> list[Inconsistency]:
    """回傳扣分差距大的地方，差距（佔配分比例）大的排前面。"""
    combos: dict[frozenset, list[dict]] = {}
    for submission in _scored_submissions(db, assignment_id, rubric):
        combos.setdefault(frozenset(submission["labels"]), []).append(submission)

    found = []
    for keys, members in combos.items():
        if len(members) < 2:
            continue
        # 標籤名稱用這組作業最常用的寫法
        names = [Counter(m["labels"][key] for m in members).most_common(1)[0][0] for key in sorted(keys)]
        for index, rule in enumerate(rubric):
            values = [m["deductions"][index] for m in members]
            if rule.max_points <= 0 or max(values) - min(values) < rule.max_points * SPREAD_SHARE:
                continue
            found.append(Inconsistency(names, rule.title, rule.max_points, sorted(
                (Member(m["id"], m["account"], m["name"], m["deductions"][index], m["confirmed"]) for m in members),
                key=lambda member: (member.deduction, member.account),
            )))
    return sorted(found, key=lambda f: (-f.spread / f.item_max, f.labels, f.item_title))
