"""助教確認：錯誤分群、整群評語、確認與修改、修改紀錄、匯出成績。"""

import io
import json
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.db import now_text
from app.services import auth, export, queries
from app.services import review as reviews
from app.services.importer import import_sample
from app.services.rubric import RubricItem, load_rubric, save_rubric
from tests.conftest import PASSWORD, signup

RUBRIC = [RubricItem("完成度", 60), RubricItem("正確性", 40)]


def _set_grade(db, submission_id, scores=(50, 30), issues=(), feedback="做得好", updated_at=None, rubric=RUBRIC):
    items = [{"index": i, "title": r.title, "max_points": r.max_points, "score": s, "reason": "r"}
             for i, (r, s) in enumerate(zip(rubric, scores), start=1)]
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO grades (submission_id, status, total_score, max_score, confidence, feedback,
                                issues_json, items_json, notes_json, updated_at)
            VALUES (?, 'done', ?, ?, 'high', ?, ?, ?, '[]', ?)
            ON CONFLICT (submission_id) DO UPDATE SET total_score = excluded.total_score,
                feedback = excluded.feedback, issues_json = excluded.issues_json,
                items_json = excluded.items_json, updated_at = excluded.updated_at
            """,
            (submission_id, sum(scores), sum(r.max_points for r in rubric), feedback,
             json.dumps(list(issues), ensure_ascii=False), json.dumps(items, ensure_ascii=False),
             updated_at or now_text()),
        )
    return queries.get_grade(db, submission_id)


@pytest.fixture
def setup(db, uploads_dir):
    user_id = auth.create_user(db, "teacher", PASSWORD)
    assignment_id = import_sample(db, uploads_dir, owner_id=user_id)
    save_rubric(db, assignment_id, "", RUBRIC)
    ids = [row["id"] for row in queries.list_submissions(db, assignment_id)]
    return user_id, assignment_id, ids


# ── 錯誤分群 ────────────────────────────────────────────

@pytest.mark.parametrize("a, b", [
    ("缺少標題", "缺少 標題。"),
    ("缺少ORDER BY", "缺少 order by"),
    ("ＳＱＬ語法錯誤", "SQL 語法錯誤"),
])
def test_issue_key_ignores_spacing_case_and_width(a, b):
    assert reviews.issue_key(a) == reviews.issue_key(b)
    assert reviews.issue_key("缺少標題") != reviews.issue_key("缺少圖片")
    assert reviews.issue_key("!!!") == "!!!"


def test_issue_groups(db, setup):
    user_id, assignment_id, ids = setup
    _set_grade(db, ids[0], issues=["缺少標題", "格式不一致"])
    _set_grade(db, ids[1], issues=["缺少 標題"])
    _set_grade(db, ids[2], issues=["缺少標題", "缺少標題。"])  # 同一份重複的標籤只算一次
    _set_grade(db, ids[3], issues=[])
    groups, no_issues = reviews.issue_groups(db, assignment_id)
    assert [(g.label, len(g.members)) for g in groups] == [("缺少標題", 3), ("格式不一致", 1)]
    assert [row["id"] for row in no_issues] == [ids[3]]
    assert groups[0].pending == 3


def test_group_note_and_suggested_feedback(db, setup):
    user_id, assignment_id, ids = setup
    grade = _set_grade(db, ids[0], issues=["缺少標題", "格式不一致"], feedback="整體不錯")
    key = reviews.issue_key("缺少標題")
    reviews.save_group_note(db, assignment_id, key, "缺少標題", "  記得加上 title。 ", user_id)
    notes = reviews.get_notes(db, assignment_id)
    assert notes == {key: "記得加上 title。"}
    assert reviews.suggested_feedback(grade, notes) == "整體不錯\n\n記得加上 title。"

    reviews.save_group_note(db, assignment_id, key, "缺少標題", "改過的", user_id)
    assert reviews.get_notes(db, assignment_id)[key] == "改過的"
    reviews.save_group_note(db, assignment_id, key, "缺少標題", "   ", user_id)
    assert reviews.get_notes(db, assignment_id) == {}
    with pytest.raises(reviews.ReviewError):
        reviews.save_group_note(db, assignment_id, key, "缺少標題", "x" * (reviews.MAX_NOTE_CHARS + 1), user_id)
    assert reviews.suggested_feedback(None, notes) == ""


# ── 確認與修改 ──────────────────────────────────────────

@pytest.mark.parametrize("values, message", [
    (["50"], "數量"),
    (["", "30"], "還沒填分數"),
    (["五十", "30"], "不是數字"),
    (["nan", "30"], "0～60"),
    (["61", "30"], "0～60"),
    (["50", "-1"], "0～40"),
])
def test_parse_scores_rejects_bad_input(values, message):
    with pytest.raises(reviews.ReviewError, match=message):
        reviews.parse_scores(RUBRIC, values)


def test_parse_scores():
    assert reviews.parse_scores(RUBRIC, [" 59.5 ", "0"]) == [59.5, 0]


def test_save_review_statuses_and_history(db, setup):
    user_id, assignment_id, ids = setup
    grade = _set_grade(db, ids[0], scores=(50, 30), feedback="做得好")
    notes = {}
    assert reviews.save_review(db, ids[0], user_id, RUBRIC, [50, 30], "做得好\r\n", grade, notes) == reviews.ACCEPTED
    assert reviews.save_review(db, ids[0], user_id, RUBRIC, [55, 30], "做得好", grade, notes) == reviews.MODIFIED
    assert reviews.save_review(db, ids[0], user_id, RUBRIC, [50, 30], "改了評語", grade, notes) == reviews.MODIFIED
    review = reviews.get_review(db, ids[0])
    assert review["total_score"] == 80 and review["max_score"] == 100 and review["ai_total_score"] == 80
    assert review["feedback"] == "改了評語" and review["username"] == "teacher"
    assert [h["action"] for h in reviews.history(db, ids[0])] == ["modified", "modified", "accepted"]

    assert reviews.save_review(db, ids[1], user_id, RUBRIC, [10, 10], "", None, notes) == reviews.MANUAL
    assert reviews.get_review(db, ids[1])["ai_total_score"] is None

    with pytest.raises(reviews.ReviewError, match="評分標準"):
        reviews.save_review(db, ids[2], user_id, [], [], "", None, notes)
    with pytest.raises(reviews.ReviewError, match="最多"):
        reviews.save_review(db, ids[2], user_id, RUBRIC, [1, 1], "x" * 5000, None, notes)


def test_accept_ai(db, setup):
    user_id, assignment_id, ids = setup
    with pytest.raises(reviews.ReviewError, match="還沒有 AI 建議"):
        reviews.accept_ai(db, ids[0], user_id, RUBRIC, None, {})
    grade = _set_grade(db, ids[0], scores=(45, 35), issues=["缺少標題"], feedback="AI 評語")
    notes = {reviews.issue_key("缺少標題"): "整群評語"}
    reviews.accept_ai(db, ids[0], user_id, RUBRIC, grade, notes)
    review = reviews.get_review(db, ids[0])
    assert review["status"] == reviews.ACCEPTED and review["total_score"] == 80
    assert review["feedback"] == "AI 評語\n\n整群評語"

    with pytest.raises(reviews.ReviewError, match="舊的評分標準"):
        reviews.accept_ai(db, ids[0], user_id, [RubricItem("完成度", 100)], grade, notes)


def test_accept_group_only_touches_pending(db, setup):
    user_id, assignment_id, ids = setup
    for submission_id in ids[:3]:
        _set_grade(db, submission_id, issues=["缺少標題"])
    reviews.save_review(db, ids[0], user_id, RUBRIC, [1, 1], "已經改過", queries.get_grade(db, ids[0]), {})
    # 用舊評分標準評的作業不會被整群接受
    _set_grade(db, ids[2], issues=["缺少標題"], scores=(90,), rubric=[RubricItem("完成度", 100)])
    accepted, skipped = reviews.accept_group(db, assignment_id, reviews.issue_key("缺少標題"), user_id, RUBRIC)
    assert (accepted, skipped) == (1, 1)
    assert reviews.get_review(db, ids[0])["feedback"] == "已經改過"
    assert reviews.history(db, ids[1])[0]["action"] == "group_accept"
    assert reviews.get_review(db, ids[2]) is None
    with pytest.raises(reviews.ReviewError):
        reviews.accept_group(db, assignment_id, "不存在", user_id, RUBRIC)


def test_reopen_keeps_history(db, setup):
    user_id, assignment_id, ids = setup
    reviews.save_review(db, ids[0], user_id, RUBRIC, [1, 1], "", None, {})
    assert reviews.reopen(db, ids[0], user_id) is True
    assert reviews.get_review(db, ids[0]) is None
    assert [h["action"] for h in reviews.history(db, ids[0])] == ["reopen", "manual"]
    assert reviews.reopen(db, ids[0], user_id) is False


def test_stale_reasons(db, setup):
    user_id, assignment_id, ids = setup
    grade = _set_grade(db, ids[0], updated_at="2026-12-15T10:00:00+08:00")
    reviews.accept_ai(db, ids[0], user_id, RUBRIC, grade, {})
    review = reviews.get_review(db, ids[0])
    assert reviews.stale_reasons(review, RUBRIC, grade) == []
    assert reviews.stale_reasons(None, RUBRIC, grade) == []
    newer = _set_grade(db, ids[0], updated_at="2026-12-15T11:00:00+08:00")
    assert reviews.stale_reasons(review, RUBRIC, newer) == ["AI 在確認後重新評分過，可以看一下新的建議"]
    assert reviews.stale_reasons(review, [RubricItem("完成度", 100)], grade) == ["評分標準在確認後改過，請重新確認分數"]


def test_next_pending_and_counts(db, setup):
    user_id, assignment_id, ids = setup
    assert reviews.next_pending(db, assignment_id) is None
    for submission_id in ids[:3]:
        _set_grade(db, submission_id)
    assert reviews.next_pending(db, assignment_id) == ids[0]
    assert reviews.next_pending(db, assignment_id, ids[1]) == ids[2]
    assert reviews.next_pending(db, assignment_id, ids[2]) == ids[0]  # 從頭找
    reviews.accept_ai(db, ids[0], user_id, RUBRIC, queries.get_grade(db, ids[0]), {})
    reviews.save_review(db, ids[5], user_id, RUBRIC, [0, 0], "", None, {})
    assert reviews.next_pending(db, assignment_id, ids[2]) == ids[1]
    assert reviews.review_counts(db, assignment_id) == {"accepted": 1, "manual": 1}


# ── 匯出 ────────────────────────────────────────────────

def test_export_workbook(db, setup):
    user_id, assignment_id, ids = setup
    with db.connect() as conn:
        conn.execute("UPDATE submissions SET name = ? WHERE id = ?", ("=HYPERLINK(\"http://x\")", ids[0]))
    grade = _set_grade(db, ids[0])
    reviews.save_review(db, ids[0], user_id, RUBRIC, [55, 35], "評語\x07有控制字元", grade, {})
    stale_grade = _set_grade(db, ids[1])
    reviews.accept_ai(db, ids[1], user_id, RUBRIC, stale_grade, {})
    _set_grade(db, ids[1], updated_at="2099-01-01T00:00:00+08:00")  # 確認後 AI 又重新評分
    _set_grade(db, ids[2], scores=(10, 10))

    content, stats = export.build_workbook(db, queries.get_assignment(db, assignment_id))
    assert stats == {"total": 7, "reviewed": 1, "stale": 1, "pending": 5}
    book = load_workbook(io.BytesIO(content))
    assert book.sheetnames == ["成績", "評分明細", "說明"]
    rows = {row[0]: row for row in book["成績"].iter_rows(min_row=2, values_only=True)}
    first = rows["S11000001"]
    assert first[1] == "=HYPERLINK(\"http://x\")" and first[3] == 90 and first[4] == 100
    assert first[5] == "評語有控制字元" and first[6] == "已修改"
    assert book["成績"]["B2"].data_type == "s"  # 不會被當成公式
    assert rows["S11000002"][6] == "需重新確認"
    assert rows["S11000003"][3] is None and rows["S11000003"][6] == "未確認" and rows["S11000003"][8] == 20
    details = list(book["評分明細"].iter_rows(values_only=True))
    assert details[0] == ("帳號", "姓名", "完成度（60）", "正確性（40）", "總分")
    assert details[1][2:] == (55, 35, 90)


# ── 頁面 ────────────────────────────────────────────────

@pytest.fixture
def graded(client, app):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜60\n正確性｜40"})
    client.post(f"{location}/grade")
    service = app.state.grading
    service.min_interval = 0
    while service.process_next():
        pass
    assignment_id = int(location.rsplit("/", 1)[1])
    done = [s["id"] for s in queries.list_submissions(app.state.db, assignment_id) if s["grade_status"] == "done"]
    return location, assignment_id, done


def test_review_flow(client, app, graded):
    location, assignment_id, done = graded
    db = app.state.db
    # 逐份確認依分流順序（優先人工檢查的先），不是依編號
    order = [item["id"] for item in reviews._pending(db, assignment_id)]
    assert sorted(order) == done
    done = order
    page = client.get(location).text
    assert "目前沒有學生有逐行註解或畫記" in page  # 沒有註解時批改檔下載停用，不會按了才跳警告
    assert "已確認 <strong>0</strong>" in page and f"tool-tile primary\" href=\"/assignments/{assignment_id}/submissions/{done[0]}\"" in page

    page = client.get(f"{location}/submissions/{done[0]}").text
    assert "助教確認" in page and "直接接受 AI 建議" in page and 'name="score_2"' in page

    response = client.post(f"{location}/submissions/{done[0]}/review", data={"action": "accept"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith(f"{location}/submissions/{done[1]}?message=")
    assert reviews.get_review(db, done[0])["status"] == reviews.ACCEPTED
    # 下一份的頁面上可以回到剛剛確認的那份
    assert f"prev={done[0]}" in response.headers["location"]
    page = client.get(response.headers["location"]).text
    assert "回到剛剛確認的" in page and f"/submissions/{done[0]}\"" in page

    response = client.post(f"{location}/submissions/{done[1]}/review",
                           data={"action": "save", "score_1": "99", "score_2": "10", "feedback": "我的評語"})
    assert response.status_code == 400 and "0～60" in response.text and 'value="99"' in response.text
    assert "我的評語" in response.text

    response = client.post(f"{location}/submissions/{done[1]}/review",
                           data={"action": "save", "score_1": "60", "score_2": "40", "feedback": "滿分"})
    assert "已儲存（已修改）" in response.text
    review = reviews.get_review(db, done[1])
    assert review["status"] == reviews.MODIFIED and review["total_score"] == 100

    page = client.get(f"{location}/submissions/{done[1]}").text
    assert "修改紀錄" in page and "修改後確認" in page and "取消確認" in page
    client.post(f"{location}/submissions/{done[1]}/review/reopen")
    assert reviews.get_review(db, done[1]) is None
    assert "取消確認" in client.get(f"{location}/submissions/{done[1]}").text  # 紀錄還在

    # 全部確認完後回到作業頁
    for submission_id in done[1:]:
        last = client.post(f"{location}/submissions/{submission_id}/review", data={"action": "accept"},
                           follow_redirects=False)
    assert last.headers["location"].startswith(f"{location}?message=")
    assert "都確認完了" in client.get(last.headers["location"]).text


def test_manual_review_without_ai(client, app):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    submission_id = queries.list_submissions(app.state.db, assignment_id)[0]["id"]
    page = client.get(f"{location}/submissions/{submission_id}").text
    assert "還沒設定評分標準" in page
    client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜100"})
    page = client.get(f"{location}/submissions/{submission_id}").text
    assert "直接接受 AI 建議" not in page
    response = client.post(f"{location}/submissions/{submission_id}/review", data={"action": "accept"})
    assert response.status_code == 400 and "還沒有 AI 建議" in response.text
    client.post(f"{location}/submissions/{submission_id}/review", data={"score_1": "70", "feedback": ""})
    assert reviews.get_review(app.state.db, submission_id)["status"] == reviews.MANUAL


def test_groups_page(client, app, graded):
    location, assignment_id, done = graded
    db = app.state.db
    groups, no_issues = reviews.issue_groups(db, assignment_id)
    assert groups and sum(len(g.members) for g in groups) + len(no_issues) >= len(done)
    group = groups[0]
    page = client.get(f"{location}/groups").text
    assert "錯誤分群" in page and group.label in page

    response = client.post(f"{location}/groups/note", data={"key": group.key, "note": "整群評語內容"},
                           follow_redirects=False)
    assert response.status_code == 303 and "#g-" in response.headers["location"]
    assert "整群評語內容" in client.get(response.headers["location"]).text
    member = group.members[0]["id"]
    assert "整群評語內容" in client.get(f"{location}/submissions/{member}").text  # 自動帶入評語

    response = client.post(f"{location}/groups/note", data={"key": "不存在", "note": "x"})
    assert "找不到這個問題分群" in response.text

    response = client.post(f"{location}/groups/accept", data={"key": group.key})
    assert f"已接受 {len(group.members)} 份" in response.text
    assert all(reviews.get_review(db, m["id"])["feedback"].endswith("整群評語內容") for m in group.members)
    assert "找不到" in client.post(f"{location}/groups/accept", data={"key": "不存在"}).text


def test_export_download(client, app, graded):
    location, assignment_id, done = graded
    client.post(f"{location}/submissions/{done[0]}/review", data={"action": "accept"})
    response = client.get(f"{location}/export.xlsx")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    disposition = response.headers["content-disposition"]
    assert "attachment" in disposition and "_成績.xlsx" in unquote(disposition)
    book = load_workbook(io.BytesIO(response.content))
    statuses = [row[6] for row in book["成績"].iter_rows(min_row=2, values_only=True)]
    assert statuses.count("已確認") == 1 and statuses.count("未確認") == 6


def test_other_users_cannot_review_or_export(app, client, graded):
    location, assignment_id, done = graded
    with TestClient(app) as other:
        signup(other, "someone_else")
        assert other.get(f"{location}/export.xlsx").status_code == 404
        assert other.get(f"{location}/groups").status_code == 404
        assert other.post(f"{location}/submissions/{done[0]}/review", data={"action": "accept"}).status_code == 404
    assert reviews.get_review(app.state.db, done[0]) is None
    assert client.post(f"{location}/submissions/999999/review", data={"action": "accept"}).status_code == 404


def test_rubric_change_marks_review_stale(client, app, graded):
    location, assignment_id, done = graded
    client.post(f"{location}/submissions/{done[0]}/review", data={"action": "accept"})
    client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜100"})
    assert load_rubric(app.state.db, assignment_id)[0].max_points == 100
    page = client.get(f"{location}/submissions/{done[0]}").text
    assert "評分標準在確認後改過" in page and "直接接受 AI 建議" not in page


def test_previous_next_student_without_saving(client, app, graded):
    location, assignment_id, done = graded
    db = app.state.db
    rows = sorted(queries.list_submissions(db, assignment_id), key=lambda r: r["account"])
    submitted = [r for r in rows if r["status"] == "已繳"]
    middle = submitted[1]
    page = client.get(f"{location}/submissions/{middle['id']}").text
    assert "上一位" in page and "下一位" in page and f"第 2／{len(submitted)} 位" in page
    assert f"/submissions/{submitted[0]['id']}\" data-leave-check rel=\"prev\"" in page
    assert f"/submissions/{submitted[2]['id']}\" data-leave-check rel=\"next\"" in page
    assert "data-unsaved-guard" in page  # 改了沒存要離開時，瀏覽器會先問
    first = client.get(f"{location}/submissions/{submitted[0]['id']}").text
    assert 'aria-disabled="true">' in first  # 第一位沒有上一位
    # 作業頁：助教確認只算已繳的作業
    page = client.get(location).text
    missing = len(rows) - len(submitted)
    assert f"已確認 <strong>0</strong>／{len(submitted)} 份已繳" in page
    if missing:
        assert f"未繳 {missing} 位不用確認" in page


def test_export_step_is_done_until_reviews_change(client, app, graded):
    location, assignment_id, done = graded
    assert "Excel、批改檔" in client.get(location).text  # 還沒匯出
    client.post(f"{location}/submissions/{done[0]}/review", data={"action": "accept"})
    assert client.get(f"{location}/export.xlsx").status_code == 200
    page = client.get(location).text
    assert "已匯出 " in page and "匯出後有修改" not in page
    # 匯出後又確認或改了分數：要重新匯出
    client.post(f"{location}/submissions/{done[1]}/review", data={"action": "accept"})
    assert "匯出後有修改" in client.get(location).text
    client.get(f"{location}/export.xlsx")
    assert "匯出後有修改" not in client.get(location).text
    client.post(f"{location}/submissions/{done[1]}/review/reopen")  # 取消確認也算有變
    assert "匯出後有修改" in client.get(location).text
