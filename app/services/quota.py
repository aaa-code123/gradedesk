"""AI 服務商回報的剩餘額度：只存服務商自己給的數字，不自己推算。

- Groq：每次回應的標頭（x-ratelimit-*）；requests 是每天次數，tokens 是每分鐘 token，每個模型分開。
- OpenRouter：免費模型（:free）呼叫後查詢 /key，得到「免費模型今天剩幾次」（所有免費模型合計）。
- Gemini 等其他服務：API 不回報剩餘額度，畫面只提示到服務商主控台查看。

owner_key 區分是哪一把金鑰：0 是系統共用金鑰，其他是使用者編號（模式 B 自己的金鑰）。
"""

from dataclasses import dataclass

from app.db import Database, now_text

SHARED = 0
# 回報方式不同，數字的意義也不同
QUOTA_KINDS = {"groq": "headers", "openrouter": "openrouter_free"}
CONSOLE_URLS = {
    "groq": "https://console.groq.com/settings/limits",
    "gemini": "https://aistudio.google.com/rate-limit",
    "openrouter": "https://openrouter.ai/settings/credits",
}


@dataclass(frozen=True)
class QuotaLine:
    label: str
    model: str
    text: str
    updated_at: str


def owner_key(owner_id: int | None, shared: bool) -> int:
    return SHARED if shared or owner_id is None else owner_id


def save(db: Database, key: int, provider: str, model: str, info: dict) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO provider_quota (owner_key, provider, model, requests_remaining, requests_limit,
                tokens_remaining, tokens_limit, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (owner_key, provider, model) DO UPDATE SET
                requests_remaining = excluded.requests_remaining, requests_limit = excluded.requests_limit,
                tokens_remaining = excluded.tokens_remaining, tokens_limit = excluded.tokens_limit,
                updated_at = excluded.updated_at
            """,
            (key, provider, model, info.get("requests_remaining"), info.get("requests_limit"),
             info.get("tokens_remaining"), info.get("tokens_limit"), now_text()),
        )


def clear(db: Database, key: int) -> None:
    """使用者換掉或刪除自己的金鑰時，舊金鑰的額度資訊就不適用了。"""
    with db.connect() as conn:
        conn.execute("DELETE FROM provider_quota WHERE owner_key = ?", (key,))


def _fraction(remaining, limit) -> str:
    return f"{remaining:,}／{limit:,}" if limit is not None else f"{remaining:,}"


def describe_row(provider: str, row) -> str | None:
    kind = QUOTA_KINDS.get(provider)
    parts = []
    if row["requests_remaining"] is not None:
        if kind == "headers":
            parts.append(f"今天還剩 {_fraction(row['requests_remaining'], row['requests_limit'])} 次")
        elif kind == "openrouter_free":
            parts.append(f"免費模型今天還剩 {_fraction(row['requests_remaining'], row['requests_limit'])} 次（所有免費模型合計）")
    if row["tokens_remaining"] is not None and kind == "headers":
        parts.append(f"這一分鐘還剩 {_fraction(row['tokens_remaining'], row['tokens_limit'])} token")
    return "・".join(parts) or None


def lines_for(db: Database, key: int, chain: list) -> tuple[list[QuotaLine], list]:
    """回傳（有回報數字的模型, 不回報剩餘額度的服務）。只列目前服務清單裡的服務。"""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM provider_quota WHERE owner_key = ? ORDER BY provider, model", (key,)
        ).fetchall()
    names = {provider.spec.name: provider for provider in chain}
    lines = []
    for row in rows:
        provider = names.get(row["provider"])
        text = describe_row(row["provider"], row) if provider else None
        if text:
            lines.append(QuotaLine(provider.spec.label, row["model"], text, row["updated_at"]))
    silent = [provider for provider in chain
              if provider.spec.name not in QUOTA_KINDS and provider.spec.name in CONSOLE_URLS]
    return lines, silent
