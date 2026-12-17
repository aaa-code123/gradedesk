"""AI 服務：統一成「送出 GradingRequest、拿回文字」的介面，錯誤分成三種讓排隊機制決定怎麼處理。

- Groq、Gemini、OpenRouter、OpenAI 都提供 OpenAI 相容的 API，共用 OpenAICompatibleProvider。
- Claude 使用 Anthropic 官方 SDK。
- FakeProvider 是示範模式：不呼叫任何服務，依內容產生固定的假分數，沒有金鑰時也能展示整個流程。
"""

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Protocol

from app import config
from app.services.grading.prompt import GradingRequest


class ProviderError(Exception):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


class RateLimited(ProviderError):
    """速率或額度限制：可以改用下一個服務，或排隊稍後再試。"""


class TemporaryError(ProviderError):
    """網路中斷、服務暫時故障、回應被截斷：稍後重試。"""


class PermanentError(ProviderError):
    """金鑰錯誤、模型不存在、請求被拒絕：重試也沒用，直接標示失敗。"""


class RequestTooLarge(PermanentError):
    """這份內容超過這個服務的單次上限（例如 Groq 免費方案每分鐘 8K token）：改用備用服務，沒有備用就失敗。"""


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    label: str
    base_url: str | None
    default_model: str | None
    # 每次請求最多幾張圖片
    max_images: int
    # 是否支援 response_format={"type": "json_object"}（官方文件有寫明才開啟）
    json_mode: bool
    # 免費方案：只適合範例資料
    free_tier: bool
    # 沒有圖片的請求改用這個模型（只在使用預設模型時）：純文字模型通常較準，而且額度和看圖模型分開計算
    text_model: str | None = None


SPECS = {
    "groq": ProviderSpec(
        "groq", "Groq", "https://api.groq.com/openai/v1", "qwen/qwen3.8-27b", 3, True, True,
        text_model="openai/gpt-oss-120b",
    ),
    "gemini": ProviderSpec(
        "gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/",
        "gemini-3.1-flash-lite", 10, False, True,
    ),
    "openrouter": ProviderSpec("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", None, 3, False, True),
    "openai": ProviderSpec("openai", "OpenAI", None, "gpt-5.4-mini", 10, True, False),
    "claude": ProviderSpec("claude", "Claude", None, "claude-haiku-5-5", 10, False, False),
    "fake": ProviderSpec("fake", "示範模式（不呼叫 AI）", None, "fake", 10, False, False),
}
# 沒有指定服務時，依這個順序找第一個有金鑰的
AUTO_ORDER = ("groq", "gemini", "claude", "openai", "openrouter")


class Provider(Protocol):
    spec: ProviderSpec
    model: str

    def complete(self, request: GradingRequest) -> str: ...


def has_images(request: GradingRequest) -> bool:
    return any(part.type == "image" for part in request.parts)


def model_used(provider, request: GradingRequest) -> str:
    """這個請求實際會用哪個模型（有些服務依有沒有圖片換模型）。"""
    model_for = getattr(provider, "model_for", None)
    return model_for(request) if model_for else provider.model


def _data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _retry_after(error) -> float | None:
    response = getattr(error, "response", None)
    value = response.headers.get("retry-after") if response is not None else None
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _int(value) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _header_quota(headers) -> dict | None:
    """Groq 的 x-ratelimit-* 標頭：requests 是每天次數，tokens 是每分鐘 token。"""
    info = {
        "requests_remaining": _int(headers.get("x-ratelimit-remaining-requests")),
        "requests_limit": _int(headers.get("x-ratelimit-limit-requests")),
        "tokens_remaining": _int(headers.get("x-ratelimit-remaining-tokens")),
        "tokens_limit": _int(headers.get("x-ratelimit-limit-tokens")),
    }
    return info if any(value is not None for value in info.values()) else None


def _sdk_error(sdk, error, label: str, model: str) -> ProviderError:
    """把 openai／anthropic SDK 的例外轉成三種錯誤（兩個 SDK 的例外類別名稱相同）。"""
    if isinstance(error, sdk.RateLimitError):
        return RateLimited(f"{label} 達到速率或額度上限", _retry_after(error))
    if isinstance(error, sdk.AuthenticationError):
        return PermanentError(f"{label} 金鑰無效或已失效")
    if isinstance(error, sdk.PermissionDeniedError):
        return PermanentError(f"{label} 金鑰沒有使用這個模型的權限")
    if isinstance(error, sdk.NotFoundError):
        return PermanentError(f"{label} 找不到模型 {model}")
    if isinstance(error, sdk.BadRequestError):
        return PermanentError(f"{label} 拒絕這個請求：{error.message}")
    if isinstance(error, sdk.APIStatusError):
        if error.status_code == 413:
            return RequestTooLarge(f"{label} 的單次上限放不下這份作業（內容或圖片太大）")
        if error.status_code >= 500:
            return TemporaryError(f"{label} 服務暫時故障（{error.status_code}）", _retry_after(error))
        return PermanentError(f"{label} 回傳錯誤（{error.status_code}）：{error.message}")
    return TemporaryError(f"連不上 {label}（網路問題或逾時）")


def _openai_error(error, label: str, model: str) -> ProviderError:
    import openai

    return _sdk_error(openai, error, label, model)


class OpenAICompatibleProvider:
    def __init__(self, spec: ProviderSpec, api_key: str, model: str, *, timeout: float, client=None):
        import openai

        self.spec = spec
        self.model = model
        # 使用者自己指定模型時不換
        self.text_model = spec.text_model if model == spec.default_model else None
        # 服務商回報的剩餘額度（模型 → 數字），由 GradingService 存進資料庫
        self.rate_info: dict[str, dict] = {}
        # SDK 只重試 1 次；更久的等待交給排隊機制
        self.client = client or openai.OpenAI(api_key=api_key, base_url=spec.base_url, timeout=timeout, max_retries=1)

    def model_for(self, request: GradingRequest) -> str:
        return self.text_model if self.text_model and not has_images(request) else self.model

    def complete(self, request: GradingRequest) -> str:
        import openai

        model = self.model_for(request)
        content = [
            {"type": "text", "text": part.text} if part.type == "text"
            else {"type": "image_url", "image_url": {"url": _data_url(part.mime, part.data)}}
            for part in request.parts
        ]
        extra = {"response_format": {"type": "json_object"}} if self.spec.json_mode else {}
        if model == self.text_model:
            # 實測 low 已經足夠評分，思考越多輸出越多，免費方案的每分鐘輸出 token 很少
            extra["reasoning_effort"] = "low"
        try:
            try:
                raw = self.client.chat.completions.with_raw_response.create(
                    model=model,
                    messages=[{"role": "system", "content": request.system}, {"role": "user", "content": content}],
                    **extra,
                )
            except openai.APIStatusError as error:
                self._note_quota(model, error.response.headers)
                raise
            self._note_quota(model, raw.headers)
            response = raw.parse()
        except openai.APIError as error:
            raise _openai_error(error, self.spec.label, model) from error

        choice = response.choices[0] if response.choices else None
        text = choice.message.content if choice else None
        if choice is not None and choice.finish_reason == "length":
            raise TemporaryError("AI 的回應太長被截斷")
        if not text:
            raise TemporaryError("AI 沒有回傳內容")
        return text

    def _note_quota(self, model: str, headers) -> None:
        """記下服務商回報的剩餘額度；查不到就不記（不自己推算）。"""
        info = None
        if self.spec.name == "groq":
            info = _header_quota(headers)
        elif self.spec.name == "openrouter" and model.endswith(":free"):
            info = self._openrouter_free_quota()
        if info:
            self.rate_info[model] = info

    def _openrouter_free_quota(self) -> dict | None:
        try:
            data = self.client.get("/key", cast_to=object)["data"]["free_model_daily_requests"]
            return {"requests_remaining": _int(data["remaining"]), "requests_limit": _int(data["limit"])}
        except Exception:  # 查不到額度不影響評分
            return None

    def check(self) -> None:
        """確認金鑰可以用：列出模型清單不花費額度。"""
        import openai

        try:
            self.client.models.list()
        except openai.APIError as error:
            raise _openai_error(error, self.spec.label, self.model) from error


class ClaudeProvider:
    # 這兩個模型可能因安全機制拒答，開啟伺服器端自動改用備用模型
    FALLBACK_MODELS = frozenset({"claude-opus-5-5", "claude-sonnet-5-5"})
    MAX_TOKENS = 8000

    def __init__(self, api_key: str, model: str, *, effort: str, timeout: float, client=None):
        import anthropic

        self.spec = SPECS["claude"]
        self.model = model
        self.effort = effort
        self.client = client or anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=1)

    def complete(self, request: GradingRequest) -> str:
        import anthropic

        blocks = [
            {"type": "text", "text": part.text} if part.type == "text"
            else {"type": "image", "source": {"type": "base64", "media_type": part.mime,
                                              "data": base64.standard_b64encode(part.data).decode("ascii")}}
            for part in request.parts
        ]
        params = {
            "model": self.model,
            "max_tokens": self.MAX_TOKENS,
            "system": request.system,
            "messages": [{"role": "user", "content": blocks}],
            "output_config": {"effort": self.effort, "format": {"type": "json_schema", "schema": request.schema}},
        }
        try:
            if self.model in self.FALLBACK_MODELS:
                response = self.client.beta.messages.create(
                    **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
                )
            else:
                response = self.client.messages.create(**params)
        except anthropic.APIError as error:
            raise _sdk_error(anthropic, error, "Claude", self.model) from error

        if response.stop_reason == "refusal":
            raise PermanentError("Claude 的安全機制拒絕處理這份作業，請人工批改")
        if response.stop_reason == "max_tokens":
            raise TemporaryError("AI 的回應太長被截斷")
        # 回應可能先有 thinking 區塊，要依類型找文字
        text = next((block.text for block in response.content if block.type == "text"), None)
        if not text:
            raise TemporaryError("AI 沒有回傳內容")
        return text

    def check(self) -> None:
        """確認金鑰可以用：列出模型清單不花費額度。"""
        import anthropic

        try:
            self.client.models.list()
        except anthropic.APIError as error:
            raise _sdk_error(anthropic, error, "Claude", self.model) from error


class FakeProvider:
    """示範模式：依作業內容的雜湊值產生固定的假分數，同一份作業每次結果相同。"""

    ISSUES = ("說明不夠完整", "格式不一致", "缺少必要項目", "細節有誤")

    def __init__(self):
        self.spec = SPECS["fake"]
        self.model = "fake"

    def check(self) -> None:
        return None

    def complete(self, request: GradingRequest) -> str:
        if request.purpose == "rubric":
            return json.dumps({"items": [
                {"title": "完成度", "max_points": 40, "criteria": "（示範模式）作業要求的項目是否都有完成"},
                {"title": "正確性", "max_points": 40, "criteria": "（示範模式）內容是否正確"},
                {"title": "呈現與說明", "max_points": 20, "criteria": "（示範模式）排版與說明是否清楚"},
            ]}, ensure_ascii=False)
        if request.purpose == "paper":
            return json.dumps({"student_id": "", "student_name": "", "class_seat": "", "rotation": 0, "questions": [],
                               "text": "（示範模式）這裡會是 AI 辨識出的手寫內容。", "unclear": []}, ensure_ascii=False)
        if request.purpose == "oral":
            return json.dumps({"questions": [
                {"question": "（示範模式）請說明你的作業中最主要的一段在做什麼。", "look_for": "能用自己的話說明目的和做法"},
                {"question": "（示範模式）如果需求改變，你會修改哪裡？為什麼？", "look_for": "能指出具體要改的位置"},
            ]}, ensure_ascii=False)
        digest = hashlib.sha256()
        for part in request.parts:
            digest.update(part.text.encode("utf-8"))
            digest.update(part.data)
        seed = int(digest.hexdigest(), 16)
        items = []
        for index, item in enumerate(request.rubric, start=1):
            ratio = 0.6 + ((seed >> (index * 8)) % 9) * 0.05  # 60%～100%
            score = round(item.max_points * ratio * 2) / 2
            items.append({"index": index, "score": min(score, item.max_points), "reason": "（示範模式）這是假的評分理由。"})
        confidence = ("high", "medium", "low")[seed % 3]
        return json.dumps(
            {
                "items": items,
                "feedback": "（示範模式，沒有實際呼叫 AI）這裡會顯示給學生的評語。",
                "issues": [self.ISSUES[seed % len(self.ISSUES)]] if seed % 4 else [],
                "confidence": confidence,
                "confidence_reason": "示範模式隨機產生",
            },
            ensure_ascii=False,
        )


def make_provider(name: str, model: str | None = None, api_key: str | None = None):
    """依服務名稱建立 provider；金鑰沒有傳入時從環境變數讀取。"""
    if name == "fake":
        return FakeProvider()
    if name not in SPECS:
        raise ValueError(f"不支援的 AI 服務：{name}（可用：{'、'.join(SPECS)}）")
    spec = SPECS[name]
    key = api_key or config._env(config.API_KEY_ENV[name])
    if not key:
        raise ValueError(f"使用 {spec.label} 需要設定 {config.API_KEY_ENV[name]}")
    model = model or spec.default_model
    if not model:
        raise ValueError(f"使用 {spec.label} 需要用 AI_MODEL 指定模型")
    if name == "claude":
        return ClaudeProvider(key, model, effort=config.AI_EFFORT, timeout=config.AI_REQUEST_TIMEOUT_SECONDS)
    return OpenAICompatibleProvider(spec, key, model, timeout=config.AI_REQUEST_TIMEOUT_SECONDS)


def parse_fallbacks(value: str, default_model: str = "") -> list[tuple[str, str | None]]:
    """解析 AI_FALLBACK_PROVIDER：「gemini,openrouter:模型」→ [(服務, 模型或 None), ...]。
    模型名稱本身可能有冒號（例如 xxx:free），所以只用第一個冒號分開。沒寫模型的第一個備用服務沿用 AI_FALLBACK_MODEL。"""
    fallbacks = []
    for entry in filter(None, (part.strip() for part in value.split(","))):
        name, _, model = entry.partition(":")
        fallbacks.append((name.strip().lower(), model.strip() or None))
    if fallbacks and fallbacks[0][1] is None and default_model:
        fallbacks[0] = (fallbacks[0][0], default_model)
    return fallbacks


def providers_from_env() -> list:
    """依 .env 建立服務清單：[主要服務, 備用服務...]。設定錯誤時直接報錯，避免默默改用示範模式。"""
    primary = (config.AI_PROVIDER or next(
        (name for name in AUTO_ORDER if config._env(config.API_KEY_ENV[name])), "fake"
    )).lower()
    providers = [make_provider(primary, config.AI_MODEL or None)]
    used = {(primary, providers[0].model)}
    for name, model in parse_fallbacks(config.AI_FALLBACK_PROVIDER, config.AI_FALLBACK_MODEL):
        provider = make_provider(name, model)
        # 和前面重複的（同服務同模型）跳過
        if (name, provider.model) not in used:
            used.add((name, provider.model))
            providers.append(provider)
    return providers
