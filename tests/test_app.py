import sqlite3
import time

from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.services import queries
from app.services.grading.providers import FakeProvider
from tests.conftest import signup


def test_old_database_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE assignments (id INTEGER PRIMARY KEY, title TEXT NOT NULL, course_name TEXT, term TEXT,"
            " teacher TEXT, opened_at TEXT, due_at TEXT, exported_at TEXT, rubric_text TEXT,"
            " source_name TEXT NOT NULL, storage_dir TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
    Database(path).init()
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(assignments)")}
    assert "instructions" in columns


def test_background_worker_grades_after_startup(tmp_path):
    app = create_app(tmp_path / "data", providers=[FakeProvider()], start_worker=True)
    app.state.grading.min_interval = 0
    with TestClient(app) as client:
        signup(client, "assistant")
        location = client.post("/samples", follow_redirects=False).headers["location"]
        assignment_id = int(location.rsplit("/", 1)[1])
        client.post(f"{location}/rubric", data={"instructions": "", "rubric_text": "完成度｜100"})
        client.post(f"{location}/grade")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if queries.grade_counts(app.state.db, assignment_id).get("done") == 5:
                break
            time.sleep(0.05)
        assert queries.grade_counts(app.state.db, assignment_id) == {"done": 5, "skipped": 2}


def test_static_assets_are_versioned(client):
    """CSS、JS 網址帶修改時間，更新後瀏覽器不會用到快取的舊檔。"""
    import re
    page = client.get("/login").text
    assert re.search(r'/static/css/style\.css\?v=\d+', page) and re.search(r'/static/js/ui\.js\?v=\d+', page)
    version = re.search(r'/static/js/ui\.js\?v=(\d+)', page).group(1)
    assert client.get(f"/static/js/ui.js?v={version}").status_code == 200
