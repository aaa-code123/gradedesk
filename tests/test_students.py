import json

from app.db import now_text
from app.services import queries
from app.services.importer import import_sample
from app.services.students import all_students, student_record


def _grade(db, submission_id, total, issues, items):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO grades (submission_id, status, total_score, max_score, confidence, feedback, issues_json,"
            " items_json, updated_at) VALUES (?, 'done', ?, 100, 'medium', 'f', ?, ?, ?)",
            (submission_id, total, json.dumps(issues, ensure_ascii=False), json.dumps(items), now_text()),
        )


def _two_assignments(db, uploads_dir, owner_id):
    first = import_sample(db, uploads_dir, owner_id)
    second = import_sample(db, uploads_dir, owner_id)
    sid = {a: {r["account"]: r["id"] for r in queries.list_submissions(db, a)} for a in (first, second)}
    items = [{"title": "完成度", "score": 20, "max_points": 60}, {"title": "正確性", "score": 40, "max_points": 40}]
    _grade(db, sid[first]["S11000001"], 60, ["缺少註解", "變數命名不清"], items)
    _grade(db, sid[second]["S11000001"], 80, ["缺少 註解"], items)  # 寫法不同算同一個問題
    _grade(db, sid[first]["S11000002"], 90, ["缺少註解"], items)
    return first, second


def test_recurring_issues_across_assignments(db, uploads_dir, user_id):
    _two_assignments(db, uploads_dir, user_id)
    record = student_record(db, user_id, "S11000001")
    assert len(record.works) == 2
    assert [(r.label, len(r.titles)) for r in record.recurring] == [("缺少註解", 2)]
    assert record.works[0].weak_items == ["完成度"]
    assert record.average_percent == 70
    assert student_record(db, user_id, "S11000002").recurring == []
    # 反覆出現問題多的排前面
    assert all_students(db, user_id)[0].account == "S11000001"


def test_only_own_assignments(db, uploads_dir, user_id):
    _two_assignments(db, uploads_dir, None)  # 不是這位使用者的作業
    assert student_record(db, user_id, "S11000001") is None
    assert all_students(db, user_id) == []


def test_student_pages(client, db, uploads_dir, user_id):
    _two_assignments(db, uploads_dir, user_id)
    listing = client.get("/students")
    assert listing.status_code == 200 and "缺少註解×2" in listing.text
    detail = client.get("/students/S11000001")
    assert detail.status_code == 200 and "反覆出現的問題" in detail.text and "AI 建議" in detail.text
    assert client.get("/students/NOPE").status_code == 404


def test_filter_students_by_course(client, db, uploads_dir, user_id):
    from app.services.students import course_options

    first, second = _two_assignments(db, uploads_dir, user_id)
    with db.connect() as conn:
        conn.execute("UPDATE assignments SET course_name = '資料庫', term = '115-1' WHERE id = ?", (first,))
        conn.execute("UPDATE assignments SET course_name = '網頁設計', term = '' WHERE id = ?", (second,))
    assert course_options(db, user_id) == [("資料庫", "115-1"), ("網頁設計", "")]
    records = all_students(db, user_id, ("資料庫", "115-1"))
    assert all(len(r.works) == 1 for r in records) and not any(r.recurring for r in records)
    page = client.get("/students", params={"course": "網頁設計", "term": ""}).text
    assert "網頁設計 的學生" in page and 'aria-current="page">網頁設計' in page
    # 不存在的課程就顯示全部
    assert "全部學生" in client.get("/students", params={"course": "沒有這門課"}).text
