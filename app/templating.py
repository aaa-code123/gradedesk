from pathlib import Path, PurePosixPath

from fastapi.templating import Jinja2Templates

from app import config

from app.services.duration import format_duration
from app.services.files import KIND_LABELS
from app.ui import DARK_THEMES, FONT_SIZES, THEMES, greeting, icon, prefs
from app.services.preview import video_mode


def filesize(size: int | None) -> str:
    if size is None:
        return ""
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


def basename(path: str) -> str:
    return PurePosixPath(path).name


BRAND = {"name": "閱卷台", "english": "GradeDesk"}


def sidebar(request) -> list[dict]:
    """左側選單：登入者的作業依課程分組。每頁都會用到，所以只查名稱。"""
    user = getattr(request.state, "user", None)
    if not user:
        return []
    from app.services import queries

    db = request.app.state.db
    return queries.group_by_course(queries.nav_assignments(db, user["id"]), queries.extra_courses(db, user["id"]))


templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
templates.env.filters.update(
    filesize=filesize, kind_label=kind_label, basename=basename, video_mode=video_mode, duration=format_duration
)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def asset(path: str) -> str:
    """靜態檔網址加上修改時間當版本號：檔案一改，瀏覽器就會抓新版，不會用到快取的舊 CSS／JS。"""
    try:
        version = int((STATIC_DIR / path).stat().st_mtime)
    except OSError:
        return f"/static/{path}"
    return f"/static/{path}?v={version}"


templates.env.globals.update(asset=asset, trial=config.TRIAL_MODE, brand=BRAND, sidebar=sidebar, icon=icon, prefs=prefs, greeting=greeting,
                             themes=THEMES, dark_themes=DARK_THEMES, font_sizes=FONT_SIZES)
