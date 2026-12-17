"""AI 評分的排隊、重試、快取和紀錄。

流程：助教按「AI 評分」→ 每份有內容的作業排入佇列 → 背景工作一次處理一份：
整理內容 → 內容和評分標準都沒變就沿用上次結果 → 呼叫 AI（額度用完時改用備用服務）→ 驗證格式 → 存檔。
暫時性錯誤會延後重試；額度用完會排隊到服務商指定的時間（例如隔天）。

使用哪個 AI 服務：作業可以指定（自己的某把金鑰＋模型，或系統共用金鑰）；沒指定時依擁有者的設定：
有自己的金鑰（模式 B）就依序用（第一把是預設，後面是備用）；否則用部署者設定的共用金鑰（模式 A），
並限制每人每天的呼叫次數。
"""

import json
import hashlib
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from app import config
from app.db import Database, now_text
from app.services.content import build_content, prepare_image
from app.services.materials import build_materials
from app.services.duration import format_duration
from app.services.events import EventLog
from app.services.grading.prompt import (
    INJECTION_ISSUE,
    PROMPT_VERSION,
    InvalidOutput,
    build_request,
    build_oral_request,
    build_paper_request,
    build_rubric_request,
    parse_oral,
    parse_paper,
    parse_result,
    parse_rubric_draft,
)
from app.services.grading.providers import (
    PermanentError, ProviderError, RateLimited, RequestTooLarge, TemporaryError, model_used,
)
from app.services.rubric import RubricItem, load_rubric
from app.services import quota
from app.services.injection import find_instructions
from app.services.user_keys import add_shared_usage, shared_usage

logger = logging.getLogger(__name__)

STEP = "AI 評分"
QUEUED, RUNNING, DONE, FAILED, SKIPPED = "queued", "running", "done", "failed", "skipped"
STATUS_LABELS = {QUEUED: "排隊中", RUNNING: "評分中", DONE: "完成", FAILED: "失敗", SKIPPED: "略過"}
MAX_RAW_RESPONSE_CHARS = 20_000
# 速率限制只要等這麼久以內就原地等，不改用備用服務（Groq 免費方案每分鐘輸出 token 很少，常要等幾秒）
SHORT_RATE_WAIT_SECONDS = 20


def _assignment_ai(assignment) -> tuple[str | None, str | None]:
    """作業指定的 AI（ai_choice, ai_model）；沒指定或舊資料沒有這兩欄時是 (None, None)。"""
    if assignment is None:
        return None, None
    try:
        return assignment["ai_choice"], assignment["ai_model"]
    except (KeyError, IndexError):
        return None, None


class NoRubric(ValueError):
    """還沒設定評分標準。"""


class SharedQuotaExceeded(RateLimited):
    """共用金鑰今天的額度用完了。"""


class GradingService:
    # 記錄每份花了幾秒；教學範例用預先寫好的結果，設成 False 就不記（記了也只是 0 秒）
    record_time = True

    def __init__(
        self,
        db: Database,
        uploads_dir: Path,
        providers: list,
        *,
        clock=time.time,
        sleep=time.sleep,
        min_interval: float = config.AI_MIN_INTERVAL_SECONDS,
        max_attempts: int = config.AI_MAX_ATTEMPTS,
        retry_base: float = config.AI_RETRY_BASE_SECONDS,
        max_wait: float = config.AI_MAX_WAIT_SECONDS,
        user_providers: Callable[[int], list | None] | None = None,
        shared_limit: int = config.AI_SHARED_DAILY_LIMIT,
    ):
        """providers 是共用金鑰的服務清單（模式 A）；user_providers(使用者編號) 回傳該使用者自己的服務清單（模式 B），
        沒有設定時回傳 None，金鑰無法使用時丟出 PermanentError。"""
        if not providers:
            raise ValueError("至少需要一個 AI 服務")
        self.db = db
        self.uploads_dir = uploads_dir
        self.providers = providers
        self.clock = clock
        self.sleep = sleep
        self.min_interval = min_interval
        self.max_attempts = max_attempts
        self.retry_base = retry_base
        self.max_wait = max_wait
        self.user_providers = user_providers
        self.shared_limit = shared_limit
        self._last_call = float("-inf")

    # ── 使用哪個 AI 服務 ────────────────────────────────────

    @property
    def primary(self):
        return self.providers[0]

    def chain_for(self, owner_id: int | None, assignment=None) -> tuple[list, bool]:
        """回傳（服務清單, 是否使用共用金鑰）。assignment 有指定 ai_choice／ai_model 時照作業的設定。"""
        choice, model = _assignment_ai(assignment)
        if choice == "shared":
            return self.providers, True
        if owner_id is not None and self.user_providers is not None:
            own = self.user_providers(owner_id, choice, model)
            if own:
                return own, False
        return self.providers, True

    def describe(self, owner_id: int | None, assignment=None) -> dict:
        """給頁面顯示：目前用哪個服務、是否示範模式或免費方案、共用額度用了多少。"""
        key_error = None
        try:
            chain, shared = self.chain_for(owner_id, assignment)
        except ProviderError as error:
            chain, shared, key_error = self.providers, True, error.message
        return {
            "primary": chain[0],
            "fallbacks": chain[1:],
            "shared": shared,
            "demo": chain[0].spec.name == "fake",
            # 共用金鑰：整串有任何免費方案就提醒；自己的金鑰：只看正在用的那把（備用的是不是免費無法得知，不誤報）
            "free_tier": (any(provider.spec.free_tier for provider in chain) if shared else chain[0].spec.free_tier),
            "usage": shared_usage(self.db, owner_id, self._today()) if owner_id is not None else 0,
            "limit": self.shared_limit,
            "key_error": key_error,
            "choice": _assignment_ai(assignment)[0],
            # 服務商回報的剩餘額度；不回報的服務（例如 Gemini）列在 quota_silent
            **dict(zip(("quotas", "quota_silent"), quota.lines_for(self.db, quota.owner_key(owner_id, shared), chain))),
            "console_urls": quota.CONSOLE_URLS,
        }

    def _today(self) -> str:
        return datetime.fromtimestamp(self.clock()).date().isoformat()

    def _seconds_until_tomorrow(self) -> float:
        now = datetime.fromtimestamp(self.clock())
        tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
        return (tomorrow - now).total_seconds()

    def _check_shared_quota(self, owner_id: int | None, chain: list, shared: bool) -> None:
        if not shared or owner_id is None or chain[0].spec.name == "fake":
            return
        if shared_usage(self.db, owner_id, self._today()) >= self.shared_limit:
            raise SharedQuotaExceeded(
                f"共用金鑰今天的額度（每人 {self.shared_limit} 次）已用完，明天自動繼續；也可以在設定頁填入自己的金鑰",
                self._seconds_until_tomorrow(),
            )

    def _record_usage(self, owner_id: int | None, calls: int, chain: list, shared: bool) -> None:
        if calls and shared and owner_id is not None and chain[0].spec.name != "fake":
            with self.db.connect() as conn:
                add_shared_usage(conn, owner_id, calls, self._today())

    # ── 排入佇列 ────────────────────────────────────────────

    def _upsert(self, conn: sqlite3.Connection, submission_id: int, status: str, *, clear_cache: bool, error: str | None = None):
        conn.execute(
            """
            INSERT INTO grades (submission_id, status, attempts, next_attempt_at, error, updated_at)
            VALUES (?, ?, 0, ?, ?, ?)
            ON CONFLICT (submission_id) DO UPDATE SET
                status = excluded.status, attempts = 0, next_attempt_at = excluded.next_attempt_at,
                error = excluded.error, updated_at = excluded.updated_at,
                result_hash = CASE WHEN ? THEN NULL ELSE result_hash END
            """,
            (submission_id, status, self.clock(), error, now_text(), clear_cache),
        )

    def enqueue_assignment(self, assignment_id: int) -> tuple[int, int]:
        """把作業的每位學生排入佇列，回傳（排入數, 略過數）。沒有內容的學生標為略過；已在處理中的不重複排入。"""
        if not load_rubric(self.db, assignment_id):
            raise NoRubric("請先設定評分標準")
        queued = skipped = 0
        with self.db.connect() as conn:
            log = EventLog(conn, assignment_id, STEP)
            rows = conn.execute(
                """
                SELECT s.id, s.content_text, g.status, a.owner_id, a.ai_choice, a.ai_model,
                       (SELECT COUNT(*) FROM submission_files f WHERE f.submission_id = s.id) AS file_count
                FROM submissions s
                JOIN assignments a ON a.id = s.assignment_id
                LEFT JOIN grades g ON g.submission_id = s.id
                WHERE s.assignment_id = ?
                """,
                (assignment_id,),
            ).fetchall()
            for row in rows:
                if row["status"] in (QUEUED, RUNNING):
                    continue
                if not row["file_count"] and not row["content_text"]:
                    self._upsert(conn, row["id"], SKIPPED, clear_cache=False, error="沒有附件也沒有文字內容")
                    skipped += 1
                else:
                    self._upsert(conn, row["id"], QUEUED, clear_cache=False)
                    queued += 1
            primary = self.describe(rows[0]["owner_id"] if rows else None, rows[0] if rows else None)["primary"]
            log.info(f"排入 AI 評分：{queued} 份；沒有內容而略過：{skipped} 份（{primary.spec.label}，{primary.model}）")
        return queued, skipped

    def enqueue_submission(self, assignment_id: int, submission_id: int) -> None:
        """重新評分一份作業：不沿用快取，一定重新呼叫 AI。"""
        if not load_rubric(self.db, assignment_id):
            raise NoRubric("請先設定評分標準")
        with self.db.connect() as conn:
            self._upsert(conn, submission_id, QUEUED, clear_cache=True)
            EventLog(conn, assignment_id, STEP).info("助教要求重新評分", submission_id)

    def reset_interrupted(self) -> int:
        """程式重新啟動時，把上次中斷的「評分中」放回佇列。"""
        with self.db.connect() as conn:
            conn.execute("UPDATE paper_pages SET status = ?, updated_at = ? WHERE status = ?", (QUEUED, now_text(), RUNNING))
            return conn.execute(
                "UPDATE grades SET status = ?, updated_at = ? WHERE status = ?", (QUEUED, now_text(), RUNNING)
            ).rowcount

    # ── 處理 ────────────────────────────────────────────────

    def _claim(self) -> sqlite3.Row | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT g.id, g.submission_id, g.attempts, g.result_hash, s.assignment_id, s.content_text,
                       a.title, a.instructions, a.hint_feedback, a.storage_dir, a.owner_id, a.ai_choice, a.ai_model
                FROM grades g
                JOIN submissions s ON s.id = g.submission_id
                JOIN assignments a ON a.id = s.assignment_id
                WHERE g.status = ? AND g.next_attempt_at <= ?
                ORDER BY g.next_attempt_at, g.id
                LIMIT 1
                """,
                (QUEUED, self.clock()),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE grades SET status = ?, attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (RUNNING, now_text(), row["id"]),
            )
            files = conn.execute(
                "SELECT rel_path, kind FROM submission_files WHERE submission_id = ?", (row["submission_id"],)
            ).fetchall()
        return row, [(f["rel_path"], f["kind"]) for f in files]

    def _wait_for_rate_limit(self) -> None:
        wait = self._last_call + self.min_interval - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last_call = self.clock()

    def _save_quota(self, key: int, provider, request) -> None:
        model = model_used(provider, request)
        info = getattr(provider, "rate_info", {}).pop(model, None)
        if info:
            quota.save(self.db, key, provider.spec.name, model, info)

    def _call_providers(self, chain: list, request, switches: list[str], calls: list[int], quota_key: int = quota.SHARED):
        """依序嘗試各服務；「額度用完」或「內容超過這個服務的單次上限」才改用下一個，其他錯誤直接往上丟。

        呼叫 AI 可能要幾十秒，這段期間不能開著資料庫連線（會鎖住網頁的寫入），所以切換紀錄先存在 switches。
        """
        last_limit: RateLimited | None = None
        for position, provider in enumerate(chain):
            too_large = None
            for attempt in range(2):
                self._wait_for_rate_limit()
                calls[0] += 1
                try:
                    return provider, provider.complete(request)
                except RateLimited as error:
                    last_limit = error
                    wait = error.retry_after
                    if attempt == 0 and wait is not None and wait <= SHORT_RATE_WAIT_SECONDS:
                        self.sleep(wait)
                        continue
                    break
                except RequestTooLarge as error:
                    # 內容放不下：換服務；已經是最後一個時，前面的服務只是額度暫時用完就排隊重試，否則失敗
                    if position + 1 == len(chain):
                        if last_limit is not None:
                            raise last_limit from error
                        raise
                    too_large = error
                    break
                finally:
                    self._save_quota(quota_key, provider, request)
            if too_large is not None:
                switches.append(f"{too_large.message}，改用 {chain[position + 1].spec.label}")
                continue
            if position + 1 < len(chain):
                switches.append(f"{last_limit.message}，改用 {chain[position + 1].spec.label}")
        raise last_limit

    def _input_hash(self, fingerprint: str, title: str, instructions: str | None, rubric, provider, model: str,
                    hint_feedback: bool = False) -> str:
        values = [PROMPT_VERSION, fingerprint, title, instructions, [asdict(item) for item in rubric],
                  provider.spec.name, model]
        if hint_feedback:  # 只在開啟時加入，原本的快取不受影響
            values.append("hint_feedback")
        payload = json.dumps(values, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def process_next(self) -> bool:
        """處理佇列中最早的一項（先處理紙本頁面，助教通常在等辨識結果）。沒有可處理的項目時回傳 False。"""
        page = self._claim_page()
        if page is not None:
            try:
                self._read_page(page)
            except Exception as error:
                logger.exception("紙本辨識發生未預期的錯誤")
                self._page_failed(page, f"系統錯誤：{type(error).__name__}")
            return True
        claimed = self._claim()
        if claimed is None:
            return False
        row, files = claimed
        grade_id, submission_id, assignment_id = row["id"], row["submission_id"], row["assignment_id"]
        try:
            self._grade(row, files)
        except Exception as error:  # 任何意外都不能讓背景工作停下來；記錄後標示失敗
            logger.exception("AI 評分發生未預期的錯誤")
            with self.db.connect() as conn:
                self._finish_failed(conn, grade_id, f"系統錯誤：{type(error).__name__}")
                EventLog(conn, assignment_id, STEP).error(f"系統錯誤：{type(error).__name__}: {error}", submission_id)
        return True

    def _grade(self, row: sqlite3.Row, files: list[tuple[str, str]]) -> None:
        started = time.monotonic()
        grade_id, submission_id, assignment_id = row["id"], row["submission_id"], row["assignment_id"]
        rubric = load_rubric(self.db, assignment_id)
        if not rubric:
            with self.db.connect() as conn:
                self._finish_failed(conn, grade_id, "還沒設定評分標準")
            return

        owner_id = row["owner_id"]
        try:
            chain, shared = self.chain_for(owner_id, row)
        except PermanentError as error:
            with self.db.connect() as conn:
                self._finish_failed(conn, grade_id, error.message)
                EventLog(conn, assignment_id, STEP).error(error.message, submission_id)
            return

        storage_dir = self.uploads_dir / row["storage_dir"]
        materials = self._materials(assignment_id, storage_dir, chain)
        content = build_content(
            row["content_text"],
            files,
            storage_dir,
            # 備用服務也要能處理同一份內容，所以取最小值；老師附件用掉的額度要扣掉
            max_images=self._max_images(chain) - materials.image_count,
            max_chars=config.MAX_PROMPT_CHARS - _text_length(materials),
            image_max_side=config.IMAGE_MAX_SIDE,
        )
        hint = bool(row["hint_feedback"])
        request = build_request(row["title"], row["instructions"], rubric, content, materials, hint_feedback=hint)
        fingerprint = content.fingerprint() + materials.fingerprint()
        input_hash = self._input_hash(
            fingerprint, row["title"], row["instructions"], rubric, chain[0], model_used(chain[0], request), hint
        )

        if row["result_hash"] == input_hash:
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE grades SET status = ?, error = NULL, updated_at = ? WHERE id = ?", (DONE, now_text(), grade_id)
                )
                EventLog(conn, assignment_id, STEP).info("內容和評分標準都沒變，沿用上次的評分結果", submission_id)
            return

        # 先用關鍵字找寫給評分者的指示：照常評分，只標示並列為優先人工檢查
        suspicious = find_instructions("\n".join(part.text for part in content.parts if part.type == "text"))
        with self.db.connect() as conn:
            log = EventLog(conn, assignment_id, STEP)
            for note in content.notes:
                log.warning(note, submission_id)
            if suspicious:
                log.warning("作業內容疑似有寫給評分者的指示，照常評分，請人工確認：" + "；".join(f"「{hit}」" for hit in suspicious),
                            submission_id)

        switches: list[str] = []
        calls = [0]
        try:
            self._check_shared_quota(owner_id, chain, shared)
            try:
                provider, text = self._call_providers(
                    chain, request, switches, calls, quota.owner_key(owner_id, shared)
                )
            finally:
                self._record_usage(owner_id, calls[0], chain, shared)
                if switches:
                    with self.db.connect() as conn:
                        log = EventLog(conn, assignment_id, STEP)
                        for message in switches:
                            log.warning(message, submission_id)
            result = parse_result(text, rubric)
            if suspicious and INJECTION_ISSUE not in result.issues:
                result.issues.append(INJECTION_ISSUE)
        except RateLimited as error:
            self._retry_later(row, error.message, error.retry_after, count_attempt=False)
            return
        except TemporaryError as error:
            self._retry_later(row, error.message, error.retry_after)
            return
        except InvalidOutput as error:
            # 重新呼叫通常就會得到正確格式，不用等太久
            self._retry_later(row, f"AI 回傳格式不符：{error}", 0)
            return
        except PermanentError as error:
            with self.db.connect() as conn:
                self._finish_failed(conn, grade_id, error.message)
                EventLog(conn, assignment_id, STEP).error(error.message, submission_id)
            return

        # 用實際回應的服務計算快取鍵：由備用服務評分的作業，下次排入時會改由主要服務重新評分
        model = model_used(provider, request)
        result_hash = input_hash if provider is chain[0] else self._input_hash(
            fingerprint, row["title"], row["instructions"], rubric, provider, model, hint
        )
        seconds = round(time.monotonic() - started, 1) if self.record_time else None
        took = f"，花了 {format_duration(seconds)}" if seconds is not None else ""
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE grades SET status = ?, error = NULL, provider = ?, model = ?, result_hash = ?,
                    total_score = ?, max_score = ?, confidence = ?, confidence_reason = ?, feedback = ?,
                    issues_json = ?, items_json = ?, notes_json = ?, raw_response = ?, seconds = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    DONE, provider.spec.label, model, result_hash,
                    result.total, result.max_total, result.confidence, result.confidence_reason, result.feedback,
                    json.dumps(result.issues, ensure_ascii=False),
                    json.dumps([asdict(item) for item in result.items], ensure_ascii=False),
                    json.dumps(content.notes, ensure_ascii=False),
                    text[:MAX_RAW_RESPONSE_CHARS], seconds, now_text(), grade_id,
                ),
            )
            EventLog(conn, assignment_id, STEP).info(
                f"完成：建議 {result.total:g}／{result.max_total:g} 分，信心 {result.confidence}"
                f"（{provider.spec.label}，{model}{took}）",
                submission_id,
            )

    def _ask(self, owner_id: int | None, chain: list, shared: bool, request, parse):
        """網頁上按鈕觸發的同步呼叫（草擬評分標準、口試題目）；格式不對時再試一次。回傳（服務, 結果）。"""
        last_error: InvalidOutput | None = None
        for _ in range(2):
            self._check_shared_quota(owner_id, chain, shared)
            calls = [0]
            try:
                provider, text = self._call_providers(chain, request, [], calls, quota.owner_key(owner_id, shared))
            finally:
                self._record_usage(owner_id, calls[0], chain, shared)
            try:
                return provider, parse(text)
            except InvalidOutput as error:
                last_error = error
        raise last_error

    @staticmethod
    def _max_images(chain: list) -> int:
        return min(provider.spec.max_images for provider in chain)

    def _materials(self, assignment_id: int, storage_dir: Path, chain: list, roles=("handout", "answer")):
        """老師的附件；服務只能看一兩張圖時，圖片全部留給學生作業。"""
        max_images = 1 if self._max_images(chain) >= 2 else 0
        return build_materials(self.db, storage_dir, assignment_id, max_images=max_images,
                               image_max_side=config.IMAGE_MAX_SIDE, roles=roles)

    def draft_rubric(self, owner_id: int | None, title: str, instructions: str, assignment=None) -> list[RubricItem]:
        """請 AI 依作業說明（和老師的附件）草擬評分標準（給設定頁用）。"""
        chain, shared = self.chain_for(owner_id, assignment)
        materials = None
        if assignment is not None:
            materials = self._materials(assignment["id"], self.uploads_dir / assignment["storage_dir"], chain)
        request = build_rubric_request(title, instructions, materials)
        return self._ask(owner_id, chain, shared, request, parse_rubric_draft)[1]

    def oral_questions(self, owner_id: int | None, assignment, submission_id: int) -> tuple[str, str, list[dict]]:
        """請 AI 針對這份作業出口試確認題目；回傳（服務名稱, 模型, 題目）。只送作業內容，不送相似度等其他學生的資訊。"""
        chain, shared = self.chain_for(owner_id, assignment)
        with self.db.connect() as conn:
            content_text = conn.execute(
                "SELECT content_text FROM submissions WHERE id = ?", (submission_id,)
            ).fetchone()["content_text"]
            files = conn.execute(
                "SELECT rel_path, kind FROM submission_files WHERE submission_id = ?", (submission_id,)
            ).fetchall()
        storage_dir = self.uploads_dir / assignment["storage_dir"]
        # 只給題目附件，不給參考答案：題目要問學生自己的作答
        materials = self._materials(assignment["id"], storage_dir, chain, roles=("handout",))
        content = build_content(
            content_text, [(f["rel_path"], f["kind"]) for f in files], storage_dir,
            max_images=self._max_images(chain) - materials.image_count,
            max_chars=config.MAX_PROMPT_CHARS - _text_length(materials), image_max_side=config.IMAGE_MAX_SIDE,
        )
        request = build_oral_request(assignment["title"], assignment["instructions"], content, materials)
        provider, questions = self._ask(owner_id, chain, shared, request, parse_oral)
        return provider.spec.label, model_used(provider, request), questions

    # ── 紙本作業辨識 ────────────────────────────────────────

    def _claim_page(self) -> sqlite3.Row | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT p.*, b.assignment_id, a.title, a.instructions, a.storage_dir, a.owner_id, a.ai_choice, a.ai_model
                FROM paper_pages p
                JOIN paper_batches b ON b.id = p.batch_id
                JOIN assignments a ON a.id = b.assignment_id
                WHERE p.status = 'queued' AND p.next_attempt_at <= ?
                ORDER BY p.next_attempt_at, p.id
                LIMIT 1
                """,
                (self.clock(),),
            ).fetchone()
            if row is not None:
                conn.execute("UPDATE paper_pages SET status = 'running', attempts = attempts + 1, updated_at = ? WHERE id = ?",
                             (now_text(), row["id"]))
        return row

    def _page_failed(self, row: sqlite3.Row, message: str) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE paper_pages SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                         (message, now_text(), row["id"]))
            EventLog(conn, row["assignment_id"], "紙本作業").error(f"第 {row['page_no']} 頁辨識失敗：{message}")

    def _page_retry(self, row: sqlite3.Row, message: str, retry_after: float | None, count_attempt: bool = True) -> None:
        attempts = row["attempts"] + 1 if count_attempt else row["attempts"]
        if count_attempt and attempts >= self.max_attempts:
            self._page_failed(row, f"{message}；已嘗試 {attempts} 次")
            return
        delay = retry_after if retry_after is not None else self.retry_base * 2 ** max(attempts - 1, 0)
        delay = min(max(delay, 0), self.max_wait)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE paper_pages SET status = 'queued', attempts = ?, next_attempt_at = ?, error = ?, updated_at = ?"
                " WHERE id = ?",
                (attempts, self.clock() + delay, message, now_text(), row["id"]),
            )

    def _read_page(self, row: sqlite3.Row) -> None:
        started = time.monotonic()
        owner_id = row["owner_id"]
        try:
            chain, shared = self.chain_for(owner_id, row)
        except PermanentError as error:
            self._page_failed(row, error.message)
            return
        image_path = self.uploads_dir / row["storage_dir"] / row["image_path"]
        image, _ = prepare_image(image_path, config.IMAGE_MAX_SIDE)
        request = build_paper_request(row["title"], row["page_no"], image, row["instructions"])
        calls = [0]
        try:
            self._check_shared_quota(owner_id, chain, shared)
            try:
                provider, text = self._call_providers(chain, request, [], calls, quota.owner_key(owner_id, shared))
            finally:
                self._record_usage(owner_id, calls[0], chain, shared)
            result = parse_paper(text)
        except RateLimited as error:
            self._page_retry(row, error.message, error.retry_after, count_attempt=False)
            return
        except TemporaryError as error:
            self._page_retry(row, error.message, error.retry_after)
            return
        except InvalidOutput as error:
            self._page_retry(row, f"AI 回傳格式不符：{error}", 0)
            return
        except PermanentError as error:
            self._page_failed(row, error.message)
            return
        seconds = round(time.monotonic() - started, 1)
        if result["rotation"] and not row["auto_rotated"]:
            # 照片方向不對：轉正後再辨識一次（只自動轉一次，避免 AI 前後判斷不一致時一直轉）
            from app.services.paper import rotate_image_file

            rotate_image_file(image_path, result["rotation"])
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE paper_pages SET status = 'queued', attempts = ?, next_attempt_at = 0, auto_rotated = 1,"
                    " rotation = (rotation + ?) % 360, seconds = COALESCE(seconds, 0) + ?, updated_at = ? WHERE id = ?",
                    (row["attempts"], result["rotation"], seconds, now_text(), row["id"]),
                )
                EventLog(conn, row["assignment_id"], "紙本作業").info(
                    f"第 {row['page_no']} 頁方向不對，已順時針轉 {result['rotation']} 度並重新辨識")
            return
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE paper_pages SET status = 'done', error = NULL, student_id = ?, student_name = ?, class_seat = ?,"
                " questions_json = ?, text = ?, unclear_json = ?, seconds = COALESCE(seconds, 0) + ?, updated_at = ? WHERE id = ?",
                (result["student_id"], result["student_name"], result["class_seat"],
                 json.dumps(result["questions"], ensure_ascii=False), result["text"],
                 json.dumps(result["unclear"], ensure_ascii=False), seconds, now_text(), row["id"]),
            )

    def _retry_later(self, row: sqlite3.Row, message: str, retry_after: float | None, count_attempt: bool = True) -> None:
        grade_id, submission_id, assignment_id = row["id"], row["submission_id"], row["assignment_id"]
        attempts = row["attempts"] + 1 if count_attempt else row["attempts"]
        with self.db.connect() as conn:
            log = EventLog(conn, assignment_id, STEP)
            if count_attempt and attempts >= self.max_attempts:
                self._finish_failed(conn, grade_id, message, attempts)
                log.error(f"{message}；已嘗試 {attempts} 次，停止重試", submission_id)
                return
            delay = retry_after if retry_after is not None else self.retry_base * 2 ** max(attempts - 1, 0)
            delay = min(max(delay, 0), self.max_wait)
            conn.execute(
                "UPDATE grades SET status = ?, attempts = ?, next_attempt_at = ?, error = ?, updated_at = ? WHERE id = ?",
                (QUEUED, attempts, self.clock() + delay, message, now_text(), grade_id),
            )
            log.warning(f"{message}；{_describe_delay(delay)}後重試", submission_id)

    def _finish_failed(self, conn: sqlite3.Connection, grade_id: int, message: str, attempts: int | None = None) -> None:
        conn.execute(
            "UPDATE grades SET status = ?, error = ?, attempts = COALESCE(?, attempts), updated_at = ? WHERE id = ?",
            (FAILED, message, attempts, now_text(), grade_id),
        )


def _text_length(content) -> int:
    return sum(len(part.text) for part in content.parts if part.type == "text")


def _describe_delay(seconds: float) -> str:
    if seconds < 1:
        return "立即"
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    if seconds < 3600:
        return f"{seconds / 60:.0f} 分鐘"
    return f"{seconds / 3600:.1f} 小時"
