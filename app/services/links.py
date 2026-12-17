"""找出學生附的網址：TronClass 文字內容、文字檔（.txt、.md）、網址捷徑檔（.url、.webloc），
以及 PDF、Word、Excel、PowerPoint 裡的網址（內文寫出來的，和藏在連結文字後面的超連結）。

系統不會開啟這些網址（避免伺服器替學生去連任意網址，也避免評分和學生事後修改的內容不一致），
只列給助教點開，並告訴 AI「有網址但你看不到」，讓 AI 降低信心、分流列為優先檢查。
程式碼和網頁裡的網址不算：那通常是程式或網頁本身的連結，不是繳交的作業。
"""

import html
import plistlib
import re
import zipfile
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree

from app.services.files import decode_text

MAX_LINKS = 10
MAX_SCAN_BYTES = 200_000
# 中文標點、括號當作網址結尾
_URL = re.compile(r"https?://[^\s<>\"'（）「」『』【】，。；、！？]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}'\""
LINK_SUFFIXES = frozenset({".url", ".webloc"})

# 文件類：Office 檔其實是 zip，直接讀裡面的 XML（不受 python-docx 等套件漏讀超連結影響）
DOCUMENT_KINDS = frozenset({"pdf", "word", "spreadsheet", "slides"})
_OFFICE_PARTS = ("word/", "ppt/slides/", "ppt/notesSlides/", "xl/sharedStrings", "xl/worksheets/", "content.xml")
MAX_PART_BYTES = 5_000_000
MAX_PARTS = 300
MAX_PDF_PAGES = 50
# 段落、儲存格、公式結束時換行，其他標籤直接拿掉（同一段被拆成好幾段文字時網址才不會被切斷）
_BLOCK_END = re.compile(r"</(?:\w+:)?(?:p|si|c|f|v|tc|h|table-cell)>")
_TAG = re.compile(r"<[^>]+>")
_ODF_HREF = re.compile(r'xlink:href="(https?://[^"]+)"', re.IGNORECASE)
_HYPERLINK_TYPE = "/hyperlink"


def find_urls(text: str) -> list[str]:
    urls = []
    for match in _URL.finditer(text or ""):
        url = match.group(0).rstrip(_TRAILING)
        if len(url) > len("https://") and url not in urls:
            urls.append(url)
    return urls


def shortcut_url(path: Path) -> str | None:
    """讀網址捷徑檔：Windows 的 .url（INI 格式的 URL=…）、Mac 的 .webloc（plist）。"""
    data = path.read_bytes()[:MAX_SCAN_BYTES]
    if path.suffix.lower() == ".webloc":
        try:
            url = plistlib.loads(data).get("URL")
        except Exception:  # 格式不對的 plist 會丟各種例外
            return None
        return url if isinstance(url, str) and _URL.fullmatch(url) else None
    text, _ = decode_text(data)
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip().lower() == "url" and _URL.fullmatch(value.strip()):
            return value.strip()
    return None


def _xml_text(xml: str) -> str:
    return html.unescape(_TAG.sub("", _BLOCK_END.sub("\n", xml)))


def _rels_urls(data: bytes) -> list[str]:
    """.rels 裡的外部超連結（Word、PowerPoint 的連結文字、Excel 儲存格的超連結都存在這裡）。"""
    urls = []
    for rel in ElementTree.fromstring(data):
        target = rel.get("Target", "")
        if (rel.get("Type", "").endswith(_HYPERLINK_TYPE) and rel.get("TargetMode") == "External"
                and _URL.fullmatch(target)):
            urls.append(target)
    return urls


def _office_urls(path: Path) -> list[str]:
    urls = []
    with zipfile.ZipFile(path) as archive:
        parts = [info for info in archive.infolist()
                 if info.filename.startswith(_OFFICE_PARTS) and info.file_size <= MAX_PART_BYTES][:MAX_PARTS]
        for info in parts:
            data = archive.read(info)
            if info.filename.endswith(".rels"):
                urls.extend(_rels_urls(data))
            elif info.filename.endswith(".xml"):
                xml = data.decode("utf-8", errors="replace")
                urls.extend(find_urls(_xml_text(xml)))
                urls.extend(html.unescape(url) for url in _ODF_HREF.findall(xml))  # .ods 的超連結
    return urls


def _pdf_urls(path: Path) -> list[str]:
    from pypdf import PdfReader

    urls = []
    for page in PdfReader(path).pages[:MAX_PDF_PAGES]:
        for annot in page.get("/Annots") or []:  # 連結文字後面的網址
            annot = annot.get_object()
            action = annot.get("/A")
            action = action.get_object() if action is not None else None
            if annot.get("/Subtype") == "/Link" and action is not None and action.get("/S") == "/URI":
                uri = str(action.get("/URI", ""))
                if _URL.fullmatch(uri):
                    urls.append(uri)
        urls.extend(find_urls(page.extract_text() or ""))
    return urls


@lru_cache(maxsize=256)
def _document_urls_cached(path: str, kind: str, _mtime: int, _size: int) -> tuple[str, ...]:
    try:
        found = _pdf_urls(Path(path)) if kind == "pdf" else _office_urls(Path(path))
    except Exception:  # 壞檔、舊版格式（.xls、.ppt 不是 zip）：讀不到就算了，內容讀取那邊會另外提示
        return ()
    return tuple(dict.fromkeys(found))


def document_urls(path: Path, kind: str) -> list[str]:
    """PDF、Word、Excel、PowerPoint 裡的網址。作業頁每次開都會呼叫，所以依檔案修改時間快取。"""
    stat = path.stat()
    return list(_document_urls_cached(str(path), kind, stat.st_mtime_ns, stat.st_size))


def submission_links(content_text: str | None, files: list[tuple[str, str]], storage_dir: Path) -> list[str]:
    """files 是（相對路徑, 類型）。回傳不重複的網址，最多 MAX_LINKS 個。"""
    urls = find_urls(content_text or "")
    for rel_path, kind in sorted(files):
        path = storage_dir / rel_path
        if not path.is_file():
            continue
        if kind == "link":
            url = shortcut_url(path)
            found = [url] if url else []
        elif kind == "text":
            found = find_urls(decode_text(path.read_bytes()[:MAX_SCAN_BYTES], truncated=True)[0])
        elif kind in DOCUMENT_KINDS:
            found = document_urls(path, kind)
        else:
            continue
        urls.extend(url for url in found if url not in urls)
    return urls[:MAX_LINKS]
