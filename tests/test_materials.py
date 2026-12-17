"""老師附件：上傳、下載、刪除，以及評分、草擬評分標準、口試題目時怎麼交給 AI。"""

import json

import pytest

from app.services import materials, queries
from app.services.grading.prompt import Part, SubmissionContent, build_request
from app.services.grading.service import GradingService
from app.services.rubric import RubricItem, save_rubric
from app.services.sample import make_png
from tests.test_grading_service import Clock, Scripted, _answer
from tests.test_review import RUBRIC, setup  # noqa: F401（共用 fixture）

HANDOUT = "John's Web site: 3 pages\nIndex.html: menu + 大頭貼\nMy classes(功課表): table"
ANSWER = "<table><tr><td>星期一</td></tr></table>"


def _files(tmp_path, **contents):
    result = []
    for name, data in contents.items():
        path = tmp_path / name.replace("__", ".")
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        result.append((path.name, path))
    return result


def _sent(request) -> str:
    return "".join(part.text for part in request.parts)


def test_add_list_delete(db, uploads_dir, setup, tmp_path):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    count = materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 題目__txt=HANDOUT), "handout")
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, answer__html=ANSWER), "answer")
    rows = materials.list_materials(db, assignment_id)
    assert count == 1 and [(r["original_name"], r["role"], r["kind"]) for r in rows] == [
        ("題目.txt", "handout", "text"), ("answer.html", "answer", "web")]
    path = uploads_dir / assignment["storage_dir"] / rows[0]["rel_path"]
    assert path.read_text(encoding="utf-8") == HANDOUT and path.name == "題目.txt"
    assert materials.describe(rows[0]) == "題目.txt（文字）"

    assert materials.delete_material(db, uploads_dir, assignment, rows[0]["id"]) is True
    assert not path.exists() and not path.parent.exists()
    assert materials.delete_material(db, uploads_dir, assignment, rows[0]["id"]) is False


def test_add_rejects_bad_files(db, uploads_dir, setup, tmp_path, monkeypatch):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    good = _files(tmp_path, a__txt="x")
    with pytest.raises(materials.MaterialError, match="類型"):
        materials.add_materials(db, uploads_dir, assignment, good, "secret")
    with pytest.raises(materials.MaterialError, match="選擇"):
        materials.add_materials(db, uploads_dir, assignment, [], "handout")
    with pytest.raises(materials.MaterialError, match="不支援"):
        materials.add_materials(db, uploads_dir, assignment, good + _files(tmp_path, b__zip=b"PK"), "handout")
    monkeypatch.setattr(materials, "MAX_FILE_BYTES", 0)
    with pytest.raises(materials.MaterialError, match="超過"):
        materials.add_materials(db, uploads_dir, assignment, good, "handout")
    monkeypatch.setattr(materials, "MAX_FILE_BYTES", 1000)
    monkeypatch.setattr(materials, "MAX_FILES", 1)
    materials.add_materials(db, uploads_dir, assignment, good, "handout")
    with pytest.raises(materials.MaterialError, match="最多 1 個"):
        materials.add_materials(db, uploads_dir, assignment, good, "handout")
    assert len(materials.list_materials(db, assignment_id)) == 1


def test_build_materials_limits(db, uploads_dir, setup, tmp_path, monkeypatch):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    storage_dir = uploads_dir / assignment["storage_dir"]
    png = make_png(30, 30, (10, 10, 10))
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, a__png=png, b__png=png, 題目__txt=HANDOUT),
                            "handout")
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, ans__txt=ANSWER), "answer")
    content = materials.build_materials(db, storage_dir, assignment_id, max_images=5, image_max_side=500)
    text = _sent(content)
    assert content.image_count == 1  # 兩張圖拼成一張
    assert "【老師提供的題目附件：題目.txt（文字）】" in text and "【老師提供的參考答案：ans.txt（文字）】" in text
    assert text.index("題目附件") < text.index("參考答案")
    only_handout = materials.build_materials(db, storage_dir, assignment_id, max_images=0, image_max_side=500,
                                             roles=("handout",))
    assert only_handout.image_count == 0 and "參考答案" not in _sent(only_handout)
    assert any("超過可以提供的 0 張" in note for note in only_handout.notes)
    monkeypatch.setattr(materials, "MAX_CHARS", 10)
    short = materials.build_materials(db, storage_dir, assignment_id, max_images=0, image_max_side=500)
    assert any("長度上限" in note for note in short.notes)


def test_build_request_puts_materials_before_submission():
    rubric = [RubricItem("完成度", 100)]
    student = SubmissionContent([Part("text", text="學生作答")])
    teacher = SubmissionContent([Part("text", text="老師題目")], ["附件 a.doc 無法讀取"])
    text = _sent(build_request("作業", "說明", rubric, student, teacher))
    assert text.index("<assignment_materials>") < text.index("老師題目") < text.index("</assignment_materials>")
    assert text.index("</assignment_materials>") < text.index("<student_submission>")
    assert "附件說明：附件 a.doc 無法讀取" in text
    assert "<assignment_materials>" not in _sent(build_request("作業", "說明", rubric, student))


def test_grading_uses_materials_and_regrades_when_they_change(db, uploads_dir, setup, tmp_path):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    clock = Clock()
    provider = Scripted(_answer())
    service = GradingService(db, uploads_dir, [provider], clock=clock, sleep=clock.sleep, min_interval=0)
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 題目__txt=HANDOUT), "handout")
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, ans__txt=ANSWER), "answer")
    service.enqueue_submission(assignment_id, ids[0])
    service.process_next()
    sent = _sent(provider.calls[0])
    assert HANDOUT in sent and ANSWER in sent and "不要把參考答案的內容直接寫進" in provider.calls[0].system
    # Groq 一次最多 3 張圖：附件沒有圖片時，全部留給學生
    assert provider.calls[0].parts.count(Part("text", text="<assignment_materials>")) == 1

    # 附件沒變：整份作業重新排入時沿用結果；換了附件：重新評分
    service.enqueue_assignment(assignment_id)
    while service.process_next():
        pass
    graded = len(provider.calls)
    service.enqueue_assignment(assignment_id)
    while service.process_next():
        pass
    assert len(provider.calls) == graded
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 補充__txt="新的要求"), "handout")
    service.enqueue_assignment(assignment_id)
    while service.process_next():
        pass
    assert len(provider.calls) == graded + 5
    assert "新的要求" in _sent(provider.calls[-1])


def test_materials_image_budget(db, uploads_dir, setup, tmp_path):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 範例__png=make_png(40, 40, (0, 0, 0))),
                            "handout")
    clock = Clock()
    provider = Scripted(_answer())
    service = GradingService(db, uploads_dir, [provider], clock=clock, sleep=clock.sleep, min_interval=0)
    service.enqueue_submission(assignment_id, ids[0])  # 這位學生交了網頁和一張照片
    service.process_next()
    images = [part for part in provider.calls[0].parts if part.type == "image"]
    assert len(images) == 2  # 附件一張、學生一張，總數不超過 Groq 的 3 張


def test_oral_gets_handout_but_not_answer(db, uploads_dir, setup, tmp_path):
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 題目__txt=HANDOUT), "handout")
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, ans__txt=ANSWER), "answer")
    provider = Scripted(json.dumps({"questions": [{"question": "q", "look_for": "l"}]}))
    service = GradingService(db, uploads_dir, [provider], min_interval=0)
    service.oral_questions(user_id, assignment, ids[0])
    sent = _sent(provider.calls[0])
    assert HANDOUT in sent and ANSWER not in sent


def test_rubric_page_upload_and_draft(client, app, tmp_path):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    page = client.get(f"{location}/rubric").text
    assert "老師附件" in page and "從 TronClass 作業頁貼上" in page

    response = client.post(f"{location}/materials", data={"role": "answer"},
                           files=[("files", ("answer.html", ANSWER.encode(), "text/html"))], follow_redirects=False)
    assert response.headers["location"].endswith("#materials")
    page = client.get(response.headers["location"]).text
    assert "已上傳 1 個附件" in page and "answer.html" in page and "參考答案（只給 AI）" in page
    material = materials.list_materials(app.state.db, assignment_id)[0]

    download = client.get(f"{location}/materials/{material['id']}")
    assert download.content == ANSWER.encode()
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["content-disposition"].startswith("attachment")

    response = client.post(f"{location}/materials", data={"role": "handout"},
                           files=[("files", ("a.exe", b"MZ", "application/octet-stream"))])
    assert "不支援 a.exe" in response.text

    provider = Scripted(json.dumps({"items": [{"title": "表格", "max_points": 100, "criteria": "c"}]},
                                   ensure_ascii=False))
    app.state.grading.providers = [provider]
    response = client.post(f"{location}/rubric/draft", data={"instructions": HANDOUT, "rubric_text": ""})
    assert response.status_code == 200 and "表格｜100" in response.text
    assert ANSWER in _sent(provider.calls[0])

    assert "已刪除附件" in client.post(f"{location}/materials/{material['id']}/delete").text
    assert client.get(f"{location}/materials/{material['id']}").status_code == 404
    assert client.post(f"{location}/materials/{material['id']}/delete").status_code == 404


def test_legacy_office_materials(db, uploads_dir, setup, tmp_path, monkeypatch):
    from app.services import legacy_office
    user_id, assignment_id, ids = setup
    assignment = queries.get_assignment(db, assignment_id)
    # 沒有 LibreOffice：請老師另存新檔，什麼都不存
    with pytest.raises(materials.MaterialError, match="另存新檔」成 .xlsx"):
        materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 成績__xls=b"old"), "answer")

    def fake_convert(path, soffice):
        if path.name == "壞.ppt":
            raise legacy_office.ConversionError("LibreOffice 無法轉換這個檔案")
        target = legacy_office.converted_path(path)
        target.write_bytes(b"new")
        return target

    monkeypatch.setattr(legacy_office, "find_soffice", lambda: "soffice")
    monkeypatch.setattr(legacy_office, "convert", fake_convert)
    materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 題目__doc=b"old"), "handout")
    row = materials.list_materials(db, assignment_id)[0]
    assert (row["original_name"], row["kind"]) == ("題目（轉檔）.docx", "word")
    folder = (uploads_dir / assignment["storage_dir"] / row["rel_path"]).parent
    assert [p.name for p in folder.iterdir()] == ["題目（轉檔）.docx"]  # 原檔刪掉
    with pytest.raises(materials.MaterialError, match="轉檔失敗"):
        materials.add_materials(db, uploads_dir, assignment, _files(tmp_path, 壞__ppt=b"old"), "handout")
    assert len(materials.list_materials(db, assignment_id)) == 1
