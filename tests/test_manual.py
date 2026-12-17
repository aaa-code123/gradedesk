import io
import zipfile

import pytest

from app.services import queries
from app.services.manual import ManualError, clean_info, parse_roster


def test_parse_roster_formats():
    text = "學號\t姓名\n410000001\t王小明\n410000002, 陳小華\n410000003 林 大 同\n\n410000001 重複\nB10\n"
    assert parse_roster(text) == [("410000001", "王小明", ""), ("410000002", "陳小華", ""), ("410000003", "林 大 同", ""),
                                  ("B10", "B10", "")]
    # 第三欄是班級座號：Tab 分欄、或空白分隔且最後一段像座號（英數字、有數字）
    assert parse_roster("410000001\t王小明\tI2B14\n410000002 陳 小華 I2B15\n410000003 Mary Ann") == [
        ("410000001", "王小明", "I2B14"), ("410000002", "陳 小華", "I2B15"), ("410000003", "Mary Ann", "")]
    with pytest.raises(ManualError, match="第 2 行"):
        parse_roster("410000001 王\n學號？ 李")
    assert parse_roster("") == []


def test_clean_info():
    info = clean_info(" Ex.1 ", " 資料庫系統 ", "115-1", "2026-12-31T23:59")
    assert (info.title, info.course_name, info.term, info.due_at) == ("Ex.1", "資料庫系統", "115-1", "2026-12-31 23:59")
    assert clean_info("A", "", "", "").course_name is None
    for args in (("", "", "", ""), ("A", "", "", "明天"), ("A" * 101, "", "", "")):
        with pytest.raises(ManualError):
            clean_info(*args)


def _create(client, **extra):
    data = {"title": "Ex.1 SQL", "course_name": "資料庫系統", "term": "115-1", "due_at": "",
            "roster": "410000001 王小明\n410000002 陳小華", **extra}
    response = client.post("/assignments/create", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    return int(response.headers["location"].split("/")[2].split("#")[0].split("?")[0]), response.headers["location"]


def test_manual_assignment_roster_and_upload(client, db):
    assignment_id, location = _create(client, then="paper")
    assert location.endswith("#paper")
    subs = {row["account"]: row for row in queries.list_submissions(db, assignment_id)}
    assert set(subs) == {"410000001", "410000002"} and subs["410000001"]["status"] == "未繳"
    page = client.get(f"/assignments/{assignment_id}").text
    assert "資料庫系統" in page and "115-1" in page and 'capture="environment"' in page

    # 新增學生：已經在名單裡的略過
    response = client.post(f"/assignments/{assignment_id}/students", data={"roster": "410000002 陳小華\n410000003 林大同"},
                           follow_redirects=False)
    assert "新增 1 位學生" in client.get(response.headers["location"]).text

    # 幫學生上傳檔案（含 zip 會解開）
    submission_id = subs["410000001"]["id"]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("q2.sql", "SELECT 2;")
    files = [("files", ("q1.sql", b"SELECT 1;", "text/plain")), ("files", ("hw.zip", archive.getvalue(), "application/zip")),
             ("files", ("", b"", "application/octet-stream"))]
    response = client.post(f"/assignments/{assignment_id}/submissions/{submission_id}/files", files=files,
                           follow_redirects=False)
    assert "已加入" in client.get(response.headers["location"]).text
    names = sorted(r["rel_path"].rsplit("/", 1)[-1] for r in queries.list_files(db, submission_id))
    assert "q1.sql" in names and "q2.sql" in names
    assert queries.get_submission(db, assignment_id, submission_id)["status"] == "已繳"
    # 同名檔案不覆蓋
    client.post(f"/assignments/{assignment_id}/submissions/{submission_id}/files",
                files=[("files", ("q1.sql", b"SELECT 9;", "text/plain"))])
    names = [r["rel_path"].rsplit("/", 1)[-1] for r in queries.list_files(db, submission_id)]
    assert "q1_2.sql" in names
    # 沒選檔案
    response = client.post(f"/assignments/{assignment_id}/submissions/{submission_id}/files",
                           files=[("files", ("", b"", "application/octet-stream"))], follow_redirects=False)
    assert "沒有可以加入的檔案" in client.get(response.headers["location"]).text


def test_manual_create_errors_keep_form(client):
    response = client.post("/assignments/create", data={"title": "", "roster": "410000001 王小明"})
    assert response.status_code == 400 and "請輸入作業名稱" in response.text and "410000001 王小明" in response.text


def test_edit_info_and_home_groups_by_course(client, db):
    first, _ = _create(client)
    second, _ = _create(client, title="期中專題", course_name="網頁設計", term="115-1")
    client.post("/samples")
    response = client.post(f"/assignments/{second}/info", data={"title": "期中專題（改）", "course_name": "網頁設計",
                                                                "term": "115-2", "due_at": "2026-12-31T23:59"},
                           follow_redirects=False)
    assert "已更新作業資訊" in client.get(response.headers["location"]).text
    home = client.get("/").text
    # 課程分組、學期新的在前，側邊選單也有
    assert home.index("網頁設計") < home.index("資料庫系統")
    assert "期中專題（改）" in home and "115-2" in home and 'class="sidebar"' in home
    bad = client.post(f"/assignments/{first}/info", data={"title": ""}, follow_redirects=False)
    assert "請輸入作業名稱" in client.get(bad.headers["location"]).text


def test_folder_upload_imports_like_zip(client, db, sample_root):
    files = []
    paths = []
    for path in sorted(p for p in sample_root.rglob("*") if p.is_file()):
        relative = f"{sample_root.name}/{path.relative_to(sample_root).as_posix()}"
        files.append(("files", (path.name, path.read_bytes(), "application/octet-stream")))
        paths.append(relative)
    response = client.post("/assignments/import-folder", files=files, data={"paths": paths}, follow_redirects=False)
    assert response.status_code == 303, response.text
    assignment_id = int(response.headers["location"].rsplit("/", 1)[1])
    accounts = {row["account"] for row in queries.list_submissions(db, assignment_id)}
    assert "S11000001" in accounts

    bad = client.post("/assignments/import-folder", files=[("files", ("x.txt", b"x", "text/plain"))],
                      data={"paths": ["../x.txt"]})
    assert bad.status_code == 400 and "路徑不安全" in bad.text


def test_new_page_modes(client):
    assert "webkitdirectory" in client.get("/assignments/new?mode=folder").text
    assert 'name="roster"' in client.get("/assignments/new?mode=manual").text
    assert 'action="/assignments/import"' in client.get("/assignments/new").text


def test_paper_upload_with_one_empty_field(client, db):
    from app.services.sample import make_png

    assignment_id, _ = _create(client)
    files = [("files", ("page1.png", make_png(200, 300, (255, 255, 255)), "image/png")), ("files", ("", b"", "application/octet-stream"))]
    response = client.post(f"/assignments/{assignment_id}/paper", files=files, follow_redirects=False)
    assert response.status_code == 303 and "error" not in response.headers["location"]


def test_batch_upload_matches_students_by_filename(client, db, uploads_dir):
    assignment_id, _ = _create(client, roster="410000001 王小明\n410000002 陳小華\n410000003 林大同 I2B14\n4100000012 李四")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("打包/I2B14_第一題.txt", "座號對應")           # 班級座號
        z.writestr("打包/說明.txt", "沒有學號")                   # 對不到
    files = [
        ("files", ("410000001.sql", b"SELECT 1;")),                             # 檔名有學號
        ("files", ("index.html", b"<link href='css/a.css'>")),                  # 資料夾有學號，保留子資料夾
        ("files", ("a.css", b"body{}")),
        ("files", ("all.zip", archive.getvalue())),                             # 對不到學生的 zip 先解開
        ("files", ("readme.txt", b"?")),
    ]
    paths = ["410000001.sql", "410000002_陳小華/index.html", "410000002_陳小華/css/a.css", "all.zip", "readme.txt"]
    response = client.post(f"/assignments/{assignment_id}/files", files=files, data={"paths": paths}, follow_redirects=False)
    location = response.headers["location"]
    assert "message=" in location and location.endswith("#students")
    subs = {s["account"]: s for s in queries.list_submissions(db, assignment_id)}
    names = {acc: sorted(f["rel_path"].split("/", 1)[1] for f in queries.list_files(db, s["id"])) for acc, s in subs.items()}
    assert names["410000001"] == ["410000001.sql"]          # 410000001 不會被 4100000012 搶走，反之亦然
    assert names["410000002"] == ["css/a.css", "index.html"]
    assert names["410000003"] == ["I2B14_第一題.txt"]
    assert names["4100000012"] == []
    assert subs["410000001"]["status"] == "已繳" and subs["4100000012"]["status"] != "已繳"
    message = client.get(location).text
    assert "已加入 3 位學生、4 個檔案" in message and "2 個檔案對不到學生" in message and "readme.txt" in message


def test_batch_upload_nothing_matched(client):
    assignment_id, _ = _create(client)
    response = client.post(f"/assignments/{assignment_id}/files", files=[("files", ("x.txt", b"x"))], follow_redirects=False)
    assert "error=" in response.headers["location"]


def test_batch_upload_sends_unnamed_scans_to_paper(client, db):
    from app.services import paper
    from app.services.sample import make_png

    assignment_id, _ = _create(client, roster="410000001 王小明\n410000002 陳小華")
    photo = make_png(200, 300, (255, 255, 255))
    files = [
        ("files", ("410000001.sql", b"SELECT 1;")),
        ("files", ("IMG_0001.png", photo, "image/png")),
        ("files", ("IMG_0002.png", photo, "image/png")),
        ("files", ("readme.txt", b"?")),
    ]
    # 沒勾選：照片只是對不到學生的檔案
    response = client.post(f"/assignments/{assignment_id}/files", files=files, follow_redirects=False)
    assert paper.list_batches(db, assignment_id) == []
    assert "IMG_0001.png" in client.get(response.headers["location"]).text

    response = client.post(f"/assignments/{assignment_id}/files", files=files, data={"to_paper": "1"}, follow_redirects=False)
    location = response.headers["location"]
    assert "message=" in location and location.endswith("#students")
    batches = paper.list_batches(db, assignment_id)
    assert len(batches) == 1
    assert len(paper.list_pages(db, batches[0]["id"])) == 2
    text = client.get(location).text
    assert "2 個照片／PDF 的檔名沒有學號，已交給紙本辨識" in text
    assert "readme.txt" in text and "IMG_0001.png" not in text.split("交給紙本辨識")[1].split("。")[0]

    # 只有照片、沒有學生對到：直接跳到紙本分頁
    response = client.post(f"/assignments/{assignment_id}/files", files=files[1:3], data={"to_paper": "1"}, follow_redirects=False)
    assert "message=" in response.headers["location"] and response.headers["location"].endswith("#paper")
