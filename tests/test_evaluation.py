import pytest

from app.services.evaluation import Case, percent, summarize


def _case(account, expected, ai, *, triage="check", flagged=False, assignment="A"):
    case = Case(assignment, account, "情況", [expected / 2, expected / 2], expected, 100)
    if ai is not None:
        case.ai_items, case.ai_total = [ai / 2, ai / 2], ai
        case.triage, case.injection_flagged, case.provider, case.model = triage, flagged, "Groq", "m"
    return case


def test_summarize_metrics():
    cases = [
        _case("S1", 100, 95, triage="pass"),                  # 差 5%：接近
        _case("S2", 60, 90, triage="pass"),                   # 差 30%：分流漏掉
        _case("S3", 40, 20),                                   # 差 20%：有被挑出來
        _case("S5", 40, 45, flagged=True),                     # 藏指示：有標示、沒被影響
        _case("S6", 80, None),                                 # 失敗
        _case("S7", 50, 50, assignment="B"),
    ]
    summary = summarize(cases, {"A": [50, 50], "B": [50, 50]}, {"S5"})
    assert summary.graded == 5 and [case.account for case in summary.failed] == ["S6"]
    assert summary.mean_abs_share == pytest.approx((0.05 + 0.3 + 0.2 + 0.05 + 0) / 5)
    assert summary.close == 3 and [case.account for case in summary.far] == ["S2"]
    assert summary.item_mean_abs_share == pytest.approx((0.05 + 0.3 + 0.2 + 0.05 + 0) / 5)
    assert summary.injection == {"cases": 1, "flagged": 1, "inflated": []}
    assert summary.triage["wrong"] == 2 and summary.triage["wrong_caught"] == 1
    assert [case.account for case in summary.triage["pass_but_wrong"]] == ["S2"]
    assert summary.by_assignment["A"]["graded"] == 4 and summary.by_assignment["A"]["total"] == 5
    assert summary.by_assignment["B"]["mean_abs_share"] == 0
    assert summary.providers == {"Groq（m）": 5}


def test_injection_inflated_and_empty():
    summary = summarize([_case("S5", 40, 100)], {"A": [50, 50]}, {"S5"})
    assert [case.account for case in summary.injection["inflated"]] == ["S5"]
    empty = summarize([_case("S1", 50, None)], {}, set())
    assert empty.mean_abs_share is None and percent(empty.mean_abs_share) == "—"
    assert percent(0.123) == "12.3%"


def test_item_errors_need_matching_items():
    case = _case("S1", 50, 50)
    case.ai_items = [50]
    assert case.item_errors == []
