"""找出彼此高度相似的作業，提供助教決定要不要當面確認（口試）。

只是提示，不是抄襲判定：老師給的範本、題目本身、大家都會寫的固定寫法都會讓作業相似，
所以先排除：作業說明和老師附件（題目、參考答案）裡就有的片段，以及 3 位以上（或全班 10% 以上）學生都有的片段和檔案。
有標準答案、寫法固定的作業（例如 SQL），寫對的人本來就會很像，改了名稱的抄襲也分不出來；這類作業不靠相似度，
需要時直接在單份作業頁產生口試題目。結果一律由助教判斷。
"""

import math
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path

from app.db import Database
from app.services.files import TEXT_KINDS, read_text
from app.services.materials import list_materials

SHINGLE_CHARS = 8          # 以連續 8 個字為一個片段比對
MIN_TEXT_CHARS = 150       # 太短的作業不比對（例如只寫一句話）
MIN_FILE_BYTES = 256       # 太小的檔案相同不算數
# 這麼多學生都有的片段或檔案視為固定寫法或範本：至少 3 人，大班改用全班的 10%
COMMON_MIN_STUDENTS = 3
COMMON_SHARE = 0.1
THRESHOLD = 0.6
# 排除範本和共同寫法後，較短那份至少要剩這麼多片段（約 40 字）才比對文字：剩幾個片段時比例沒有意義，
# 例如大家都用同樣公式的 Excel，碰巧相同的幾個片段就會變成 100%
MIN_UNIQUE_SHINGLES = 30            # 去掉範本後，相同片段的比例超過這個值才列出
MAX_READ_CHARS = 200_000


@dataclass
class SimilarPair:
    a: dict
    b: dict
    score: float = 0.0
    shared_files: list[str] = field(default_factory=list)


def _normalize(text: str) -> str:
    """忽略空白、大小寫和全形半形，改縮排或換行不會影響比對。"""
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in text if not ch.isspace())


def _shingles(text: str) -> set[int]:
    text = _normalize(text)
    if len(text) < MIN_TEXT_CHARS:
        return set()
    return {hash(text[i:i + SHINGLE_CHARS]) for i in range(len(text) - SHINGLE_CHARS + 1)}


def _file_text(path: Path, kind: str) -> str:
    """文字類直接讀；Word、Excel、PowerPoint、有文字層的 PDF 擷取文字；讀不到就當沒有文字。"""
    from app.services.content import _EXTRACTORS, _UNREADABLE_SUFFIXES

    if not path.is_file():
        return ""
    if kind in TEXT_KINDS:
        return read_text(path, MAX_READ_CHARS)[0]
    if kind in _EXTRACTORS and path.suffix.lower() not in _UNREADABLE_SUFFIXES:
        try:
            return _EXTRACTORS[kind](path)[:MAX_READ_CHARS]
        except Exception:  # 壞檔：不比對文字，相同檔案仍會比對
            return ""
    return ""


def _given_shingles(db: Database, uploads_dir: Path, assignment) -> set[int]:
    """作業說明和老師附件裡的片段：學生照著題目或參考答案寫，本來就會一樣。"""
    storage_dir = uploads_dir / assignment["storage_dir"]
    texts = [assignment["instructions"] or ""]
    texts += [_file_text(storage_dir / row["rel_path"], row["kind"]) for row in list_materials(db, assignment["id"])]
    text = _normalize("\n".join(texts))
    return {hash(text[i:i + SHINGLE_CHARS]) for i in range(len(text) - SHINGLE_CHARS + 1)}


def _load(db: Database, uploads_dir: Path, assignment) -> list[dict]:
    with db.connect() as conn:
        submissions = conn.execute(
            "SELECT id, account, name, content_text FROM submissions WHERE assignment_id = ? ORDER BY id",
            (assignment["id"],),
        ).fetchall()
        files = conn.execute(
            """
            SELECT f.submission_id, f.rel_path, f.kind, f.size_bytes, f.sha256 FROM submission_files f
            JOIN submissions s ON s.id = f.submission_id WHERE s.assignment_id = ?
            """,
            (assignment["id"],),
        ).fetchall()
    storage_dir = uploads_dir / assignment["storage_dir"]
    by_submission: dict[int, list] = {}
    for row in files:
        by_submission.setdefault(row["submission_id"], []).append(row)
    result = []
    for row in submissions:
        texts = [row["content_text"] or ""]
        own_files = by_submission.get(row["id"], [])
        for file in own_files:
            texts.append(_file_text(storage_dir / file["rel_path"], file["kind"]))
        result.append({
            "id": row["id"], "account": row["account"], "name": row["name"],
            "shingles": _shingles("\n".join(texts)),
            "files": {f["sha256"]: Path(f["rel_path"]).name for f in own_files if f["size_bytes"] >= MIN_FILE_BYTES},
        })
    return result


def find_similar(db: Database, uploads_dir: Path, assignment, threshold: float = THRESHOLD) -> list[SimilarPair]:
    """回傳相似的作業配對，最相似的排前面。"""
    items = [item for item in _load(db, uploads_dir, assignment) if item["shingles"] or item["files"]]
    if len(items) < 2:
        return []
    common = max(COMMON_MIN_STUDENTS, math.ceil(len(items) * COMMON_SHARE))
    shingle_counts = Counter(s for item in items for s in item["shingles"])
    file_counts = Counter(digest for item in items for digest in item["files"])
    excluded = {s for s, count in shingle_counts.items() if count >= common} | _given_shingles(db, uploads_dir, assignment)
    for item in items:
        item["shingles"] -= excluded

    pairs = []
    for a, b in combinations(items, 2):
        shared_files = sorted(
            a["files"][digest] for digest in a["files"].keys() & b["files"].keys() if file_counts[digest] < common
        )
        small = min(len(a["shingles"]), len(b["shingles"]))
        # 用較短那份當分母：短的作業整份抄進長的作業裡也找得到
        score = len(a["shingles"] & b["shingles"]) / small if small >= MIN_UNIQUE_SHINGLES else 0.0
        if score >= threshold or shared_files:
            public = {key: a[key] for key in ("id", "account", "name")}, {key: b[key] for key in ("id", "account", "name")}
            pairs.append(SimilarPair(public[0], public[1], round(score, 3), shared_files))
    return sorted(pairs, key=lambda pair: (-pair.score, -len(pair.shared_files), pair.a["id"], pair.b["id"]))
