"""外觀設定：主題配色、字級存在 cookie，每頁的 <html> 帶上設定；不合法的值不採用。"""

from datetime import datetime
from types import SimpleNamespace

from app.ui import greeting, icon, prefs


def test_default_appearance(client):
    page = client.get("/").text
    assert 'data-theme="indigo"' in page and 'data-size="md"' in page


def test_save_appearance_form(client):
    response = client.post("/settings/appearance", data={"theme": "night", "size": "xl"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/settings?")
    page = client.get("/settings").text
    assert 'data-theme="night"' in page and 'data-size="xl"' in page
    assert 'content="dark"' in page
    # 設定頁目前的選項是勾選的
    assert 'value="night" checked' in page and 'value="xl" checked' in page


def test_save_appearance_fetch_and_invalid_values(client):
    response = client.post("/settings/appearance", data={"theme": "forest", "size": "lg"},
                           headers={"X-Requested-With": "fetch"})
    assert response.status_code == 204
    client.post("/settings/appearance", data={"theme": "<script>", "size": "huge"}, headers={"X-Requested-With": "fetch"})
    page = client.get("/").text
    assert 'data-theme="forest"' in page and 'data-size="lg"' in page
    # 被竄改的 cookie 也不採用
    fake = SimpleNamespace(cookies={"gd_theme": "evil", "gd_size": "999px"})
    assert prefs(fake) == {"theme": "indigo", "size": "md"}


def test_appearance_needs_login(anon):
    response = anon.post("/settings/appearance", data={"theme": "night"}, follow_redirects=False)
    assert response.status_code in (303, 401)
    assert "gd_theme" not in response.headers.get("set-cookie", "")


def test_icon_and_greeting():
    svg = str(icon("check"))
    assert svg.startswith("<svg") and 'aria-hidden="true"' in svg
    labelled = str(icon("x", '打叉"<'))
    assert 'aria-label="打叉&#34;&lt;"' in labelled
    assert greeting(datetime(2026, 12, 17, 8)) == "早安"
    assert greeting(datetime(2026, 12, 17, 22)) == "晚安"
