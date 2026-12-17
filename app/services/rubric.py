"""評分標準：每行一個項目，格式「項目名稱｜配分｜評分說明」。"""

import re
from dataclasses import dataclass

from app.db import Database

MAX_ITEMS = 20
MAX_POINTS = 1000
_SEPARATOR = re.compile(r"[|｜]")
_POINTS = re.compile(r"^(\d+(?:\.\d+)?)\s*分?$")

TEMPLATE = """完成度｜40｜作業要求的項目是否都有完成
正確性｜40｜內容、程式或查詢結果是否正確
呈現與說明｜20｜排版清楚、有適當的說明"""


class RubricError(ValueError):
    """評分標準格式錯誤。訊息會直接顯示給使用者。"""


@dataclass(frozen=True)
class RubricItem:
    title: str
    max_points: float
    criteria: str = ""


def _format_points(points: float) -> str:
    return f"{points:g}"


def parse_rubric_text(text: str) -> list[RubricItem]:
    items = []
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        fields = [field.strip() for field in _SEPARATOR.split(line, maxsplit=2)]
        if len(fields) < 2:
            raise RubricError(f"第 {number} 行少了配分，格式是「項目名稱｜配分｜評分說明」")
        title, points_text = fields[0], fields[1]
        criteria = fields[2] if len(fields) > 2 else ""
        if not title:
            raise RubricError(f"第 {number} 行沒有項目名稱")
        match = _POINTS.match(points_text)
        if not match:
            raise RubricError(f"第 {number} 行的配分「{points_text}」不是數字")
        points = float(match.group(1))
        if not 0 < points <= MAX_POINTS:
            raise RubricError(f"第 {number} 行的配分要大於 0、最多 {MAX_POINTS}")
        items.append(RubricItem(title, points, criteria))
    if not items:
        raise RubricError("請至少輸入一個評分項目")
    if len(items) > MAX_ITEMS:
        raise RubricError(f"評分項目最多 {MAX_ITEMS} 個")
    return items


def format_rubric_text(items: list[RubricItem]) -> str:
    lines = []
    for item in items:
        line = f"{item.title}｜{_format_points(item.max_points)}"
        lines.append(f"{line}｜{item.criteria}" if item.criteria else line)
    return "\n".join(lines)


def total_points(items: list[RubricItem]) -> float:
    return sum(item.max_points for item in items)


def load_rubric(db: Database, assignment_id: int) -> list[RubricItem]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT title, max_points, criteria FROM rubric_items WHERE assignment_id = ? ORDER BY position",
            (assignment_id,),
        ).fetchall()
    return [RubricItem(row["title"], row["max_points"], row["criteria"]) for row in rows]


def save_rubric(db: Database, assignment_id: int, instructions: str, items: list[RubricItem],
                hint_feedback: bool | None = None) -> None:
    """hint_feedback 是 None 時不改原本的設定。"""
    with db.connect() as conn:
        conn.execute("UPDATE assignments SET instructions = ? WHERE id = ?", (instructions.strip() or None, assignment_id))
        if hint_feedback is not None:
            conn.execute("UPDATE assignments SET hint_feedback = ? WHERE id = ?", (int(hint_feedback), assignment_id))
        conn.execute("DELETE FROM rubric_items WHERE assignment_id = ?", (assignment_id,))
        conn.executemany(
            "INSERT INTO rubric_items (assignment_id, position, title, max_points, criteria) VALUES (?, ?, ?, ?, ?)",
            [(assignment_id, position, item.title, item.max_points, item.criteria) for position, item in enumerate(items, start=1)],
        )
