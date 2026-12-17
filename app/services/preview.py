"""網頁作業預覽：在網站內開啟學生的 HTML，連結、圖片、CSS 用相對路徑載入。

安全：
- 只能讀這位學生這份作業登記過的檔案（路徑不能跳出作業資料夾）。
- 回應加上 CSP sandbox：學生網頁的 script 不執行、表單送不出去、不能改上層頁面；
  也不載入外部網站的資源（CDN、字型），避免把助教的 IP 等資訊送給第三方，所以預覽的樣子可能和學生電腦上不同。
- 只提供網頁、樣式、圖片和影片；其他類型的檔案回 404。
- 影片用串流（支援拖曳進度），瀏覽器不能播放的格式改成下載。
"""

import mimetypes
import posixpath
import sqlite3
from pathlib import Path, PurePosixPath

from app.services.files import decode_text

# sandbox 沒有 allow-scripts：script 一律不執行；allow-same-origin 讓相對路徑的圖片和 CSS 能帶登入狀態載入
PREVIEW_CSP = "; ".join((
    "sandbox allow-same-origin",
    "default-src 'none'",
    "img-src 'self' data:",
    "style-src 'self' 'unsafe-inline'",
    "font-src 'self' data:",
    "media-src 'self'",
    "frame-src 'self'",
    "form-action 'none'",
    "base-uri 'none'",
    "frame-ancestors 'self'",
))

TEXT_TYPES = {".html": "text/html", ".htm": "text/html", ".css": "text/css"}
IMAGE_TYPES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"})
# 瀏覽器可以直接播放的影片；mov 要看瀏覽器（多數 H.264 編碼的可以）
PLAYABLE_VIDEO = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/mp4"}
DOWNLOAD_VIDEO = frozenset({".avi", ".mkv", ".wmv"})


def video_mode(rel_path: str) -> str | None:
    """回傳 "play"、"download" 或 None（不是影片）。"""
    suffix = PurePosixPath(rel_path).suffix.lower()
    return "play" if suffix in PLAYABLE_VIDEO else "download" if suffix in DOWNLOAD_VIDEO else None


def base_dir(files: list[sqlite3.Row]) -> str:
    """這份作業所有檔案的共同資料夾，預覽網址從這裡開始算相對路徑。"""
    parents = [posixpath.dirname(row["rel_path"]) for row in files]
    return posixpath.commonpath(parents) if parents else ""


def relative_name(files: list[sqlite3.Row], rel_path: str) -> str:
    base = base_dir(files)
    return posixpath.relpath(rel_path, base) if base else rel_path


def find_file(files: list[sqlite3.Row], name: str) -> sqlite3.Row | None:
    """依預覽網址的路徑找出登記過的檔案；找不到再忽略大小寫找一次（學生在 Windows 上寫錯大小寫也能顯示）。"""
    base = base_dir(files)
    wanted = posixpath.normpath(posixpath.join(base, name)) if base else posixpath.normpath(name)
    if wanted.startswith("..") or (base and not (wanted + "/").startswith(base + "/")):
        return None
    for row in files:
        if row["rel_path"] == wanted:
            return row
    folded = wanted.casefold()
    return next((row for row in files if row["rel_path"].casefold() == folded), None)


def content_for(path: Path, rel_path: str) -> tuple[bytes, str] | None:
    """回傳（內容, Content-Type）；不提供預覽的類型回傳 None。文字檔統一轉成 UTF-8（學生可能用 Big5 存檔）。"""
    suffix = PurePosixPath(rel_path).suffix.lower()
    if suffix in TEXT_TYPES:
        text, _ = decode_text(path.read_bytes())
        return text.encode("utf-8"), f"{TEXT_TYPES[suffix]}; charset=utf-8"
    if suffix in IMAGE_TYPES:
        return path.read_bytes(), mimetypes.types_map.get(suffix, "image/svg+xml" if suffix == ".svg" else "application/octet-stream")
    return None
