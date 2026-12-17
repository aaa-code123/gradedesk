"""登入、註冊、登出，以及 AI 金鑰設定（模式 B）。"""

import hmac
import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response

from app import config
from app.routers.deps import get_db, require_user, safe_next
from app.services import auth, demo, user_keys
from app.services.grading.providers import SPECS, ProviderError
from app.templating import templates
from app.ui import FONT_SIZES, SIZE_COOKIE, THEME_COOKIE, THEMES

logger = logging.getLogger(__name__)
router = APIRouter()


def _client_key(request: Request) -> str:
    return f"ip:{request.client.host if request.client else 'unknown'}"


def _set_session_cookie(request: Request, response, token: str) -> None:
    response.set_cookie(
        config.SESSION_COOKIE,
        token,
        max_age=config.SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=config.COOKIE_SECURE or request.url.scheme == "https",
    )


def _login_page(request: Request, *, error: str | None = None, next_url: str = "/", status_code: int = 200):
    return templates.TemplateResponse(
        request, "login.html",
        {"error": error, "next": next_url, "signup_needs_code": bool(config.SIGNUP_CODE)},
        status_code=status_code,
    )


@router.get("/login")
def login_form(request: Request, next: str = "/"):
    if getattr(request.state, "user", None):
        return RedirectResponse(safe_next(next), status_code=303)
    return _login_page(request, next_url=safe_next(next))


@router.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    throttle: auth.LoginThrottle = request.app.state.login_throttle
    keys = (f"user:{username.strip().lower()}", _client_key(request))
    if throttle.blocked(*keys):
        return _login_page(request, error="登入失敗太多次，請 10 分鐘後再試。", next_url=safe_next(next), status_code=429)
    user = auth.authenticate(get_db(request), username, password)
    if user is None:
        throttle.record_failure(*keys)
        return _login_page(request, error="帳號或密碼錯誤。", next_url=safe_next(next), status_code=400)
    throttle.reset(keys[0])
    response = RedirectResponse(safe_next(next), status_code=303)
    _set_session_cookie(request, response, auth.create_session(get_db(request), user["id"]))
    return response


def _signup_page(request: Request, error: str | None = None, username: str = "", status_code: int = 200):
    return templates.TemplateResponse(
        request, "signup.html",
        {"error": error, "username": username, "needs_code": bool(config.SIGNUP_CODE),
         "min_password": auth.MIN_PASSWORD_LENGTH},
        status_code=status_code,
    )


@router.get("/signup")
def signup_form(request: Request):
    return _signup_page(request)


@router.post("/signup")
def signup(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    password_again: str = Form(""),
    code: str = Form(""),
):
    if config.SIGNUP_CODE and not hmac.compare_digest(code.strip().encode(), config.SIGNUP_CODE.encode()):
        return _signup_page(request, "邀請碼不正確。", username, 400)
    if password != password_again:
        return _signup_page(request, "兩次輸入的密碼不一樣。", username, 400)
    try:
        user_id = auth.create_user(get_db(request), username, password)
    except auth.AuthError as error:
        return _signup_page(request, str(error), username, 400)
    if config.TRIAL_MODE:
        # 試用站：一註冊就有完整的教學範例可以點
        try:
            demo.create_demo_course(get_db(request), request.app.state.uploads_dir, user_id)
        except Exception:  # 範例載入失敗不影響註冊，首頁仍可手動載入
            logger.exception("試用站自動載入教學範例失敗")
    response = RedirectResponse("/", status_code=303)
    _set_session_cookie(request, response, auth.create_session(get_db(request), user_id))
    return response


@router.post("/logout")
def logout(request: Request):
    auth.delete_session(get_db(request), request.cookies.get(config.SESSION_COOKIE))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(config.SESSION_COOKIE)
    return response


# ── AI 金鑰設定 ─────────────────────────────────────────────

def _settings_page(request: Request, user, *, error: str | None = None, message: str | None = None,
                   form: dict | None = None, status_code: int = 200):
    db = get_db(request)
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "settings": user_keys.get_settings(db, user["id"]),
            "keys": user_keys.list_keys(db, user["id"]),
            "broken": user_keys.broken_key_ids(db, request.app.state.cipher, user["id"]),
            "specs": SPECS,
            "model_choices": user_keys.MODEL_CHOICES,
            "ai": request.app.state.grading.describe(user["id"]),
            "providers": [SPECS[name] for name in user_keys.USER_PROVIDERS],
            "error": error,
            "message": message,
            "form": form or {},
            "min_password": auth.MIN_PASSWORD_LENGTH,
        },
        status_code=status_code,
    )


@router.get("/settings")
def settings_page(request: Request, message: str | None = None, user=Depends(require_user)):
    return _settings_page(request, user, message=message)


@router.post("/settings")
async def save_settings(
    request: Request,
    provider: str = Form(""),
    model: str = Form(""),
    api_key: str = Form(""),
    user=Depends(require_user),
):
    form = {"provider": provider, "model": model.strip()}
    if provider not in user_keys.USER_PROVIDERS:
        return _settings_page(request, user, error="請選擇 AI 服務。", form=form, status_code=400)
    api_key = api_key.strip()
    if not api_key:
        return _settings_page(request, user, error="請輸入金鑰。", form=form, status_code=400)
    factory = request.app.state.provider_factory
    try:
        provider_obj = factory(provider, model.strip() or None, api_key)
        # 先確認金鑰可以用再存（列出模型清單，不花費額度）
        await run_in_threadpool(provider_obj.check)
    except ValueError as error:
        return _settings_page(request, user, error=str(error), form=form, status_code=400)
    except ProviderError as error:
        return _settings_page(request, user, error=f"金鑰測試失敗：{error.message}", form=form, status_code=400)
    db = get_db(request)
    first = not user_keys.list_keys(db, user["id"])
    user_keys.add_key(db, request.app.state.cipher, user["id"], provider, model.strip() or None, api_key)
    message = ("已儲存，之後的 AI 評分會使用你自己的金鑰。" if first else
               "已儲存，新金鑰排在最後當備用；要改成預設請按「設為預設」，或在作業頁指定用這把。")
    return RedirectResponse(f"/settings?{urlencode({'message': message})}", status_code=303)


@router.post("/settings/model")
async def change_model(request: Request, model: str = Form(""), key_id: int | None = Form(None), user=Depends(require_user)):
    """只換某把金鑰的模型（沒指定就是預設那把），沿用已存的金鑰，不用重新輸入。"""
    db = get_db(request)
    keys = user_keys.list_keys(db, user["id"])
    key = next((k for k in keys if k.id == key_id), None) if key_id is not None else (keys[0] if keys else None)
    if key is None:
        return _settings_page(request, user, error="還沒有存自己的金鑰。", status_code=400)
    model = model.strip()[:100]
    try:
        api_key = user_keys.get_secret(db, request.app.state.cipher, user["id"], key.id)
        provider_obj = request.app.state.provider_factory(key.provider, model or None, api_key)
        await run_in_threadpool(provider_obj.check)
    except user_keys.KeyUnavailable as error:
        return _settings_page(request, user, error=str(error), status_code=400)
    except ValueError as error:
        return _settings_page(request, user, error=str(error), status_code=400)
    except ProviderError as error:
        return _settings_page(request, user, error=f"金鑰測試失敗：{error.message}", status_code=400)
    user_keys.set_model(db, user["id"], key.id, model or None)
    label = model or "預設模型"
    return RedirectResponse(f"/settings?{urlencode({'message': f'金鑰 {key.key_hint} 已改用 {label}。'})}", status_code=303)


@router.post("/settings/keys/{key_id}/default")
def make_default_key(request: Request, key_id: int, user=Depends(require_user)):
    db = get_db(request)
    key = user_keys.get_key(db, user["id"], key_id)
    if key is None:
        return _settings_page(request, user, error="找不到這把金鑰。", status_code=404)
    user_keys.make_default(db, user["id"], key_id)
    return RedirectResponse(f"/settings?{urlencode({'message': f'已把金鑰 {key.key_hint} 設為預設，其他金鑰當備用。'})}", status_code=303)


@router.post("/settings/keys/{key_id}/delete")
def delete_one_key(request: Request, key_id: int, user=Depends(require_user)):
    db = get_db(request)
    key = user_keys.get_key(db, user["id"], key_id)
    if key is None:
        return _settings_page(request, user, error="找不到這把金鑰。", status_code=404)
    user_keys.delete_key(db, user["id"], key_id)
    rest = "改用系統共用金鑰" if not user_keys.list_keys(db, user["id"]) else "指定用這把的作業改回依設定頁"
    return RedirectResponse(f"/settings?{urlencode({'message': f'已刪除金鑰 {key.key_hint}，{rest}。'})}", status_code=303)


@router.post("/settings/delete")
def delete_settings(request: Request, user=Depends(require_user)):
    user_keys.delete_settings(get_db(request), user["id"])
    return RedirectResponse(f"/settings?{urlencode({'message': '已刪除你所有的金鑰，改用系統共用金鑰。'})}", status_code=303)


# ── 修改密碼 ─────────────────────────────────────────────────

@router.post("/settings/password")
def change_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password_again: str = Form(""),
    user=Depends(require_user),
):
    """改密碼要先輸入目前的密碼；猜錯和登入失敗一起計次。改好後其他裝置的登入會被登出。"""
    throttle: auth.LoginThrottle = request.app.state.login_throttle
    keys = (f"user:{user['username'].lower()}", _client_key(request))
    if throttle.blocked(*keys):
        return _settings_page(request, user, error="密碼輸入錯誤太多次，請 10 分鐘後再試。", status_code=429)
    if new_password != new_password_again:
        return _settings_page(request, user, error="兩次輸入的新密碼不一樣。", status_code=400)
    try:
        auth.change_password(get_db(request), user["id"], current_password, new_password,
                             keep_token=request.cookies.get(config.SESSION_COOKIE))
    except auth.AuthError as error:
        if "目前的密碼" in str(error):
            throttle.record_failure(*keys)
        return _settings_page(request, user, error=str(error), status_code=400)
    message = "已修改密碼，其他裝置上的登入都已登出。"
    return RedirectResponse(f"/settings?{urlencode({'message': message})}#password", status_code=303)


# ── 外觀：主題配色、字級 ───────────────────────────────────────

@router.post("/settings/appearance")
def save_appearance(request: Request, theme: str = Form(""), size: str = Form(""), user=Depends(require_user)):
    """存在這台瀏覽器的 cookie。網頁用 fetch 送出時回 204（畫面已經即時套用），否則回設定頁。"""
    if request.headers.get("x-requested-with") == "fetch":
        response = Response(status_code=204)
    else:
        response = RedirectResponse(f"/settings?{urlencode({'message': '已套用外觀設定。'})}#appearance", status_code=303)
    secure = config.COOKIE_SECURE or request.url.scheme == "https"
    for cookie, value, allowed in ((THEME_COOKIE, theme, THEMES), (SIZE_COOKIE, size, FONT_SIZES)):
        if value in allowed:
            response.set_cookie(cookie, value, max_age=365 * 86400, samesite="lax", secure=secure)
    return response
