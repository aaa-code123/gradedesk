"""服務商回報的剩餘額度：只記錄服務商給的數字。"""

import json

import httpx2
import openai
import pytest

from app.services import quota, user_keys
from app.services.content import Part
from app.services.grading.prompt import RESULT_SCHEMA, SYSTEM_PROMPT, GradingRequest
from app.services.grading.providers import SPECS, OpenAICompatibleProvider, RateLimited
from app.services.grading.service import GradingService
from app.services.rubric import RubricItem

REQUEST = GradingRequest(SYSTEM_PROMPT, [Part("text", text="作業")], RESULT_SCHEMA, [RubricItem("完成度", 100)])
ANSWER = json.dumps({"items": [{"index": 1, "score": 90, "reason": "r"}], "feedback": "好", "issues": [],
                     "confidence": "high", "confidence_reason": ""})
GROQ_HEADERS = {"x-ratelimit-limit-requests": "100", "x-ratelimit-remaining-requests": "87",
                "x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "6200"}


def _chat(content=ANSWER):
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}]}


def _provider(spec, model, handler):
    client = openai.OpenAI(api_key="k", base_url=SPECS[spec].base_url,
                           http_client=httpx2.Client(transport=httpx2.MockTransport(handler)), max_retries=0)
    return OpenAICompatibleProvider(SPECS[spec], "k", model, timeout=5, client=client)


def test_groq_headers_are_recorded_per_model():
    provider = _provider("groq", "qwen/qwen3.8-27b",
                         lambda request: httpx2.Response(200, json=_chat(), headers=GROQ_HEADERS))
    provider.complete(REQUEST)  # 純文字：改用 gpt-oss
    assert provider.rate_info == {"openai/gpt-oss-120b": {
        "requests_remaining": 87, "requests_limit": 100, "tokens_remaining": 6200, "tokens_limit": 8000}}


def test_groq_rate_limit_response_is_recorded():
    headers = {**GROQ_HEADERS, "x-ratelimit-remaining-requests": "0"}
    provider = _provider("groq", "my-model",
                         lambda request: httpx2.Response(429, json={"error": {"message": "slow"}}, headers=headers))
    with pytest.raises(RateLimited):
        provider.complete(REQUEST)
    assert provider.rate_info["my-model"]["requests_remaining"] == 0


def test_openrouter_free_model_asks_key_endpoint():
    def handler(request):
        if request.url.path.endswith("/key"):
            return httpx2.Response(200, json={"data": {"free_model_daily_requests": {"used": 5, "limit": 50, "remaining": 45}}})
        return httpx2.Response(200, json=_chat())

    provider = _provider("openrouter", "some/model:free", handler)
    provider.complete(REQUEST)
    assert provider.rate_info == {"some/model:free": {"requests_remaining": 45, "requests_limit": 50}}


def test_openrouter_paid_model_and_gemini_record_nothing():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx2.Response(200, json=_chat(), headers=GROQ_HEADERS)

    paid = _provider("openrouter", "some/model", handler)
    paid.complete(REQUEST)
    gemini = _provider("gemini", "gemini-x", handler)
    gemini.complete(REQUEST)
    assert paid.rate_info == {} and gemini.rate_info == {}
    assert not any(path.endswith("/key") for path in calls)


def test_openrouter_key_failure_is_ignored():
    def handler(request):
        if request.url.path.endswith("/key"):
            return httpx2.Response(500, json={})
        return httpx2.Response(200, json=_chat())

    provider = _provider("openrouter", "m:free", handler)
    provider.complete(REQUEST)  # 查不到額度也不影響評分
    assert provider.rate_info == {}


class Reporting:
    def __init__(self, name, model, info):
        self.spec, self.model, self.info = SPECS[name], model, info
        self.rate_info = {}

    def complete(self, request):
        if self.info:
            self.rate_info[self.model] = self.info
        return ANSWER


def test_service_saves_and_describes_by_key(db, uploads_dir, user_id):
    groq = Reporting("groq", "qwen", {"requests_remaining": 87, "requests_limit": 100,
                                      "tokens_remaining": 6200, "tokens_limit": 8000})
    gemini = Reporting("gemini", "flash", None)
    service = GradingService(db, uploads_dir, [groq, gemini], min_interval=0)
    service._call_providers(service.providers, REQUEST, [], [0])

    info = service.describe(user_id)
    assert [(line.label, line.model, line.text) for line in info["quotas"]] == [
        ("Groq", "qwen", "今天還剩 87／100 次・這一分鐘還剩 6,200／8,000 token")]
    assert info["quota_silent"] == [gemini]

    # 同一次呼叫沒有新數字時，不會用舊數字更新時間
    groq.info = None
    service._call_providers(service.providers, REQUEST, [], [0])
    assert len(service.describe(user_id)["quotas"]) == 1

    # 使用者自己的金鑰分開記；換金鑰就清掉
    service._call_providers([Reporting("groq", "qwen", {"requests_remaining": 3, "requests_limit": 100})],
                            REQUEST, [], [0], user_id)
    with db.connect() as conn:
        keys = [row["owner_key"] for row in conn.execute("SELECT owner_key FROM provider_quota ORDER BY owner_key")]
    assert keys == [quota.SHARED, user_id]
    user_keys.delete_settings(db, user_id)
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM provider_quota WHERE owner_key = ?", (user_id,)).fetchone()[0] == 0


def test_openrouter_line_text():
    row = {"requests_remaining": 45, "requests_limit": 50, "tokens_remaining": None, "tokens_limit": None}
    assert quota.describe_row("openrouter", row) == "免費模型今天還剩 45／50 次（所有免費模型合計）"
    assert quota.describe_row("gemini", row) is None


def test_pages_show_quota(client, app):
    db = app.state.db
    assert "服務商回報的剩餘額度" not in client.get("/settings").text  # 示範模式不顯示

    app.state.grading.providers = [Reporting("groq", "qwen", None), Reporting("gemini", "flash", None)]
    page = client.get("/settings").text
    assert "還沒有資料" not in page and "Google Gemini：API 不回報剩餘額度" in page
    assert "aistudio.google.com" not in page  # 共用金鑰的主控台使用者看不到，不放連結
    assert "本系統限制每人每天" in page

    quota.save(db, quota.SHARED, "groq", "qwen", {"requests_remaining": 87, "requests_limit": 100})
    page = client.get("/settings").text
    assert "Groq（qwen）：今天還剩 87／100 次" in page
