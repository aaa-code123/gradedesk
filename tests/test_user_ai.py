"""模式 B（自己的金鑰）、共用金鑰每日上限、AI 草擬評分標準。"""

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import auth, queries, user_keys
from app.services.grading.providers import SPECS, FakeProvider, PermanentError
from app.services.grading.service import DONE, QUEUED, GradingService
from app.services.importer import import_sample
from app.services.rubric import RubricItem, load_rubric, save_rubric
from tests.conftest import PASSWORD, signup
from tests.test_grading_service import Clock, Scripted, _answer


class StubProvider(FakeProvider):
    """假裝是使用者選的服務；回傳和示範模式相同的假結果，不連網。"""

    def __init__(self, name, model, api_key, fail_check=None):
        super().__init__()
        self.spec = SPECS[name]
        self.model = model or "stub-model"
        self.api_key = api_key
        self.fail_check = fail_check

    def check(self):
        if self.fail_check:
            raise self.fail_check


@pytest.fixture
def made():
    return []


@pytest.fixture
def app(data_dir, made):
    def factory(name, model=None, api_key=None):
        if not api_key:
            raise ValueError("缺少金鑰")
        provider = StubProvider(name, model, api_key,
                                PermanentError("Groq 金鑰無效或已失效") if api_key == "bad-key" else None)
        made.append(provider)
        return provider

    return create_app(data_dir, providers=[FakeProvider()], start_worker=False, provider_factory=factory)


# ── 加密存放 ────────────────────────────────────────────

def test_keys_are_encrypted_and_need_the_same_master_key(db, data_dir):
    user_id = auth.create_user(db, "teacher", PASSWORD)
    cipher = user_keys.load_cipher(data_dir)
    assert (data_dir / "secret.key").exists()
    assert user_keys.load_cipher(data_dir).decrypt(cipher.encrypt(b"x")) == b"x"  # 重新啟動讀到同一把主金鑰

    user_keys.save_settings(db, cipher, user_id, "claude", None, "sk-ant-secret-1234")
    with db.connect() as conn:
        stored = conn.execute("SELECT encrypted_key FROM user_ai_keys").fetchone()["encrypted_key"]
    assert "secret" not in stored
    assert user_keys.get_api_key(db, cipher, user_id) == "sk-ant-secret-1234"
    settings = user_keys.get_settings(db, user_id)
    assert settings.provider == "claude" and settings.key_hint == "…1234"

    with pytest.raises(user_keys.KeyUnavailable):
        user_keys.get_api_key(db, Fernet(Fernet.generate_key()), user_id)

    user_keys.delete_settings(db, user_id)
    assert user_keys.get_settings(db, user_id) is None and user_keys.get_api_key(db, cipher, user_id) is None


def test_secret_key_from_environment(tmp_path):
    secret = Fernet.generate_key().decode()
    cipher = user_keys.load_cipher(tmp_path / "unused", secret)
    assert Fernet(secret.encode()).decrypt(cipher.encrypt(b"x")) == b"x"
    assert not (tmp_path / "unused").exists()


# ── 設定頁 ──────────────────────────────────────────────

def test_settings_page_saves_checked_key(client, app, user_id, made):
    page = client.get("/settings")
    assert page.status_code == 200 and "示範模式" in page.text

    response = client.post("/settings", data={"provider": "claude", "model": "", "api_key": " sk-good-9876 "},
                           follow_redirects=False)
    assert response.status_code == 303
    page = client.get(response.headers["location"])
    assert "已儲存" in page.text and "…9876" in page.text and "sk-good-9876" not in page.text
    assert made[-1].api_key == "sk-good-9876"

    ai = app.state.grading.describe(user_id)
    assert not ai["shared"] and ai["primary"].spec.name == "claude" and not ai["demo"]

    # 只換模型：沿用已存的金鑰，先測試再存
    assert "換模型" in page.text and "claude-sonnet-5-5" in page.text
    response = client.post("/settings/model", data={"model": "claude-sonnet-5-5"}, follow_redirects=False)
    assert response.status_code == 303 and "已改用 claude-sonnet-5-5" in client.get(response.headers["location"]).text
    assert made[-1].api_key == "sk-good-9876" and made[-1].model == "claude-sonnet-5-5"
    assert app.state.grading.describe(user_id)["primary"].model == "claude-sonnet-5-5"

    response = client.post("/settings/delete", follow_redirects=False)
    assert "已刪除" in client.get(response.headers["location"]).text
    assert client.post("/settings/model", data={"model": "x"}).status_code == 400  # 沒有自己的金鑰就不能只換模型
    assert app.state.grading.describe(user_id)["shared"]


@pytest.mark.parametrize("data, message", [
    ({"provider": "", "api_key": "k"}, "請選擇"),
    ({"provider": "fake", "api_key": "k"}, "請選擇"),
    ({"provider": "groq", "api_key": "  "}, "請輸入金鑰"),
    ({"provider": "groq", "api_key": "bad-key"}, "金鑰測試失敗：Groq 金鑰無效"),
])
def test_settings_rejects_bad_input(client, user_id, data, message):
    response = client.post("/settings", data=data)
    assert response.status_code == 400 and message in response.text
    assert user_keys.get_settings(client.app.state.db, user_id) is None


def test_unreadable_key_is_reported(client, app, user_id):
    user_keys.save_settings(app.state.db, Fernet(Fernet.generate_key()), user_id, "groq", None, "k")
    ai = app.state.grading.describe(user_id)
    assert ai["key_error"] and "重新輸入" in ai["key_error"] and ai["shared"]
    page = client.get("/settings").text
    assert "無法解密" in page and "/delete" in page  # 解不開也列出金鑰，才能刪除


def test_unreadable_key_is_skipped_when_another_works(client, app, user_id, db):
    """資料搬到別台主機：舊金鑰解不開、排第一；新加的那把照常使用，設定頁標出舊的請刪除。"""
    user_keys.add_key(db, Fernet(Fernet.generate_key()), user_id, "claude", None, "old-key-0000")
    assert client.post("/settings", data={"provider": "claude", "model": "", "api_key": "new-key-1111"},
                       follow_redirects=False).status_code == 303
    old, new = user_keys.list_keys(db, user_id)
    assert user_keys.broken_key_ids(db, app.state.cipher, user_id) == {old.id}
    ai = app.state.grading.describe(user_id)
    assert not ai["key_error"] and not ai["shared"] and ai["primary"].api_key == "new-key-1111"
    page = client.get("/settings").text
    assert page.count("無法解密，請刪除後重新輸入") == 1 and f"/settings/keys/{old.id}/delete" in page
    client.post(f"/settings/keys/{old.id}/delete")
    assert [k.id for k in user_keys.list_keys(db, user_id)] == [new.id]
    assert "無法解密" not in client.get("/settings").text


def test_own_key_is_used_for_grading(client, app, user_id, made):
    client.post("/settings", data={"provider": "groq", "model": "my-model", "api_key": "k-1"})
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    assert "Groq（my-model）" in client.get(location).text
    client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜100"})
    client.post(f"{location}/grade")
    service = app.state.grading
    service.min_interval = 0
    while service.process_next():
        pass
    done = [s for s in queries.list_submissions(app.state.db, assignment_id) if s["grade_status"] == DONE]
    assert len(done) == 5
    grade = queries.get_grade(app.state.db, done[0]["id"])
    assert grade["provider"] == "Groq" and grade["model"] == "my-model"
    # 自己的金鑰不算共用額度
    assert user_keys.shared_usage(app.state.db, user_id) == 0


# ── 共用金鑰每日上限 ────────────────────────────────────

def _quota_setup(db, uploads_dir, limit):
    user_id = auth.create_user(db, "teacher", PASSWORD)
    assignment_id = import_sample(db, uploads_dir, owner_id=user_id)
    save_rubric(db, assignment_id, "", [RubricItem("完成度", 60), RubricItem("正確性", 40)])
    clock = Clock()
    provider = Scripted(_answer())
    service = GradingService(db, uploads_dir, [provider], clock=clock, sleep=clock.sleep, min_interval=0,
                             shared_limit=limit)
    return user_id, assignment_id, clock, provider, service


def test_shared_limit_waits_until_tomorrow(db, uploads_dir):
    user_id, assignment_id, clock, provider, service = _quota_setup(db, uploads_dir, limit=2)
    service.enqueue_assignment(assignment_id)
    for _ in range(3):
        service.process_next()
    assert len(provider.calls) == 2
    assert user_keys.shared_usage(db, user_id, service._today()) == 2

    grades = [queries.get_grade(db, s["id"]) for s in queries.list_submissions(db, assignment_id)]
    waiting = [g for g in grades if g and g["status"] == QUEUED]
    assert len(waiting) == 3 and all(g["attempts"] == 0 for g in waiting)
    assert waiting[0]["next_attempt_at"] == pytest.approx(clock.now + service._seconds_until_tomorrow())
    assert "共用金鑰今天的額度" in waiting[0]["error"]
    assert service.describe(user_id)["usage"] == 2

    # 隔天額度重新計算
    clock.now += service._seconds_until_tomorrow() + 1
    service.process_next()
    assert len(provider.calls) == 3


def test_demo_mode_has_no_limit(db, uploads_dir):
    user_id = auth.create_user(db, "teacher", PASSWORD)
    assignment_id = import_sample(db, uploads_dir, owner_id=user_id)
    save_rubric(db, assignment_id, "", [RubricItem("完成度", 100)])
    service = GradingService(db, uploads_dir, [FakeProvider()], min_interval=0, shared_limit=1)
    service.enqueue_assignment(assignment_id)
    while service.process_next():
        pass
    assert queries.grade_counts(db, assignment_id)[DONE] == 5
    assert user_keys.shared_usage(db, user_id) == 0


# ── AI 草擬評分標準 ─────────────────────────────────────

def test_rubric_draft_fills_form_without_saving(client, app):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    page = client.get(f"{location}/rubric")
    assert "讓 AI 依作業說明草擬" in page.text

    response = client.post(f"{location}/rubric/draft", data={"instructions": " ", "rubric_text": "舊的"})
    assert response.status_code == 400 and "請先填寫作業說明" in response.text and "舊的" in response.text

    response = client.post(f"{location}/rubric/draft", data={"instructions": "做個人網頁", "rubric_text": ""})
    assert response.status_code == 200
    assert "呈現與說明｜20" in response.text and "還沒有儲存" in response.text and "配分合計 100 分" in response.text
    assert load_rubric(app.state.db, assignment_id) == []


def test_rubric_draft_reports_bad_output_and_counts_usage(client, app, user_id):
    service = app.state.grading
    provider = Scripted("這不是 JSON")
    service.providers = [provider]
    location = client.post("/samples", follow_redirects=False).headers["location"]
    response = client.post(f"{location}/rubric/draft", data={"instructions": "做個人網頁", "rubric_text": "x｜1"})
    assert response.status_code == 502 and "AI 草擬失敗" in response.text
    assert len(provider.calls) == 2  # 格式不對會再試一次
    assert user_keys.shared_usage(app.state.db, user_id, service._today()) == 2

    service.shared_limit = 2
    response = client.post(f"{location}/rubric/draft", data={"instructions": "做個人網頁", "rubric_text": ""})
    assert response.status_code == 502 and "額度" in response.text and len(provider.calls) == 2


def test_second_browser_cannot_use_first_users_key(app, client, made):
    client.post("/settings", data={"provider": "claude", "api_key": "k-1"})
    with TestClient(app) as other:
        signup(other, "someone_else")
        assert "示範模式" in other.get("/settings").text


# ── 多把金鑰、每份作業選 AI ─────────────────────────────

def test_several_keys_default_and_backups(client, app, user_id, made, db):
    for provider, key in (("claude", "sk-claude-1111"), ("gemini", "gm-key-2222")):
        assert client.post("/settings", data={"provider": provider, "model": "", "api_key": key},
                           follow_redirects=False).status_code == 303
    keys = user_keys.list_keys(db, user_id)
    assert [k.provider for k in keys] == ["claude", "gemini"]
    ai = app.state.grading.describe(user_id)
    assert ai["primary"].spec.name == "claude" and [p.spec.name for p in ai["fallbacks"]] == ["gemini"]  # 第二把當備用
    page = client.get("/settings").text
    assert "預設" in page and "備用 1" in page and "…1111" in page and "…2222" in page and "sk-claude" not in page

    client.post(f"/settings/keys/{keys[1].id}/default")
    assert app.state.grading.describe(user_id)["primary"].spec.name == "gemini"
    client.post("/settings/model", data={"key_id": keys[0].id, "model": "claude-opus-5-5"})
    assert user_keys.get_key(db, user_id, keys[0].id).model == "claude-opus-5-5"

    client.post(f"/settings/keys/{keys[1].id}/delete")
    assert [k.provider for k in user_keys.list_keys(db, user_id)] == ["claude"]


def test_assignment_picks_key_model_or_shared(client, app, user_id, made, db, data_dir):
    for provider, key in (("claude", "sk-claude-1111"), ("gemini", "gm-key-2222")):
        client.post("/settings", data={"provider": provider, "model": "", "api_key": key})
    claude, gemini = user_keys.list_keys(db, user_id)
    assignment_id = import_sample(db, app.state.uploads_dir if hasattr(app.state, "uploads_dir") else data_dir / "uploads", owner_id=user_id)
    grading = app.state.grading

    def ai():
        return grading.describe(user_id, queries.get_assignment(db, assignment_id))

    assert ai()["primary"].spec.name == "claude" and ai()["choice"] is None
    assert "這份作業用哪個 AI" in client.get(f"/assignments/{assignment_id}").text

    # 指定 Gemini 那把：排第一，Claude 當備用
    response = client.post(f"/assignments/{assignment_id}/ai", data={"ai_choice": f"key:{gemini.id}", "ai_model": ""},
                           follow_redirects=False)
    assert "改用金鑰" in client.get(response.headers["location"]).text
    assert ai()["primary"].spec.name == "gemini" and [p.spec.name for p in ai()["fallbacks"]] == ["claude"]
    assert grading.describe(user_id)["primary"].spec.name == "claude"  # 其他地方照設定頁

    # 依設定頁、只換模型：換預設金鑰的模型
    client.post(f"/assignments/{assignment_id}/ai", data={"ai_choice": "", "ai_model": "claude-sonnet-5-5"})
    assert ai()["primary"].spec.name == "claude" and ai()["primary"].model == "claude-sonnet-5-5"
    assert user_keys.get_key(db, user_id, claude.id).model is None  # 設定頁的金鑰不變

    # 系統共用金鑰：沒勾「只有範例資料」不能選
    response = client.post(f"/assignments/{assignment_id}/ai", data={"ai_choice": "shared"}, follow_redirects=False)
    assert "請勾選" in client.get(response.headers["location"]).text and not ai()["shared"]
    client.post(f"/assignments/{assignment_id}/ai", data={"ai_choice": "shared", "confirm_sample": "1"})
    assert ai()["shared"] and ai()["choice"] == "shared"

    # 別人的金鑰或亂填：拒絕
    response = client.post(f"/assignments/{assignment_id}/ai", data={"ai_choice": "key:9999"}, follow_redirects=False)
    assert "找不到這把金鑰" in client.get(response.headers["location"]).text

    # 刪掉被指定的金鑰：作業改回依設定頁
    client.post(f"/assignments/{assignment_id}/ai", data={"ai_choice": f"key:{gemini.id}"})
    client.post(f"/settings/keys/{gemini.id}/delete")
    assert ai()["choice"] is None and ai()["primary"].spec.name == "claude"


def test_old_single_key_is_moved_to_key_list(data_dir):
    import sqlite3
    from app.db import Database
    database = Database(data_dir / "old.db")
    database.init()
    with database.connect() as conn:
        conn.execute("INSERT INTO users (username, password_hash, created_at) VALUES ('t', 'x', 'now')")
        conn.execute("INSERT INTO user_ai_settings (user_id, provider, model, encrypted_key, key_hint, updated_at) "
                     "VALUES (1, 'claude', NULL, 'enc', '…1234', 'now')")
    database.init()  # 重新啟動：搬到 user_ai_keys
    keys = user_keys.list_keys(database, 1)
    assert [(k.provider, k.key_hint, k.position) for k in keys] == [("claude", "…1234", 0)]
    with database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_ai_settings").fetchone()[0] == 0
