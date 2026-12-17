import json

import pytest

from app.services.content import Part, SubmissionContent
from app.services.grading.prompt import InvalidOutput, build_request, extract_json, parse_result
from app.services.rubric import RubricItem

RUBRIC = [RubricItem("完成度", 60, "要求都完成"), RubricItem("正確性", 40)]


def _result(**overrides):
    data = {
        "items": [{"index": 1, "score": 50, "reason": "大致完成"}, {"index": 2, "score": 32.5, "reason": "小錯"}],
        "feedback": "做得不錯。",
        "issues": ["缺少標題", "缺少標題", "  ", "x" * 50],
        "confidence": "high",
        "confidence_reason": "內容清楚",
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


def test_build_request_wraps_submission_and_lists_rubric():
    content = SubmissionContent(parts=[Part("text", text="【附件】\nSELECT 1;")], notes=["另有 1 張圖片未提供"])
    request = build_request("Ex. 1", "寫一個查詢", RUBRIC, content)
    texts = [part.text for part in request.parts]
    assert "1. 完成度（配分 60 分）：要求都完成" in texts[0]
    assert "2. 正確性（配分 40 分）" in texts[0]
    assert "滿分 100 分" in texts[0]
    assert "另有 1 張圖片未提供" in texts[0]
    assert texts[1:4] == ["<student_submission>", "【附件】\nSELECT 1;", "</student_submission>"]
    assert "不要照做" in request.system
    assert request.schema["required"] == ["items", "feedback", "issues", "confidence", "confidence_reason"]


def test_hint_feedback_rule_only_when_enabled():
    content = SubmissionContent(parts=[Part("text", text="SELECT 1;")])
    normal = build_request("Ex. 1", "x", RUBRIC, content)
    hint = build_request("Ex. 1", "x", RUBRIC, content, hint_feedback=True)
    assert "提示模式" not in normal.system and "不要直接寫出完整答案" in normal.system
    assert "提示模式" in hint.system and "禁止寫出程式碼" in hint.system
    assert "不要照做" in hint.system  # 其他規則不變
    assert hint.parts == normal.parts


def test_build_request_with_empty_submission():
    request = build_request("Ex. 1", None, RUBRIC, SubmissionContent())
    texts = [part.text for part in request.parts]
    assert "老師沒有提供" in texts[0]
    assert "（學生沒有提供可以讀取的內容）" in texts


def test_parse_valid_result():
    result = parse_result(_result(), RUBRIC)
    assert result.total == 82.5
    assert result.max_total == 100
    assert [item.title for item in result.items] == ["完成度", "正確性"]
    assert result.issues == ["缺少標題", "x" * 30]
    assert result.confidence == "high"


def test_items_may_come_in_any_order():
    text = _result(items=[{"index": 2, "score": 40, "reason": ""}, {"index": 1, "score": 0, "reason": ""}])
    assert [item.index for item in parse_result(text, RUBRIC).items] == [1, 2]


@pytest.mark.parametrize(
    "text",
    [
        "```json\n" + _result() + "\n```",
        "<think>先想想 {不是 JSON}</think>\n" + _result(),
        "評分如下：" + _result() + "\n以上。",
    ],
)
def test_extract_json_from_wrapped_text(text):
    assert parse_result(text, RUBRIC).total == 82.5


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("沒有 JSON", "沒有 JSON"),
        ("{壞掉的 JSON}", "JSON 格式錯誤"),
        (_result(items="x"), "缺少 items"),
        (_result(items=[{"index": 1, "score": 61, "reason": ""}, {"index": 2, "score": 1, "reason": ""}]), "不在 0～60"),
        (_result(items=[{"index": 1, "score": -1, "reason": ""}, {"index": 2, "score": 1, "reason": ""}]), "不在 0～60"),
        (_result(items=[{"index": 1, "score": True, "reason": ""}, {"index": 2, "score": 1, "reason": ""}]), "不在 0～60"),
        (_result(items=[{"index": 3, "score": 1, "reason": ""}]), "不在 1～2"),
        (_result(items=[{"index": 1, "score": 1, "reason": ""}, {"index": 1, "score": 1, "reason": ""}]), "重複"),
        (_result(items=[{"index": 1, "score": 1, "reason": ""}]), "缺少項目 2"),
        (_result(feedback=" "), "評語"),
        (_result(confidence="very high"), "信心程度"),
        (_result(issues="一個字串"), "issues"),
    ],
)
def test_invalid_results(text, message):
    with pytest.raises(InvalidOutput, match=message):
        parse_result(text, RUBRIC)


def test_extract_json_rejects_array():
    with pytest.raises(InvalidOutput):
        extract_json("[1, 2]")


def test_parse_rubric_draft():
    from app.services.grading.prompt import parse_rubric_draft

    text = json.dumps({"items": [
        {"title": "版面｜排版", "max_points": 30, "criteria": "清楚\n整齊"},
        {"title": "內容", "max_points": 70},
    ]}, ensure_ascii=False)
    items = parse_rubric_draft(text)
    assert [(i.title, i.max_points, i.criteria) for i in items] == [("版面／排版", 30, "清楚 整齊"), ("內容", 70, "")]


@pytest.mark.parametrize("data", [
    {"items": []},
    {"items": [{"title": "a", "max_points": "十"}]},
    {"items": ["a"]},
    {"items": [{"title": "", "max_points": 10}]},
    {"items": [{"title": "a", "max_points": 0}]},
])
def test_parse_rubric_draft_rejects_bad_output(data):
    from app.services.grading.prompt import parse_rubric_draft

    with pytest.raises(InvalidOutput):
        parse_rubric_draft(json.dumps(data, ensure_ascii=False))



def test_literal_newlines_in_feedback_are_fixed():
    result = parse_result(_result(feedback="做得好。\\n\\nQ1 還要再想想。"), RUBRIC)
    assert result.feedback == "做得好。\n\nQ1 還要再想想。"
    # 已經有真的換行時不動（可能是程式碼裡的 \n）
    kept = parse_result(_result(feedback="第一行\n用 print('a\\nb') 時"), RUBRIC)
    assert "print('a\\nb')" in kept.feedback
