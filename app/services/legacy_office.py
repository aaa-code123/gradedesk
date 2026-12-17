"""舊版 Office 檔（.doc、.xls、.ppt）用 LibreOffice 轉成新版格式，再用原本的方式讀取。

LibreOffice 是選用的：找得到 soffice 就轉檔，找不到或轉檔失敗就回傳 None，
由呼叫的一方提示助教請學生另存成新版格式。雲端的 Docker 映像會裝 LibreOffice；本機要自己安裝。

安全：學生的檔案可能藏巨集。轉檔用 headless 模式、獨立的設定資料夾，不執行巨集（LibreOffice 預設的巨集安全性），
並設定逾時，卡住就結束。
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

# 舊格式 → 轉成的新格式
TARGETS = {".doc": "docx", ".xls": "xlsx", ".ppt": "pptx"}
TIMEOUT_SECONDS = 90

_WINDOWS_PATHS = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
)


class ConversionError(Exception):
    """轉檔失敗；訊息給助教看。"""


def find_soffice() -> str | None:
    """依序找：環境變數 LIBREOFFICE_PATH、PATH 上的 soffice／libreoffice、Windows 預設安裝位置。"""
    configured = os.environ.get("LIBREOFFICE_PATH", "").strip()
    if configured:
        return configured if Path(configured).is_file() else None
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    return next((path for path in _WINDOWS_PATHS if Path(path).is_file()), None)


def needs_conversion(path: Path) -> bool:
    return path.suffix.lower() in TARGETS


def converted_path(path: Path) -> Path:
    """轉檔後的檔案放在原檔旁邊，例如「作業.doc」→「作業（轉檔）.docx」。"""
    return path.with_name(f"{path.stem}（轉檔）.{TARGETS[path.suffix.lower()]}")


def convert(path: Path, soffice: str | None = None, timeout: float = TIMEOUT_SECONDS) -> Path:
    """把舊版 Office 檔轉成新版，回傳新檔案的路徑。失敗時丟出 ConversionError。"""
    soffice = soffice or find_soffice()
    if soffice is None:
        raise ConversionError("這台電腦沒有安裝 LibreOffice")
    target = converted_path(path)
    fmt = TARGETS[path.suffix.lower()]
    with tempfile.TemporaryDirectory(prefix="lo-") as work:
        work_dir = Path(work)
        # 用英文檔名轉檔，避免中文路徑在不同系統的編碼問題；每次用獨立的設定資料夾，可以同時轉多個檔
        source = work_dir / f"input{path.suffix.lower()}"
        shutil.copyfile(path, source)
        profile = (work_dir / "profile").as_uri()
        command = [soffice, f"-env:UserInstallation={profile}", "--headless", "--norestore", "--nolockcheck",
                   "--convert-to", fmt, "--outdir", str(work_dir / "out"), str(source)]
        try:
            completed = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as error:
            raise ConversionError(f"轉檔超過 {timeout:g} 秒，已停止") from error
        except OSError as error:
            raise ConversionError(f"無法執行 LibreOffice（{type(error).__name__}）") from error
        output = work_dir / "out" / f"input.{fmt}"
        if completed.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            raise ConversionError("LibreOffice 無法轉換這個檔案（可能損壞、有密碼或不是真的 Office 檔）")
        shutil.move(str(output), target)
    return target
