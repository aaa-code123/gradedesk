"""公開試用站（TRIAL_MODE）：每頁提醒、註冊後自動載入教學範例。"""

from fastapi.testclient import TestClient

from app import config
from app.templating import templates
from tests.conftest import signup


def test_trial_site_banner_and_demo_on_signup(app, monkeypatch):
    monkeypatch.setattr(config, "TRIAL_MODE", True)
    monkeypatch.setitem(templates.env.globals, "trial", True)
    with TestClient(app) as client:
        assert "試用站" in client.get("/login").text
        assert signup(client, "visitor").status_code == 303
        home = client.get("/").text
        assert "試用站" in home and "範例 Ex.1" in home  # 一註冊就有教學範例的作業


def test_normal_site_has_no_banner_and_no_auto_demo(client):
    home = client.get("/").text
    assert "試用站" not in home and "範例 Ex.1" not in home
