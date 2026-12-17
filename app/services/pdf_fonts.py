"""找產生 PDF 用的中文字型和等寬字型（程式碼用）。

不附字型檔（中文字型動輒 10MB 以上，授權也要另外處理），用系統已安裝的：
- Windows：微軟正黑體（msjh.ttc）、Consolas。
- Linux／Docker：fonts-noto-cjk 套件（Noto Sans CJK TC，內含等寬的 Noto Sans Mono CJK TC）。
- 其他位置用環境變數 PDF_FONT_PATH（中文）、PDF_MONO_FONT_PATH（等寬，選用）指定。
找不到中文字型時，PDF 輸出無法使用，其他功能不受影響。
"""

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_CJK_CANDIDATES = (
    "C:/Windows/Fonts/msjh.ttc",
    "C:/Windows/Fonts/NotoSansTC-VF.ttf",
    "C:/Windows/Fonts/mingliu.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)
_MONO_CANDIDATES = (
    "C:/Windows/Fonts/consola.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/System/Library/Fonts/Menlo.ttc",
)


@dataclass(frozen=True)
class FontFile:
    path: str
    index: int = 0  # .ttc 字型集合裡的第幾個


@dataclass(frozen=True)
class PdfFonts:
    cjk: FontFile
    mono: FontFile | None  # None 時程式碼也用中文字型（英數字不是等寬，但看得懂）


def _collection_index(path: str, prefer: tuple[str, ...]) -> int | None:
    """.ttc 裡依字型名稱挑一個；找不到想要的就用第 0 個。"""
    if not path.lower().endswith(".ttc"):
        return 0
    from fontTools.ttLib import TTCollection

    try:
        names = [font["name"].getDebugName(4) or "" for font in TTCollection(path).fonts]
    except Exception:
        return None
    for wanted in prefer:
        for index, name in enumerate(names):
            if wanted in name:
                return index
    return 0


def _pick(env: str, candidates: tuple[str, ...], prefer: tuple[str, ...]) -> FontFile | None:
    configured = os.environ.get(env, "").strip()
    for path in ((configured,) if configured else ()) + candidates:
        if path and Path(path).is_file():
            index = _collection_index(path, prefer)
            if index is not None:
                return FontFile(path, index)
    return None


@lru_cache(maxsize=1)
def find_fonts() -> PdfFonts | None:
    cjk = _pick("PDF_FONT_PATH", _CJK_CANDIDATES, ("Sans CJK TC", "JhengHei", "TC"))
    if cjk is None:
        return None
    # Noto CJK 的 .ttc 裡就有等寬又有中文的字型，優先用它
    noto_mono = _collection_index(cjk.path, ("Mono CJK TC",)) if "NotoSansCJK" in cjk.path else None
    if noto_mono:
        return PdfFonts(cjk, FontFile(cjk.path, noto_mono))
    return PdfFonts(cjk, _pick("PDF_MONO_FONT_PATH", _MONO_CANDIDATES, ("Menlo",)))
