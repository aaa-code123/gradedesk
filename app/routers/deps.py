"""各頁面共用：登入檢查。登入狀態由 main.py 的中介層放在 request.state.user。"""

from fastapi import Request

from app.db import Database


class LoginRequired(Exception):
    """尚未登入；main.py 會導向登入頁。"""


def require_user(request: Request):
    user = getattr(request.state, "user", None)
    if user is None:
        raise LoginRequired()
    return user


def get_db(request: Request) -> Database:
    return request.app.state.db


def safe_next(target: str | None) -> str:
    """登入後要回到的頁面；只接受本站的相對路徑，避免被導向到其他網站。"""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"
