"""口試確認題目的存取。出題本身在 GradingService.oral_questions。"""

import json

from app.db import Database, now_text


def save_questions(db: Database, submission_id: int, user_id: int, label: str, model: str, questions: list[dict]) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO oral_questions (submission_id, questions_json, provider, model, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (submission_id) DO UPDATE SET questions_json = excluded.questions_json,
                provider = excluded.provider, model = excluded.model,
                created_by = excluded.created_by, created_at = excluded.created_at
            """,
            (submission_id, json.dumps(questions, ensure_ascii=False), label, model,
             user_id, now_text()),
        )


def get_questions(db: Database, submission_id: int) -> dict | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM oral_questions WHERE submission_id = ?", (submission_id,)).fetchone()
    if row is None:
        return None
    return dict(row, questions=json.loads(row["questions_json"]))
