import pytest

from app.services.importer import import_sample
from app.services.rubric import (
    TEMPLATE,
    RubricError,
    RubricItem,
    format_rubric_text,
    load_rubric,
    parse_rubric_text,
    save_rubric,
    total_points,
)


def test_parse_with_both_separators_and_comments():
    items = parse_rubric_text("# 註解\n\n完成度｜40｜要求都完成\n正確性 | 50分 | 結果正確\n呈現|10")
    assert items == [
        RubricItem("完成度", 40, "要求都完成"),
        RubricItem("正確性", 50, "結果正確"),
        RubricItem("呈現", 10, ""),
    ]
    assert total_points(items) == 100


def test_criteria_may_contain_separator():
    assert parse_rubric_text("SQL｜20｜使用 a|b 運算子")[0].criteria == "使用 a|b 運算子"


def test_template_is_valid():
    assert total_points(parse_rubric_text(TEMPLATE)) == 100


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "至少"),
        ("只有名稱", "第 1 行少了配分"),
        ("｜10", "第 1 行沒有項目名稱"),
        ("A｜十分", "不是數字"),
        ("A｜0", "大於 0"),
        ("A｜2000", "大於 0"),
        ("\n".join(f"項目{i}｜1" for i in range(21)), "最多 20"),
    ],
)
def test_parse_errors(text, message):
    with pytest.raises(RubricError, match=message):
        parse_rubric_text(text)


def test_format_round_trip():
    items = [RubricItem("A", 12.5, "說明"), RubricItem("B", 30, "")]
    assert format_rubric_text(items) == "A｜12.5｜說明\nB｜30"
    assert parse_rubric_text(format_rubric_text(items)) == items


def test_save_and_load(db, uploads_dir):
    assignment_id = import_sample(db, uploads_dir)
    assert load_rubric(db, assignment_id) == []
    save_rubric(db, assignment_id, "做一個網頁", [RubricItem("A", 60), RubricItem("B", 40, "x")])
    save_rubric(db, assignment_id, "  ", [RubricItem("C", 10)])
    assert load_rubric(db, assignment_id) == [RubricItem("C", 10)]
    with db.connect() as conn:
        assert conn.execute("SELECT instructions FROM assignments WHERE id = ?", (assignment_id,)).fetchone()[0] is None
