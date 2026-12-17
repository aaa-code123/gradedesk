"""SQLite 資料庫：結構定義與連線。"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 只存登入權杖的雜湊值，資料庫外流時也無法拿來登入
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL
);

-- 模式 B：使用者自己的 AI 金鑰，加密後存放
CREATE TABLE IF NOT EXISTS user_ai_settings (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    model TEXT,
    encrypted_key TEXT NOT NULL,
    key_hint TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 模式 B（多把）：排第一的是預設，後面的是額度用完或出錯時的備用；作業也可以指定用哪一把
CREATE TABLE IF NOT EXISTS user_ai_keys (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    model TEXT,
    encrypted_key TEXT NOT NULL,
    key_hint TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_ai_keys_user ON user_ai_keys(user_id, position);

-- 模式 A：每位使用者每天使用共用金鑰的次數
CREATE TABLE IF NOT EXISTS ai_usage (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);

-- AI 服務商回報的剩餘額度（只存服務商給的數字）；owner_key 0 是系統共用金鑰，其他是使用者編號
CREATE TABLE IF NOT EXISTS provider_quota (
    owner_key INTEGER NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    requests_remaining INTEGER,
    requests_limit INTEGER,
    tokens_remaining INTEGER,
    tokens_limit INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_key, provider, model)
);

CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY,
    owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    course_name TEXT,
    term TEXT,
    teacher TEXT,
    opened_at TEXT,
    due_at TEXT,
    exported_at TEXT,
    rubric_text TEXT,
    instructions TEXT,
    hint_feedback INTEGER NOT NULL DEFAULT 0,
    source_name TEXT NOT NULL,
    storage_dir TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    account TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    late_submitted_at TEXT,
    content_html TEXT,
    content_text TEXT,
    folder_name TEXT,
    teacher_score REAL,
    final_score REAL,
    comment TEXT,
    in_workbook INTEGER NOT NULL,
    UNIQUE (assignment_id, account)
);

CREATE TABLE IF NOT EXISTS submission_files (
    id INTEGER PRIMARY KEY,
    submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL
);

-- 助教在程式碼、文字檔上的逐行註解（line 從 1 開始）
CREATE TABLE IF NOT EXISTS line_comments (
    id INTEGER PRIMARY KEY,
    submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES submission_files(id) ON DELETE CASCADE,
    line INTEGER NOT NULL,
    color TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 助教在圖片、PDF 頁面上的畫記（筆跡、文字、符號），座標用頁面寬高的比例存，和解析度無關
CREATE TABLE IF NOT EXISTS page_marks (
    id INTEGER PRIMARY KEY,
    submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES submission_files(id) ON DELETE CASCADE,
    page INTEGER NOT NULL,
    rotation INTEGER NOT NULL DEFAULT 0,
    shapes_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (file_id, page)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    submission_id INTEGER REFERENCES submissions(id) ON DELETE CASCADE,
    level TEXT NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    step TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rubric_items (
    id INTEGER PRIMARY KEY,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    title TEXT NOT NULL,
    max_points REAL NOT NULL,
    criteria TEXT NOT NULL DEFAULT ''
);

-- 老師提供的作業附件：題目附件（handout）或只給 AI 看的參考答案（answer）
CREATE TABLE IF NOT EXISTS assignment_materials (
    id INTEGER PRIMARY KEY,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('handout', 'answer')),
    rel_path TEXT NOT NULL,
    original_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 每位學生一筆 AI 評分；next_attempt_at 是 Unix 秒數，排隊和重試用
CREATE TABLE IF NOT EXISTS grades (
    id INTEGER PRIMARY KEY,
    submission_id INTEGER NOT NULL UNIQUE REFERENCES submissions(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed', 'skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    error TEXT,
    provider TEXT,
    model TEXT,
    result_hash TEXT,
    total_score REAL,
    max_score REAL,
    confidence TEXT,
    confidence_reason TEXT,
    feedback TEXT,
    issues_json TEXT,
    items_json TEXT,
    notes_json TEXT,
    raw_response TEXT,
    updated_at TEXT NOT NULL
);

-- 助教確認後的成績（定案）；AI 建議留在 grades，兩邊分開存
-- status：accepted 直接接受 AI 建議、modified 有修改、manual 沒有 AI 建議由助教自己評
CREATE TABLE IF NOT EXISTS reviews (
    submission_id INTEGER PRIMARY KEY REFERENCES submissions(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('accepted', 'modified', 'manual')),
    total_score REAL NOT NULL,
    max_score REAL NOT NULL,
    items_json TEXT NOT NULL,
    feedback TEXT NOT NULL,
    ai_total_score REAL,
    ai_updated_at TEXT,
    triage TEXT,
    reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at TEXT NOT NULL
);

-- 每次確認、修改、取消確認都留下一筆，不會被覆蓋
CREATE TABLE IF NOT EXISTS review_history (
    id INTEGER PRIMARY KEY,
    submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    total_score REAL,
    items_json TEXT,
    feedback TEXT,
    created_at TEXT NOT NULL
);

-- 錯誤分群：助教對同一個問題寫一次的評語
CREATE TABLE IF NOT EXISTS issue_notes (
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    issue_key TEXT NOT NULL,
    label TEXT NOT NULL,
    note TEXT NOT NULL,
    updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (assignment_id, issue_key)
);

-- 口試確認題目：AI 依作業內容出題，助教當面確認學生是否理解自己的作業
CREATE TABLE IF NOT EXISTS oral_questions (
    submission_id INTEGER PRIMARY KEY REFERENCES submissions(id) ON DELETE CASCADE,
    questions_json TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

-- 紙本作業：一次上傳是一批，每頁由 AI 轉成文字並讀學號，助教確認後才加進學生的作業
CREATE TABLE IF NOT EXISTS paper_batches (
    id INTEGER PRIMARY KEY,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    source_name TEXT NOT NULL,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE TABLE IF NOT EXISTS paper_pages (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES paper_batches(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL,
    image_path TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    error TEXT,
    student_id TEXT,
    text TEXT,
    unclear_json TEXT,
    submission_id INTEGER REFERENCES submissions(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
);

-- 沒有作業也要顯示的課程（有作業的課程直接用作業的 course_name、term 分組）
CREATE TABLE IF NOT EXISTS courses (
    id INTEGER PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    term TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (owner_id, name, term)
);

-- 課程名單：新增作業時可以直接帶入，紙本作業也用來對照班級座號
CREATE TABLE IF NOT EXISTS course_students (
    id INTEGER PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    course_name TEXT NOT NULL,
    term TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL,
    name TEXT NOT NULL,
    seat TEXT,
    UNIQUE (owner_id, course_name, term, account)
);

CREATE INDEX IF NOT EXISTS idx_paper_queue ON paper_pages(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_history_submission ON review_history(submission_id);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_submissions_assignment ON submissions(assignment_id);
CREATE INDEX IF NOT EXISTS idx_rubric_assignment ON rubric_items(assignment_id);
CREATE INDEX IF NOT EXISTS idx_grades_queue ON grades(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_files_submission ON submission_files(submission_id);
CREATE INDEX IF NOT EXISTS idx_line_comments_submission ON line_comments(submission_id);
CREATE INDEX IF NOT EXISTS idx_page_marks_submission ON page_marks(submission_id);
CREATE INDEX IF NOT EXISTS idx_events_assignment ON events(assignment_id);
"""


# （資料表, 欄位, 定義）：CREATE TABLE 之後才加入的欄位，讓舊的資料庫也能升級
MIGRATIONS = (
    ("assignments", "instructions", "TEXT"),
    ("assignments", "owner_id", "INTEGER REFERENCES users(id) ON DELETE CASCADE"),
    ("reviews", "triage", "TEXT"),
    ("assignments", "hint_feedback", "INTEGER NOT NULL DEFAULT 0"),
    # 班級座號（選填）：紙本作業只寫班級座號時用來對照名單
    ("submissions", "seat", "TEXT"),
    # 紙本辨識：AI 讀到的姓名、班級座號、這頁寫了哪幾題；圖片已轉了幾度、是否已自動轉正過
    ("paper_pages", "student_name", "TEXT"),
    ("paper_pages", "class_seat", "TEXT"),
    ("paper_pages", "questions_json", "TEXT"),
    ("paper_pages", "rotation", "INTEGER NOT NULL DEFAULT 0"),
    ("paper_pages", "auto_rotated", "INTEGER NOT NULL DEFAULT 0"),
    # AI 處理花了幾秒（評分：最後一次成功的呼叫；紙本：含自動轉正後重新辨識）
    ("grades", "seconds", "REAL"),
    ("paper_pages", "seconds", "REAL"),
    # 這份作業用哪個 AI：NULL＝依設定頁、"shared"＝系統共用金鑰、"key:編號"＝指定自己的某把金鑰；ai_model 換模型
    ("assignments", "ai_choice", "TEXT"),
    ("assignments", "ai_model", "TEXT"),
    # 最後一次匯出成績 Excel 的時間，和當時助教確認狀態的指紋（之後又改了分數就要重新匯出）
    # （exported_at 是 TronClass 匯出作業的時間，不要混用）
    ("assignments", "grades_exported_at", "TEXT"),
    ("assignments", "grades_exported_hash", "TEXT"),
)


def now_text() -> str:
    """本地時間，精確到秒，例如 2026-12-14T17:30:05+08:00。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self.path = path

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            # 舊版資料庫補上後來新增的欄位
            for table, column, definition in MIGRATIONS:
                columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            # 舊版每人只有一把金鑰（user_ai_settings）：搬到 user_ai_keys
            conn.execute(
                """INSERT INTO user_ai_keys (user_id, provider, model, encrypted_key, key_hint, position, updated_at)
                   SELECT user_id, provider, model, encrypted_key, key_hint, 0, updated_at FROM user_ai_settings
                   WHERE user_id NOT IN (SELECT user_id FROM user_ai_keys)""")
            conn.execute("DELETE FROM user_ai_settings")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """每次操作開一個連線；區塊正常結束就提交，發生例外就整批取消。"""
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        # SQLite 預設不檢查外鍵，要每個連線各自開啟，刪除作業時才會一併刪除學生資料
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
