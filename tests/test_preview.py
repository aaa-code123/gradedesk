from app.services import queries
from app.services.preview import find_file


def _sample(client, db):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    subs = {row["account"]: row["id"] for row in queries.list_submissions(db, assignment_id)}
    return assignment_id, subs


def _view(assignment_id, submission_id, name):
    return f"/assignments/{assignment_id}/submissions/{submission_id}/view/{name}"


def test_html_preview_is_sandboxed(client, db):
    assignment_id, subs = _sample(client, db)
    response = client.get(_view(assignment_id, subs["S11000001"], "index.html"))
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    csp = response.headers["content-security-policy"]
    assert csp.startswith("sandbox allow-same-origin;") and "allow-scripts" not in csp
    assert "frame-ancestors 'self'" in csp and "script-src" not in csp  # default-src 'none' 擋掉 script
    assert '<img src="photo.png"' in response.text
    # 相對路徑的圖片
    image = client.get(_view(assignment_id, subs["S11000001"], "photo.png"))
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    # 一般頁面維持原本的 CSP
    assert "frame-ancestors 'none'" in client.get(f"/assignments/{assignment_id}").headers["content-security-policy"]


def test_submission_page_shows_preview_and_images(client, db):
    assignment_id, subs = _sample(client, db)
    page = client.get(f"/assignments/{assignment_id}/submissions/{subs['S11000001']}").text
    assert f'<iframe src="{_view(assignment_id, subs["S11000001"], "index.html")}"' in page
    assert f'<img class="attachment" src="{_view(assignment_id, subs["S11000001"], "photo.png")}"' in page


def test_preview_only_serves_this_submissions_files(client, db):
    assignment_id, subs = _sample(client, db)
    own = subs["S11000006"]
    assert client.get(_view(assignment_id, own, "index.html")).status_code == 200
    assert client.get(_view(assignment_id, own, "photo.png")).status_code == 404  # 別的學生的檔案
    assert client.get(_view(assignment_id, own, "../S11000001_範例學生甲/index.html")).status_code == 404
    assert client.get(_view(assignment_id, own, "..%2F..%2Fgrading.db")).status_code == 404
    assert client.get(_view(assignment_id, own, "作業.doc")).status_code == 404  # 不能預覽的類型
    assert client.get(_view(assignment_id, subs["S11000005"], "說明.txt")).status_code == 404


def test_find_file_is_case_insensitive_and_stays_inside():
    files = [{"rel_path": "dl/S1_甲/index.html"}, {"rel_path": "dl/S1_甲/img/Me.PNG"}]
    assert find_file(files, "img/me.png")["rel_path"] == "dl/S1_甲/img/Me.PNG"
    assert find_file(files, "img/../index.html")["rel_path"] == "dl/S1_甲/index.html"
    assert find_file(files, "../S2_乙/index.html") is None
    assert find_file(files, "nope.html") is None


def test_other_users_cannot_preview(client, db, app):
    from tests.conftest import signup
    from fastapi.testclient import TestClient
    assignment_id, subs = _sample(client, db)
    with TestClient(app) as other:
        assert signup(other, "someone").status_code == 303
        assert other.get(_view(assignment_id, subs["S11000001"], "index.html")).status_code == 404


def test_big5_html_is_served_as_utf8(tmp_path):
    from app.services.preview import content_for
    page = tmp_path / "index.html"
    page.write_bytes('<meta charset="big5"><p>我的網頁</p>'.encode("cp950"))
    body, media_type = content_for(page, "x/index.html")
    assert media_type == "text/html; charset=utf-8" and "我的網頁" in body.decode("utf-8")
    assert content_for(page, "x/script.js") is None
