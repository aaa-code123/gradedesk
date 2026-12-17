"""模式 B：使用者自己的 AI 金鑰。用 Fernet（cryptography）加密後存放，畫面上只顯示末 4 碼。"""

import os
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from app import config
from app.db import Database, now_text

SECRET_FILE = "secret.key"
USER_PROVIDERS = ("groq", "gemini", "openrouter", "openai", "claude")
# 設定頁「只換模型」的建議（可以自己輸入別的）
MODEL_CHOICES = {
    "claude": [("claude-haiku-5-5", "Haiku 5.5：最便宜、最快（預設）"),
               ("claude-sonnet-5-5", "Sonnet 5.5：較準，約 20 倍價錢"),
               ("claude-opus-5-5", "Opus 5.5：最準，約 40 倍價錢")],
}


def load_cipher(data_dir: Path, secret: str = "") -> Fernet:
    """主金鑰優先用環境變數 SECRET_KEY；沒有時讀取（或第一次產生）資料夾中的 secret.key。"""
    if secret:
        try:
            return Fernet(secret.encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            # 不是 Fernet 格式（例如雲端平台自動產生的隨機字串）：用 SHA-256 推出一把固定的主金鑰
            import base64
            import hashlib
            return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest()))
    path = data_dir / SECRET_FILE
    if not path.exists():
        data_dir.mkdir(parents=True, exist_ok=True)
        # 只有擁有者可以讀寫（Windows 上 chmod 只影響唯讀屬性，資料夾本身已在 .gitignore）
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(Fernet.generate_key())
    return Fernet(path.read_bytes().strip())


@dataclass
class UserAISettings:
    provider: str
    model: str | None
    key_hint: str
    updated_at: str


@dataclass
class UserKey:
    id: int
    provider: str
    model: str | None
    key_hint: str
    position: int
    updated_at: str


class KeyUnavailable(Exception):
    """存放的金鑰無法解密（主金鑰換過）。"""


def key_hint(api_key: str) -> str:
    return f"…{api_key[-4:]}" if len(api_key) >= 8 else "…"


def list_keys(db: Database, user_id: int) -> list[UserKey]:
    """使用者的金鑰，依順序（第一把是預設）。"""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, provider, model, key_hint, position, updated_at FROM user_ai_keys "
            "WHERE user_id = ? ORDER BY position, id", (user_id,)).fetchall()
    return [UserKey(**dict(row)) for row in rows]


def broken_key_ids(db: Database, cipher: Fernet, user_id: int) -> set[int]:
    """解不開的金鑰（主金鑰換過，例如資料搬到別台主機），設定頁標出來請使用者刪除後重新輸入。"""
    broken = set()
    for key in list_keys(db, user_id):
        try:
            get_secret(db, cipher, user_id, key.id)
        except KeyUnavailable:
            broken.add(key.id)
    return broken


def get_key(db: Database, user_id: int, key_id: int) -> UserKey | None:
    return next((key for key in list_keys(db, user_id) if key.id == key_id), None)


def get_secret(db: Database, cipher: Fernet, user_id: int, key_id: int) -> str | None:
    with db.connect() as conn:
        row = conn.execute("SELECT encrypted_key FROM user_ai_keys WHERE id = ? AND user_id = ?",
                           (key_id, user_id)).fetchone()
    if row is None:
        return None
    try:
        return cipher.decrypt(row["encrypted_key"].encode("ascii")).decode("utf-8")
    except InvalidToken as error:
        raise KeyUnavailable("存放的金鑰無法解密，請重新輸入金鑰") from error


def add_key(db: Database, cipher: Fernet, user_id: int, provider: str, model: str | None, api_key: str) -> int:
    """新增一把金鑰，排在最後（第一把時就是預設）。"""
    encrypted = cipher.encrypt(api_key.encode("utf-8")).decode("ascii")
    with db.connect() as conn:
        position = conn.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM user_ai_keys WHERE user_id = ?",
                                (user_id,)).fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO user_ai_keys (user_id, provider, model, encrypted_key, key_hint, position, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, provider, model or None, encrypted, key_hint(api_key), position, now_text()))
        conn.execute("DELETE FROM provider_quota WHERE owner_key = ?", (user_id,))
        return cursor.lastrowid


def set_model(db: Database, user_id: int, key_id: int, model: str | None) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE user_ai_keys SET model = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                     (model or None, now_text(), key_id, user_id))


def make_default(db: Database, user_id: int, key_id: int) -> None:
    """把這把金鑰移到第一個（預設），其他照原本順序往後。"""
    order = [key.id for key in list_keys(db, user_id)]
    if key_id not in order:
        return
    order.remove(key_id)
    with db.connect() as conn:
        for position, other in enumerate([key_id] + order):
            conn.execute("UPDATE user_ai_keys SET position = ? WHERE id = ?", (position, other))


def delete_key(db: Database, user_id: int, key_id: int) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM user_ai_keys WHERE id = ? AND user_id = ?", (key_id, user_id))
        conn.execute("DELETE FROM provider_quota WHERE owner_key = ?", (user_id,))
        # 指定用這把金鑰的作業改回「依設定頁」
        conn.execute("UPDATE assignments SET ai_choice = NULL, ai_model = NULL WHERE owner_id = ? AND ai_choice = ?",
                     (user_id, f"key:{key_id}"))


# 舊的單一金鑰介面：對應到第一把（預設）金鑰

def get_settings(db: Database, user_id: int) -> UserAISettings | None:
    keys = list_keys(db, user_id)
    if not keys:
        return None
    first = keys[0]
    return UserAISettings(first.provider, first.model, first.key_hint, first.updated_at)


def get_api_key(db: Database, cipher: Fernet, user_id: int) -> str | None:
    keys = list_keys(db, user_id)
    return get_secret(db, cipher, user_id, keys[0].id) if keys else None


def save_settings(db: Database, cipher: Fernet, user_id: int, provider: str, model: str | None, api_key: str) -> None:
    """換掉預設金鑰（沒有金鑰時新增）。"""
    keys = list_keys(db, user_id)
    if not keys:
        add_key(db, cipher, user_id, provider, model, api_key)
        return
    encrypted = cipher.encrypt(api_key.encode("utf-8")).decode("ascii")
    with db.connect() as conn:
        conn.execute("UPDATE user_ai_keys SET provider = ?, model = ?, encrypted_key = ?, key_hint = ?, updated_at = ? "
                     "WHERE id = ?", (provider, model or None, encrypted, key_hint(api_key), now_text(), keys[0].id))
        conn.execute("DELETE FROM provider_quota WHERE owner_key = ?", (user_id,))


def delete_settings(db: Database, user_id: int) -> None:
    """刪除全部金鑰。"""
    for key in list_keys(db, user_id):
        delete_key(db, user_id, key.id)
    with db.connect() as conn:
        conn.execute("DELETE FROM provider_quota WHERE owner_key = ?", (user_id,))


# ── 模式 A 的每日用量 ───────────────────────────────────────

def today() -> str:
    return date.today().isoformat()


def shared_usage(db: Database, user_id: int, day: str | None = None) -> int:
    with db.connect() as conn:
        row = conn.execute("SELECT calls FROM ai_usage WHERE user_id = ? AND day = ?", (user_id, day or today())).fetchone()
    return row["calls"] if row else 0


def add_shared_usage(conn: sqlite3.Connection, user_id: int, calls: int = 1, day: str | None = None) -> None:
    conn.execute(
        "INSERT INTO ai_usage (user_id, day, calls) VALUES (?, ?, ?)"
        " ON CONFLICT (user_id, day) DO UPDATE SET calls = calls + excluded.calls",
        (user_id, day or today(), calls),
    )


def shared_limit() -> int:
    return config.AI_SHARED_DAILY_LIMIT
