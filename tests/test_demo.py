"""教學範例課程：一鍵建立，各功能頁面都有內容可以展示，而且不會排入 AI 佇列。"""

from app.services import demo, paper, queries


def _assignments(db, user_id):
    rows = queries.assignment_progress(db, user_id)
    return {row["title"]: row["id"] for row in rows}


def test_demo_course_covers_features(client, db, user_id):
    response = client.post("/samples/demo", follow_redirects=False)
    assert response.status_code == 303 and "error=" not in response.headers["location"]
    ids = _assignments(db, user_id)
    sql, web, quiz = ids["範例 Ex.1 SQL 查詢練習"], ids["範例 Ex.2 個人網頁"], ids["範例 Ex.3 紙本小考"]
    home = client.get("/").text
    assert demo.COURSE in home and "學生名單（7 位）" in home
    assert "紙本待確認 7 頁" in home and "7</strong> 頁紙本作業辨識好了" not in home  # 有待確認的 AI 結果時先提那個
    quiz_page = client.get(f"/assignments/{quiz}").text
    assert "7 頁等你確認" in quiz_page and "去確認紙本" in quiz_page

    # 不會呼叫 AI：沒有排隊中的評分或紙本頁面
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM grades WHERE status IN ('queued', 'running')").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM paper_pages WHERE status != 'done'").fetchone()[0] == 0

    page = client.get(f"/assignments/{sql}").text
    assert "6 份的 AI 結果是預先寫好的" in page and "建議直接通過" in page and "作業內含對評分者的指示" in page
    # 預先寫好的結果不記評分時間，不會顯示「花了 0 秒」
    assert "AI 評分花的時間" not in page and "花了" not in client.get(f"/assignments/{sql}/log").text
    assert 'href="#students"' in page and 'href="#paper"' in page  # 快速跳轉
    groups = client.get(f"/assignments/{sql}/groups").text
    assert "下週前補交" in groups and "缺少題目" in groups
    # 整群評語收在「寫／修改整群評語」，已有的評語直接顯示；都確認的群組名單收起來
    assert "修改整群評語" in groups and "寫整群評語" in groups and 'class="group-note"' in groups
    assert "都確認了" in groups and "member-fold" in groups
    assert "範例學生己" in client.get(f"/assignments/{web}/similarity").text
    with db.connect() as conn:
        copy_id = conn.execute("SELECT id FROM submissions WHERE assignment_id = ? AND account = 'S11000006'",
                               (sql,)).fetchone()[0]
        big5_id = conn.execute("SELECT id FROM submissions WHERE assignment_id = ? AND account = 'S11000003'",
                               (sql,)).fetchone()[0]
    assert "HAVING 而不是 WHERE" in client.get(f"/assignments/{sql}/submissions/{copy_id}").text
    assert "要寫成 &#39;CSIE&#39;" in client.get(f"/assignments/{sql}/submissions/{big5_id}").text

    with db.connect() as conn:
        web_ids = {row["account"]: row["id"] for row in conn.execute(
            "SELECT id, account FROM submissions WHERE assignment_id = ?", (web,))}
    for account, url in (("S11000002", "~s11000002/index.html"), ("S11000003", "~s11000003/"), ("S11000006", "~s11000006/")):
        assert url in client.get(f"/assignments/{web}/submissions/{web_ids[account]}").text
    assert "預覽網頁" in client.get(f"/assignments/{web}/submissions/{web_ids['S11000001']}").text
    assert "site.zip" in client.get(f"/assignments/{web}/log").text
    from app.services import consistency
    from app.services.rubric import load_rubric
    assert consistency.find_inconsistencies(db, web, load_rubric(db, web))
    assert client.get(f"/assignments/{web}/analysis").status_code == 200
    assert client.get(f"/assignments/{web}/review-slides.pptx").status_code == 200
    assert client.get(f"/assignments/{sql}/export.xlsx").status_code == 200

    students = client.get("/students").text
    assert "說明不完整×2" in students

    batch = paper.list_batches(db, quiz)[0]
    batch_page = client.get(f"/assignments/{quiz}/paper/{batch['id']}").text
    assert "只看要確認的 1 頁" in batch_page and "全部 7 頁" in batch_page  # 篩選只顯示要確認的頁
    assert 'rows="10"' not in batch_page  # 辨識文字框依內容行數決定高度
    assert "名單中沒有這個學號" in batch_page and "名單裡沒有這 1 個學號" in batch_page and "沒寫身分，跟著前一頁" in batch_page and "已轉 90 度" in batch_page

    # 再載入一次不會撞名
    client.post("/samples/demo")
    assert f"{demo.COURSE} 2" in client.get("/").text


def test_assignment_page_tabs(client, db, user_id):
    client.post("/samples/demo")
    ids = _assignments(db, user_id)
    page = client.get(f"/assignments/{ids['範例 Ex.1 SQL 查詢練習']}").text
    assert 'role="tablist"' in page
    for name in ("overview", "students", "grading", "review", "paper"):
        assert f'data-tab-panel="{name}"' in page and f'href="#{name}"' in page
    assert "<b>待確認 4</b>" in page  # 確認與匯出標籤：6 份已評、2 份已確認
    # 動作完成後回到對應的分頁
    quiz = ids["範例 Ex.3 紙本小考"]
    response = client.post(f"/assignments/{quiz}/grade", follow_redirects=False)
    assert response.headers["location"].endswith("#grading")
    batch = paper.list_batches(db, quiz)[0]
    response = client.post(f"/assignments/{quiz}/paper/{batch['id']}/delete", follow_redirects=False)
    assert response.headers["location"].endswith("#paper")


def test_subpage_nav_and_submission_layout(client, db, user_id):
    client.post("/samples/demo")
    ids = _assignments(db, user_id)
    web = ids["範例 Ex.2 個人網頁"]
    groups = client.get(f"/assignments/{web}/groups").text
    assert f'href="/assignments/{web}/groups" aria-current="page"' in groups
    for key in ("rubric", "similarity", "analysis", "log"):
        assert f'href="/assignments/{web}/{key}"' in groups
    with db.connect() as conn:
        sid = conn.execute("SELECT id FROM submissions WHERE assignment_id = ? AND account = 'S11000002'", (web,)).fetchone()[0]
    page = client.get(f"/assignments/{web}/submissions/{sid}").text
    assert 'class="grade-layout"' in page and 'id="work"' in page
    # 「網址沒開啟」已列在 AI 建議卡，最上面的提醒不重複（下方處理紀錄照常列出）
    assert "系統沒有開啟" not in page.split('class="grade-layout"')[0] and "系統沒有開啟" in page
