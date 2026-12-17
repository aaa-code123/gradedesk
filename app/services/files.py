"""判斷學生附件的類型，並讀出文字內容。"""

import hashlib
from html.parser import HTMLParser
from pathlib import Path, PurePath

EXTENSION_KINDS = {
    **dict.fromkeys((".txt", ".md", ".csv", ".log", ".rtf"), "text"),
    **dict.fromkeys(
        (
            ".sql", ".py", ".ipynb", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".js", ".ts",
            ".php", ".rb", ".go", ".r", ".m", ".kt", ".swift", ".json", ".xml", ".yml", ".yaml",
            ".sh", ".bat", ".ps1",
        ),
        "code",
    ),
    **dict.fromkeys((".html", ".htm", ".css"), "web"),
    **dict.fromkeys((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"), "image"),
    ".pdf": "pdf",
    ".docx": "word",
    ".doc": "word_legacy",
    **dict.fromkeys((".xlsx", ".xls", ".ods"), "spreadsheet"),
    **dict.fromkeys((".pptx", ".ppt"), "slides"),
    **dict.fromkeys((".zip", ".rar", ".7z"), "archive"),
    **dict.fromkeys((".mp4", ".m4v", ".mov", ".webm", ".avi", ".mkv", ".wmv"), "video"),
    **dict.fromkeys((".url", ".webloc"), "link"),
}

KIND_LABELS = {
    "text": "文字",
    "code": "程式碼",
    "web": "網頁",
    "image": "圖片",
    "pdf": "PDF",
    "word": "Word",
    "word_legacy": "舊版 Word",
    "spreadsheet": "試算表",
    "slides": "簡報",
    "archive": "壓縮檔",
    "video": "影片",
    "link": "網址捷徑",
    "other": "其他",
}

# 可以直接當文字讀取的類型
TEXT_KINDS = frozenset({"text", "code", "web"})

# 作業系統或 Office 自動產生的檔案，不算學生的作業
_IGNORED_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
_IGNORED_DIRS = frozenset({"__macosx"})

# 嘗試的文字編碼：台灣的 Windows 舊程式常用 Big5（cp950）存檔
_TEXT_ENCODINGS = ("utf-8-sig", "cp950")


def classify(name: str) -> str:
    return EXTENSION_KINDS.get(PurePath(name).suffix.lower(), "other")


def is_ignored_name(name: str) -> bool:
    lower = name.lower()
    return lower in _IGNORED_NAMES or lower in _IGNORED_DIRS or name.startswith(("~$", "._"))


def is_ignored(relative: PurePath) -> bool:
    """relative 是相對於學生資料夾的路徑；任何一層被忽略，整個檔案就忽略。"""
    return any(is_ignored_name(part) for part in relative.parts)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def decode_text(data: bytes, truncated: bool = False) -> tuple[str, str]:
    """依序嘗試 UTF-8 和 Big5，都不行就用 UTF-8 並把無法辨識的字元換成 �。回傳（文字, 使用的編碼）。

    truncated 表示 data 是從長檔案截下的前段：結尾可能切在一個中文字的中間，那幾個位元組要先去掉。
    """
    # 一個字最多 4 個位元組，所以截斷的檔案最多去掉結尾 3 個位元組再試
    cuts = range(4) if truncated else range(1)
    for encoding in _TEXT_ENCODINGS:
        for cut in cuts:
            try:
                return data[: len(data) - cut].decode(encoding), encoding
            except UnicodeDecodeError:
                continue
    return data.decode("utf-8", errors="replace"), "utf-8（含無法辨識的字元）"


def read_text(path: Path, max_chars: int) -> tuple[str, str, bool]:
    """讀取文字檔，最多 max_chars 個字。回傳（文字, 編碼, 是否被截斷）。"""
    # 一個字最多 4 個位元組，多讀一點再依字數截斷
    limit = max_chars * 4
    with open(path, "rb") as file:
        data = file.read(limit + 1)
    truncated = len(data) > limit
    text, encoding = decode_text(data[:limit], truncated=truncated)
    if len(text) > max_chars:
        text, truncated = text[:max_chars], True
    return text, encoding, truncated


_BLOCK_TAGS = frozenset(
    {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "header", "footer",
     "nav", "article", "table", "ul", "ol", "pre", "blockquote", "hr", "title"}
)
_SKIPPED_TAGS = frozenset({"script", "style", "head"})


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.link: tuple[str, int] | None = None  # 目前所在超連結的（網址, 開始時 parts 的長度）

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            self.link = (href, len(self.parts)) if href.lower().startswith(("http://", "https://")) else None
        if tag in _SKIPPED_TAGS:
            self.skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "img":
            alt = dict(attrs).get("alt")
            self.parts.append(f"[圖片{('：' + alt) if alt else ''}]")

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            # 連結文字不是網址本身時（例如「我的網頁」），把網址接在後面，助教和 AI 才知道有附網址
            href, start = self.link
            if href not in "".join(self.parts[start:]):
                self.parts.append(f"（{href}）")
            self.link = None
        if tag in _SKIPPED_TAGS and self.skip_depth:
            self.skip_depth -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """把 TronClass 文字編輯器的 HTML 轉成純文字：去掉標籤、script 和 style，保留段落換行。"""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)
