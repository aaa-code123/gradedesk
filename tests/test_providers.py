"""用假的 HTTP 傳輸層測試各 AI 服務：檢查送出的請求格式和錯誤分類，不會連網，也不花錢。"""

import json

import anthropic
import httpx2
import openai
import pytest

from app.services.content import Part
from app.services.grading import providers as providers_module
from app.services.grading.prompt import RESULT_SCHEMA, SYSTEM_PROMPT, GradingRequest, parse_result
from app.services.grading.providers import (
    SPECS,
    ClaudeProvider,
    FakeProvider,
    OpenAICompatibleProvider,
    PermanentError,
    RateLimited,
    TemporaryError,
    make_provider,
    parse_fallbacks,
    providers_from_env,
)
from app.services.rubric import RubricItem

RUBRIC = [RubricItem("完成度", 60), RubricItem("正確性", 40)]
REQUEST = GradingRequest(
    system=SYSTEM_PROMPT,
    parts=[Part("text", text="說明"), Part("image", data=b"\xff\xd8jpeg", mime="image/jpeg")],
    schema=RESULT_SCHEMA,
    rubric=RUBRIC,
)
ANSWER = json.dumps(
    {"items": [{"index": 1, "score": 50, "reason": "r"}, {"index": 2, "score": 30, "reason": "r"}],
     "feedback": "好", "issues": [], "confidence": "high", "confidence_reason": ""},
    ensure_ascii=False,
)


class Recorder:
    """記錄送出的請求，並回傳預先設定的回應。"""

    def __init__(self, status=200, body=None, headers=None):
        self.status, self.body, self.headers = status, body, headers or {}
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(self.status, json=self.body, headers=self.headers)

    @property
    def sent(self) -> dict:
        return json.loads(self.requests[-1].content)


def _openai(recorder, spec_name="groq", model="test-model"):
    client = openai.OpenAI(
        api_key="test-key", base_url=SPECS[spec_name].base_url or "https://api.openai.com/v1",
        http_client=httpx2.Client(transport=httpx2.MockTransport(recorder)), max_retries=0,
    )
    return OpenAICompatibleProvider(SPECS[spec_name], "test-key", model, timeout=5, client=client)


def _chat_body(content=ANSWER, finish_reason="stop"):
    return {
        "id": "x", "object": "chat.completion", "created": 0, "model": "test-model",
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}],
    }


def test_openai_compatible_request_shape():
    recorder = Recorder(body=_chat_body())
    text = _openai(recorder).complete(REQUEST)
    assert parse_result(text, RUBRIC).total == 80
    request = recorder.requests[-1]
    assert str(request.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key"
    sent = recorder.sent
    assert sent["model"] == "test-model"
    assert sent["response_format"] == {"type": "json_object"}
    assert sent["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    user = sent["messages"][1]["content"]
    assert user[0] == {"type": "text", "text": "說明"}
    assert user[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_gemini_does_not_send_json_mode():
    recorder = Recorder(body=_chat_body())
    _openai(recorder, "gemini").complete(REQUEST)
    assert "response_format" not in recorder.sent
    assert str(recorder.requests[-1].url).startswith("https://generativelanguage.googleapis.com/v1beta/openai/")


@pytest.mark.parametrize(
    ("status", "error", "message"),
    [
        (429, RateLimited, "速率或額度"),
        (401, PermanentError, "金鑰無效"),
        (403, PermanentError, "權限"),
        (404, PermanentError, "找不到模型"),
        (400, PermanentError, "拒絕"),
        (503, TemporaryError, "暫時故障"),
        (413, providers_module.RequestTooLarge, "單次上限"),
        (418, PermanentError, "418"),
    ],
)
def test_openai_compatible_error_mapping(status, error, message):
    recorder = Recorder(status=status, body={"error": {"message": "boom"}}, headers={"retry-after": "12"})
    with pytest.raises(error, match=message) as raised:
        _openai(recorder).complete(REQUEST)
    if status == 429:
        assert raised.value.retry_after == 12


def test_openai_compatible_connection_error():
    def broken(request):
        raise httpx2.ConnectError("down")

    with pytest.raises(TemporaryError, match="連不上"):
        _openai(broken).complete(REQUEST)


@pytest.mark.parametrize(("content", "finish"), [(None, "stop"), (ANSWER, "length")])
def test_openai_compatible_empty_or_truncated(content, finish):
    with pytest.raises(TemporaryError):
        _openai(Recorder(body=_chat_body(content, finish))).complete(REQUEST)


def _claude(recorder, model="claude-haiku-5-5"):
    client = anthropic.Anthropic(
        api_key="test-key", http_client=httpx2.Client(transport=httpx2.MockTransport(recorder)), max_retries=0
    )
    return ClaudeProvider("test-key", model, effort="medium", timeout=5, client=client)


def _message_body(stop_reason="end_turn", text=ANSWER):
    content = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    if text is not None:
        content.append({"type": "text", "text": text})
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }


def test_claude_request_shape_and_reads_text_after_thinking():
    recorder = Recorder(body=_message_body())
    text = _claude(recorder).complete(REQUEST)
    assert parse_result(text, RUBRIC).total == 80
    request = recorder.requests[-1]
    assert request.url.path == "/v1/messages"
    # SDK 版本不同，金鑰可能放在 x-api-key 或 Authorization 標頭
    assert "test-key" in (request.headers.get("x-api-key", "") + request.headers.get("authorization", ""))
    sent = recorder.sent
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["system"] == SYSTEM_PROMPT
    assert sent["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": RESULT_SCHEMA}}
    assert "temperature" not in sent and "thinking" not in sent
    blocks = sent["messages"][0]["content"]
    assert blocks[0] == {"type": "text", "text": "說明"}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["source"]["media_type"] == "image/jpeg"


def test_claude_opus_uses_server_side_fallback():
    recorder = Recorder(body=_message_body())
    _claude(recorder, "claude-opus-5-5").complete(REQUEST)
    assert recorder.sent["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in recorder.requests[-1].headers["anthropic-beta"]


@pytest.mark.parametrize(
    ("stop_reason", "error"), [("refusal", PermanentError), ("max_tokens", TemporaryError)]
)
def test_claude_stop_reasons(stop_reason, error):
    with pytest.raises(error):
        _claude(Recorder(body=_message_body(stop_reason))).complete(REQUEST)


def test_claude_without_text_block():
    with pytest.raises(TemporaryError, match="沒有回傳"):
        _claude(Recorder(body=_message_body(text=None))).complete(REQUEST)


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, RateLimited), (401, PermanentError), (403, PermanentError), (404, PermanentError),
     (400, PermanentError), (529, TemporaryError), (409, PermanentError)],
)
def test_claude_error_mapping(status, error):
    body = {"type": "error", "error": {"type": "x", "message": "boom"}}
    with pytest.raises(error):
        _claude(Recorder(status=status, body=body)).complete(REQUEST)


def test_fake_provider_is_deterministic_and_valid():
    first = FakeProvider().complete(REQUEST)
    assert first == FakeProvider().complete(REQUEST)
    result = parse_result(first, RUBRIC)
    assert 0 <= result.total <= 100


def test_make_provider_requires_key_and_model(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        make_provider("groq")
    with pytest.raises(ValueError, match="AI_MODEL"):
        make_provider("openrouter", api_key="k")
    with pytest.raises(ValueError, match="不支援"):
        make_provider("nope")
    provider = make_provider("claude", api_key="k")
    assert provider.model == "claude-haiku-5-5"


def test_providers_from_env(monkeypatch):
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(providers_module.config, "AI_PROVIDER", "")
    monkeypatch.setattr(providers_module.config, "AI_FALLBACK_PROVIDER", "")
    assert [p.spec.name for p in providers_from_env()] == ["fake"]

    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("GROQ_API_KEY", "q")
    monkeypatch.setattr(providers_module.config, "AI_FALLBACK_PROVIDER", "gemini")
    chain = providers_from_env()
    assert [p.spec.name for p in chain] == ["groq", "gemini"]
    assert chain[0].model == "qwen/qwen3.8-27b"
    assert chain[1].model == "gemini-3.1-flash-lite"

    # 多個備用服務，依序；重複的跳過；模型名稱可含冒號
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    monkeypatch.setattr(providers_module.config, "AI_FALLBACK_PROVIDER",
                        "Gemini, groq ,openrouter:nvidia/nemotron-3.5-super-vl:free,gemini")
    chain = providers_from_env()
    assert [p.spec.name for p in chain] == ["groq", "gemini", "openrouter"]
    assert chain[2].model == "nvidia/nemotron-3.5-super-vl:free"


def test_parse_fallbacks():
    assert parse_fallbacks("") == []
    assert parse_fallbacks("gemini", "m") == [("gemini", "m")]
    assert parse_fallbacks("gemini:x,openrouter:a/b:free", "m") == [("gemini", "x"), ("openrouter", "a/b:free")]


def test_check_lists_models_without_spending_quota():
    ok = Recorder(body={"object": "list", "data": []})
    _openai(ok).check()
    assert ok.requests[-1].url.path.endswith("/models") and ok.requests[-1].method == "GET"

    with pytest.raises(PermanentError, match="金鑰無效"):
        _openai(Recorder(401, {"error": {"message": "bad key"}})).check()


def test_claude_check():
    ok = Recorder(body={"data": [], "has_more": False, "first_id": None, "last_id": None})
    _claude(ok).check()
    assert ok.requests[-1].url.path == "/v1/models"
    with pytest.raises(PermanentError):
        _claude(Recorder(401, {"type": "error", "error": {"type": "authentication_error", "message": "x"}})).check()
    FakeProvider().check()


def test_fake_provider_drafts_rubric():
    from app.services.grading.prompt import build_rubric_request, parse_rubric_draft

    request = build_rubric_request("網頁作業", "做一個個人網頁")
    assert request.purpose == "rubric" and "做一個個人網頁" in request.parts[0].text
    items = parse_rubric_draft(FakeProvider().complete(request))
    assert [item.max_points for item in items] == [40, 40, 20]


TEXT_ONLY = GradingRequest(system=SYSTEM_PROMPT, parts=[Part("text", text="說明")], schema=RESULT_SCHEMA, rubric=RUBRIC)


def test_groq_default_model_routes_text_only_requests():
    recorder = Recorder(body=_chat_body())
    provider = _openai(recorder, model=SPECS["groq"].default_model)
    provider.complete(TEXT_ONLY)
    assert recorder.sent["model"] == "openai/gpt-oss-120b"
    assert recorder.sent["reasoning_effort"] == "low"
    assert providers_module.model_used(provider, TEXT_ONLY) == "openai/gpt-oss-120b"
    provider.complete(REQUEST)  # 有圖片：用看圖模型，不送 reasoning_effort
    assert recorder.sent["model"] == SPECS["groq"].default_model
    assert "reasoning_effort" not in recorder.sent


def test_explicit_model_is_not_routed():
    recorder = Recorder(body=_chat_body())
    provider = _openai(recorder, model="my-model")
    provider.complete(TEXT_ONLY)
    assert recorder.sent["model"] == "my-model" and provider.text_model is None
    assert providers_module.model_used(FakeProvider(), TEXT_ONLY) == "fake"
