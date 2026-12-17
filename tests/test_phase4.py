"""第 4 階段：信心分流、相似作業與口試題目、全班分析與檢討簡報、紙本作業辨識。"""

import io
import json
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from pptx import Presentation

from app.services import analysis, auth, oral, paper, queries, similarity, slides
from app.services import review as reviews
from app.services.grading.prompt import INJECTION_ISSUE, InvalidOutput, parse_oral, parse_paper
from app.services.grading.providers import FakeProvider, PermanentError, RateLimited, TemporaryError
from app.services.grading.service import GradingService
from app.services.importer import import_sample
from app.services.rubric import RubricItem, save_rubric
from app.services.sample import make_pdf, make_png
from tests.conftest import PASSWORD, signup
from tests.test_grading_service import Clock, Scripted
from tests.test_review import RUBRIC, _set_grade, graded, setup  # noqa: F401（共用 fixture）


def _set_confidence(db, submission_id, confidence="high", notes=(), issues=None):
    with db.connect() as conn:
        conn.execute("UPDATE grades SET confidence = ?, notes_json = ? WHERE submission_id = ?",
                     (confidence, json.dumps(list(notes), ensure_ascii=False), submission_id))
        if issues is not None:
            conn.execute("UPDATE grades SET issues_json = ? WHERE submission_id = ?",
                         (json.dumps(issues, ensure_ascii=False), submission_id))


def _clear_events(db, submission_id):
    with db.connect() as conn:
        conn.execute("DELETE FROM events WHERE submission_id = ?", (submission_id,))


# ── 信心分流 ────────────────────────────────────────────

def test_triage_rules():
    grade = {"confidence": "high", "notes": [], "issues": []}
    assert reviews.triage(grade, 0) == ("pass", [])
    level, reasons = reviews.triage({**grade, "confidence": "low", "confidence_reason": "圖片模糊"}, 0)
    assert level == "check" and reasons == ["AI 信心低：圖片模糊"]
    assert reviews.triage({**grade, "notes": ["略過壓縮檔"]}, 0)[1] == ["有部分內容沒有提供給 AI"]
    assert reviews.triage({**grade, "issues": [INJECTION_ISSUE]}, 0)[1] == ["作業內含對評分者的指示"]
    assert reviews.triage(grade, 2)[1] == ["有 2 個需注意的項目"]
    # 資料庫查出來的列：JSON 還沒解析
    assert reviews.triage({"confidence": "high", "notes_json": "[]", "issues_json": "[]"}, 0)[0] == "pass"


def test_triage_order_bulk_accept_and_stats(db, setup):
    user_id, assignment_id, ids = setup
    for submission_id in ids[:4]:
        _set_grade(db, submission_id)
        _clear_events(db, submission_id)
        _set_confidence(db, submission_id, "high")
    _set_confidence(db, ids[2], "medium")
    # 優先人工檢查的先看
    assert reviews.next_pending(db, assignment_id) == ids[2]
    assert reviews.next_pending(db, assignment_id, ids[2]) == ids[0]
    assert reviews.next_pending(db, assignment_id, ids[3]) == ids[2]
    assert reviews.triage_map(db, assignment_id)[ids[2]]["triage"] == "check"

    # 先改一份建議通過的分數，再一次接受其他建議通過的
    reviews.save_review(db, ids[0], user_id, RUBRIC, [10, 10], "改了", queries.get_grade(db, ids[0]), {})
    assert reviews.accept_triaged(db, assignment_id, user_id, RUBRIC) == (2, 0)
    assert reviews.get_review(db, ids[2]) is None
    assert reviews.history(db, ids[1])[0]["action"] == "triage_accept"
    assert reviews.triage_stats(db, assignment_id) == {"pass": {"reviewed": 3, "changed": 1},
                                                       "check": {"reviewed": 0, "changed": 0}}


def test_triage_on_pages(client, app, graded):
    location, assignment_id, done = graded
    db = app.state.db
    for submission_id in done:
        _clear_events(db, submission_id)
        _set_confidence(db, submission_id, "high")
    _set_confidence(db, done[1], "low")
    page = client.get(location).text
    assert "優先人工檢查 1" in page and "建議直接通過 4" in page
    assert "優先人工檢查" in client.get(f"{location}/submissions/{done[1]}").text
    response = client.post(f"{location}/triage/accept")
    assert "已接受 4 份建議直接通過的作業" in response.text
    assert reviews.get_review(db, done[1]) is None


# ── 相似作業 ────────────────────────────────────────────

ESSAY = ("資料庫正規化的目的是減少重複的資料，避免新增、修改和刪除時發生異常。第一正規化要求每個欄位都是不可再分割的值，"
         "第二正規化要求非鍵屬性完全依賴主鍵，第三正規化要求非鍵屬性之間沒有遞移依賴。我用學生選課的例子說明，"
         "把學生、課程和選課紀錄拆成三個資料表，並用學號和課號當外來鍵連接。")
OTHER = ("我這次做的是圖書館借書系統的資料表設計，包含讀者、書籍、館藏與借閱紀錄四個資料表。讀者可以借多本書，"
         "每一本館藏同時只能被一位讀者借走，所以借閱紀錄用館藏編號加借出日期當作主鍵，歸還日期允許空值。")
TEMPLATE = "（老師提供的作業說明範本：請說明你的設計、畫出 ER 圖、列出資料表與主鍵外來鍵，並說明理由。）" * 3


def test_find_similar(db, uploads_dir, setup):
    user_id, assignment_id, ids = setup
    texts = {ids[0]: ESSAY, ids[1]: ESSAY.replace("我用", "我拿") + "以上。", ids[2]: OTHER,
             ids[3]: "太短", ids[4]: OTHER.replace("圖書館", "社區圖書室")[:40] + ESSAY[:30]}
    with db.connect() as conn:
        for submission_id in ids:
            conn.execute("UPDATE submissions SET content_text = ? WHERE id = ?",
                         (TEMPLATE + texts.get(submission_id, ""), submission_id))
        for submission_id in (ids[2], ids[5]):  # 兩人交了完全相同的附件
            conn.execute("INSERT INTO submission_files (submission_id, rel_path, kind, size_bytes, sha256)"
                         " VALUES (?, 'same.png', 'image', 5000, 'abc')", (submission_id,))
    pairs = similarity.find_similar(db, uploads_dir, queries.get_assignment(db, assignment_id))
    found = {(p.a["id"], p.b["id"]): p for p in pairs}
    assert found[(ids[0], ids[1])].score > 0.7  # 第 5 份也有開頭 30 字：3 人都有的片段不算
    assert found[(ids[2], ids[5])].shared_files == ["same.png"]
    assert (ids[0], ids[2]) not in found  # 只有共同的範本，不算相似
    assert pairs[0].a["id"] == ids[0] and set(pairs[0].a) == {"id", "account", "name"}


def test_similarity_page(client, app):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    page = client.get(f"{location}/similarity")
    assert page.status_code == 200 and "相似不代表抄襲" in page.text


# ── 口試題目 ────────────────────────────────────────────

def test_parse_oral():
    text = json.dumps({"questions": [{"question": " 為什麼用 LEFT JOIN？ ", "look_for": "保留沒有修課的學生"},
                                     {"question": "第二題"}]}, ensure_ascii=False)
    assert parse_oral(text) == [{"question": "為什麼用 LEFT JOIN？", "look_for": "保留沒有修課的學生"},
                                {"question": "第二題", "look_for": ""}]
    for bad in ({"questions": []}, {"questions": [{"look_for": "x"}]}, {"questions": ["x"]}):
        with pytest.raises(InvalidOutput):
            parse_oral(json.dumps(bad))


def test_oral_questions_route(client, app):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    submission_id = queries.list_submissions(app.state.db, assignment_id)[0]["id"]
    response = client.post(f"{location}/submissions/{submission_id}/oral", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].endswith("#oral")
    saved = oral.get_questions(app.state.db, submission_id)
    assert len(saved["questions"]) == 2 and saved["provider"].startswith("示範模式")
    assert "請說明你的作業中最主要的一段" in client.get(response.headers["location"]).text

    provider = Scripted("不是 JSON")
    app.state.grading.providers = [provider]
    response = client.post(f"{location}/submissions/{submission_id}/oral")
    assert response.status_code == 502 and "產生口試題目失敗" in response.text
    request = provider.calls[0]
    assert request.purpose == "oral"
    sent = "".join(part.text for part in request.parts)
    assert "我是資工系的學生" in sent and "S11000002" not in sent  # 只送這份作業


# ── 全班分析與檢討簡報 ──────────────────────────────────

def test_class_analysis(db, setup):
    user_id, assignment_id, ids = setup
    _set_grade(db, ids[0], scores=(60, 40), issues=["缺少標題"])
    _set_grade(db, ids[1], scores=(30, 10), issues=["缺少標題", "格式不一致"])
    _set_grade(db, ids[2], scores=(45, 25))
    reviews.save_review(db, ids[2], user_id, RUBRIC, [50, 30], "", queries.get_grade(db, ids[2]), {})
    reviews.save_group_note(db, assignment_id, reviews.issue_key("缺少標題"), "缺少標題", "記得加 title", user_id)
    result = analysis.class_analysis(db, assignment_id)
    assert (result.students, result.submitted, result.scored, result.reviewed, result.ai_only) == (7, 6, 3, 1, 2)
    assert result.mean == pytest.approx((100 + 40 + 80) / 3) and result.median == 80
    assert (result.highest, result.lowest, result.max_score) == (100, 40, 100)
    counts = {b["label"]: b["count"] for b in result.histogram}
    assert counts["40–49"] == 1 and counts["80–89"] == 1 and counts["90–100"] == 1 and sum(counts.values()) == 3
    assert [(i.title, round(i.rate, 3)) for i in result.items] == [("完成度", round(140 / 180, 3)), ("正確性", 0.667)]
    assert [(i.label, i.count, i.note) for i in result.issues][0] == ("缺少標題", 2, "記得加 title")
    assert result.issues[0].share == pytest.approx(2 / 3)
    assert [i.title for i in result.weakest] == ["正確性", "完成度"]  # 得分率低的在前


def test_empty_analysis(db, setup):
    result = analysis.class_analysis(db, setup[1])
    assert result.scored == 0 and result.mean is None and result.items == [] and result.issues == []
    deck = Presentation(io.BytesIO(slides.build_slides("空的作業", None, result)))
    assert len(deck.slides) == 2  # 封面和整體表現


def _deck_text(deck) -> str:
    return "\n".join(shape.text_frame.text for slide in deck.slides for shape in slide.shapes if shape.has_text_frame)


def test_review_slides_have_no_student_names(db, setup):
    user_id, assignment_id, ids = setup
    issues = [f"問題{i}" for i in range(7)]
    for submission_id in ids[:3]:
        _set_grade(db, submission_id, scores=(40, 20), issues=issues)
    result = analysis.class_analysis(db, assignment_id)
    deck = Presentation(io.BytesIO(slides.build_slides("範例作業", "資料庫系統", result)))
    text = _deck_text(deck)
    assert "常見問題（2）" in text and "問題6" in text and "下次作業請注意" in text
    assert "S11000001" not in text and "範例學生" not in text
    charts = [shape.chart for slide in deck.slides for shape in slide.shapes if shape.has_chart]
    assert [len(list(chart.plots[0].categories)) for chart in charts] == [10, 2]
    assert not any(chart.has_legend for chart in charts)


def test_analysis_page_and_download(client, app, graded):
    location, assignment_id, done = graded
    page = client.get(f"{location}/analysis").text
    assert "分數分布" in page and "表格檢視" in page and "下載檢討簡報" in page
    response = client.get(f"{location}/review-slides.pptx")
    assert response.status_code == 200 and "presentationml" in response.headers["content-type"]
    assert "檢討簡報.pptx" in unquote(response.headers["content-disposition"])
    assert len(Presentation(io.BytesIO(response.content)).slides) >= 4
    location2 = client.post("/samples", follow_redirects=False).headers["location"]
    assert "還沒有分數" in client.get(f"{location2}/analysis").text


# ── 紙本作業 ────────────────────────────────────────────

def _page_answer(student_id="", text="SELECT * FROM student;", unclear=()):
    return json.dumps({"student_id": student_id, "text": text, "unclear": list(unclear)}, ensure_ascii=False)


def test_parse_paper():
    assert parse_paper(_page_answer(" S11000004 ", " 答案 ", ["第 2 行"])) == {
        "student_id": "S11000004", "student_name": None, "class_seat": None, "rotation": 0, "questions": [],
        "text": "答案", "unclear": ["第 2 行"]}
    full = parse_paper(json.dumps({"student_id": "", "student_name": " 王小明 ", "class_seat": "I2B14", "rotation": 90,
                                   "questions": ["13-1 第1題", " "], "text": "x", "unclear": []}))
    assert (full["student_name"], full["class_seat"], full["rotation"], full["questions"]) == ("王小明", "I2B14", 90, ["13-1 第1題"])
    assert parse_paper(json.dumps({"text": "x", "rotation": 45}))["rotation"] == 0  # 不是 90 的倍數就當成不用轉
    assert parse_paper(json.dumps({"student_id": None, "text": "x"}))["student_id"] is None
    with pytest.raises(InvalidOutput):
        parse_paper(json.dumps({"student_id": "", "unclear": []}))
    with pytest.raises(InvalidOutput):
        parse_paper(json.dumps({"student_id": "", "text": "x", "unclear": "x"}))


@pytest.fixture
def scans(tmp_path):
    png = tmp_path / "p1.png"
    png.write_bytes(make_png(300, 400, (250, 250, 250)))
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(make_pdf("page two"))
    return [("p1.png", png), ("scan.pdf", pdf)]


def _paper_service(db, uploads_dir, *answers):
    clock = Clock()
    provider = Scripted(*answers)
    return GradingService(db, uploads_dir, [provider], clock=clock, sleep=clock.sleep, min_interval=0), provider, clock


def test_paper_flow(db, uploads_dir, setup, scans):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    batch_id = paper.create_batch(db, uploads_dir, assignment, scans, user_id)
    pages = paper.list_pages(db, batch_id)
    assert [p["page_no"] for p in pages] == [1, 2] and all(p["status"] == "queued" for p in pages)
    assert (uploads_dir / assignment["storage_dir"] / pages[0]["image_path"]).is_file()

    service, provider, _ = _paper_service(
        db, uploads_dir, _page_answer("s11000004", "第一頁答案", ["第 3 行"]), _page_answer("", "第二頁答案"))
    with pytest.raises(paper.PaperError, match="辨識中"):
        paper.confirm_batch(db, uploads_dir, assignment, batch_id, {}, {}, user_id)
    assert service.process_next() and service.process_next()
    assert provider.calls[0].purpose == "paper" and provider.calls[0].parts[1].type == "image"
    pages = paper.list_pages(db, batch_id)
    assert pages[0]["student_id"] == "s11000004" and pages[0]["unclear"] == ["第 3 行"]

    submissions = queries.list_submissions(db, assignment_id)
    absent = next(s for s in submissions if s["account"] == "S11000004")
    assert absent["status"] == "未繳"
    suggested = paper.suggest(pages, submissions)
    assert suggested == {pages[0]["id"]: absent["id"], pages[1]["id"]: absent["id"]}  # 沒寫學號的頁面接在前一頁

    with pytest.raises(paper.PaperError, match="名單"):
        paper.confirm_batch(db, uploads_dir, assignment, batch_id, {pages[0]["id"]: 999999}, {}, user_id)
    result = paper.confirm_batch(db, uploads_dir, assignment, batch_id, suggested,
                                 {pages[1]["id"]: "第二頁（助教修正）"}, user_id)
    assert result == {"students": 1, "pages": 2, "skipped": 0}
    files = queries.list_files(db, absent["id"])
    assert sorted(f["kind"] for f in files) == ["image", "image", "text"]
    text_file = next(f for f in files if f["kind"] == "text")
    content = (uploads_dir / assignment["storage_dir"] / text_file["rel_path"]).read_text(encoding="utf-8")
    assert "第一頁答案" in content and "第二頁（助教修正）" in content and text_file["rel_path"].endswith("S11000004_紙本辨識文字.txt")
    assert queries.get_submission(db, assignment_id, absent["id"])["status"] == "已繳"
    assert any("加入紙本作業 2 頁" in e["message"] for e in queries.list_events(db, assignment_id, absent["id"]))
    with pytest.raises(paper.PaperError, match="確認過"):
        paper.confirm_batch(db, uploads_dir, assignment, batch_id, suggested, {}, user_id)
    with pytest.raises(paper.PaperError, match="不能刪除"):
        paper.delete_batch(db, uploads_dir, assignment, batch_id)

    # 加入後跟線上作業一樣評分：AI 會看到辨識文字
    save_rubric(db, assignment_id, "", [RubricItem("完成度", 100)])
    grader, grade_provider, _ = _paper_service(db, uploads_dir, json.dumps(
        {"items": [{"index": 1, "score": 80, "reason": "r"}], "feedback": "f", "issues": [],
         "confidence": "high", "confidence_reason": ""}))
    grader.enqueue_submission(assignment_id, absent["id"])
    grader.process_next()
    assert "第二頁（助教修正）" in "".join(part.text for part in grade_provider.calls[0].parts)


def test_suggest_does_not_guess_after_unknown_id():
    submissions = [{"id": 1, "account": "S11000001"}, {"id": 2, "account": "S11000002"}]
    pages = [{"id": 10, "student_id": None, "submission_id": None},
             {"id": 11, "student_id": "S 1100-0001", "submission_id": None},
             {"id": 12, "student_id": None, "submission_id": None},
             {"id": 13, "student_id": "S99999999", "submission_id": None},
             {"id": 14, "student_id": None, "submission_id": None}]
    # 第 1 頁沒寫學號、下一頁才寫：歸給下一頁的學生；寫了但對不上名單的頁面和它後面的頁面不猜
    assert paper.suggest(pages, submissions) == {10: 1, 11: 1, 12: 1, 13: None, 14: None}


def test_create_batch_rejects_bad_files(db, uploads_dir, setup, tmp_path, monkeypatch):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    text = tmp_path / "a.docx"
    text.write_bytes(b"x")
    png = tmp_path / "p.png"
    png.write_bytes(make_png(10, 10, (0, 0, 0)))
    with pytest.raises(paper.PaperError, match="無法開啟"):
        paper.create_batch(db, uploads_dir, assignment, [("bad.pdf", bad)], user_id)
    with pytest.raises(paper.PaperError, match="不支援"):
        paper.create_batch(db, uploads_dir, assignment, [("a.docx", text)], user_id)
    with pytest.raises(paper.PaperError, match="選擇"):
        paper.create_batch(db, uploads_dir, assignment, [], user_id)
    monkeypatch.setattr(paper, "MAX_PAGES", 1)
    with pytest.raises(paper.PaperError, match="最多 1 頁"):
        paper.create_batch(db, uploads_dir, assignment, [("p.png", png), ("p2.png", png)], user_id)
    assert paper.list_batches(db, assignment_id) == []
    assert not any((uploads_dir / assignment["storage_dir"] / "paper").iterdir())


def test_page_errors_and_retries(db, uploads_dir, setup, scans):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    batch_id = paper.create_batch(db, uploads_dir, assignment, scans[:1], user_id)
    service, provider, clock = _paper_service(
        db, uploads_dir, RateLimited("額度用完", retry_after=600), TemporaryError("暫時錯誤"), "壞掉的回應",
        _page_answer(text="好了"))
    service.process_next()
    page = paper.list_pages(db, batch_id)[0]
    assert page["status"] == "queued" and page["attempts"] == 0 and page["next_attempt_at"] == clock.now + 600
    assert service.process_next() is False  # 還沒到重試時間
    clock.now += 600
    service.process_next()
    assert paper.list_pages(db, batch_id)[0]["attempts"] == 1
    clock.now += 60
    service.process_next()  # 格式錯誤：立刻重試
    service.process_next()
    assert paper.list_pages(db, batch_id)[0]["text"] == "好了"

    batch2 = paper.create_batch(db, uploads_dir, assignment, scans[:1], user_id)
    service, _, _ = _paper_service(db, uploads_dir, PermanentError("金鑰無效"))
    service.process_next()
    page = paper.list_pages(db, batch2)[0]
    assert page["status"] == "failed" and page["error"] == "金鑰無效"

    batch3 = paper.create_batch(db, uploads_dir, assignment, scans[:1], user_id)
    service, _, _ = _paper_service(db, uploads_dir, RuntimeError("bug"))
    service.process_next()
    assert paper.list_pages(db, batch3)[0]["error"] == "系統錯誤：RuntimeError"

    batch4 = paper.create_batch(db, uploads_dir, assignment, scans[:1], user_id)
    service, _, clock = _paper_service(db, uploads_dir, TemporaryError("一直失敗"))
    service.max_attempts = 2
    for _ in range(3):
        clock.now += 1000
        service.process_next()
    assert paper.list_pages(db, batch4)[0]["status"] == "failed"

    with db.connect() as conn:
        conn.execute("UPDATE paper_pages SET status = 'running'")
    service.reset_interrupted()
    assert {p["status"] for p in paper.list_pages(db, batch4)} == {"queued"}


def test_paper_routes(client, app, tmp_path):
    db = app.state.db
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    assert "紙本作業" in client.get(location).text
    response = client.post(f"{location}/paper", files=[
        ("files", ("p1.png", make_png(200, 300, (255, 255, 255)), "image/png")),
        ("files", ("scan.pdf", make_pdf("two"), "application/pdf")),
    ], follow_redirects=False)
    batch_url = response.headers["location"]
    batch_id = int(batch_url.rsplit("/", 1)[1])
    assert "正在逐頁辨識" in client.get(batch_url).text
    while app.state.grading.process_next():
        pass
    page = client.get(batch_url).text
    assert "示範模式" in page and "確認，加入學生作業" in page
    pages = paper.list_pages(db, batch_id)
    image = client.get(f"{batch_url}/pages/{pages[0]['id']}.jpg")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert client.get(f"{batch_url}/pages/999999.jpg").status_code == 404

    target = next(s for s in queries.list_submissions(db, assignment_id) if s["account"] == "S11000004")
    response = client.post(f"{batch_url}/confirm", data={
        f"student_{pages[0]['id']}": str(target["id"]), f"student_{pages[1]['id']}": "",
        f"text_{pages[0]['id']}": "助教改過的文字\r\n第二行"})
    assert "已把 1 頁加進 1 位學生的作業" in response.text and "1 頁沒有指定學生" in response.text
    assert paper.list_pages(db, batch_id)[0]["text"] == "助教改過的文字\n第二行"
    assert "已加入作業" in client.get(location).text
    assert "不能刪除" in client.post(f"{batch_url}/delete").text

    response = client.post(f"{location}/paper", files=[("files", ("x.docx", b"x", "application/octet-stream"))])
    assert "不支援" in response.text
    response = client.post(f"{location}/paper", files=[("files", ("p.png", make_png(50, 50, (0, 0, 0)), "image/png"))],
                           follow_redirects=False)
    second = response.headers["location"]
    assert "已刪除這批紙本作業" in client.post(f"{second}/delete").text
    assert client.get(second).status_code == 404

    with TestClient(app) as other:
        signup(other, "someone_else")
        assert other.get(batch_url).status_code == 404
        assert other.get(f"{batch_url}/pages/{pages[0]['id']}.jpg").status_code == 404


def test_similarity_ignores_given_text_and_tiny_leftovers(db, uploads_dir, setup):
    """作業說明裡的內容（例如標準寫法）不算相似；排除後只剩幾個字的作業不比對文字。"""
    user_id, assignment_id, ids = setup
    answer = "SELECT dept, COUNT(*) AS total FROM student GROUP BY dept ORDER BY total DESC;" * 3
    with db.connect() as conn:
        conn.execute("UPDATE assignments SET instructions = ? WHERE id = ?", ("參考寫法：" + answer, assignment_id))
        conn.execute("UPDATE submissions SET content_text = ? WHERE id = ?", (answer + "我的心得：很簡單", ids[0]))
        conn.execute("UPDATE submissions SET content_text = ? WHERE id = ?", (answer + "我的心得：還好", ids[1]))
    assert similarity.find_similar(db, uploads_dir, queries.get_assignment(db, assignment_id)) == []
