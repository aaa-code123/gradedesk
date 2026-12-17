"""路徑與各項限制。數值集中在這裡，程式其他地方不寫死。"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env_file(path: Path) -> None:
    """讀取專案根目錄的 .env（每行 KEY=VALUE）。已經設定的環境變數優先，不會被覆蓋。"""
    if not path.exists():
        return
    # utf-8-sig：Windows 記事本存檔時可能在開頭加上 BOM
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_env_file(BASE_DIR / ".env")

# 執行期間的資料（資料庫、上傳的作業）都放在這裡。已列在 .gitignore，學生作業不會進入版本控制。
DATA_DIR = Path(os.environ.get("GRADING_DATA_DIR", "").strip() or BASE_DIR / "instance")
DATABASE_NAME = "grading.db"
UPLOADS_DIRNAME = "uploads"

# 上傳的 zip 最大 300 MB；一班的作業通常遠小於此
MAX_UPLOAD_BYTES = int(float(os.environ.get("MAX_UPLOAD_MB", "").strip() or
                             (50 if os.environ.get("TRIAL_MODE", "").strip().lower() in ("1", "true", "yes") else 300))
                       * 1024 * 1024)
UPLOAD_CHUNK_BYTES = 1024 * 1024
# 解壓縮的限制：避免解開後暴增的壓縮檔（zip bomb）塞滿硬碟
MAX_ARCHIVE_ENTRIES = 5000
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
MAX_ENTRY_BYTES = 200 * 1024 * 1024

# 頁面上顯示文字檔時最多讀取的字元數
MAX_TEXT_CHARS = 200_000


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


# ── AI 評分（模式 A：部署者在 .env 設定的共用金鑰）──────────────────────────
# 使用的服務：groq、gemini、openrouter、openai、claude、fake（示範模式，不呼叫 AI）。
# 沒有填寫時，依序找第一個有金鑰的服務；都沒有金鑰就用示範模式。
AI_PROVIDER = _env("AI_PROVIDER").lower()
# 主要服務額度用完時改用的服務（例如 groq 用完改用 gemini）；不填就不切換
# 備用服務可以有多個，依序嘗試，用逗號分開；「服務:模型」可以指定模型，例如 gemini,openrouter:模型名稱
AI_FALLBACK_PROVIDER = _env("AI_FALLBACK_PROVIDER")
# 指定模型；不填就用各服務的預設模型（見 app/services/grading/providers.py）
AI_MODEL = _env("AI_MODEL")
AI_FALLBACK_MODEL = _env("AI_FALLBACK_MODEL")
# Claude 的思考程度：low、medium、high（越高越準也越貴）
AI_EFFORT = _env("AI_EFFORT") or "medium"
API_KEY_ENV = {
    "groq": "GROQ_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
    "claude": "ANTHROPIC_API_KEY",
}

# 兩次呼叫 AI 至少間隔幾秒（免費方案約每分鐘 30 次）
AI_MIN_INTERVAL_SECONDS = _env_float("AI_MIN_INTERVAL_SECONDS", 2.0)
# 每份作業最多嘗試幾次（不含因為額度用完而排隊等待的次數）
AI_MAX_ATTEMPTS = 4
# 失敗後的等待時間：30 秒、60 秒、120 秒…；服務商有指定等待時間時照它的
AI_RETRY_BASE_SECONDS = 30.0
# 額度用完時最多排隊等多久（例如每日額度用完，隔天再繼續）
AI_MAX_WAIT_SECONDS = 24 * 60 * 60
AI_REQUEST_TIMEOUT_SECONDS = 120.0
# 背景工作沒有待處理的作業時，每隔幾秒檢查一次
AI_POLL_SECONDS = 1.0

# 模式 A：每位使用者每天最多用共用金鑰呼叫 AI 幾次（免費額度大家共用）；用完的作業排到隔天
AI_SHARED_DAILY_LIMIT = int(_env_float("AI_SHARED_DAILY_LIMIT", 100))

# ── 帳號 ─────────────────────────────────────────────────
# 註冊邀請碼：有設定時，註冊要輸入這組邀請碼（部署到網路上時建議設定）
SIGNUP_CODE = _env("SIGNUP_CODE")
SESSION_DAYS = 7
SESSION_COOKIE = "session"
# 部署在 HTTPS 時設為 true，登入 cookie 只透過加密連線傳送
COOKIE_SECURE = _env("COOKIE_SECURE").lower() in ("1", "true", "yes")
# 公開試用站（例如 Render）：每頁提醒只放虛構資料、資料可能被清除；註冊後自動載入教學範例；上傳上限預設 50 MB
TRIAL_MODE = _env("TRIAL_MODE").lower() in ("1", "true", "yes")
# 同一個帳號或 IP 在 10 分鐘內登入失敗 5 次，就暫停登入 10 分鐘
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 10 * 60

# 加密使用者金鑰用的主金鑰（Fernet 格式）。沒設定時自動產生並存在資料夾的 secret.key；
# 部署到雲端時要設定在環境變數，否則重新部署後已存的使用者金鑰會無法解密。
SECRET_KEY = _env("SECRET_KEY")

# 送給 AI 的作業內容上限
MAX_PROMPT_CHARS = 60_000
IMAGE_MAX_SIDE = 1568
