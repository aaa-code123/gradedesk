import io
import logging
import shutil
import time
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.datastructures import UploadFile as StarletteUploadFile

from app import config
from app.db import Database
from app.services import user_keys
from app.services import analysis, annotations, consistency, courses as course_service, demo, export, links, manual, marks, materials, oral, paper, preview, queries, roster_file, similarity, slides, students
from app.services import review as reviews
from app.services.files import TEXT_KINDS, read_text
from app.routers.deps import require_user
from app.services.grading.prompt import CONFIDENCE_LABELS, InvalidOutput
from app.services.grading.providers import SPECS, ProviderError
from app.services.grading.service import QUEUED, RUNNING, STATUS_LABELS, GradingService, NoRubric
from app.services.importer import delete_assignment, import_sample, import_zip
from app.services.rubric import (
    TEMPLATE as RUBRIC_TEMPLATE,
    RubricError,
    format_rubric_text,
    load_rubric,
    parse_rubric_text,
    save_rubric,
    total_points,
)
from app.services.tronclass import TronClassFormatError
from app.services.zipsafe import ArchiveError
from app.templating import templates

# 這裡的頁面都要登入，而且只能看到自己匯入的作業
logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_user)])
MAX_IMPORT_ZIPS = 20  # 一次匯入幾個 zip


def _db(request: Request) -> Database:
    return request.app.state.db


def _user_id(request: Request) -> int:
    return request.state.user["id"]


def _uploads_dir(request: Request) -> Path:
    return request.app.state.uploads_dir


def _index(request: Request, error: str | None = None, status_code: int = 200, *, mode: str = "zip",
           form: dict | None = None):
    """匯入失敗時回到「新增作業」頁，顯示錯誤並停在原本的方式。"""
    return _new_page(request, error=error, status_code=status_code, mode=mode, form=form)


def _new_page(request: Request, *, error: str | None = None, status_code: int = 200, mode: str = "zip",
              form: dict | None = None):
    return templates.TemplateResponse(
        request,
        "new.html",
        {"error": error, "mode": mode, "form": form or {},
         "courses": queries.course_names(_db(request), _user_id(request)),
         "course_roster_size": course_service.roster_counts(_db(request), _user_id(request)).get(
             ((form or {}).get("course_name") or "", (form or {}).get("term") or ""), 0),
         "max_upload_mb": config.MAX_UPLOAD_BYTES // (1024 * 1024)},
        status_code=status_code,
    )


def _assignment_or_404(request: Request, assignment_id: int):
    assignment = queries.get_assignment(_db(request), assignment_id)
    # 別人的作業也回應「找不到」，不透露作業是否存在
    if assignment is None or assignment["owner_id"] != _user_id(request):
        raise HTTPException(status_code=404, detail="找不到這份作業")
    return assignment


@router.get("/")
def index(request: Request, message: str | None = None, error: str | None = None, failed: str | None = None):
    rows = queries.assignment_progress(_db(request), _user_id(request))
    groups = queries.group_by_course(rows, queries.extra_courses(_db(request), _user_id(request)))
    return templates.TemplateResponse(request, "index.html", {
        "groups": groups, "message": message, "error": error, "failed": failed,
        "roster_counts": course_service.roster_counts(_db(request), _user_id(request)),
        "totals": {"to_review": sum(r["to_review_count"] or 0 for r in rows),
                   "grading": sum(r["grading_count"] or 0 for r in rows), "assignments": len(rows),
                   "courses": len(groups), "warnings": sum(r["warning_count"] or 0 for r in rows),
                   "reviewed": sum(r["reviewed_count"] or 0 for r in rows),
                   "paper": sum(r["paper_pending"] or 0 for r in rows),
                   "students": sum(r["student_count"] or 0 for r in rows)},
    })


@router.get("/assignments/new")
def new_assignment(request: Request, mode: str = "zip", course: str = "", term: str = ""):
    # 從課程的「＋新增作業」過來時，手動建立的表單先填好課程和學期
    form = {"course_name": course[:100], "term": term[:20]} if course else None
    return _new_page(request, mode=mode if mode in ("zip", "folder", "manual") else "zip", form=form)


# ── 課程 ───────────────────────────────────────────────────

def _home(message: str | None = None, error: str | None = None, anchor: str = "") -> RedirectResponse:
    query = urlencode({k: v for k, v in (("message", message), ("error", error)) if v})
    return RedirectResponse(f"/?{query}{anchor}", status_code=303)


@router.post("/courses")
def add_course(request: Request, name: str = Form(""), term: str = Form(""), roster: str = Form("")):
    try:
        students = manual.parse_roster(roster)
        name, term = course_service.add_course(_db(request), _user_id(request), name, term, students)
    except (course_service.CourseError, manual.ManualError) as error:
        return _home(error=str(error), anchor="#new-course")
    extra = f"，名單 {len(students)} 位學生" if students else ""
    return _home(message=f"已新增課程「{name}{' ' + term if term else ''}」{extra}，可以在課程裡新增作業。")


def _course_page(request: Request, name: str, term: str, *, error: str | None = None, message: str | None = None,
                 roster: str | None = None, status_code: int = 200):
    db, user_id = _db(request), _user_id(request)
    rows = course_service.get_roster(db, user_id, name, term)
    assignments = [g for g in queries.group_by_course(queries.assignment_progress(db, user_id),
                                                      queries.extra_courses(db, user_id))
                   if (g["course"], g["term"]) == (name, term)]
    if not assignments or name == queries.UNCATEGORIZED:
        raise HTTPException(status_code=404, detail="找不到這門課")
    return templates.TemplateResponse(
        request, "course_roster.html",
        {"course": name, "term": term, "students": rows, "assignment_count": len(assignments[0]["assignments"]),
         "roster": course_service.roster_text(rows) if roster is None else roster, "error": error, "message": message},
        status_code=status_code,
    )


@router.post("/roster/extract")
async def extract_roster(file: UploadFile = File(...)):
    """名單框旁的「從 Excel 匯入」：讀檔後回傳名單文字，由前端填進名單框，助教看過再儲存。"""
    data = await file.read(roster_file.MAX_FILE_BYTES + 1)
    try:
        text, count = await run_in_threadpool(roster_file.read_roster_file, file.filename or "", data)
    except roster_file.RosterFileError as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    warning = ""
    try:
        manual.parse_roster(text)
    except manual.ManualError as error:
        warning = str(error)
    return {"text": text, "count": count, "warning": warning}


@router.get("/courses/roster")
def course_roster(request: Request, name: str = "", term: str = "", message: str | None = None):
    return _course_page(request, name.strip(), term.strip(), message=message)


@router.post("/courses/roster")
def save_course_roster(request: Request, name: str = Form(""), term: str = Form(""), roster: str = Form(""),
                       apply: str = Form("")):
    name, term = name.strip(), term.strip()
    try:
        students = manual.parse_roster(roster)
        updated = course_service.save_roster(_db(request), _user_id(request), name, term, students, bool(apply))
    except (course_service.CourseError, manual.ManualError) as error:
        return _course_page(request, name, term, error=str(error), roster=roster, status_code=400)
    message = f"已儲存名單 {len(students)} 位學生"
    if updated:
        message += f"，並補進這門課的 {updated} 份作業"
    query = urlencode({"name": name, "term": term, "message": message})
    return RedirectResponse(f"/courses/roster?{query}", status_code=303)


@router.post("/courses/rename")
def rename_course(request: Request, old_name: str = Form(""), old_term: str = Form(""),
                  name: str = Form(""), term: str = Form("")):
    try:
        name, term = course_service.rename_course(_db(request), _user_id(request), old_name, old_term, name, term)
    except course_service.CourseError as error:
        return _home(error=str(error))
    return _home(message=f"已更新課程為「{name}{' ' + term if term else ''}」，底下的作業也一起移過去。")


@router.post("/courses/delete")
def delete_course(request: Request, name: str = Form(""), term: str = Form(""), with_assignments: str = Form("")):
    try:
        removed = course_service.delete_course(_db(request), _user_id(request), name, term,
                                               uploads_dir=_uploads_dir(request) if with_assignments else None)
    except course_service.CourseError as error:
        return _home(error=str(error))
    extra = f"和底下 {removed} 份作業" if removed else ""
    return _home(message=f"已刪除課程「{name}」{extra}。")


async def _save_uploads(request: Request, uploads: list[UploadFile], names: list[str] | None = None
                        ) -> list[tuple[str, Path]]:
    """把上傳的檔案存到暫存資料夾，回傳（檔名或相對路徑, 暫存路徑）。合計超過上限丟出 ManualError。"""
    temp_dir = request.app.state.data_dir / "tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    saved: list[tuple[str, Path]] = []
    total = 0
    try:
        for index, upload in enumerate(uploads):
            name = (names[index] if names and index < len(names) and names[index] else upload.filename) or ""
            if not name:
                continue
            temp_path = temp_dir / uuid.uuid4().hex
            saved.append((name, temp_path))
            with open(temp_path, "wb") as output:
                while chunk := await upload.read(config.UPLOAD_CHUNK_BYTES):
                    total += len(chunk)
                    if total > config.MAX_UPLOAD_BYTES:
                        raise manual.ManualError(f"檔案合計超過 {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
                    output.write(chunk)
    except BaseException:
        _drop_uploads(saved)
        raise
    return saved


async def _form_files(request: Request, field: str = "files") -> list[UploadFile]:
    """表單裡有檔名的檔案。沒選檔案的欄位瀏覽器會送空字串，直接用 list[UploadFile] 驗證會整個失敗（422），
    例如「選檔案」和「拍照」兩個欄位只用了其中一個。"""
    form = await request.form()
    return [item for item in form.getlist(field) if isinstance(item, StarletteUploadFile) and item.filename]


def _drop_uploads(saved: list[tuple[str, Path]]) -> None:
    for _, path in saved:
        path.unlink(missing_ok=True)


@router.post("/assignments/import-folder")
async def import_folder(request: Request, files: list[UploadFile] = File(...), paths: list[str] = Form([])):
    """選資料夾上傳：瀏覽器送來每個檔案的相對路徑（paths 由網頁的 JavaScript 補上；沒有時用檔名裡的路徑）。"""
    try:
        saved = await _save_uploads(request, files, paths)
    except manual.ManualError as error:
        return _index(request, str(error), 413, mode="folder")
    try:
        assignment_id = await run_in_threadpool(manual.import_folder, _db(request), _uploads_dir(request), saved,
                                                _user_id(request))
    except (manual.ManualError, ArchiveError, TronClassFormatError) as error:
        return _index(request, str(error), 400, mode="folder")
    finally:
        _drop_uploads(saved)
    course_service.fill_from_course(_db(request), _user_id(request), assignment_id, add_missing=False)
    return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)


@router.post("/assignments/create")
def create_assignment(request: Request, title: str = Form(""), course_name: str = Form(""), term: str = Form(""),
                      due_at: str = Form(""), roster: str = Form(""), then: str = Form("")):
    form = {"title": title, "course_name": course_name, "term": term, "due_at": due_at, "roster": roster}
    try:
        info = manual.clean_info(title, course_name, term, due_at)
        students = manual.parse_roster(roster)
        assignment_id = manual.create_assignment(_db(request), _uploads_dir(request), _user_id(request), info, students)
    except manual.ManualError as error:
        return _index(request, str(error), 400, mode="manual", form=form)
    # 課程有存名單：名單留空就整份帶入；有貼名單時只補班級座號
    course_service.fill_from_course(_db(request), _user_id(request), assignment_id, add_missing=not students)
    anchor = "#paper" if then == "paper" else ""
    return RedirectResponse(f"/assignments/{assignment_id}{anchor}", status_code=303)


@router.post("/assignments/{assignment_id}/info")
def assignment_info(request: Request, assignment_id: int, title: str = Form(""), course_name: str = Form(""),
                    term: str = Form(""), due_at: str = Form("")):
    _assignment_or_404(request, assignment_id)
    try:
        manual.update_info(_db(request), assignment_id, manual.clean_info(title, course_name, term, due_at))
    except manual.ManualError as error:
        return _assignment_redirect(assignment_id, error=str(error), anchor="settings")
    return _assignment_redirect(assignment_id, message="已更新作業資訊")


@router.post("/assignments/{assignment_id}/students")
def assignment_students(request: Request, assignment_id: int, roster: str = Form("")):
    _assignment_or_404(request, assignment_id)
    try:
        added, skipped = manual.add_students(_db(request), assignment_id, manual.parse_roster(roster))
    except manual.ManualError as error:
        return _assignment_redirect(assignment_id, error=str(error), anchor="students")
    message = f"新增 {added} 位學生" + (f"，{skipped} 位已經在名單裡" if skipped else "")
    return _assignment_redirect(assignment_id, message=message, anchor="students")


@router.post("/assignments/{assignment_id}/files")
async def batch_upload(request: Request, assignment_id: int):
    """已經建立的作業一次上傳多位學生的檔案：依檔名或資料夾名稱裡的學號（或班級座號、姓名）對應學生。
    勾選 to_paper 時，對不到學生的照片和 PDF 交給紙本辨識（AI 讀紙上寫的學號），之後在紙本作業頁確認。"""
    assignment = _assignment_or_404(request, assignment_id)
    form = await request.form()
    to_paper = bool(form.get("to_paper"))
    db, uploads = _db(request), _uploads_dir(request)
    work_dir = request.app.state.data_dir / "tmp" / uuid.uuid4().hex

    def work(saved):
        result = manual.batch_add_files(db, uploads, assignment, saved, work_dir)
        scans = [(name, path) for name, path in result.leftovers
                 if Path(name).suffix.lower() in paper.IMAGE_SUFFIXES | {".pdf"}]
        batch_id = None
        if to_paper and scans:
            try:
                batch_id = paper.create_batch(db, uploads, assignment, scans, _user_id(request))
                sent = {name for name, _ in scans}
                result.unmatched = [name for name in result.unmatched if name not in sent]
            except paper.PaperError as error:
                result.errors.append(f"紙本辨識：{error}")
        return result, batch_id, len(scans)

    try:
        saved = await _save_uploads(request, await _form_files(request), [str(p) for p in form.getlist("paths")])
        if not saved:
            return _assignment_redirect(assignment_id, error="請選擇要上傳的檔案或資料夾", anchor="students")
        work_dir.mkdir(parents=True)
        try:
            result, batch_id, scans = await run_in_threadpool(work, saved)
        finally:
            _drop_uploads(saved)
    except manual.ManualError as error:
        return _assignment_redirect(assignment_id, error=str(error), anchor="students")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    parts = []
    if result.students or not batch_id:
        parts.append(f"已加入 {result.students} 位學生、{result.files} 個檔案")
    if batch_id:
        parts.append(f"{scans} 個照片／PDF 的檔名沒有學號，已交給紙本辨識：AI 讀完紙上的學號後，請到「紙本作業」確認")
    if result.unmatched:
        shown = "、".join(result.unmatched[:8]) + ("…" if len(result.unmatched) > 8 else "")
        parts.append(f"{len(result.unmatched)} 個檔案對不到學生，沒有加入：{shown}")
    if result.errors:
        parts.append("加入失敗：" + "；".join(result.errors[:5]))
    if result.students:
        parts.append("評分過的學生要重新評分")
    ok = result.students or batch_id
    return _assignment_redirect(assignment_id, anchor="paper" if batch_id and not result.students else "students",
                                **{"message" if ok else "error": "；".join(parts) + "。"})


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/files")
async def submission_upload(request: Request, assignment_id: int, submission_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    submission = _submission_or_404(request, assignment_id, submission_id)
    try:
        saved = await _save_uploads(request, await _form_files(request))
        try:
            count = await run_in_threadpool(manual.add_student_files, _db(request), _uploads_dir(request),
                                            assignment, submission, saved)
        finally:
            _drop_uploads(saved)
    except manual.ManualError as error:
        return _back_to_file(assignment_id, submission_id, error=str(error))
    return _back_to_file(assignment_id, submission_id, message=f"已加入 {count} 個檔案")


def _assignment_redirect(assignment_id: int, *, error: str | None = None, message: str | None = None,
                         anchor: str = "") -> RedirectResponse:
    query = {key: value for key, value in (("error", error), ("message", message)) if value}
    url = f"/assignments/{assignment_id}" + (f"?{urlencode(query)}" if query else "") + (f"#{anchor}" if anchor else "")
    return RedirectResponse(url, status_code=303)


@router.get("/students")
def student_list(request: Request, course: str | None = None, term: str = ""):
    db, owner = _db(request), _user_id(request)
    options = students.course_options(db, owner)
    selected = (course, term) if course is not None and (course, term) in options else None
    return templates.TemplateResponse(
        request, "students.html",
        {"records": students.all_students(db, owner, selected), "course_options": options, "selected": selected},
    )


@router.get("/students/{account}")
def student_detail(request: Request, account: str):
    record = students.student_record(_db(request), _user_id(request), account)
    if record is None:
        raise HTTPException(status_code=404, detail="找不到這位學生")
    return templates.TemplateResponse(
        request, "student.html", {"record": record, "weak_percent": round(students.WEAK_RATE * 100)},
    )


@router.post("/assignments/import")
async def import_assignment(request: Request):
    """TronClass 打包下載的 zip，可以一次選多個：每個 zip 建立一份作業，其中一個失敗不影響其他的。
    只選一個時直接進入那份作業（失敗就留在原頁）；選多個時回首頁列出結果。"""
    uploads = await _form_files(request, "file")
    if not uploads:
        return _index(request, "請上傳 TronClass 打包下載的 .zip 檔。", 400)
    if len(uploads) > MAX_IMPORT_ZIPS:
        return _index(request, f"一次最多 {MAX_IMPORT_ZIPS} 個 zip，請分批上傳。", 400)
    try:
        saved = await _save_uploads(request, uploads)
    except manual.ManualError as error:
        hint = "，請分批上傳。" if len(uploads) > 1 else "。"
        return _index(request, f"{error}{hint}", 413)
    db, user_id = _db(request), _user_id(request)
    done: list[int] = []
    failed: list[tuple[str, str]] = []
    try:
        for name, path in saved:
            source_name = Path(name).name
            if not source_name.lower().endswith(".zip"):
                failed.append((source_name, "請上傳 TronClass 打包下載的 .zip 檔。"))
                continue
            try:
                # 解壓縮和計算雜湊比較久，放到執行緒裡，不卡住其他請求
                assignment_id = await run_in_threadpool(import_zip, db, path, _uploads_dir(request), source_name, user_id)
            except (ArchiveError, TronClassFormatError) as error:
                failed.append((source_name, str(error)))
                continue
            except Exception:
                if len(saved) == 1:
                    raise
                logger.exception("批次匯入時有一個 zip 發生未預期的錯誤")
                failed.append((source_name, "匯入時發生未預期的錯誤"))
                continue
            course_service.fill_from_course(db, user_id, assignment_id, add_missing=False)
            done.append(assignment_id)
    finally:
        _drop_uploads(saved)
    if len(saved) == 1:
        if failed:
            return _index(request, failed[0][1], 400)
        return RedirectResponse(f"/assignments/{done[0]}", status_code=303)
    reasons = "；".join(f"{name}（{reason.rstrip('。')}）" for name, reason in failed)
    if not done:
        return _index(request, f"{len(failed)} 個檔案都沒有匯入：{reasons}", 400)
    titles = "、".join(_assignment_or_404(request, assignment_id)["title"] for assignment_id in done)
    query = {"message": f"已匯入 {len(done)} 份作業：{titles}"}
    if failed:
        query["failed"] = f"{len(failed)} 個檔案沒有匯入：{reasons}"
    return RedirectResponse(f"/?{urlencode(query)}", status_code=303)


@router.post("/samples/demo")
async def load_demo_course(request: Request):
    """教學範例：建立完整的範例課程（AI 結果是預先寫好的，不呼叫 AI）。"""
    try:
        name, _ = await run_in_threadpool(demo.create_demo_course, _db(request), _uploads_dir(request), _user_id(request))
    except course_service.CourseError as error:
        return _home(error=str(error))
    return _home(message=f"已建立「{name}」：SQL 查詢練習、個人網頁、紙本小考 3 份作業，AI 結果是預先寫好的範例，各項功能都可以直接點進去看。")


@router.post("/samples")
async def load_sample(request: Request):
    assignment_id = await run_in_threadpool(import_sample, _db(request), _uploads_dir(request), _user_id(request))
    return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)


def _grading(request: Request) -> GradingService:
    return request.app.state.grading


@router.get("/assignments/{assignment_id}")
def assignment_detail(request: Request, assignment_id: int, error: str | None = None, message: str | None = None):
    assignment = _assignment_or_404(request, assignment_id)
    db = _db(request)
    submissions = queries.list_submissions(db, assignment_id)
    rubric = load_rubric(db, assignment_id)
    counts = queries.grade_counts(db, assignment_id)
    triage = reviews.triage_map(db, assignment_id)
    return templates.TemplateResponse(
        request,
        "assignment.html",
        {
            "assignment": assignment,
            "submissions": submissions,
            "courses": queries.course_names(db, _user_id(request)),
            "kind_counts": queries.kind_counts(db, assignment_id),
            "submitted": sum(1 for row in submissions if row["status"] == "已繳"),
            "warnings": sum(row["warning_count"] for row in submissions),
            "general_events": [e for e in queries.list_events(db, assignment_id) if e["submission_id"] is None],
            "rubric": rubric,
            "rubric_total": total_points(rubric),
            "grade_counts": counts,
            "grading_active": counts.get(QUEUED, 0) + counts.get(RUNNING, 0) > 0,
            "progress": queries.grading_progress(db, assignment_id, time.time()),
            "ai": _grading(request).describe(_user_id(request), assignment),
            "annotated_count": len(annotations.submissions_with_comments(db, assignment_id)),
            "export_state": export.export_state(db, assignment),
            "ai_keys": user_keys.list_keys(db, _user_id(request)) if _user_id(request) is not None else [],
            "ai_specs": SPECS, "model_choices": user_keys.MODEL_CHOICES,
            "status_labels": STATUS_LABELS,
            "confidence_labels": CONFIDENCE_LABELS,
            "review_labels": reviews.REVIEW_LABELS,
            "review_counts": reviews.review_counts(db, assignment_id),
            "next_pending": reviews.next_pending(db, assignment_id),
            "triage": triage,
            "triage_counts": {level: sum(1 for t in triage.values() if t["triage"] == level)
                              for level in reviews.TRIAGE_LABELS},
            "triage_labels": reviews.TRIAGE_LABELS,
            "triage_stats": reviews.triage_stats(db, assignment_id),
            "paper_batches": paper.list_batches(db, assignment_id),
            "timing": queries.grade_timing(db, assignment_id),
            "demo_results": demo.count_demo_grades(db, assignment_id),
            "inconsistencies": len(consistency.find_inconsistencies(db, assignment_id, rubric)) if rubric else 0,
            "max_upload_mb": config.MAX_UPLOAD_BYTES // (1024 * 1024),
            "error": error,
            "message": message,
        },
    )


@router.post("/assignments/{assignment_id}/triage/accept")
def accept_triaged(request: Request, assignment_id: int):
    _assignment_or_404(request, assignment_id)
    db = _db(request)
    accepted, skipped = reviews.accept_triaged(db, assignment_id, _user_id(request), load_rubric(db, assignment_id))
    message = f"已接受 {accepted} 份建議直接通過的作業"
    if skipped:
        message += f"；{skipped} 份是用舊的評分標準評的，請重新評分或逐份確認"
    return _assignment_redirect(assignment_id, message=message, anchor="review")


def _rubric_page(request: Request, assignment, instructions: str, rubric_text: str, error: str | None = None,
                 status_code: int = 200, message: str | None = None):
    return templates.TemplateResponse(
        request,
        "rubric.html",
        {"assignment": assignment, "instructions": instructions, "rubric_text": rubric_text, "error": error,
         "message": message, "ai": _grading(request).describe(_user_id(request), assignment),
         "materials": materials.list_materials(_db(request), assignment["id"]), "material_roles": materials.ROLES,
         "max_materials": materials.MAX_FILES},
        status_code=status_code,
    )


@router.get("/assignments/{assignment_id}/rubric")
def rubric_form(request: Request, assignment_id: int, error: str | None = None, message: str | None = None):
    assignment = _assignment_or_404(request, assignment_id)
    items = load_rubric(_db(request), assignment_id)
    return _rubric_page(
        request, assignment, assignment["instructions"] or "", format_rubric_text(items) if items else RUBRIC_TEMPLATE,
        error=error, message=message,
    )


def _rubric_redirect(assignment_id: int, **query):
    return RedirectResponse(f"/assignments/{assignment_id}/rubric?{urlencode(query)}#materials", status_code=303)


@router.post("/assignments/{assignment_id}/materials")
async def upload_materials(request: Request, assignment_id: int, role: str = Form(""),
                           files: list[UploadFile] = File(...)):
    assignment = _assignment_or_404(request, assignment_id)
    temp_dir = request.app.state.data_dir / "tmp" / uuid.uuid4().hex
    temp_dir.mkdir(parents=True)
    try:
        saved = []
        for upload in files:
            name = Path(upload.filename or "").name
            if not name:
                continue
            path = temp_dir / f"{len(saved)}"
            size = 0
            with open(path, "wb") as output:
                while chunk := await upload.read(config.UPLOAD_CHUNK_BYTES):
                    size += len(chunk)
                    if size > materials.MAX_FILE_BYTES:
                        return _rubric_redirect(assignment_id, error=f"{name} 超過 {materials.MAX_FILE_BYTES // (1024 * 1024)} MB")
                    output.write(chunk)
            saved.append((name, path))
        try:
            # 舊版 Office 檔可能要轉檔（幾秒），不要卡住其他請求
            count = await run_in_threadpool(
                materials.add_materials, _db(request), _uploads_dir(request), assignment, saved, role
            )
        except materials.MaterialError as error:
            return _rubric_redirect(assignment_id, error=str(error))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return _rubric_redirect(assignment_id, message=f"已上傳 {count} 個附件；之後的 AI 評分會一起參考（已評過的作業要重新評分才會套用）")


@router.get("/assignments/{assignment_id}/materials/{material_id}")
def download_material(request: Request, assignment_id: int, material_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    material = materials.get_material(_db(request), assignment_id, material_id)
    if material is None:
        raise HTTPException(status_code=404, detail="找不到這個附件")
    # 一律下載，不在網站內開啟（附件可能是含有 script 的 HTML）
    return FileResponse(_uploads_dir(request) / assignment["storage_dir"] / material["rel_path"],
                        media_type="application/octet-stream", filename=material["original_name"],
                        content_disposition_type="attachment")


@router.post("/assignments/{assignment_id}/materials/{material_id}/delete")
def remove_material(request: Request, assignment_id: int, material_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    if not materials.delete_material(_db(request), _uploads_dir(request), assignment, material_id):
        raise HTTPException(status_code=404, detail="找不到這個附件")
    return _rubric_redirect(assignment_id, message="已刪除附件")


@router.post("/assignments/{assignment_id}/rubric")
def rubric_save(request: Request, assignment_id: int, instructions: str = Form(""), rubric_text: str = Form(""),
                hint_feedback: str = Form("")):
    assignment = _assignment_or_404(request, assignment_id)
    try:
        items = parse_rubric_text(rubric_text)
    except RubricError as error:
        return _rubric_page(request, assignment, instructions, rubric_text, str(error), 400)
    save_rubric(_db(request), assignment_id, instructions, items, hint_feedback=bool(hint_feedback))
    return _assignment_redirect(assignment_id, anchor="grading")


@router.post("/assignments/{assignment_id}/rubric/draft")
async def rubric_draft(request: Request, assignment_id: int, instructions: str = Form(""), rubric_text: str = Form("")):
    assignment = _assignment_or_404(request, assignment_id)
    if not instructions.strip():
        return _rubric_page(request, assignment, instructions, rubric_text, "請先填寫作業說明，AI 才能草擬評分標準。", 400)
    try:
        items = await run_in_threadpool(
            _grading(request).draft_rubric, _user_id(request), assignment["title"], instructions, assignment
        )
    except (ProviderError, InvalidOutput) as error:
        message = error.message if isinstance(error, ProviderError) else f"AI 回傳的格式不正確（{error}）"
        return _rubric_page(request, assignment, instructions, rubric_text, f"AI 草擬失敗：{message}", 502)
    return _rubric_page(
        request, assignment, instructions, format_rubric_text(items),
        message=f"以下是 AI 草擬的評分標準（配分合計 {total_points(items):g} 分），還沒有儲存。請檢查、修改後按「儲存」。",
    )


@router.post("/assignments/{assignment_id}/grade")
def grade_assignment(request: Request, assignment_id: int):
    _assignment_or_404(request, assignment_id)
    try:
        _grading(request).enqueue_assignment(assignment_id)
    except NoRubric as error:
        return _assignment_redirect(assignment_id, error=str(error), anchor="grading")
    return _assignment_redirect(assignment_id, anchor="grading")


@router.post("/assignments/{assignment_id}/ai")
def choose_ai(request: Request, assignment_id: int, ai_choice: str = Form(""), ai_model: str = Form(""),
              confirm_sample: str = Form("")):
    """這份作業用哪個 AI：依設定頁、自己的某把金鑰（可換模型），或系統共用金鑰（只限範例資料，要勾選確認）。"""
    _assignment_or_404(request, assignment_id)
    db = _db(request)
    user_id = _user_id(request)
    keys = {f"key:{key.id}": key for key in user_keys.list_keys(db, user_id)} if user_id is not None else {}
    choice = ai_choice.strip()
    model = ai_model.strip()[:100] or None
    if choice == "shared":
        if not confirm_sample:
            return _assignment_redirect(assignment_id, anchor="grading",
                                        error="改用系統共用金鑰前，請勾選「這份作業只有範例或虛構資料」。")
        model = None
    elif choice and choice not in keys:
        return _assignment_redirect(assignment_id, anchor="grading", error="找不到這把金鑰，請重新選擇。")
    elif not choice and not keys:
        model = None  # 沒有自己的金鑰時，依設定頁就是共用金鑰，不能換模型
    if model and choice:
        key = keys[choice]
        if model == (key.model or SPECS[key.provider].default_model):
            model = None
    with db.connect() as conn:
        conn.execute("UPDATE assignments SET ai_choice = ?, ai_model = ? WHERE id = ?", (choice or None, model, assignment_id))
    label = ("系統共用金鑰" if choice == "shared" else
             f"金鑰 {keys[choice].key_hint}" if choice else "設定頁的預設")
    message = f"這份作業改用{label}" + (f"（{model}）" if model else "") + "，之後的 AI 評分和紙本辨識都會用它。"
    return _assignment_redirect(assignment_id, anchor="grading", message=message)


@router.get("/assignments/{assignment_id}/grading/status")
def grading_status(request: Request, assignment_id: int):
    """作業頁輪詢用：目前評分進度（JSON）。"""
    _assignment_or_404(request, assignment_id)
    progress = queries.grading_progress(_db(request), assignment_id, time.time())
    return JSONResponse(progress, headers={"Cache-Control": "no-store"})


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/grade")
def regrade_submission(request: Request, assignment_id: int, submission_id: int):
    _assignment_or_404(request, assignment_id)
    if queries.get_submission(_db(request), assignment_id, submission_id) is None:
        raise HTTPException(status_code=404, detail="找不到這位學生的作業")
    target = f"/assignments/{assignment_id}/submissions/{submission_id}"
    try:
        _grading(request).enqueue_submission(assignment_id, submission_id)
    except NoRubric as error:
        return RedirectResponse(f"{target}?{urlencode({'error': str(error)})}", status_code=303)
    return RedirectResponse(target, status_code=303)


@router.get("/assignments/{assignment_id}/log")
def assignment_log(request: Request, assignment_id: int, only_warnings: bool = False):
    assignment = _assignment_or_404(request, assignment_id)
    events = queries.list_events(_db(request), assignment_id)
    if only_warnings:
        events = [event for event in events if event["level"] != "info"]
    return templates.TemplateResponse(
        request, "log.html", {"assignment": assignment, "events": events, "only_warnings": only_warnings}
    )


def _submission_or_404(request: Request, assignment_id: int, submission_id: int):
    submission = queries.get_submission(_db(request), assignment_id, submission_id)
    if submission is None:
        raise HTTPException(status_code=404, detail="找不到這位學生的作業")
    return submission


def _score_values(rubric, review, grade) -> list[str]:
    """確認表單的預設分數：已確認的成績 → AI 建議 → 空白（評分標準改過時不沿用）。"""
    for source in (review, grade if grade and grade["status"] == "done" else None):
        if source and reviews.matches_rubric(source["items"], rubric):
            return [f"{item['score']:g}" for item in source["items"]]
    return [""] * len(rubric)


def _neighbours(db: Database, assignment_id: int, submission) -> dict:
    """上一位／下一位（依學號）：已繳的作業之間切換；目前這位未繳時就在全部學生之間切換。"""
    rows = sorted(queries.list_submissions(db, assignment_id), key=lambda row: row["account"])
    if submission["status"] == "已繳":
        rows = [row for row in rows if row["status"] == "已繳"]
    ids = [row["id"] for row in rows]
    if submission["id"] not in ids:
        return {"prev": None, "next": None, "position": 0, "total": len(ids)}
    index = ids.index(submission["id"])
    return {"prev": rows[index - 1] if index > 0 else None,
            "next": rows[index + 1] if index + 1 < len(rows) else None,
            "position": index + 1, "total": len(ids), "only_submitted": submission["status"] == "已繳"}


def _submission_page(request: Request, assignment, submission, *, error: str | None = None,
                     message: str | None = None, form: dict | None = None, status_code: int = 200,
                     just_saved: int | None = None):
    db = _db(request)
    submission_id = submission["id"]
    storage_dir = _uploads_dir(request) / assignment["storage_dir"]
    files = []
    rows = queries.list_files(db, submission_id)
    comments = annotations.list_comments(db, submission_id)
    file_marks = marks.list_marks(db, submission_id)
    view_base = f"/assignments/{assignment['id']}/submissions/{submission_id}/view/"
    for row in rows:
        entry = {"row": row, "text": None, "encoding": None, "truncated": False,
                 "view_url": view_base + quote(preview.relative_name(rows, row["rel_path"])),
                 "comments": comments.get(row["id"], {}),
                 "marked_pages": sorted(file_marks.get(row["id"], {})),
                 "source_ok": annotations.supports_source(row["rel_path"])}
        path = storage_dir / row["rel_path"]
        if row["kind"] in TEXT_KINDS and path.is_file():
            entry["text"], entry["encoding"], entry["truncated"] = read_text(path, config.MAX_TEXT_CHARS)
            entry["lines"] = annotations.split_lines(entry["text"])
        files.append(entry)
    grade = queries.get_grade(db, submission_id)
    events = queries.list_events(db, assignment["id"], submission_id)
    rubric = load_rubric(db, assignment["id"])
    review = reviews.get_review(db, submission_id)
    notes = reviews.get_notes(db, assignment["id"])
    if form is None:
        form = {
            "scores": _score_values(rubric, review, grade),
            "feedback": review["feedback"] if review else reviews.suggested_feedback(grade, notes),
        }
    return templates.TemplateResponse(
        request,
        "submission.html",
        {
            "assignment": assignment,
            "submission": submission,
            "files": files,
            "links": links.submission_links(
                submission["content_text"], [(row["rel_path"], row["kind"]) for row in rows], storage_dir
            ),
            "events": events,
            "grade": grade,
            "has_comments": bool(comments or file_marks),
            "colors": annotations.PRESET_COLORS,
            "default_color": annotations.DEFAULT_COLOR,
            "formats": annotations.FORMATS,
            "rubric": rubric,
            "review": review,
            "stale": reviews.stale_reasons(review, rubric, grade),
            "history": reviews.history(db, submission_id),
            "oral": oral.get_questions(db, submission_id),
            "ai": _grading(request).describe(_user_id(request), assignment),
            "form": form,
            "triage": reviews.triage(grade, sum(1 for e in events if e["level"] != "info"))
                      if grade and grade["status"] == "done" else None,
            "triage_labels": reviews.TRIAGE_LABELS,
            "can_accept": bool(grade and grade["status"] == "done" and reviews.matches_rubric(grade["items"], rubric)),
            "next_pending": reviews.next_pending(db, assignment["id"], submission_id),
            "nav": _neighbours(db, assignment["id"], submission),
            "just_saved": queries.get_submission(db, assignment["id"], just_saved) if just_saved else None,
            "status_labels": STATUS_LABELS,
            "confidence_labels": CONFIDENCE_LABELS,
            "review_labels": reviews.REVIEW_LABELS,
            "action_labels": reviews.ACTION_LABELS,
            "error": error,
            "message": message,
        },
        status_code=status_code,
    )


@router.get("/assignments/{assignment_id}/submissions/{submission_id}/view/{name:path}")
def submission_file_view(request: Request, assignment_id: int, submission_id: int, name: str):
    """網頁作業預覽和圖片顯示（安全限制見 app/services/preview.py）。"""
    assignment = _assignment_or_404(request, assignment_id)
    _submission_or_404(request, assignment_id, submission_id)
    row = preview.find_file(queries.list_files(_db(request), submission_id), name)
    path = _uploads_dir(request) / assignment["storage_dir"] / row["rel_path"] if row else None
    mode = preview.video_mode(row["rel_path"]) if path and path.is_file() else None
    if mode == "play":  # 串流，支援拖曳進度（Range）
        return FileResponse(path, media_type=preview.PLAYABLE_VIDEO[path.suffix.lower()],
                            headers={"Content-Security-Policy": preview.PREVIEW_CSP})
    if mode == "download":
        return FileResponse(path, media_type="application/octet-stream", filename=path.name,
                            content_disposition_type="attachment")
    result = preview.content_for(path, row["rel_path"]) if path and path.is_file() else None
    if result is None:
        raise HTTPException(status_code=404, detail="找不到這個檔案，或這種檔案不能預覽")
    body, media_type = result
    return Response(body, media_type=media_type, headers={"Content-Security-Policy": preview.PREVIEW_CSP})


def _back_to_file(assignment_id: int, submission_id: int, *, file_id: int = 0, line: int = 0,
                  error: str | None = None, message: str | None = None) -> RedirectResponse:
    query = {key: value for key, value in (("error", error), ("message", message)) if value}
    url = f"/assignments/{assignment_id}/submissions/{submission_id}"
    url += f"?{urlencode(query)}" if query else ""
    url += f"#f{file_id}-L{line}" if file_id and line else f"#file-{file_id}" if file_id else ""
    return RedirectResponse(url, status_code=303)


def _line_count(request: Request, assignment, submission_id: int, file_id: int) -> int:
    row = next((r for r in queries.list_files(_db(request), submission_id) if r["id"] == file_id), None)
    path = _uploads_dir(request) / assignment["storage_dir"] / row["rel_path"] if row else None
    if path is None or not path.is_file():
        return 0
    text, _, _ = read_text(path, config.MAX_TEXT_CHARS)
    return len(annotations.split_lines(text))


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/comments")
def comment_add(request: Request, assignment_id: int, submission_id: int, file_id: int = Form(...),
                line: int = Form(...), color: str = Form(annotations.DEFAULT_COLOR), custom_color: str = Form(""),
                body: str = Form(""), preset: str = Form("")):
    """逐行註解。沒有 JavaScript 時，選了 AI 問題但沒寫內容，就用那個問題當內容。"""
    assignment = _assignment_or_404(request, assignment_id)
    _submission_or_404(request, assignment_id, submission_id)
    try:
        annotations.add_comment(_db(request), submission_id, file_id, line,
                                custom_color if color == "custom" else color, body.strip() or preset,
                                _line_count(request, assignment, submission_id, file_id))
    except annotations.AnnotationError as error:
        return _back_to_file(assignment_id, submission_id, file_id=file_id, error=str(error))
    return _back_to_file(assignment_id, submission_id, file_id=file_id, line=line)


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/comments/{comment_id}")
def comment_update(request: Request, assignment_id: int, submission_id: int, comment_id: int,
                   color: str = Form(annotations.DEFAULT_COLOR), body: str = Form(""), delete: str = Form("")):
    _assignment_or_404(request, assignment_id)
    _submission_or_404(request, assignment_id, submission_id)
    db = _db(request)
    if delete:
        annotations.delete_comment(db, submission_id, comment_id)
        return _back_to_file(assignment_id, submission_id, message="已刪除註解")
    try:
        file_id = annotations.update_comment(db, submission_id, comment_id, color, body)
    except annotations.AnnotationError as error:
        return _back_to_file(assignment_id, submission_id, error=str(error))
    if not file_id:
        raise HTTPException(status_code=404, detail="找不到這個註解")
    return _back_to_file(assignment_id, submission_id, file_id=file_id)


def _markable_file(request: Request, assignment, submission_id: int, file_id: int):
    """回傳（檔案列, 路徑, 頁數）；不能畫記就 404。"""
    row = next((r for r in queries.list_files(_db(request), submission_id) if r["id"] == file_id), None)
    if row is None or row["kind"] not in marks.MARKABLE_KINDS:
        raise HTTPException(status_code=404, detail="這個檔案不能畫記")
    path = _uploads_dir(request) / assignment["storage_dir"] / row["rel_path"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="檔案不見了")
    try:
        total = marks.page_count(path, row["kind"])
    except Exception:  # pdfium 打不開的 PDF
        raise HTTPException(status_code=404, detail="這個 PDF 打不開，無法畫記")
    return row, path, total


@router.get("/assignments/{assignment_id}/submissions/{submission_id}/mark/{file_id}")
def mark_editor(request: Request, assignment_id: int, submission_id: int, file_id: int, page: int = 1,
                error: str | None = None, message: str | None = None):
    assignment = _assignment_or_404(request, assignment_id)
    submission = _submission_or_404(request, assignment_id, submission_id)
    row, _, total = _markable_file(request, assignment, submission_id, file_id)
    page = min(max(page, 1), total)
    saved = marks.list_marks(_db(request), submission_id).get(file_id, {})
    current = saved.get(page)
    base = f"/assignments/{assignment_id}/submissions/{submission_id}/mark/{file_id}"
    return templates.TemplateResponse(request, "mark.html", {
        "assignment": assignment, "submission": submission, "file": row, "page": page, "total": total,
        "base_url": base, "image_url": f"{base}/{page}/base.jpg",
        "data": {"rotation": current.rotation if current else 0, "shapes": current.shapes if current else []},
        "marked_pages": sorted(saved), "colors": {**annotations.PRESET_COLORS, "#fdd835": "黃"},
        "error": error, "message": message,
    })


@router.get("/assignments/{assignment_id}/submissions/{submission_id}/mark/{file_id}/{page}/base.jpg")
async def mark_base_image(request: Request, assignment_id: int, submission_id: int, file_id: int, page: int):
    assignment = _assignment_or_404(request, assignment_id)
    _submission_or_404(request, assignment_id, submission_id)
    row, path, total = _markable_file(request, assignment, submission_id, file_id)
    if not 1 <= page <= total:
        raise HTTPException(status_code=404, detail="頁碼不對")

    def encode() -> bytes:
        buffer = io.BytesIO()
        marks.base_image(path, row["kind"], page).save(buffer, format="JPEG", quality=88)
        return buffer.getvalue()

    try:
        body = await run_in_threadpool(encode)
    except Exception:  # 壞掉的圖片或 PDF
        raise HTTPException(status_code=404, detail="這一頁無法顯示")
    return Response(body, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/mark/{file_id}/{page}")
def mark_save(request: Request, assignment_id: int, submission_id: int, file_id: int, page: int,
              shapes: str = Form("[]"), rotation: int = Form(0), go: str = Form("")):
    """go：儲存後去哪裡。數字是同一份 PDF 的其他頁，back 回作業頁，其他留在這一頁。"""
    assignment = _assignment_or_404(request, assignment_id)
    _submission_or_404(request, assignment_id, submission_id)
    _, _, total = _markable_file(request, assignment, submission_id, file_id)
    editor = f"/assignments/{assignment_id}/submissions/{submission_id}/mark/{file_id}"
    try:
        marks.save_marks(_db(request), submission_id, file_id, page, rotation, shapes, total)
    except marks.MarkError as error:
        return RedirectResponse(f"{editor}?{urlencode({'page': page, 'error': str(error)})}", status_code=303)
    if go == "back":
        return _back_to_file(assignment_id, submission_id, file_id=file_id, message="已儲存畫記")
    target = int(go) if go.isdigit() and 1 <= int(go) <= total else page
    return RedirectResponse(f"{editor}?{urlencode({'page': target, 'message': '已儲存'})}", status_code=303)


def _bundle_response(bundle: annotations.Bundle, fallback: str, zip_name: str) -> Response:
    if len(bundle.files) == 1:
        name, data = bundle.files[0]
        media = "application/pdf" if name.endswith(".pdf") else "application/octet-stream"
        return _attachment(data, media, fallback + PurePosixPath(name).suffix, name)
    return _attachment(annotations.zip_files(bundle.files), "application/zip", fallback + ".zip", zip_name)


@router.get("/assignments/{assignment_id}/submissions/{submission_id}/annotated")
async def submission_annotated(request: Request, assignment_id: int, submission_id: int, format: str = "pdf"):
    assignment = _assignment_or_404(request, assignment_id)
    submission = _submission_or_404(request, assignment_id, submission_id)
    storage_dir = _uploads_dir(request) / assignment["storage_dir"]
    try:
        bundle = await run_in_threadpool(annotations.student_bundle, _db(request), assignment, submission,
                                         storage_dir, format)
    except annotations.AnnotationError as error:
        return _back_to_file(assignment_id, submission_id, error=str(error))
    if bundle is None or not bundle.files:
        return _back_to_file(assignment_id, submission_id, error="這份作業還沒有逐行註解")
    label = annotations.student_label(submission)
    return _bundle_response(bundle, "annotated", f"{label}_批改.zip")


def _class_bundle(db: Database, assignment, storage_dir: Path, fmt: str) -> list[tuple[str, bytes]]:
    files = []
    for submission_id in annotations.submissions_with_comments(db, assignment["id"]):
        submission = queries.get_submission(db, assignment["id"], submission_id)
        bundle = annotations.student_bundle(db, assignment, submission, storage_dir, fmt)
        files.extend(bundle.files if bundle else [])
    return files


@router.get("/assignments/{assignment_id}/annotated.zip")
async def assignment_annotated(request: Request, assignment_id: int, format: str = "pdf"):
    assignment = _assignment_or_404(request, assignment_id)
    storage_dir = _uploads_dir(request) / assignment["storage_dir"]
    try:
        files = await run_in_threadpool(_class_bundle, _db(request), assignment, storage_dir, format)
    except annotations.AnnotationError as error:
        return _assignment_redirect(assignment_id, error=str(error), anchor="review")
    if not files:
        return _assignment_redirect(assignment_id, anchor="review",
                                    error="還沒有學生有逐行註解或畫記，不用下載批改檔；要交成績請按「匯出成績 Excel」。")
    return _attachment(annotations.zip_files(files), "application/zip", "annotated.zip",
                       _download_name(assignment["title"], "批改檔.zip"))


@router.get("/assignments/{assignment_id}/submissions/{submission_id}")
def submission_detail(request: Request, assignment_id: int, submission_id: int,
                      error: str | None = None, message: str | None = None, prev: int | None = None):
    assignment = _assignment_or_404(request, assignment_id)
    return _submission_page(request, assignment, _submission_or_404(request, assignment_id, submission_id),
                            error=error, message=message, just_saved=prev)


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/review")
async def review_submission(request: Request, assignment_id: int, submission_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    submission = _submission_or_404(request, assignment_id, submission_id)
    form = await request.form()
    db = _db(request)
    rubric = load_rubric(db, assignment_id)
    grade = queries.get_grade(db, submission_id)
    notes = reviews.get_notes(db, assignment_id)
    values = [str(form.get(f"score_{index}", "")) for index in range(1, len(rubric) + 1)]
    feedback = str(form.get("feedback", ""))
    try:
        if form.get("action") == "accept":
            reviews.accept_ai(db, submission_id, _user_id(request), rubric, grade, notes)
            message = "已接受 AI 建議"
        else:
            scores = reviews.parse_scores(rubric, values)
            status = reviews.save_review(db, submission_id, _user_id(request), rubric, scores, feedback, grade, notes)
            message = f"已儲存（{reviews.REVIEW_LABELS[status]}）"
    except reviews.ReviewError as error:
        return _submission_page(request, assignment, submission, error=str(error),
                                form={"scores": values, "feedback": feedback}, status_code=400)
    # 確認後直接帶到下一份還沒確認的作業
    next_id = reviews.next_pending(db, assignment_id, submission_id)
    if next_id is None:
        return RedirectResponse(
            f"/assignments/{assignment_id}?{urlencode({'message': message + '。有 AI 建議的作業都確認完了'})}",
            status_code=303,
        )
    query = urlencode({"message": f"{submission['account']} {message}", "prev": submission_id})
    return RedirectResponse(f"/assignments/{assignment_id}/submissions/{next_id}?{query}", status_code=303)


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/review/reopen")
def reopen_review(request: Request, assignment_id: int, submission_id: int):
    _assignment_or_404(request, assignment_id)
    _submission_or_404(request, assignment_id, submission_id)
    reviews.reopen(_db(request), submission_id, _user_id(request))
    query = urlencode({"message": "已取消確認，成績回到未確認"})
    return RedirectResponse(f"/assignments/{assignment_id}/submissions/{submission_id}?{query}", status_code=303)


@router.post("/assignments/{assignment_id}/submissions/{submission_id}/oral")
async def oral_questions(request: Request, assignment_id: int, submission_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    submission = _submission_or_404(request, assignment_id, submission_id)
    try:
        label, model, questions = await run_in_threadpool(
            _grading(request).oral_questions, _user_id(request), assignment, submission_id
        )
    except (ProviderError, InvalidOutput) as error:
        message = error.message if isinstance(error, ProviderError) else f"AI 回傳的格式不正確（{error}）"
        return _submission_page(request, assignment, submission, error=f"產生口試題目失敗：{message}", status_code=502)
    oral.save_questions(_db(request), submission_id, _user_id(request), label, model, questions)
    query = urlencode({"message": "已產生口試確認題目"})
    return RedirectResponse(f"/assignments/{assignment_id}/submissions/{submission_id}?{query}#oral", status_code=303)


@router.get("/assignments/{assignment_id}/similarity")
async def assignment_similarity(request: Request, assignment_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    # 要讀所有學生的檔案，放到執行緒裡做
    pairs = await run_in_threadpool(similarity.find_similar, _db(request), _uploads_dir(request), assignment)
    return templates.TemplateResponse(
        request, "similarity.html",
        {"assignment": assignment, "pairs": pairs, "threshold": similarity.THRESHOLD},
    )


# ── 錯誤分群 ────────────────────────────────────────────

@router.get("/assignments/{assignment_id}/groups")
def assignment_groups(request: Request, assignment_id: int, error: str | None = None, message: str | None = None):
    assignment = _assignment_or_404(request, assignment_id)
    groups, no_issues = reviews.issue_groups(_db(request), assignment_id)
    found = consistency.find_inconsistencies(_db(request), assignment_id, load_rubric(_db(request), assignment_id))
    return templates.TemplateResponse(
        request,
        "groups.html",
        {"assignment": assignment, "groups": groups, "no_issues": no_issues,
         "inconsistencies": found,
         "spread_percent": round(consistency.SPREAD_SHARE * 100),
         "review_labels": reviews.REVIEW_LABELS, "confidence_labels": CONFIDENCE_LABELS,
         "max_note": reviews.MAX_NOTE_CHARS, "error": error, "message": message},
    )


def _groups_redirect(assignment_id: int, key: str = "", **query):
    anchor = f"#g-{quote(key)}" if key else ""
    return RedirectResponse(f"/assignments/{assignment_id}/groups?{urlencode(query)}{anchor}", status_code=303)


def _find_group(request: Request, assignment_id: int, key: str):
    groups, _ = reviews.issue_groups(_db(request), assignment_id)
    return next((group for group in groups if group.key == key), None)


@router.post("/assignments/{assignment_id}/groups/note")
def group_note(request: Request, assignment_id: int, key: str = Form(""), note: str = Form("")):
    _assignment_or_404(request, assignment_id)
    group = _find_group(request, assignment_id, key)
    if group is None:
        return _groups_redirect(assignment_id, error="找不到這個問題分群，可能 AI 重新評分過")
    try:
        reviews.save_group_note(_db(request), assignment_id, key, group.label, note, _user_id(request))
    except reviews.ReviewError as error:
        return _groups_redirect(assignment_id, key, error=str(error))
    return _groups_redirect(assignment_id, key, message=f"已儲存「{group.label}」的整群評語，還沒確認的作業會自動帶入")


@router.post("/assignments/{assignment_id}/groups/accept")
def group_accept(request: Request, assignment_id: int, key: str = Form("")):
    _assignment_or_404(request, assignment_id)
    db = _db(request)
    try:
        accepted, skipped = reviews.accept_group(db, assignment_id, key, _user_id(request), load_rubric(db, assignment_id))
    except reviews.ReviewError as error:
        return _groups_redirect(assignment_id, error=str(error))
    message = f"已接受 {accepted} 份的 AI 建議"
    if skipped:
        message += f"；{skipped} 份是用舊的評分標準評的，請重新評分或逐份確認"
    return _groups_redirect(assignment_id, key, message=message)


# ── 紙本作業 ────────────────────────────────────────────

def _paper_redirect(assignment_id: int, batch_id: int | None = None, **query):
    target = f"/assignments/{assignment_id}/paper/{batch_id}" if batch_id else f"/assignments/{assignment_id}"
    anchor = "" if batch_id else "#paper"  # 回作業頁時打開「紙本作業」分頁
    return RedirectResponse((f"{target}?{urlencode(query)}" if query else target) + anchor, status_code=303)


@router.post("/assignments/{assignment_id}/paper")
async def upload_paper(request: Request, assignment_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    files = await _form_files(request)
    temp_dir = request.app.state.data_dir / "tmp" / uuid.uuid4().hex
    temp_dir.mkdir(parents=True)
    try:
        saved, total = [], 0
        for upload in files:
            name = Path(upload.filename or "").name
            if not name:
                continue
            path = temp_dir / f"{len(saved)}{Path(name).suffix.lower()}"
            with open(path, "wb") as output:
                while chunk := await upload.read(config.UPLOAD_CHUNK_BYTES):
                    total += len(chunk)
                    if total > config.MAX_UPLOAD_BYTES:
                        return _paper_redirect(assignment_id, error=f"檔案合計超過 {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
                    output.write(chunk)
            saved.append((name, path))
        try:
            batch_id = await run_in_threadpool(
                paper.create_batch, _db(request), _uploads_dir(request), assignment, saved, _user_id(request)
            )
        except paper.PaperError as error:
            return _paper_redirect(assignment_id, error=str(error))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return _paper_redirect(assignment_id, batch_id)


def _batch_or_404(request: Request, assignment_id: int, batch_id: int):
    batch = paper.get_batch(_db(request), assignment_id, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="找不到這批紙本作業")
    return batch


@router.get("/assignments/{assignment_id}/paper/{batch_id}")
def paper_batch(request: Request, assignment_id: int, batch_id: int, error: str | None = None, message: str | None = None):
    assignment = _assignment_or_404(request, assignment_id)
    batch = _batch_or_404(request, assignment_id, batch_id)
    db = _db(request)
    pages = paper.list_pages(db, batch_id)
    submissions = queries.list_submissions(db, assignment_id)
    suggested, notes, follows = paper.suggest_follows(pages, submissions, paper.seat_examples(db, assignment_id))
    return templates.TemplateResponse(
        request, "paper.html",
        {"assignment": assignment, "batch": batch, "pages": pages, "submissions": submissions,
         "suggested": suggested, "uncertain": set(notes), "notes": notes, "follows": follows,
         "processing": any(page["status"] in (paper.QUEUED, paper.RUNNING) for page in pages),
         "progress": paper.batch_progress(pages),
         "candidates": paper.new_student_candidates(pages, submissions),
         "page_labels": paper.PAGE_LABELS, "ai": _grading(request).describe(_user_id(request), assignment),
         "error": error, "message": message},
    )


@router.post("/assignments/{assignment_id}/paper/{batch_id}/students")
async def paper_add_students(request: Request, assignment_id: int, batch_id: int):
    """把 AI 從紙上讀到、名單裡沒有的學號加成學生（助教勾選、可以先改學號和姓名）。
    加入後頁面會自動對應到這些學生，但還是要按「確認，加入學生作業」才算完成。"""
    _assignment_or_404(request, assignment_id)
    batch = _batch_or_404(request, assignment_id, batch_id)
    if batch["confirmed_at"]:
        return _paper_redirect(assignment_id, batch_id, error="這批已經確認過了")
    form = await request.form()
    lines = []
    for index in form.getlist("row"):
        if not form.get(f"add_{index}"):
            continue
        account = str(form.get(f"account_{index}", "")).strip()
        name = str(form.get(f"name_{index}", "")).strip()
        seat = str(form.get(f"seat_{index}", "")).strip()
        lines.append("\t".join((account, name, seat)))
    if not lines:
        return _paper_redirect(assignment_id, batch_id, error="請勾選要加入的學生")
    try:
        added, skipped = manual.add_students(_db(request), assignment_id, manual.parse_roster("\n".join(lines)))
    except manual.ManualError as error:
        return _paper_redirect(assignment_id, batch_id, error=str(error))
    message = (f"已把 {added} 位學生加進名單" + (f"（{skipped} 位已經在名單裡）" if skipped else "")
               + "，對應的頁面已經自動選好；請逐頁檢查後按最下面的「確認，加入學生作業」")
    return _paper_redirect(assignment_id, batch_id, message=message)


@router.get("/assignments/{assignment_id}/paper/{batch_id}/status")
def paper_batch_status(request: Request, assignment_id: int, batch_id: int):
    """辨識頁輪詢用：這批紙本辨識到第幾頁（JSON）。"""
    _assignment_or_404(request, assignment_id)
    _batch_or_404(request, assignment_id, batch_id)
    progress = paper.batch_progress(paper.list_pages(_db(request), batch_id))
    return JSONResponse(progress, headers={"Cache-Control": "no-store"})


@router.get("/assignments/{assignment_id}/paper/{batch_id}/pages/{page_id}.jpg")
def paper_page_image(request: Request, assignment_id: int, batch_id: int, page_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    _batch_or_404(request, assignment_id, batch_id)
    page = next((p for p in paper.list_pages(_db(request), batch_id) if p["id"] == page_id), None)
    if page is None:
        raise HTTPException(status_code=404, detail="找不到這一頁")
    return FileResponse(_uploads_dir(request) / assignment["storage_dir"] / page["image_path"], media_type="image/jpeg")


@router.post("/assignments/{assignment_id}/paper/{batch_id}/pages/{page_id}/rotate")
async def rotate_paper_page(request: Request, assignment_id: int, batch_id: int, page_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    _batch_or_404(request, assignment_id, batch_id)
    form = await request.form()
    degrees = 270 if form.get("direction") == "left" else 90
    try:
        await run_in_threadpool(paper.rotate_page, _db(request), _uploads_dir(request), assignment, batch_id, page_id, degrees)
    except paper.PaperError as error:
        return _paper_redirect(assignment_id, batch_id, error=str(error))
    return RedirectResponse(f"/assignments/{assignment_id}/paper/{batch_id}#page-{page_id}", status_code=303)


@router.post("/assignments/{assignment_id}/paper/{batch_id}/pages/{page_id}/reread")
def reread_paper_page(request: Request, assignment_id: int, batch_id: int, page_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    _batch_or_404(request, assignment_id, batch_id)
    try:
        paper.reread_page(_db(request), assignment, batch_id, page_id)
    except paper.PaperError as error:
        return _paper_redirect(assignment_id, batch_id, error=str(error))
    return RedirectResponse(f"/assignments/{assignment_id}/paper/{batch_id}#page-{page_id}", status_code=303)


@router.post("/assignments/{assignment_id}/paper/{batch_id}/confirm")
async def confirm_paper(request: Request, assignment_id: int, batch_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    _batch_or_404(request, assignment_id, batch_id)
    form = await request.form()
    mapping, texts = {}, {}
    for page in paper.list_pages(_db(request), batch_id):
        value = str(form.get(f"student_{page['id']}", "")).strip()
        mapping[page["id"]] = int(value) if value.isdigit() else None
        if f"text_{page['id']}" in form:
            texts[page["id"]] = str(form.get(f"text_{page['id']}")).replace("\r\n", "\n")
    try:
        result = paper.confirm_batch(_db(request), _uploads_dir(request), assignment, batch_id, mapping, texts,
                                     _user_id(request))
    except paper.PaperError as error:
        return _paper_redirect(assignment_id, batch_id, error=str(error))
    message = f"已把 {result['pages']} 頁加進 {result['students']} 位學生的作業，請按「開始 AI 評分」"
    if result["skipped"]:
        message += f"；{result['skipped']} 頁沒有指定學生，沒有加入"
    return _paper_redirect(assignment_id, message=message)


@router.post("/assignments/{assignment_id}/paper/{batch_id}/delete")
def delete_paper(request: Request, assignment_id: int, batch_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    _batch_or_404(request, assignment_id, batch_id)
    try:
        paper.delete_batch(_db(request), _uploads_dir(request), assignment, batch_id)
    except paper.PaperError as error:
        return _paper_redirect(assignment_id, batch_id, error=str(error))
    return _paper_redirect(assignment_id, message="已刪除這批紙本作業")


# ── 全班分析與檢討簡報 ──────────────────────────────────

@router.get("/assignments/{assignment_id}/analysis")
def assignment_analysis(request: Request, assignment_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    result = analysis.class_analysis(_db(request), assignment_id)
    return templates.TemplateResponse(
        request, "analysis.html",
        {"assignment": assignment, "a": result, "peak": max([b["count"] for b in result.histogram] + [1])},
    )


def _download_name(title: str, suffix: str) -> str:
    safe = "".join("_" if ch in '\\/:*?"<>|' or ord(ch) < 32 else ch for ch in title).strip()
    return f"{safe or 'assignment'}_{suffix}"


def _attachment(content: bytes, media_type: str, fallback: str, filename: str) -> Response:
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"})


@router.get("/assignments/{assignment_id}/review-slides.pptx")
async def review_slides(request: Request, assignment_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    result = analysis.class_analysis(_db(request), assignment_id)
    content = await run_in_threadpool(slides.build_slides, assignment["title"], assignment["course_name"], result)
    return _attachment(content, "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                       "review.pptx", _download_name(assignment["title"], "檢討簡報.pptx"))


# ── 匯出 ────────────────────────────────────────────────

@router.get("/assignments/{assignment_id}/export.xlsx")
def export_grades(request: Request, assignment_id: int):
    assignment = _assignment_or_404(request, assignment_id)
    content, _ = export.build_workbook(_db(request), assignment)
    export.mark_exported(_db(request), assignment_id)
    return _attachment(content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       "grades.xlsx", _download_name(assignment["title"], "成績.xlsx"))


@router.post("/assignments/{assignment_id}/delete")
def remove_assignment(request: Request, assignment_id: int):
    _assignment_or_404(request, assignment_id)
    if not delete_assignment(_db(request), _uploads_dir(request), assignment_id):
        raise HTTPException(status_code=404, detail="找不到這份作業")
    return RedirectResponse("/", status_code=303)
