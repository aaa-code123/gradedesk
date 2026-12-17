import subprocess

import pytest

from app.services import legacy_office
from app.services.legacy_office import ConversionError, convert, converted_path, find_soffice


def test_targets_and_paths(tmp_path):
    assert converted_path(tmp_path / "作業.DOC").name == "作業（轉檔）.docx"
    assert converted_path(tmp_path / "表.xls").name == "表（轉檔）.xlsx"
    assert converted_path(tmp_path / "簡報.ppt").name == "簡報（轉檔）.pptx"
    assert find_soffice() is None  # conftest 設成不存在的路徑


def _fake_run(returncode=0, write=True):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        outdir = command[command.index("--outdir") + 1]
        fmt = command[command.index("--convert-to") + 1]
        if write:
            from pathlib import Path
            Path(outdir).mkdir(parents=True, exist_ok=True)
            (Path(outdir) / f"input.{fmt}").write_bytes(b"new")
        return subprocess.CompletedProcess(command, returncode)
    return run, calls


def test_convert_success(tmp_path, monkeypatch):
    run, calls = _fake_run()
    monkeypatch.setattr(legacy_office.subprocess, "run", run)
    source = tmp_path / "作業.doc"
    source.write_bytes(b"old")
    target = convert(source, "soffice")
    assert target == tmp_path / "作業（轉檔）.docx" and target.read_bytes() == b"new"
    command, kwargs = calls[0]
    assert "--headless" in command and command[command.index("--convert-to") + 1] == "docx"
    assert any(arg.startswith("-env:UserInstallation=file:") for arg in command)  # 獨立的設定資料夾
    assert command[-1].endswith("input.doc")  # 用英文檔名轉檔
    assert kwargs["timeout"] == legacy_office.TIMEOUT_SECONDS


@pytest.mark.parametrize("returncode, write", [(1, True), (0, False)])
def test_convert_failure(tmp_path, monkeypatch, returncode, write):
    monkeypatch.setattr(legacy_office.subprocess, "run", _fake_run(returncode, write)[0])
    source = tmp_path / "表.xls"
    source.write_bytes(b"old")
    with pytest.raises(ConversionError, match="無法轉換"):
        convert(source, "soffice")
    assert not converted_path(source).exists()


def test_convert_timeout_and_missing(tmp_path, monkeypatch):
    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    monkeypatch.setattr(legacy_office.subprocess, "run", slow)
    source = tmp_path / "簡報.ppt"
    source.write_bytes(b"old")
    with pytest.raises(ConversionError, match="超過"):
        convert(source, "soffice", timeout=5)
    with pytest.raises(ConversionError, match="沒有安裝"):
        convert(source)
