"""帳號、密碼和登入狀態。

- 密碼用標準函式庫的 scrypt 加鹽雜湊，不存明碼。
- 登入權杖是隨機字串，資料庫只存它的 SHA-256。
- 連續登入失敗會暫停一段時間，避免被猜密碼。
"""

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque

from app import config
from app.db import Database, now_text

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128


class AuthError(ValueError):
    """註冊或登入失敗。訊息會直接顯示給使用者。"""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        method, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    if method != "scrypt":
        return False
    digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), **_SCRYPT)
    return hmac.compare_digest(digest.hex(), digest_hex)


# 帳號不存在時也做一次雜湊，讓回應時間一樣，無法藉此判斷帳號是否存在
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def check_password_rules(password: str) -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise AuthError(f"密碼要 {MIN_PASSWORD_LENGTH}～{MAX_PASSWORD_LENGTH} 個字元")


def create_user(db: Database, username: str, password: str) -> int:
    username = username.strip()
    if not USERNAME_PATTERN.match(username):
        raise AuthError("帳號要 3～32 個字元，只能用英文字母、數字和 _ . -")
    check_password_rules(password)
    try:
        with db.connect() as conn:
            user_id = conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, hash_password(password), now_text()),
            ).lastrowid
            # 加入帳號功能之前匯入的作業沒有擁有者，交給第一位使用者
            if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1:
                conn.execute("UPDATE assignments SET owner_id = ? WHERE owner_id IS NULL", (user_id,))
    except sqlite3.IntegrityError as error:
        raise AuthError("這個帳號已經有人使用") from error
    return user_id


def authenticate(db: Database, username: str, password: str) -> sqlite3.Row | None:
    with db.connect() as conn:
        user = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if user is None:
        verify_password(password, _DUMMY_HASH)
        return None
    return user if verify_password(password, user["password_hash"]) else None


def set_password(db: Database, user_id: int, password: str, keep_token: str | None = None) -> None:
    """換成新密碼，並登出這個帳號在其他地方的登入（keep_token 那一個保留，通常是目前這台）。"""
    check_password_rules(password)
    with db.connect() as conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                     (user_id, _token_hash(keep_token) if keep_token else ""))


def change_password(db: Database, user_id: int, current: str, new: str, keep_token: str | None = None) -> None:
    """使用者自己改密碼：要先輸入目前的密碼。"""
    with db.connect() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not verify_password(current, row["password_hash"]):
        raise AuthError("目前的密碼不正確。")
    if current == new:
        raise AuthError("新密碼和目前的密碼一樣。")
    set_password(db, user_id, new, keep_token)


def reset_password(db: Database, username: str, password: str) -> None:
    """管理指令用：忘記密碼時直接設定新密碼，並登出這個帳號所有的登入。"""
    with db.connect() as conn:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if row is None:
        raise AuthError(f"找不到帳號 {username.strip()}")
    set_password(db, row["id"], password)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()


def create_session(db: Database, user_id: int, clock=time.time) -> str:
    token = secrets.token_urlsafe(32)
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (clock(),))
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (_token_hash(token), user_id, clock() + config.SESSION_DAYS * 86400, now_text()),
        )
    return token


def session_user(db: Database, token: str | None, clock=time.time) -> sqlite3.Row | None:
    if not token:
        return None
    with db.connect() as conn:
        return conn.execute(
            "SELECT u.id, u.username FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = ? AND s.expires_at > ?",
            (_token_hash(token), clock()),
        ).fetchone()


def delete_session(db: Database, token: str | None) -> None:
    if token:
        with db.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


class LoginThrottle:
    """記錄登入失敗；同一個帳號或來源在時間窗內失敗太多次就暫停。只存在記憶體，重新啟動後清空。"""

    def __init__(self, max_failures: int = config.LOGIN_MAX_FAILURES, window: float = config.LOGIN_WINDOW_SECONDS,
                 clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.clock = clock
        self._failures: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _recent(self, key: str) -> deque[float]:
        entries = self._failures[key]
        while entries and entries[0] <= self.clock() - self.window:
            entries.popleft()
        return entries

    def blocked(self, *keys: str) -> bool:
        with self._lock:
            return any(len(self._recent(key)) >= self.max_failures for key in keys)

    def record_failure(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                self._recent(key).append(self.clock())

    def reset(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                self._failures.pop(key, None)
