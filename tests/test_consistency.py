import json

from app.db import now_text
from app.services import queries
from app.services.consistency import find_inconsistencies
from app.services.importer import import_sample
from app.services.review import save_review
from app.services.rubric import RubricItem, save_rubric

RUBRIC = [RubricItem("查詢正確", 40), RubricItem("排序", 20)]


def _setup(db, uploads_dir, grades):
    """grades：{學號: (各項分數, 問題標籤)}"""
    assignment_id = import_sample(db, uploads_dir)
    save_rubric(db, assignment_id, "x", RUBRIC)
    ids = {}
    with db.connect() as conn:
        for row in queries.list_submissions(db, assignment_id):
            if row["account"] not in grades:
                continue
            scores, issues = grades[row["account"]]
            items = [{"index": i + 1, "title": r.title, "score": s, "max_points": r.max_points, "reason": ""}
                     for i, (r, s) in enumerate(zip(RUBRIC, scores))]
            conn.execute(
                "INSERT INTO grades (submission_id, status, total_score, max_score, confidence, feedback, issues_json,"
                " items_json, updated_at) VALUES (?, 'done', ?, 60, 'medium', 'f', ?, ?, ?)",
                (row["id"], sum(scores), json.dumps(issues, ensure_ascii=False), json.dumps(items), now_text()),
            )
            ids[row["account"]] = row["id"]
    return assignment_id, ids


def test_same_issue_combination_with_different_deduction_is_flagged(db, uploads_dir):
    assignment_id, ids = _setup(db, uploads_dir, {
        "S11000001": ([40, 18], ["缺少 ORDER BY"]),
        "S11000002": ([40, 5], ["缺少ORDER BY"]),  # 寫法不同算同一個問題
        "S11000003": ([40, 15], ["缺少 order by"]),
        "S11000004": ([40, 20], []),
        "S11000005": ([30, 20], ["WHERE 條件錯"]),
    })
    found = find_inconsistencies(db, assignment_id, RUBRIC)
    assert len(found) == 1
    flag = found[0]
    assert flag.item_title == "排序" and flag.labels == ["缺少 ORDER BY"]
    assert (flag.lowest, flag.highest) == (2, 15)
    assert [m.account for m in flag.members] == ["S11000001", "S11000003", "S11000002"]


def test_different_combinations_are_not_compared(db, uploads_dir):
    assignment_id, _ = _setup(db, uploads_dir, {
        "S11000001": ([40, 15], ["缺少 ORDER BY"]),
        "S11000002": ([10, 0], ["缺少 ORDER BY", "WHERE 條件錯", "沒有 JOIN"]),  # 還有其他問題，扣得多是合理的
        "S11000003": ([40, 16], ["缺少 ORDER BY"]),
        "S11000004": ([39, 20], ["只有一份的問題"]),
    })
    assert find_inconsistencies(db, assignment_id, RUBRIC) == []


def test_no_issue_submissions_are_compared_too(db, uploads_dir):
    assignment_id, _ = _setup(db, uploads_dir, {
        "S11000001": ([40, 20], []),
        "S11000002": ([28, 20], []),  # AI 沒標出問題卻扣了 12 分
    })
    flag = find_inconsistencies(db, assignment_id, RUBRIC)[0]
    assert flag.labels == [] and flag.item_title == "查詢正確" and flag.spread == 12


def test_confirmed_scores_are_used(db, uploads_dir, user_id):
    assignment_id, ids = _setup(db, uploads_dir, {
        "S11000001": ([40, 15], ["缺少 ORDER BY"]),
        "S11000002": ([40, 14], ["缺少 ORDER BY"]),
    })
    assert find_inconsistencies(db, assignment_id, RUBRIC) == []
    save_review(db, ids["S11000002"], user_id, RUBRIC, [40, 2], "再加油", queries.get_grade(db, ids["S11000002"]), {})
    flag = find_inconsistencies(db, assignment_id, RUBRIC)[0]
    assert next(m for m in flag.members if m.account == "S11000002").confirmed
    # 評分標準改了、分數對不上的作業不比
    assert find_inconsistencies(db, assignment_id, [RubricItem("別的", 60)]) == []


def test_groups_page_shows_inconsistency(client, db, uploads_dir):
    response = client.post("/samples", follow_redirects=False)
    assignment_id = int(response.headers["location"].rsplit("/", 1)[1])
    save_rubric(db, assignment_id, "x", RUBRIC)
    with db.connect() as conn:
        for account, sort_score in (("S11000001", 18), ("S11000002", 5)):
            sid = next(r["id"] for r in queries.list_submissions(db, assignment_id) if r["account"] == account)
            items = [{"title": "查詢正確", "score": 40, "max_points": 40}, {"title": "排序", "score": sort_score, "max_points": 20}]
            conn.execute("INSERT INTO grades (submission_id, status, total_score, max_score, confidence, feedback,"
                         " issues_json, items_json, updated_at) VALUES (?, 'done', ?, 60, 'high', 'f', ?, ?, ?)",
                         (sid, 40 + sort_score, '["缺少 ORDER BY"]', json.dumps(items), now_text()))
    page = client.get(f"/assignments/{assignment_id}/groups").text
    assert "評分一致性檢查" in page and "扣 2.0～15.0 分" in page and "AI 建議</span>" in page
    assert "1 處扣分不一致" in client.get(f"/assignments/{assignment_id}").text
