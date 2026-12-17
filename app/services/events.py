"""處理紀錄：每份作業的每個步驟都寫進 events 資料表，出錯時看得出原因。"""

import sqlite3

from app.db import now_text


class EventLog:
    def __init__(self, conn: sqlite3.Connection, assignment_id: int, step: str):
        self.conn = conn
        self.assignment_id = assignment_id
        self.step = step

    def add(self, level: str, message: str, submission_id: int | None = None) -> None:
        self.conn.execute(
            "INSERT INTO events (assignment_id, submission_id, level, step, message, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (self.assignment_id, submission_id, level, self.step, message, now_text()),
        )

    def info(self, message: str, submission_id: int | None = None) -> None:
        self.add("info", message, submission_id)

    def warning(self, message: str, submission_id: int | None = None) -> None:
        self.add("warning", message, submission_id)

    def error(self, message: str, submission_id: int | None = None) -> None:
        self.add("error", message, submission_id)
