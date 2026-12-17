"""網站進入點。啟動：uvicorn app.main:create_app --factory --reload"""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import config
from app.db import Database
from app.routers import account, pages
from app.routers.deps import LoginRequired
from app.services import auth, user_keys
from app.services.grading.providers import PermanentError, make_provider, providers_from_env
from app.services.grading.service import GradingService
from app.templating import templates

logger = logging.getLogger("uvicorn.error")

STATIC_DIR = Path(__file__).resolve().parent / "static"

SECURITY_HEADERS = {
    # 學生作業可能含有 HTML 和 script：頁面只載入本站的資源，也不允許被其他網站嵌入
    "Content-Security-Policy": "; ".join(
        (
            "default-src 'self'",
            "img-src 'self' data:",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        )
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


async def run_worker(service: GradingService) -> None:
    """背景工作：一次處理一份作業，佇列空了就稍等再檢查。"""
    while True:
        try:
            worked = await run_in_threadpool(service.process_next)
        except Exception:
            logger.exception("AI 評分背景工作發生錯誤")
            worked = False
        if not worked:
            await asyncio.sleep(config.AI_POLL_SECONDS)


def create_app(
    data_dir: Path | None = None,
    providers: list | None = None,
    start_worker: bool = True,
    provider_factory=make_provider,
) -> FastAPI:
    """data_dir、providers、provider_factory 讓測試使用暫存資料夾和假的 AI 服務；
    start_worker=False 時由測試自己呼叫 process_next。"""
    data_dir = Path(data_dir or config.DATA_DIR)
    database = Database(data_dir / config.DATABASE_NAME)
    database.init()
    uploads_dir = data_dir / config.UPLOADS_DIRNAME
    uploads_dir.mkdir(parents=True, exist_ok=True)
    cipher = user_keys.load_cipher(data_dir, config.SECRET_KEY)

    def user_providers(user_id: int, choice: str | None = None, model: str | None = None) -> list | None:
        """模式 B：使用者自己的金鑰依序建立服務（第一把是預設，後面是備用）。
        作業指定了某把金鑰（choice="key:編號"）時把那把排第一，model 換掉它的模型。"""
        keys = user_keys.list_keys(database, user_id)
        if not keys:
            return None
        chosen = None
        if choice and choice.startswith("key:") and choice[4:].isdigit():
            chosen = next((key for key in keys if key.id == int(choice[4:])), None)
        if chosen is not None:
            keys = [chosen] + [key for key in keys if key.id != chosen.id]
        elif model:
            chosen = keys[0]  # 依設定頁、但換模型：換預設金鑰的模型
        # 解不開（例如搬到別台主機、SECRET_KEY 換過）或設定錯誤的金鑰跳過，用其他能用的；全部都不能用才報錯
        providers, first_error = [], None
        for key in keys:
            try:
                providers.append(provider_factory(key.provider, (model or key.model) if key is chosen else key.model,
                                                  user_keys.get_secret(database, cipher, user_id, key.id)))
            except (user_keys.KeyUnavailable, ValueError) as error:
                first_error = first_error or error
        if not providers:
            raise PermanentError(f"你的金鑰無法使用：{first_error}，請到設定頁刪除後重新輸入")
        return providers

    grading = GradingService(database, uploads_dir, providers or providers_from_env(), user_providers=user_providers)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        interrupted = grading.reset_interrupted()
        if interrupted:
            logger.info("上次中斷的 %d 份作業已放回 AI 評分佇列", interrupted)
        task = asyncio.create_task(run_worker(grading)) if start_worker else None
        yield
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="閱卷台 GradeDesk", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.db = database
    app.state.data_dir = data_dir
    app.state.uploads_dir = uploads_dir
    app.state.grading = grading
    app.state.cipher = cipher
    app.state.provider_factory = provider_factory
    app.state.login_throttle = auth.LoginThrottle()

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(account.router)
    app.include_router(pages.router)

    @app.middleware("http")
    async def load_user(request: Request, call_next):
        """讀取登入 cookie，把使用者放在 request.state.user（靜態檔案不需要）。"""
        request.state.user = None
        if not request.url.path.startswith("/static/"):
            token = request.cookies.get(config.SESSION_COOKIE)
            if token:
                request.state.user = await run_in_threadpool(auth.session_user, database, token)
        return await call_next(request)

    @app.middleware("http")
    async def check_origin(request: Request, call_next):
        """擋掉從其他網站送來的表單（CSRF）。瀏覽器送出表單時會帶 Origin 標頭；
        "null"（沙箱 iframe 等）也擋掉。登入 cookie 另外設定 SameSite=Lax，兩層保護。"""
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("不接受從其他網站送出的請求", status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            # 網頁作業預覽自己設定更嚴格的 CSP（sandbox），不要蓋掉
            if name not in response.headers:
                response.headers[name] = value
        return response

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, error: LoginRequired):
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        query = urlencode({"next": target}) if request.method == "GET" else ""
        return RedirectResponse(f"/login?{query}" if query else "/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, error: StarletteHTTPException):
        message = error.detail if error.status_code != 405 else "不支援這個操作"
        if error.status_code == 404 and message == "Not Found":
            message = "找不到這個頁面"
        return templates.TemplateResponse(
            request, "error.html", {"status_code": error.status_code, "message": message}, status_code=error.status_code
        )

    return app
