"""帳號、登入、登出與權限。"""

import pytest
from fastapi.testclient import TestClient

from app import config
from app.routers.deps import safe_next
from app.services import auth, queries
from app.services.importer import import_sample
from tests.conftest import PASSWORD, signup


def _login(client, username, password=PASSWORD, next_url="/"):
    return client.post("/login", data={"username": username, "password": password, "next": next_url},
                       follow_redirects=False)


# ── 服務層 ──────────────────────────────────────────────

def test_password_hash_round_trip():
    stored = auth.hash_password("secret-pass")
    assert stored != "secret-pass" and stored.startswith("scrypt$")
    assert auth.verify_password("secret-pass", stored)
    assert not auth.verify_password("wrong-pass", stored)
    assert not auth.verify_password("secret-pass", "garbage")


@pytest.mark.parametrize("username, password, message", [
    ("ab", PASSWORD, "3～32"),
    ("有中文", PASSWORD, "3～32"),
    ("good_name", "short", "8～128"),
    ("good_name", "x" * 200, "8～128"),
])
def test_create_user_validation(db, username, password, message):
    with pytest.raises(auth.AuthError, match=message):
        auth.create_user(db, username, password)


def test_duplicate_username_ignores_case(db):
    auth.create_user(db, "Teacher", PASSWORD)
    with pytest.raises(auth.AuthError, match="已經有人使用"):
        auth.create_user(db, "teacher", PASSWORD)
    assert auth.authenticate(db, "TEACHER", PASSWORD)["username"] == "Teacher"
    assert auth.authenticate(db, "teacher", "wrong-password") is None
    assert auth.authenticate(db, "nobody", PASSWORD) is None


def test_first_user_claims_existing_assignments(db, uploads_dir):
    orphan = import_sample(db, uploads_dir)
    first = auth.create_user(db, "first", PASSWORD)
    second = auth.create_user(db, "second", PASSWORD)
    assert [a["id"] for a in queries.list_assignments(db, first)] == [orphan]
    assert queries.list_assignments(db, second) == []


def test_session_expires_and_is_stored_hashed(db):
    user_id = auth.create_user(db, "someone", PASSWORD)
    token = auth.create_session(db, user_id, clock=lambda: 1000.0)
    with db.connect() as conn:
        stored = conn.execute("SELECT token_hash FROM sessions").fetchone()["token_hash"]
    assert stored != token
    assert auth.session_user(db, token, clock=lambda: 1001.0)["id"] == user_id
    assert auth.session_user(db, token, clock=lambda: 1000.0 + config.SESSION_DAYS * 86400 + 1) is None
    assert auth.session_user(db, "not-a-token") is None and auth.session_user(db, None) is None


def test_login_throttle():
    now = [0.0]
    throttle = auth.LoginThrottle(max_failures=2, window=60, clock=lambda: now[0])
    throttle.record_failure("user:a", "ip:1")
    assert not throttle.blocked("user:a")
    throttle.record_failure("user:a", "ip:1")
    assert throttle.blocked("user:a") and throttle.blocked("user:b", "ip:1")
    now[0] = 61
    assert not throttle.blocked("user:a", "ip:1")
    throttle.record_failure("user:a")
    throttle.record_failure("user:a")
    throttle.reset("user:a")
    assert not throttle.blocked("user:a")


@pytest.mark.parametrize("target, expected", [
    ("/assignments/1", "/assignments/1"),
    ("//evil.example", "/"),
    ("https://evil.example", "/"),
    ("/\\evil.example", "/"),
    ("", "/"),
    (None, "/"),
])
def test_safe_next(target, expected):
    assert safe_next(target) == expected


# ── 頁面 ────────────────────────────────────────────────

def test_pages_require_login(anon):
    response = anon.get("/assignments/1?x=1", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fassignments%2F1%3Fx%3D1"
    assert anon.post("/samples", follow_redirects=False).headers["location"] == "/login"
    assert anon.get("/settings", follow_redirects=False).status_code == 303
    assert "登入" in anon.get("/login").text
    assert "註冊" in anon.get("/signup").text
    assert anon.get("/static/css/style.css").status_code == 200


def test_signup_login_logout(anon):
    assert signup(anon, "teacher").headers["location"] == "/"
    assert "teacher" in anon.get("/").text
    # 已登入時打開登入頁直接回去
    assert anon.get("/login?next=/settings", follow_redirects=False).headers["location"] == "/settings"

    assert anon.post("/logout", follow_redirects=False).headers["location"] == "/login"
    assert anon.get("/", follow_redirects=False).status_code == 303

    assert _login(anon, "teacher", "wrong-password").status_code == 400
    response = _login(anon, "teacher", next_url="https://evil.example")
    assert response.status_code == 303 and response.headers["location"] == "/"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert anon.get("/").status_code == 200


def test_signup_errors(anon):
    signup(anon, "teacher")
    anon.post("/logout")
    response = signup(anon, "teacher")
    assert response.status_code == 400 and "已經有人使用" in response.text
    response = anon.post("/signup", data={"username": "other", "password": PASSWORD, "password_again": "different-1"})
    assert response.status_code == 400 and "不一樣" in response.text


def test_signup_code(anon, monkeypatch):
    monkeypatch.setattr(config, "SIGNUP_CODE", "letmein")
    assert "邀請碼" in anon.get("/signup").text
    data = {"username": "teacher", "password": PASSWORD, "password_again": PASSWORD}
    response = anon.post("/signup", data={**data, "code": "wrong"})
    assert response.status_code == 400 and "邀請碼不正確" in response.text
    assert anon.post("/signup", data={**data, "code": "letmein"}, follow_redirects=False).status_code == 303


def test_login_is_throttled(anon):
    signup(anon, "teacher")
    anon.post("/logout")
    for _ in range(config.LOGIN_MAX_FAILURES):
        assert _login(anon, "teacher", "wrong-password").status_code == 400
    # 鎖住之後連正確的密碼也要等
    response = _login(anon, "teacher")
    assert response.status_code == 429 and "太多次" in response.text


def test_cross_site_post_is_rejected(client):
    response = client.post("/samples", headers={"origin": "https://evil.example"}, follow_redirects=False)
    assert response.status_code == 403
    assert client.post("/samples", headers={"origin": "null"}, follow_redirects=False).status_code == 403
    response = client.post("/samples", headers={"origin": "http://testserver"}, follow_redirects=False)
    assert response.status_code == 303


def test_users_only_see_their_own_assignments(app, client):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    with TestClient(app) as other:
        signup(other, "someone_else")
        assert f"href=\"{location}\"" not in other.get("/").text
        assert other.get(location).status_code == 404
        assert other.get(f"{location}/rubric").status_code == 404
        assert other.post(f"{location}/delete").status_code == 404
    assert client.get(location).status_code == 200
    assert f"href=\"{location}\"" in client.get("/").text
