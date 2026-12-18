from app.services import queries


def _import(client, sample_zip):
    with open(sample_zip, "rb") as file:
        return client.post(
            "/assignments/import",
            files={"file": ("download.zip", file, "application/zip")},
            follow_redirects=False,
        )


def test_home_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "我的課程" in response.text and "閱卷台" in response.text
    assert "歡迎使用" in response.text and 'href="/assignments/new"' in response.text
    assert "default-src 'self'" in response.headers["content-security-policy"]


def test_upload_zip_and_browse(client, sample_zip, db):
    response = _import(client, sample_zip)
    assert response.status_code == 303
    location = response.headers["location"]

    page = client.get(location)
    assert page.status_code == 200
    assert "範例作業 My web pages" in page.text
    assert "S11000001" in page.text
    assert "舊版 Word" in page.text

    assignment_id = int(location.rsplit("/", 1)[1])
    submission = next(s for s in queries.list_submissions(db, assignment_id) if s["account"] == "S11000005")
    detail = client.get(f"{location}/submissions/{submission['id']}")
    assert detail.status_code == 200
    assert "GROUP BY dept" in detail.text
    assert "這是用 Big5 存的說明檔。" in detail.text
    assert "cp950" in detail.text

    log = client.get(f"{location}/log?only_warnings=true")
    assert log.status_code == 200
    assert "狀態是已繳，但沒有附件也沒有文字內容" in log.text
    assert "匯入完成" not in log.text

    home = client.get("/")
    assert "範例作業 My web pages" in home.text


def test_student_html_is_escaped(client, db):
    response = client.post("/samples", follow_redirects=False)
    location = response.headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    submission = next(s for s in queries.list_submissions(db, assignment_id) if s["account"] == "S11000001")
    detail = client.get(f"{location}/submissions/{submission['id']}")
    # 學生的 HTML 以原始碼顯示，不會被瀏覽器執行
    assert "&lt;h1&gt;關於我&lt;/h1&gt;" in detail.text
    assert "<h1>關於我</h1>" not in detail.text


def test_rejects_non_zip(client):
    response = client.post("/assignments/import", files={"file": ("grades.xlsx", b"x", "application/octet-stream")})
    assert response.status_code == 400
    assert "請上傳 TronClass 打包下載的 .zip 檔" in response.text


def test_rejects_broken_zip(client, uploads_dir, data_dir):
    response = client.post("/assignments/import", files={"file": ("a.zip", b"not zip", "application/zip")})
    assert response.status_code == 400
    assert "不是有效的 zip" in response.text
    assert list(uploads_dir.iterdir()) == []
    assert list((data_dir / "tmp").iterdir()) == []


def test_upload_too_large(client, monkeypatch):
    monkeypatch.setattr("app.config.MAX_UPLOAD_BYTES", 10)
    response = client.post("/assignments/import", files={"file": ("a.zip", b"0" * 100, "application/zip")})
    assert response.status_code == 413


def test_sample_button_and_delete(client, db):
    response = client.post("/samples", follow_redirects=False)
    assert response.status_code == 303
    assignment_id = int(response.headers["location"].rsplit("/", 1)[1])

    deleted = client.post(f"/assignments/{assignment_id}/delete", follow_redirects=False)
    assert deleted.status_code == 303
    assert queries.get_assignment(db, assignment_id) is None
    assert client.get(f"/assignments/{assignment_id}").status_code == 404


def test_not_found_pages(client):
    response = client.get("/assignments/999")
    assert response.status_code == 404
    assert "找不到這份作業" in response.text
    assert client.get("/nope").status_code == 404
    assert client.post("/assignments/999/delete").status_code == 404


def test_submission_from_other_assignment_is_404(client, db):
    first = int(client.post("/samples", follow_redirects=False).headers["location"].rsplit("/", 1)[1])
    second = int(client.post("/samples", follow_redirects=False).headers["location"].rsplit("/", 1)[1])
    submission_id = queries.list_submissions(db, first)[0]["id"]
    assert client.get(f"/assignments/{second}/submissions/{submission_id}").status_code == 404


def _sample(client) -> tuple[str, int]:
    location = client.post("/samples", follow_redirects=False).headers["location"]
    return location, int(location.rsplit("/", 1)[1])


def test_rubric_form_and_validation(client, db):
    location, assignment_id = _sample(client)
    form = client.get(f"{location}/rubric")
    assert form.status_code == 200
    assert "完成度｜40" in form.text  # 預設範本

    bad = client.post(f"{location}/rubric", data={"instructions": "x", "rubric_text": "完成度｜很多"})
    assert bad.status_code == 400
    assert "不是數字" in bad.text
    assert "完成度｜很多" in bad.text  # 保留使用者輸入

    saved = client.post(
        f"{location}/rubric", data={"instructions": "做網頁", "rubric_text": "版面｜30\n內容｜70｜自我介紹"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    page = client.get(location)
    assert "版面" in page.text and "滿分 100.0 分" in page.text
    assert "版面｜30\n內容｜70｜自我介紹" in client.get(f"{location}/rubric").text
    assert queries.get_assignment(db, assignment_id)["hint_feedback"] == 0
    assert "提示模式（不寫出正確答案）" not in page.text

    client.post(f"{location}/rubric", data={"instructions": "做網頁", "rubric_text": "版面｜30\n內容｜70",
                                            "hint_feedback": "1"})
    assert queries.get_assignment(db, assignment_id)["hint_feedback"] == 1
    assert "提示模式（不寫出正確答案）" in client.get(location).text
    assert 'name="hint_feedback" value="1" checked' in client.get(f"{location}/rubric").text
    # 沒勾選就關閉
    client.post(f"{location}/rubric", data={"instructions": "做網頁", "rubric_text": "版面｜30\n內容｜70"})
    assert queries.get_assignment(db, assignment_id)["hint_feedback"] == 0


def test_grading_without_rubric_shows_error(client):
    location, _ = _sample(client)
    response = client.post(f"{location}/grade")
    assert response.status_code == 200
    assert "請先設定評分標準" in response.text


def test_grade_with_demo_provider(client, app, db):
    location, assignment_id = _sample(client)
    client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜60\n正確性｜40"})
    page = client.get(location)
    assert "示範模式" in page.text

    assert client.post(f"{location}/grade", follow_redirects=False).status_code == 303
    assert "排隊中 5" in client.get(location).text
    while app.state.grading.process_next():
        pass
    page = client.get(location)
    assert "完成 5" in page.text and "略過 2" in page.text

    submission = next(s for s in queries.list_submissions(db, assignment_id) if s["account"] == "S11000001")
    detail = client.get(f"{location}/submissions/{submission['id']}")
    assert "給學生的評語" in detail.text
    assert "示範模式，沒有實際呼叫 AI" in detail.text

    regrade = client.post(f"{location}/submissions/{submission['id']}/grade", follow_redirects=False)
    assert regrade.status_code == 303
    assert "排隊中" in client.get(f"{location}/submissions/{submission['id']}").text


def test_grading_progress_is_live(client, app, db):
    location, assignment_id = _sample(client)
    client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜60\n正確性｜40"})
    status = client.get(f"{location}/grading/status").json()
    assert status["active"] is False and status["total"] == 0
    assert 'data-grade-progress' in client.get(location).text and "AI 評分中" not in client.get(location).text.split("</h1>")[0]

    client.post(f"{location}/grade", follow_redirects=False)
    page = client.get(location).text
    # 評分中：上方提醒、進度區、按鈕停用；頁面靠 JS 輪詢 /grading/status 自動更新
    assert "data-grading-banner" in page and 'data-active="1"' in page and "評分中…" in page
    status = client.get(f"{location}/grading/status")
    assert status.headers["cache-control"] == "no-store"
    data = status.json()
    assert data["active"] and data["total"] == 5 and data["finished"] == 0 and data["counts"]["queued"] == 5

    app.state.grading.process_next()
    data = client.get(f"{location}/grading/status").json()
    assert data["finished"] == 1 and data["recent"][0]["status"] == "done" and data["recent"][0]["account"]
    while app.state.grading.process_next():
        pass
    data = client.get(f"{location}/grading/status").json()
    assert not data["active"] and data["finished"] == 5 and len(data["recent"]) == 5
    page = client.get(location).text
    assert "data-grading-banner" not in page and 'data-active="1"' not in page and "評分中…" not in page


def test_grading_progress_shows_retry_wait(client, db):
    location, assignment_id = _sample(client)
    client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜60\n正確性｜40"})
    client.post(f"{location}/grade", follow_redirects=False)
    sub = next(s for s in queries.list_submissions(db, assignment_id) if s["account"] == "S11000001")
    with db.connect() as conn:   # 模擬額度用完：等 30 秒後重試
        conn.execute("UPDATE grades SET error = '額度用完', next_attempt_at = 1030 WHERE submission_id = ?", (sub["id"],))
    data = queries.grading_progress(db, assignment_id, 1000.0)
    assert data["active"] and data["waiting"][0]["account"] == "S11000001" and data["waiting"][0]["wait"] == 30


def test_regrade_unknown_submission_is_404(client):
    location, _ = _sample(client)
    assert client.post(f"{location}/submissions/99999/grade").status_code == 404


def _import_many(client, files):
    return client.post("/assignments/import", files=[("file", (name, data, "application/zip")) for name, data in files],
                       follow_redirects=False)


def test_import_several_zips_at_once(client, db, sample_zip, uploads_dir, data_dir):
    good = sample_zip.read_bytes()
    assert " multiple " in client.get("/assignments/new").text
    response = _import_many(client, [("一.zip", good), ("壞掉.zip", b"not zip"), ("成績.xlsx", b"x"), ("二.zip", good)])
    assert response.status_code == 303 and response.headers["location"].startswith("/?")
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0] == 2
    page = client.get(response.headers["location"]).text
    assert "已匯入 2 份作業" in page and "2 個檔案沒有匯入" in page
    assert "壞掉.zip（" in page and "成績.xlsx（" in page
    assert len(list(uploads_dir.iterdir())) == 2 and list((data_dir / "tmp").iterdir()) == []


def test_import_several_zips_all_fail_or_too_many(client, db, monkeypatch):
    response = _import_many(client, [("a.zip", b"x"), ("b.zip", b"y")])
    assert response.status_code == 400 and "2 個檔案都沒有匯入" in response.text
    assert _import_many(client, [(f"{n}.zip", b"x") for n in range(21)]).status_code == 400
    monkeypatch.setattr("app.config.MAX_UPLOAD_BYTES", 10)
    response = _import_many(client, [("a.zip", b"0" * 6), ("b.zip", b"0" * 6)])  # 個別沒超過，合計超過
    assert response.status_code == 413 and "分批" in response.text
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0] == 0
