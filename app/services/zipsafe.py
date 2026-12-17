"""安全地解開上傳的 zip：防止路徑跳脫、壓縮炸彈，並還原 Big5 中文檔名。"""

import re
import stat
import zipfile
from pathlib import Path, PurePosixPath


class ArchiveError(ValueError):
    """壓縮檔不能使用。訊息會直接顯示給使用者。"""


_UTF8_FLAG = 0x800
_ENCRYPTED_FLAG = 0x1
# Windows 檔名不能用的字元
_ILLEGAL_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_COPY_BLOCK = 1024 * 1024


def decode_name(info: zipfile.ZipInfo) -> str:
    """Windows 壓縮的 zip 常用 Big5（cp950）存中文檔名又沒標示編碼，Python 會當成 cp437 而變成亂碼，這裡還原。"""
    if info.flag_bits & _UTF8_FLAG:
        return info.filename
    raw = info.filename.encode("cp437")
    for encoding in ("utf-8", "cp950"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


def _safe_part(part: str) -> str:
    cleaned = _ILLEGAL_CHARS.sub("_", part).rstrip(" .")
    if not cleaned:
        cleaned = "_"
    if cleaned.split(".")[0].lower() in _RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def safe_parts(name: str) -> tuple[str, ...]:
    """把壓縮檔內的路徑轉成可以安全建立的各層名稱；絕對路徑或含 .. 的路徑一律拒絕。"""
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ArchiveError(f"壓縮檔中有不安全的路徑：{name}")
    parts = [part for part in path.parts if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ArchiveError(f"壓縮檔中有不安全的路徑：{name}")
    return tuple(_safe_part(part) for part in parts)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def safe_extract(
    zip_path: Path,
    dest: Path,
    *,
    max_entries: int,
    max_total_bytes: int,
    max_entry_bytes: int,
) -> list[Path]:
    """解開到 dest，回傳解開的檔案。超過限制或內容可疑時丟出 ArchiveError；呼叫的一方負責清掉 dest。"""
    dest = dest.resolve()
    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as error:
        raise ArchiveError("檔案不是有效的 zip 壓縮檔") from error

    extracted: list[Path] = []
    total = 0
    with archive:
        infos = archive.infolist()
        if len(infos) > max_entries:
            raise ArchiveError(f"壓縮檔內的檔案太多（超過 {max_entries} 個）")
        for info in infos:
            if _is_symlink(info):
                continue
            if info.is_dir():
                # 空資料夾也要建立：沒有附件的學生（未繳、只用文字編輯器）只有空資料夾
                parts = safe_parts(decode_name(info))
                folder = dest.joinpath(*parts) if parts else None
                if folder is not None and folder.resolve().is_relative_to(dest):
                    folder.mkdir(parents=True, exist_ok=True)
                continue
            if info.flag_bits & _ENCRYPTED_FLAG:
                raise ArchiveError("壓縮檔有設定密碼，請上傳沒有密碼的 zip")
            parts = safe_parts(decode_name(info))
            if not parts:
                continue
            target = dest.joinpath(*parts)
            if not target.resolve().is_relative_to(dest):
                raise ArchiveError(f"壓縮檔中有不安全的路徑：{info.filename}")
            if target.exists():
                # 清理檔名後撞名（例如 a:b 和 a_b），保留第一個
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # 壓縮檔標示的大小可以造假，所以複製時實際計算
            written = 0
            try:
                with archive.open(info) as source, open(target, "wb") as output:
                    while block := source.read(_COPY_BLOCK):
                        written += len(block)
                        total += len(block)
                        if written > max_entry_bytes:
                            raise ArchiveError(f"壓縮檔內有單一檔案太大：{'/'.join(parts)}")
                        if total > max_total_bytes:
                            raise ArchiveError("壓縮檔解開後太大")
                        output.write(block)
            except (zipfile.BadZipFile, EOFError, NotImplementedError) as error:
                raise ArchiveError(f"壓縮檔內的檔案損壞或格式不支援：{'/'.join(parts)}") from error
            extracted.append(target)
    return extracted
