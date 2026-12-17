"""匯出成績 Excel：助教確認過的分數和評語，用來帶回 TronClass。

只有確認過的作業會填分數；還沒確認的留空並標示，避免把未經人工檢查的 AI 分數當成正式成績。
"""

import io
import json

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill

from app.db import Database, now_text
from app.services.review import REVIEW_LABELS, matches_rubric
from app.services.rubric import load_rubric, total_points

HEADER_FONT = Font(bold=True)
HEADER_FILL = PatternFill("solid", fgColor="E3ECFB")
WARN_FILL = PatternFill("solid", fgColor="FFF4D6")


def _clean(value):
    """移除 Excel 不接受的控制字元；以 = 開頭的文字強制存成文字，避免被當成公式執行。"""
    if not isinstance(value, str):
        return value
    return ILLEGAL_CHARACTERS_RE.sub("", value)


def _append(sheet, values: list, fill=None) -> None:
    sheet.append([_clean(value) for value in values])
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str) and cell.value.startswith("="):
            cell.data_type = "s"
        if fill:
            cell.fill = fill


def _header(sheet, titles: list[str], widths: list[int]) -> None:
    _append(sheet, titles)
    for cell, width in zip(sheet[1], widths):
        cell.font, cell.fill = HEADER_FONT, HEADER_FILL
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.freeze_panes = "A2"


def _rows(db: Database, assignment_id: int):
    with db.connect() as conn:
        return conn.execute(
            """
            SELECT s.account, s.name, s.status, g.status AS grade_status, g.total_score AS ai_total,
                   g.updated_at AS grade_updated_at, r.status AS review_status, r.total_score, r.max_score,
                   r.items_json, r.feedback, r.reviewed_at, r.ai_updated_at
            FROM submissions s
            LEFT JOIN grades g ON g.submission_id = s.id
            LEFT JOIN reviews r ON r.submission_id = s.id
            WHERE s.assignment_id = ?
            ORDER BY s.account
            """,
            (assignment_id,),
        ).fetchall()


def build_workbook(db: Database, assignment) -> tuple[bytes, dict]:
    """回傳（xlsx 內容, 統計）。"""
    rubric = load_rubric(db, assignment["id"])
    rows = _rows(db, assignment["id"])
    stats = {"total": len(rows), "reviewed": 0, "stale": 0, "pending": 0}

    book = Workbook()
    grades = book.active
    grades.title = "成績"
    _header(grades, ["帳號", "姓名", "繳交狀態", "成績", "滿分", "評語", "確認狀態", "確認時間", "AI 建議分數"],
            [14, 10, 10, 8, 8, 60, 14, 18, 12])

    details = book.create_sheet("評分明細")
    _header(details, ["帳號", "姓名", *[f"{r.title}（{r.max_points:g}）" for r in rubric], "總分"],
            [14, 10, *[14] * len(rubric), 8])

    for row in rows:
        ai_total = row["ai_total"] if row["grade_status"] == "done" else None
        if row["review_status"] is None:
            stats["pending"] += 1
            _append(grades, [row["account"], row["name"], row["status"], None, total_points(rubric) or None,
                             None, "未確認", None, ai_total], WARN_FILL)
            continue
        items = json.loads(row["items_json"])
        stale = not matches_rubric(items, rubric) or (
            row["grade_status"] == "done" and row["grade_updated_at"] != row["ai_updated_at"])
        stats["stale" if stale else "reviewed"] += 1
        label = "需重新確認" if stale else REVIEW_LABELS[row["review_status"]]
        _append(grades, [row["account"], row["name"], row["status"], row["total_score"], row["max_score"],
                         row["feedback"], label, row["reviewed_at"][:16].replace("T", " "), ai_total],
                WARN_FILL if stale else None)
        _append(details, [row["account"], row["name"], *[item["score"] for item in items], row["total_score"]])

    for cell in grades["F"][1:]:
        cell.alignment = Alignment(wrap_text=True, vertical="top")

    info = book.create_sheet("說明")
    info.column_dimensions["A"].width = 16
    info.column_dimensions["B"].width = 70
    for key, value in [
        ("作業", assignment["title"]),
        ("課程", assignment["course_name"] or ""),
        ("匯出時間", now_text()[:16].replace("T", " ")),
        ("學生數", stats["total"]),
        ("已確認", stats["reviewed"]),
        ("需重新確認", stats["stale"]),
        ("未確認", stats["pending"]),
        ("說明", "「成績」只填助教確認過的分數；未確認的留空，「AI 建議分數」僅供參考。"
                 "黃色列表示未確認或確認後評分標準、AI 建議有變動。"),
        ("帶回 TronClass", "匯入前請先在 TronClass 匯出目前成績備份；TronClass 的匯入格式以學校版本為準。"),
    ]:
        _append(info, [key, value])
    info["B8"].alignment = info["B9"].alignment = Alignment(wrap_text=True)

    output = io.BytesIO()
    book.save(output)
    return output.getvalue(), stats


# ── 匯出狀態：作業頁第 5 步「匯出成績」要不要打勾 ─────────────

def review_fingerprint(db: Database, assignment_id: int) -> str:
    """助教確認結果的指紋：任何一位的確認、分數或取消確認有變，指紋就不同。"""
    import hashlib
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT r.submission_id, r.status, r.total_score, r.reviewed_at FROM reviews r "
            "JOIN submissions s ON s.id = r.submission_id WHERE s.assignment_id = ? ORDER BY r.submission_id",
            (assignment_id,)).fetchall()
    return hashlib.sha256(repr([tuple(row) for row in rows]).encode("utf-8")).hexdigest()


def mark_exported(db: Database, assignment_id: int) -> None:
    from app.db import now_text
    fingerprint = review_fingerprint(db, assignment_id)
    with db.connect() as conn:
        conn.execute("UPDATE assignments SET grades_exported_at = ?, grades_exported_hash = ? WHERE id = ?",
                     (now_text(), fingerprint, assignment_id))


def export_state(db: Database, assignment) -> dict | None:
    """None：還沒匯出過；{"at": 時間, "current": 匯出後確認結果有沒有變}。"""
    if not assignment["grades_exported_at"]:
        return None
    return {"at": assignment["grades_exported_at"],
            "current": assignment["grades_exported_hash"] == review_fingerprint(db, assignment["id"])}
