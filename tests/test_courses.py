"""課程：先建立沒有作業的課程、在課程裡新增作業、改名（作業一起搬）、刪除空課程。"""

from app.services import courses, queries


def _create_assignment(client, course, term):
    data = {"title": "Ex.1", "course_name": course, "term": term, "due_at": "", "roster": ""}
    response = client.post("/assignments/create", data=data, follow_redirects=False)
    assert response.status_code == 303
    return int(response.headers["location"].split("/")[2].split("#")[0].split("?")[0])


def test_add_empty_course_shows_on_home_and_sidebar(client):
    response = client.post("/courses", data={"name": " 資料庫系統 ", "term": "115-1"}, follow_redirects=False)
    assert response.status_code == 303 and "message=" in response.headers["location"]
    page = client.get("/").text
    assert "資料庫系統" in page and "還沒有作業" in page
    # 課程的「新增作業」會帶入課程和學期
    assert "/assignments/new?mode=manual&amp;course=%E8%B3%87%E6%96%99%E5%BA%AB%E7%B3%BB%E7%B5%B1&amp;term=115-1" in page
    new_page = client.get("/assignments/new", params={"mode": "manual", "course": "資料庫系統", "term": "115-1"}).text
    assert 'value="資料庫系統"' in new_page and 'value="115-1"' in new_page
    # 重複、保留名稱、空白都擋下
    again = client.post("/courses", data={"name": "資料庫系統", "term": "115-1"}, follow_redirects=False)
    assert "error=" in again.headers["location"]
    assert "error=" in client.post("/courses", data={"name": "未分類"}, follow_redirects=False).headers["location"]
    assert "error=" in client.post("/courses", data={"name": "  "}, follow_redirects=False).headers["location"]


def test_rename_moves_assignments_and_delete_rules(client, db, user_id):
    assignment_id = _create_assignment(client, "資料庫", "115-1")
    client.post("/courses/rename", data={"old_name": "資料庫", "old_term": "115-1", "name": "資料庫系統", "term": "115-1"})
    assert queries.get_assignment(db, assignment_id)["course_name"] == "資料庫系統"
    # 有作業的課程不能刪
    response = client.post("/courses/delete", data={"name": "資料庫系統", "term": "115-1"}, follow_redirects=False)
    assert "error=" in response.headers["location"]
    # 空的課程可以刪
    courses.add_course(db, user_id, "網頁設計", "")
    client.post("/courses/delete", data={"name": "網頁設計", "term": ""})
    assert all(c["name"] != "網頁設計" for c in courses.list_courses(db, user_id))
    # 名稱清單也包含另外建立的課程，新增作業時可以選
    courses.add_course(db, user_id, "演算法", "")
    assert set(queries.course_names(db, user_id)) == {"資料庫系統", "演算法"}


def test_courses_are_per_user(client, anon, db, user_id):
    courses.add_course(db, user_id, "只有我看得到", "")
    from tests.conftest import signup
    signup(anon, "other_ta")
    assert "只有我看得到" not in anon.get("/").text


# ── 課程名單 ────────────────────────────────────────────

ROSTER = "410000001\t王小明\tI2B14\n410000002\t陳小華\tI2B15"


def test_course_roster_fills_new_assignment(client, db, user_id):
    response = client.post("/courses", data={"name": "資料庫系統", "term": "115-1", "roster": ROSTER},
                           follow_redirects=False)
    assert "2" in response.headers["location"] and "error=" not in response.headers["location"]
    assert [r["seat"] for r in courses.get_roster(db, user_id, "資料庫系統", "115-1")] == ["I2B14", "I2B15"]
    assert courses.roster_counts(db, user_id) == {("資料庫系統", "115-1"): 2}
    home = client.get("/").text
    assert "學生名單（2 位）" in home
    new_page = client.get("/assignments/new", params={"mode": "manual", "course": "資料庫系統", "term": "115-1"}).text
    assert "已有 2 位學生的課程名單" in new_page
    # 名單留空：整份課程名單帶進作業，班級座號也帶進去
    assignment_id = _create_assignment(client, "資料庫系統", "115-1")
    rows = queries.list_submissions(db, assignment_id)
    assert {(r["account"], r["seat"]) for r in rows} == {("410000001", "I2B14"), ("410000002", "I2B15")}


def test_pasted_roster_only_gets_seats_from_course(client, db, user_id):
    courses.add_course(db, user_id, "資料庫系統", "", [("410000001", "王小明", "I2B14"), ("410000002", "陳小華", "")])
    data = {"title": "Ex.2", "course_name": "資料庫系統", "term": "", "due_at": "", "roster": "410000001 王小明"}
    response = client.post("/assignments/create", data=data, follow_redirects=False)
    assignment_id = int(response.headers["location"].split("/")[2].split("?")[0].split("#")[0])
    rows = queries.list_submissions(db, assignment_id)
    assert [(r["account"], r["seat"]) for r in rows] == [("410000001", "I2B14")]


def test_edit_roster_page_and_apply_to_assignments(client, db, user_id):
    assignment_id = _create_assignment(client, "資料庫系統", "")
    page = client.get("/courses/roster", params={"name": "資料庫系統", "term": ""})
    assert page.status_code == 200 and "同時補進這門課現有的 1 份作業" in page.text
    response = client.post("/courses/roster", data={"name": "資料庫系統", "term": "", "roster": ROSTER, "apply": "1"},
                           follow_redirects=False)
    assert response.status_code == 303
    shown = client.get(response.headers["location"]).text
    assert "已儲存名單 2 位學生" in shown and "410000001\t王小明\tI2B14" in shown
    assert len(queries.list_submissions(db, assignment_id)) == 2
    # 不勾「補進作業」只改課程名單
    client.post("/courses/roster", data={"name": "資料庫系統", "term": "", "roster": ROSTER + "\n410000003 林小美"})
    assert len(queries.list_submissions(db, assignment_id)) == 2
    assert len(courses.get_roster(db, user_id, "資料庫系統", "")) == 3
    # 格式錯誤顯示在頁面上，保留輸入
    bad = client.post("/courses/roster", data={"name": "資料庫系統", "term": "", "roster": "只有一欄"})
    assert bad.status_code == 400 and "只有一欄" in bad.text
    assert client.get("/courses/roster", params={"name": "不存在", "term": ""}).status_code == 404
    assert client.get("/courses/roster", params={"name": "未分類", "term": ""}).status_code == 404


def test_rename_and_delete_move_roster(client, db, user_id):
    courses.add_course(db, user_id, "資料庫", "", [("410000001", "王小明", "")])
    client.post("/courses/rename", data={"old_name": "資料庫", "old_term": "", "name": "資料庫系統", "term": ""})
    assert [r["account"] for r in courses.get_roster(db, user_id, "資料庫系統", "")] == ["410000001"]
    assert courses.get_roster(db, user_id, "資料庫", "") == []
    client.post("/courses/delete", data={"name": "資料庫系統", "term": ""})
    assert courses.roster_counts(db, user_id) == {}


def test_delete_course_with_assignments(client, db, user_id, uploads_dir):
    first = _create_assignment(client, "資料庫", "115-1")
    second = _create_assignment(client, "資料庫", "115-1")
    other = _create_assignment(client, "網頁設計", "115-1")
    folder = uploads_dir / queries.get_assignment(db, first)["storage_dir"]
    folder.mkdir(parents=True, exist_ok=True)
    # 沒勾「連同作業一起刪除」不會刪
    response = client.post("/courses/delete", data={"name": "資料庫", "term": "115-1"}, follow_redirects=False)
    assert "error=" in response.headers["location"]
    assert queries.get_assignment(db, first) is not None
    response = client.post("/courses/delete", data={"name": "資料庫", "term": "115-1", "with_assignments": "1"},
                           follow_redirects=False)
    assert "error=" not in response.headers["location"]
    assert queries.get_assignment(db, first) is None and queries.get_assignment(db, second) is None
    assert not folder.exists()
    assert queries.get_assignment(db, other) is not None  # 別的課不受影響
    assert "資料庫" not in queries.course_names(db, user_id)
