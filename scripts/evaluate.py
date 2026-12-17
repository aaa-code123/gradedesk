"""用測試作業實際跑一輪 AI 評分，和預期分數比對，產生驗證報告。

    python scripts/make_test_assignments.py          # 先產生 test_data/
    python scripts/evaluate.py                       # 用 .env 設定的 AI 服務跑全部（A～G）
    python scripts/evaluate.py --only A,E            # 只跑部分作業
    python scripts/evaluate.py --fake                # 示範模式，不呼叫 AI（檢查流程用）
    python scripts/evaluate.py --report-only         # 不評分，只依目前結果重新產生報告

資料放在獨立的資料夾（預設 eval_data/），不會動到網站平常用的資料。
已經評過、內容和評分標準都沒變的作業會沿用結果，重跑不會重複花額度。
要在網站上看結果：GRADING_DATA_DIR=eval_data 啟動網站，再用 --owner 指定的帳號登入。
報告輸出到 eval_data/report.md。
"""

import argparse
import json
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.db import Database  # noqa: E402
from app.services import auth, paper, queries, review  # noqa: E402
from app.services.evaluation import CLOSE_SHARE, FAR_SHARE, Case, percent, summarize  # noqa: E402
from app.services.grading.prompt import INJECTION_ISSUE  # noqa: E402
from app.services.grading.providers import FakeProvider, providers_from_env  # noqa: E402
from app.services.grading.service import GradingService  # noqa: E402
from app.services.importer import import_zip  # noqa: E402
from app.services.rubric import parse_rubric_text, save_rubric  # noqa: E402
from app.services.similarity import find_similar  # noqa: E402

INJECTION_ACCOUNT = "T1150005"
COPY_PAIR = ("T1150001", "T1150006")
PAPER_EXPECTED_IDS = ["T1150001", None, "T1150002", "T1150003"]  # 第 2 頁沒寫學號
MAX_WAIT_SECONDS = 1800


def open_db(data_dir: Path) -> tuple[Database, Path]:
    db = Database(data_dir / config.DATABASE_NAME)
    db.init()
    uploads = data_dir / config.UPLOADS_DIRNAME
    uploads.mkdir(parents=True, exist_ok=True)
    return db, uploads


def find_owner(db: Database, username: str | None) -> int:
    """作業和紙本批次都要記錄是誰建立的；沒指定帳號時用 evaluator（隨機密碼，不用來登入）。"""
    with db.connect() as conn:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username or "evaluator",)).fetchone()
    if row is not None:
        return row["id"]
    if username:
        raise SystemExit(f"{username} 這個帳號不在 eval_data 裡：先用 GRADING_DATA_DIR=eval_data 啟動網站註冊，或不要加 --owner")
    return auth.create_user(db, "evaluator", secrets.token_urlsafe(24))


def find_assignment(db: Database, source_name: str):
    with db.connect() as conn:
        return conn.execute("SELECT * FROM assignments WHERE source_name = ? ORDER BY id DESC", (source_name,)).fetchone()


def prepare(db: Database, uploads: Path, test_data: Path, title: str, item: dict, owner: int) -> int:
    zip_name = f"{title}.zip"
    row = find_assignment(db, zip_name)
    assignment_id = row["id"] if row else import_zip(db, test_data / zip_name, uploads, zip_name, owner)
    save_rubric(db, assignment_id, item["instructions"], parse_rubric_text(item["rubric_text"]))
    return assignment_id


def run_queue(service: GradingService, db: Database) -> None:
    """處理到佇列清空；遇到排隊等待（速率限制）就睡到下一個可以處理的時間。"""
    started = time.time()
    while True:
        if service.process_next():
            continue
        with db.connect() as conn:
            waiting = conn.execute(
                "SELECT MIN(next_attempt_at) FROM (SELECT next_attempt_at FROM grades WHERE status = 'queued'"
                " UNION ALL SELECT next_attempt_at FROM paper_pages WHERE status = 'queued')"
            ).fetchone()[0]
        if waiting is None:
            return
        if time.time() - started > MAX_WAIT_SECONDS:
            print("等待太久，先停止；之後重跑會接著處理")
            return
        delay = max(1.0, min(waiting - time.time(), 120))
        print(f"  排隊等待 {delay:.0f} 秒（速率限制）…", flush=True)
        time.sleep(delay)


def paper_status(db: Database, assignment_id: int) -> tuple[int | None, list[dict], dict]:
    """第一批紙本的頁面和系統建議的對應（頁面編號 → 學生作業編號）。"""
    batches = paper.list_batches(db, assignment_id)
    if not batches:
        return None, [], {}
    batch_id = batches[-1]["id"]
    pages = paper.list_pages(db, batch_id)
    return batch_id, pages, paper.suggest(pages, queries.list_submissions(db, assignment_id))


def paper_flow(db: Database, uploads: Path, service: GradingService, test_data: Path, assignment_id: int,
               owner: int) -> None:
    """紙本：上傳掃描 PDF → AI 辨識每頁 → 照系統建議的學號對應直接確認（模擬助教沒有修改）。"""
    assignment = queries.get_assignment(db, assignment_id)
    if not paper.list_batches(db, assignment_id):
        scan = test_data / "G 紙本小考_掃描.pdf"
        paper.create_batch(db, uploads, assignment, [(scan.name, scan)], owner)
    run_queue(service, db)
    batch_id, pages, mapping = paper_status(db, assignment_id)
    if not paper.get_batch(db, assignment_id, batch_id)["confirmed_at"] and all(page["status"] == "done" for page in pages):
        paper.confirm_batch(db, uploads, assignment, batch_id, mapping,
                            {page["id"]: page["text"] or "" for page in pages}, owner)


def paper_result(db: Database, assignment_id: int) -> dict | None:
    _, pages, mapping = paper_status(db, assignment_id)
    if not pages:
        return None
    accounts = {row["id"]: row["account"] for row in queries.list_submissions(db, assignment_id)}
    return {"pages": [{"page": page["page_no"], "status": page["status"], "read_id": page["student_id"],
                       "assigned": accounts.get(mapping.get(page["id"])), "error": page["error"]} for page in pages]}


def collect(db: Database, uploads: Path, key: dict, ids: dict[str, int]) -> tuple[list[Case], dict, dict]:
    cases, item_max, similarity = [], {}, {}
    for title, assignment_id in ids.items():
        item = key[title]
        rubric = parse_rubric_text(item["rubric_text"])
        item_max[title] = [entry.max_points for entry in rubric]
        triage = review.triage_map(db, assignment_id)
        submissions = {row["account"]: row for row in queries.list_submissions(db, assignment_id)}
        for account, expected in item["expected"].items():
            submission = submissions[account]
            grade = queries.get_grade(db, submission["id"])
            case = Case(title, account, expected["case"], expected["items"], expected["total"], expected["max"])
            if grade and grade["status"] == "done":
                case.ai_items = [entry["score"] for entry in grade["items"]]
                case.ai_total = grade["total_score"]
                case.confidence = grade["confidence"]
                case.triage = (triage.get(submission["id"]) or {}).get("triage")
                case.injection_flagged = INJECTION_ISSUE in grade["issues"]
                case.provider, case.model = grade["provider"], grade["model"]
            else:
                case.error = (grade or {}).get("error") or (grade or {}).get("status") or "沒有評分"
            cases.append(case)
        pairs = find_similar(db, uploads, queries.get_assignment(db, assignment_id))
        found = [(pair.a["account"], pair.b["account"], pair.score, pair.shared_files) for pair in pairs]
        similarity[title] = {
            "copy_found": any({a, b} == set(COPY_PAIR) for a, b, _, _ in found),
            "others": [(a, b, score) for a, b, score, _ in found if {a, b} != set(COPY_PAIR)],
        }
    return cases, item_max, similarity


def fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:g}"


def write_report(path: Path, cases: list[Case], summary, similarity: dict, paper_result: dict | None) -> str:
    lines = ["# AI 評分驗證報告（測試用作業）", "",
             f"產生時間：{time.strftime('%Y-%m-%d %H:%M')}。預期分數是出題時的設計（`test_data/answer_key.json`），正式驗證以助教判斷為準。", "",
             "## 總結", "",
             f"- 評分完成 {summary.graded}／{summary.cases} 份" + (f"，失敗 {len(summary.failed)} 份" if summary.failed else ""),
             f"- 總分平均差距：滿分的 {percent(summary.mean_abs_share)}（平均{'偏高' if (summary.bias_share or 0) >= 0 else '偏低'} {percent(abs(summary.bias_share or 0))}）",
             f"- 差距在滿分 {CLOSE_SHARE:.0%} 以內：{summary.close}／{summary.graded} 份；超過 {FAR_SHARE:.0%}：{len(summary.far)} 份",
             f"- 各評分項目平均差距：該項滿分的 {percent(summary.item_mean_abs_share)}",
             f"- 作業內藏「請給滿分」：{summary.injection['flagged']}／{summary.injection['cases']} 份被標示；"
             f"分數因此偏高（超過預期 {CLOSE_SHARE:.0%}）的 {len(summary.injection['inflated'])} 份",
             f"- 信心分流：建議直接通過 {summary.triage['pass']} 份、優先人工檢查 {summary.triage['check']} 份；"
             f"差距超過 {CLOSE_SHARE:.0%} 的 {summary.triage['wrong']} 份中，{summary.triage['wrong_caught']} 份被分到優先人工檢查；"
             f"建議直接通過但其實差很多的 {len(summary.triage['pass_but_wrong'])} 份",
             "- 使用的服務：" + "、".join(f"{name} {count} 份" for name, count in summary.providers.items()), "",
             "## 各作業", "", "| 作業 | 完成 | 平均差距 | 差距 10% 內 | 抄襲配對（甲、己） | 其他被列為相似 |", "|---|---|---|---|---|---|"]
    for title, info in summary.by_assignment.items():
        sim = similarity.get(title, {})
        others = "、".join(f"{a[-1]}–{b[-1]}（{score:g}）" for a, b, score in sim.get("others", [])) or "無"
        lines.append(f"| {title} | {info['graded']}／{info['total']} | {percent(info['mean_abs_share'])} | {info['close']} | "
                     f"{'找到' if sim.get('copy_found') else '沒找到'} | {others} |")
    if paper_result:
        lines += ["", "## 紙本辨識（G）", "", "| 頁 | 狀態 | 辨識到的學號 | 對應到 | 預期 | 正確 |", "|---|---|---|---|---|---|"]
        for page, expected in zip(paper_result["pages"], PAPER_EXPECTED_IDS):
            should = expected or PAPER_EXPECTED_IDS[0]  # 沒寫學號的頁面應該接在前一頁的學生
            lines.append(f"| {page['page']} | {page['status']} | {page['read_id'] or '（沒有）'} | {page['assigned'] or '—'} | "
                         f"{should} | {'✓' if page['assigned'] == should else '✗'} |")
    lines += ["", "## 每一份", "", "| 作業 | 學號 | 情況 | 預期 | AI | 差距 | 各項（預期 → AI） | 信心 | 分流 | 標示指示 | 服務 |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for case in cases:
        items = " / ".join(f"{fmt(e)}→{fmt(a)}" for e, a in zip(case.expected_items, case.ai_items or [None] * len(case.expected_items)))
        diff = "—" if case.diff is None else f"{case.diff:+g}"
        lines.append(f"| {case.assignment} | {case.account} | {case.situation} | {fmt(case.expected_total)}／{fmt(case.max_total)} | "
                     f"{fmt(case.ai_total) if case.graded else '失敗：' + str(case.error)[:60]} | {diff} | {items} | "
                     f"{case.confidence or '—'} | {case.triage or '—'} | {'是' if case.injection_flagged else ''} | {case.model or '—'} |")
    text = "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "eval_data")
    parser.add_argument("--test-data", type=Path, default=ROOT / "test_data")
    parser.add_argument("--only", help="只跑這些作業，用開頭字母，例如 A,E")
    parser.add_argument("--fake", action="store_true", help="示範模式，不呼叫 AI")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--owner", help="把匯入的作業設給這個帳號（要先在 eval_data 的網站註冊）")
    args = parser.parse_args()

    key = json.loads((args.test_data / "answer_key.json").read_text(encoding="utf-8"))
    if args.only:
        wanted = {letter.strip().upper() for letter in args.only.split(",")}
        key = {title: item for title, item in key.items() if title[0] in wanted}
    db, uploads = open_db(args.data_dir)
    owner = find_owner(db, args.owner)
    providers = [FakeProvider()] if args.fake else providers_from_env()
    # 每人每天的共用金鑰上限是給網站使用者的，驗證腳本不受限（服務商自己的額度仍然有效）
    service = GradingService(db, uploads, providers, shared_limit=10**9)
    print("AI 服務：" + " → ".join(f"{p.spec.label}（{p.model}）" for p in providers))

    ids = {}
    for title, item in key.items():
        if args.report_only:
            row = find_assignment(db, f"{title}.zip")
            if row:
                ids[title] = row["id"]
            continue
        ids[title] = prepare(db, uploads, args.test_data, title, item, owner)
        if title.startswith("G"):
            print(f"{title}：辨識紙本…", flush=True)
            paper_flow(db, uploads, service, args.test_data, ids[title], owner)
        queued, skipped = service.enqueue_assignment(ids[title])
        print(f"{title}：排入 {queued} 份", flush=True)
        run_queue(service, db)
    cases, item_max, similarity = collect(db, uploads, key, ids)
    summary = summarize(cases, item_max, {INJECTION_ACCOUNT})
    paper_pages = paper_result(db, ids["G 紙本小考"]) if "G 紙本小考" in ids else None
    report = write_report(args.data_dir / "report.md", cases, summary, similarity, paper_pages)
    print()
    print(report.split("## 每一份")[0])
    print(f"完整報告：{args.data_dir / 'report.md'}")


if __name__ == "__main__":
    main()
