"""紙本作業（手機拍照）：依拍攝時間排序、方向自動轉正和手動旋轉、學號／班級座號／姓名對照名單、
兩頁只標一頁時的歸屬判斷。全部用虛構資料，不呼叫真的 AI。"""

import io
import json

import pytest
from PIL import Image

from app.services import manual, paper, queries
from app.services.sample import make_png
from tests.test_grading_service import Clock, Scripted
from tests.test_review import setup  # noqa: F401（共用 fixture）
from app.services.grading.service import GradingService


def _answer(student_id="", name="", seat="", rotation=0, questions=(), text="SELECT 1;"):
    return json.dumps({"student_id": student_id, "student_name": name, "class_seat": seat, "rotation": rotation,
                       "questions": list(questions), "text": text, "unclear": []}, ensure_ascii=False)


def _photo(path, taken_at, size=(400, 300)):
    """有 EXIF 拍攝時間的假照片（橫式）。"""
    image = Image.new("RGB", size, (250, 250, 250))
    exif = Image.Exif()
    exif[306] = taken_at
    image.save(path, format="JPEG", exif=exif)
    return path


def _service(db, uploads_dir, *answers):
    clock = Clock()
    provider = Scripted(*answers)
    return GradingService(db, uploads_dir, [provider], clock=clock, sleep=clock.sleep, min_interval=0), provider


# ── 依拍攝時間排序 ──────────────────────────────────────

def test_photos_sorted_by_shooting_time(db, uploads_dir, setup, tmp_path):
    user_id, assignment_id, _ = setup
    assignment = queries.get_assignment(db, assignment_id)
    late = _photo(tmp_path / "a.jpg", "2026:12:10 10:05:00", size=(401, 300))
    early = _photo(tmp_path / "b.jpg", "2026:12:10 10:00:00", size=(402, 300))
    batch_id = paper.create_batch(db, uploads_dir, assignment, [("a.jpg", late), ("b.jpg", early)], user_id)
    widths = [Image.open(uploads_dir / assignment["storage_dir"] / p["image_path"]).width for p in paper.list_pages(db, batch_id)]
    assert widths == [402, 401]  # 先拍的排前面

    # 有一張沒有拍攝時間：維持上傳順序
    plain = tmp_path / "c.png"
    plain.write_bytes(make_png(403, 300, (255, 255, 255)))
    batch_id = paper.create_batch(db, uploads_dir, assignment, [("a.jpg", late), ("c.png", plain), ("b.jpg", early)], user_id)
    widths = [Image.open(uploads_dir / assignment["storage_dir"] / p["image_path"]).width for p in paper.list_pages(db, batch_id)]
    assert widths == [401, 403, 402]


# ── 方向 ────────────────────────────────────────────────

def test_sideways_page_is_rotated_and_read_again(db, uploads_dir, setup, tmp_path):
    user_id, assignment_id, _ = setup
    assignment = queries.get_assignment(db, assignment_id)
    photo = _photo(tmp_path / "side.jpg", "2026:12:10 10:00:00", size=(400, 300))
    batch_id = paper.create_batch(db, uploads_dir, assignment, [("side.jpg", photo)], user_id)
    service, provider = _service(db, uploads_dir, _answer(rotation=90), _answer(student_id="S11000001", rotation=90))
    assert service.process_next()  # 第一次：AI 說要轉 90 度 → 轉正、重新排隊
    page = paper.list_pages(db, batch_id)[0]
    assert (page["status"], page["rotation"], page["auto_rotated"], page["attempts"]) == ("queued", 90, 1, 0)
    path = uploads_dir / assignment["storage_dir"] / page["image_path"]
    assert Image.open(path).size == (300, 400)
    assert service.process_next()  # 第二次：已經自動轉過，不再轉（避免 AI 判斷不一致時一直轉）
    page = paper.list_pages(db, batch_id)[0]
    assert (page["status"], page["rotation"], page["student_id"]) == ("done", 90, "S11000001")
    assert Image.open(path).size == (300, 400) and len(provider.calls) == 2
    assert any("已順時針轉 90 度" in e["message"] for e in queries.list_events(db, assignment_id))


def test_manual_rotate_and_reread(db, uploads_dir, setup, tmp_path):
    user_id, assignment_id, _ = setup
    assignment = queries.get_assignment(db, assignment_id)
    photo = _photo(tmp_path / "p.jpg", "2026:12:10 10:00:00", size=(400, 300))
    batch_id = paper.create_batch(db, uploads_dir, assignment, [("p.jpg", photo)], user_id)
    page = paper.list_pages(db, batch_id)[0]
    with pytest.raises(paper.PaperError, match="辨識中"):
        paper.reread_page(db, assignment, batch_id, page["id"])
    service, provider = _service(db, uploads_dir, _answer(text="第一次"), _answer(text="第二次", rotation=180))
    service.process_next()

    paper.rotate_page(db, uploads_dir, assignment, batch_id, page["id"], 270)  # 向左轉
    page = paper.list_pages(db, batch_id)[0]
    assert page["rotation"] == 270
    assert Image.open(uploads_dir / assignment["storage_dir"] / page["image_path"]).size == (300, 400)
    with pytest.raises(paper.PaperError, match="90 度"):
        paper.rotate_page(db, uploads_dir, assignment, batch_id, page["id"], 45)

    paper.reread_page(db, assignment, batch_id, page["id"])
    service.process_next()
    page = paper.list_pages(db, batch_id)[0]
    assert page["text"] == "第二次" and page["rotation"] == 270  # 助教轉過就以助教為準，不再自動轉

    with db.connect() as conn:
        conn.execute("UPDATE paper_batches SET confirmed_at = 'x' WHERE id = ?", (batch_id,))
    with pytest.raises(paper.PaperError, match="確認過"):
        paper.rotate_page(db, uploads_dir, assignment, batch_id, page["id"], 90)


# ── 這頁是誰的 ──────────────────────────────────────────

ROSTER = [{"id": 1, "account": "411000001", "name": "王小明", "seat": "I2B01"},
          {"id": 2, "account": "411000002", "name": "陳小華", "seat": "I2B02"},
          {"id": 3, "account": "411000003", "name": "林大同", "seat": None},
          {"id": 4, "account": "411000004", "name": "林大同", "seat": None}]


def _page(page_id, student_id=None, seat=None, name=None, questions=()):
    return {"id": page_id, "submission_id": None, "student_id": student_id, "class_seat": seat,
            "student_name": name, "questions": list(questions)}


def test_identify_by_id_seat_or_unique_name():
    assert paper.identify(_page(1, student_id="411-000-001"), ROSTER) == (1, True)
    assert paper.identify(_page(1, seat="i2b02"), ROSTER) == (2, True)
    assert paper.identify(_page(1, name="王 小明"), ROSTER) == (1, True)
    assert paper.identify(_page(1, name="林大同"), ROSTER) == (None, True)  # 同名的不用姓名配對
    assert paper.identify(_page(1), ROSTER) == (None, False)


def test_two_pages_with_mark_on_either_page():
    # 王小明：學號寫在第 1 頁；陳小華：班級座號寫在第 2 頁（第 1 頁沒寫）
    pages = [_page(10, student_id="411000001", questions=["13-1 第1題"]),
             _page(11, questions=["13-2 第1題"]),
             _page(12, questions=["13-1 第1題"]),
             _page(13, seat="I2B02", questions=["13-2 第1題"])]
    mapping, uncertain = paper.suggest_detail(pages, ROSTER)
    # 11：前一頁是王小明，且王小明還沒寫過 13-2 → 王小明
    # 12：前一頁（11）的王小明已經寫過 13-1 第1題 → 不是他；下一頁是陳小華 → 陳小華
    assert mapping == {10: 1, 11: 1, 12: 2, 13: 2}
    assert uncertain == set()


def test_ambiguous_page_picks_student_with_fewer_pages_and_flags_it():
    pages = [_page(10, student_id="411000001"), _page(11, student_id="411000001"),
             _page(12), _page(13, student_id="411000002")]
    mapping, uncertain = paper.suggest_detail(pages, ROSTER)
    assert mapping[12] == 1 and uncertain == {12}  # 前後都可能：先跟前一頁（多半是背面），但王小明已有 2 頁，請助教確認

    pages = [_page(10, student_id="411000001", questions=["1"]), _page(11, questions=["1"]),
             _page(12, student_id="411000002", questions=["1"])]
    mapping, uncertain = paper.suggest_detail(pages, ROSTER)
    assert mapping[11] is None and uncertain == {11}  # 前後兩位都寫過第 1 題：不猜

    mapping, uncertain = paper.suggest_detail([_page(10, student_id="999")], ROSTER)
    assert mapping == {10: None} and uncertain == {10}  # 寫了但名單沒有


# 學號連號：讀錯一碼常剛好變成另一位同學（真實試跑時發現）
DENSE = [{"id": 10 + n, "account": f"4110000{n:02d}", "name": name, "seat": None}
         for n, name in enumerate(["王小明", "陳小華", "林志豪", "張雅婷", "李建宏", "吳佳穎"], start=1)]


def test_name_cross_checks_a_misread_id():
    # 學號讀成陳小華的，但姓名寫張雅婷 → 選張雅婷並請確認
    student, _, note = paper.identify_detail(_page(1, student_id="411000002", name="張雅婷"), DENSE)
    assert student == 14 and "姓名相符" in note
    # 姓名有看不清楚的字也算相符
    student, _, note = paper.identify_detail(_page(1, student_id="411000002", name="張[?]婷"), DENSE)
    assert student == 14 and note
    # 姓名像（有共同的字）就照學號，不打擾助教
    assert paper.identify_detail(_page(1, student_id="411000002", name="陳小[?]"), DENSE) == (12, True, None)
    # 姓名完全不像、也找不到相符的：保留學號對到的人，但請確認
    student, _, note = paper.identify_detail(_page(1, student_id="411000002", name="趙錢孫"), DENSE)
    assert student == 12 and "學號可能讀錯一碼" in note


def test_unknown_id_suggests_the_one_digit_neighbour():
    roster = DENSE[:1] + [{"id": 30, "account": "411000099", "name": "周杰", "seat": None}]
    student, _, note = paper.identify_detail(_page(1, student_id="411000098"), roster)  # 只和 411000099 差一碼
    assert student == 30 and "只差一碼" in note
    # 好幾位都只差一碼、又沒姓名可挑：不猜
    student, _, note = paper.identify_detail(_page(1, student_id="411000009"), DENSE)
    assert student is None and note == paper.NO_MATCH_ID
    # 好幾位只差一碼時，用姓名挑
    student, _, note = paper.identify_detail(_page(1, student_id="411000009", name="林志[?]"), DENSE)
    assert student == 13 and note


def test_same_seat_in_batch_follows_the_matched_page():
    # 名單沒有班級座號：第 2 頁只寫座號，第 3 頁寫座號＋姓名 → 兩頁都是林志豪
    pages = [_page(1, student_id="411000001", questions=["13-1"]),
             _page(2, seat="I2B53", questions=["13-1"]), _page(3, seat="I2B53", name="林志豪", questions=["13-2"])]
    mapping, notes = paper.suggest_notes(pages, DENSE)
    assert mapping == {1: 11, 2: 13, 3: 13} and notes == {}


def test_seat_number_matches_id_suffix_when_examples_agree():
    # 名單沒有座號欄；已確認的例子都是「座號末兩碼 = 學號末兩碼」→ 用座號＋姓名推測
    examples = [("I2B01", "411000001"), ("I2B02", "411000002"), ("I2B03", "411000003")]
    pages = [_page(1, seat="I2B04", name="張雅[?]"),      # 座號對到張雅婷、姓名相符 → 不用確認
             _page(2, seat="I2B05", name="李明德"),       # 座號對到李建宏、只有一個字相同 → 選了但要確認
             _page(3, seat="I2B06", name="趙錢孫"),       # 姓名完全不像 → 不猜
             _page(4, seat="I2B06")]                      # 只有座號、末兩碼只有一位 → 選了但要確認
    mapping, notes = paper.suggest_notes(pages, DENSE, examples)
    assert mapping[1] == 14 and 1 not in notes
    assert mapping[2] == 15 and "一個字相同" in notes[2]
    assert mapping[3] is None
    assert mapping[4] == 16 and "學號末兩碼" in notes[4]
    # 例子不夠或不一致：不用這條規則
    assert paper.suggest_notes(pages[3:], DENSE, examples[:2])[0][4] is None
    assert not paper.seat_rule_holds(examples + [("I2B09", "411000004"), ("I2B08", "411000005")])
    assert paper.seat_rule_holds(examples + [("I2B04", "411000004"), ("I2B09", "411000005")])  # 5 個裡 4 個符合（座號讀錯一個）也算


def test_unmarked_back_page_follows_previous_page():
    # 真實試跑：第 17 頁寫了身分但對不上名單，第 18 頁（背面）被給了下一位，連帶第 20 頁也被推給再下一位
    pages = [_page(16, student_id="411000001", questions=["13-1"]), _page(17, name="趙錢孫", questions=["13-1"]),
             _page(18, questions=["13-2"]), _page(19, student_id="411000002", questions=["13-1"]),
             _page(20, questions=["13-2"])]
    mapping, notes, follows = paper.suggest_follows(pages, DENSE)
    assert mapping[18] is None and notes[18] == paper.FOLLOW_UNKNOWN  # 等前一頁選好再跟著選
    assert mapping[20] == 12 and 20 not in notes  # 背面跟前一頁，不被推給下一位
    assert follows == {18, 20}


def test_same_seat_needs_a_compatible_name_and_first_blank_page_is_flagged():
    pages = [_page(1, seat="I2B53", name="林志豪", questions=["13-1"]),
             _page(2, seat="I2B53", name="趙錢孫", questions=["13-2"])]  # 座號一樣但姓名完全不像：不跟
    mapping, notes = paper.suggest_notes(pages, DENSE)
    assert mapping[1] == 13 and mapping[2] is None
    # 批次第一頁沒寫身分：先給下一位，但提醒可能是上一批最後一頁的背面
    mapping, notes = paper.suggest_notes([_page(1, questions=["13-2"]), _page(2, student_id="411000001", questions=["13-1"])], DENSE)
    assert mapping[1] == 11 and notes[1] == paper.FIRST_PAGE_BLANK


def test_roster_seat_is_saved_and_used(client, app):
    db = app.state.db
    response = client.post("/assignments/create", data={
        "title": "紙本練習", "course_name": "", "term": "", "due_at": "", "then": "",
        "roster": "411000001 王小明 I2B01\n411000002 陳小華"}, follow_redirects=False)
    assignment_id = int(response.headers["location"].rsplit("/", 1)[1].split("?")[0])
    seats = {s["account"]: s["seat"] for s in queries.list_submissions(db, assignment_id)}
    assert seats == {"411000001": "I2B01", "411000002": None}
    client.post(f"/assignments/{assignment_id}/students", data={"roster": "411000002\t陳小華\tI2B02"})
    assert {s["account"]: s["seat"] for s in queries.list_submissions(db, assignment_id)}["411000002"] == "I2B02"
    assert "I2B02" in client.get(f"/assignments/{assignment_id}").text


def test_rotate_and_reread_routes(client, app):
    db = app.state.db
    location = client.post("/samples", follow_redirects=False).headers["location"]
    buffer = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(buffer, format="JPEG")
    batch_url = client.post(f"{location}/paper", files=[("files", ("p.jpg", buffer.getvalue(), "image/jpeg"))],
                            follow_redirects=False).headers["location"]
    batch_id = int(batch_url.rsplit("/", 1)[1])
    # 辨識中：頁面顯示進度，JS 輪詢 /status，辨識完自動重新載入
    assert "data-paper-progress" in client.get(batch_url).text
    status = client.get(f"{batch_url}/status")
    assert status.headers["cache-control"] == "no-store"
    assert status.json() == {"pages": 1, "finished": 0, "failed": 0, "active": True, "eta": None}
    while app.state.grading.process_next():
        pass
    assert client.get(f"{batch_url}/status").json()["active"] is False
    page = paper.list_pages(db, batch_id)[0]
    html = client.get(batch_url).text
    assert "向左轉" in html and "重新辨識" in html and "沒寫身分" in html
    response = client.post(f"{batch_url}/pages/{page['id']}/rotate", data={"direction": "left"}, follow_redirects=False)
    assert response.headers["location"].endswith(f"#page-{page['id']}")
    assert paper.list_pages(db, batch_id)[0]["rotation"] == 270
    assert f"?v=270" in client.get(batch_url).text  # 圖片網址跟著變，瀏覽器才不會顯示舊圖
    client.post(f"{batch_url}/pages/{page['id']}/reread")
    assert paper.list_pages(db, batch_id)[0]["status"] == "queued"
    response = client.post(f"{batch_url}/pages/{page['id']}/reread")
    assert "辨識中" in unquote_location(response)


def unquote_location(response) -> str:
    from urllib.parse import unquote
    return unquote(response.text if response.status_code == 200 else response.headers.get("location", ""))


def test_paper_thumbnails_open_in_page_viewer(client, db, user_id, uploads_dir):
    """看大圖用同一頁的檢視器（data-lightbox）；連結帶旋轉版本，轉過的頁面不會看到舊圖。"""
    from app.services import demo, paper as paper_service, queries as q

    demo.create_demo_course(db, uploads_dir, user_id)
    quiz = next(r["id"] for r in q.assignment_progress(db, user_id) if r["title"] == "範例 Ex.3 紙本小考")
    batch = paper_service.list_batches(db, quiz)[0]
    page = client.get(f"/assignments/{quiz}/paper/{batch['id']}").text
    assert page.count('data-lightbox="paper"') == 7 and ".jpg?v=90" in page and 'data-caption="第 1 頁' in page


def _numbered(page_id, page_no, **kw):
    return {**_page(page_id, **kw), "page_no": page_no}


def test_new_student_candidates_flag_likely_misreads():
    pages = [
        _numbered(1, 1, student_id="411000001"),                     # 名單裡有
        _numbered(2, 2, student_id="4110-00010", name="張 三"),        # 名單沒有；寫法不同也當同一個學號
        _numbered(3, 3, student_id="411000010", seat="i2b10"),
        _numbered(4, 4, student_id="411000005"),                     # 和 411000001～4 只差一碼：可能讀錯
        _numbered(5, 5, student_id="41100002"),                      # 少一碼
        _numbered(6, 6, name="王小明"),                               # 沒寫學號：不列
    ]
    found = {c["account"]: c for c in paper.new_student_candidates(pages, ROSTER)}
    assert set(found) == {"411000010", "411000005", "41100002"}
    ten = found["411000010"]
    assert ten["name"] == "張三" and ten["seat"] == "I2B10" and [p["no"] for p in ten["pages"]] == [2, 3]
    assert ten["checked"] and not ten["warnings"]
    assert not found["411000005"]["checked"] and "只差一碼" in found["411000005"]["warnings"][0]
    assert not found["41100002"]["checked"] and "有 8 碼" in found["41100002"]["warnings"][0]
    # 已確認的頁面不再列出
    assert paper.new_student_candidates([{**pages[1], "submission_id": 9}], ROSTER) == []


def test_add_read_ids_as_students(client, db, user_id, uploads_dir):
    """一鍵把讀到的學號加成學生：助教勾選、可先改；加入後頁面自動對應，仍要按確認。"""
    from app.services import demo, paper as paper_service, queries as q

    demo.create_demo_course(db, uploads_dir, user_id)
    quiz = next(r["id"] for r in q.assignment_progress(db, user_id) if r["title"] == "範例 Ex.3 紙本小考")
    batch = paper_service.list_batches(db, quiz)[0]
    url = f"/assignments/{quiz}/paper/{batch['id']}"
    page = client.get(url).text
    assert "名單裡沒有這 1 個學號" in page and 'value="S11000099"' in page
    assert client.post(f"{url}/students", data={"row": "1"}, follow_redirects=False).headers["location"].count("error=") == 1
    response = client.post(f"{url}/students", data={"row": "1", "add_1": "1", "account_1": "S11000099",
                                                     "name_1": "新同學", "seat_1": ""}, follow_redirects=False)
    assert "message=" in response.headers["location"]
    students = {s["account"]: s for s in q.list_submissions(db, quiz)}
    assert students["S11000099"]["name"] == "新同學"
    page = client.get(url).text
    assert "名單裡沒有這" not in page            # 已經在名單裡，不再列出
    pages = paper_service.list_pages(db, batch["id"])
    suggested = paper_service.suggest(pages, q.list_submissions(db, quiz))
    page7 = next(p for p in pages if p["student_id"] == "S11000099")
    assert suggested[page7["id"]] == students["S11000099"]["id"]   # 自動選好，但還沒確認
    assert page7["submission_id"] is None and paper_service.get_batch(db, quiz, batch["id"])["confirmed_at"] is None
