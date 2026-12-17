"""測試只用虛構的範例資料（app/services/sample.py），不使用任何真實學生作業。"""

import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.grading.providers import FakeProvider
from app.services.sample import build_sample_download


def zip_folder(source: Path, zip_path: Path, base: Path | None = None) -> Path:
    """把 source 打包成 zip；壓縮檔內的路徑相對於 base（預設是 source 的上一層，所以會保留外層資料夾）。"""
    base = base or source.parent
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(base).as_posix())
    return zip_path


@pytest.fixture
def data_dir(tmp_path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def app(data_dir):
    # 測試不啟動背景工作、不呼叫真的 AI；需要評分時直接呼叫 app.state.grading.process_next()
    return create_app(data_dir, providers=[FakeProvider()], start_worker=False)


PASSWORD = "correct-horse-1"


def signup(client: TestClient, username: str, password: str = PASSWORD):
    """用註冊頁建立帳號（註冊後會自動登入）。"""
    return client.post(
        "/signup",
        data={"username": username, "password": password, "password_again": password},
        follow_redirects=False,
    )


@pytest.fixture
def anon(app):
    """還沒登入的瀏覽器。"""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def client(app):
    """已登入的助教（帳號 assistant）。"""
    with TestClient(app) as test_client:
        assert signup(test_client, "assistant").status_code == 303
        yield test_client


@pytest.fixture
def user_id(client, db) -> int:
    with db.connect() as conn:
        return conn.execute("SELECT id FROM users WHERE username = 'assistant'").fetchone()["id"]


@pytest.fixture
def db(app):
    return app.state.db


@pytest.fixture
def uploads_dir(app) -> Path:
    return app.state.uploads_dir


@pytest.fixture
def sample_root(tmp_path) -> Path:
    return build_sample_download(tmp_path / "download")


@pytest.fixture
def sample_zip(tmp_path, sample_root) -> Path:
    return zip_folder(sample_root, tmp_path / "sample.zip")


@pytest.fixture(autouse=True)
def no_libreoffice(monkeypatch):
    """測試結果不能因為電腦有沒有裝 LibreOffice 而不同；要測轉檔的測試自己換掉 find_soffice。"""
    monkeypatch.setenv("LIBREOFFICE_PATH", "/nonexistent/soffice")
