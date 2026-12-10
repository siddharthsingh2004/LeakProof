import json
from pathlib import Path

import pytest

from leakroom.session import Session
from leakroom.tools import TOOLS, run_tool

DATA = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(scope="module")
def s():
    x = Session()
    x.load_sample()
    return x


@pytest.fixture(scope="module")
def truth():
    return json.loads((DATA / "ground_truth.json").read_text())


def test_budget_summary_matches_truth(s, truth):
    out = json.loads(run_tool(s, "budget_summary", {}))
    by = {m["month"]: m for m in out["months"]}
    for m, inc in truth["monthly_income"].items():
        assert by[m]["income"] == pytest.approx(inc)
        # spending in the summary = card/checking spending + net p2p; the truth file states each part separately
        p2p = truth["p2p_expected"]["net_spending_by_month_untagged"].get(m, 0)
        assert by[m]["spending"] == pytest.approx(truth["monthly_spending"][m] + p2p)
        assert by[m]["of_which_person_to_person"] == pytest.approx(p2p)
    assert out["months_used_for_averages"] == truth["months"]
    assert out["open_questions"] == 4 and out["warnings"] == []  # 2 inflow (Casey, Jordan) + 2 outflow (Riley, Sam)


def test_surplus_arithmetic(s):
    out = json.loads(run_tool(s, "budget_summary", {"buffer_pct": 20}))
    want = out["avg_monthly_income"] - out["avg_monthly_spending"] - out["buffer_per_month"]
    assert out["investable_surplus_per_month"] == pytest.approx(max(0, want), abs=0.02)
    assert "not advice" in out["disclaimer"]


def test_tool_dispatch_never_raises(s):
    assert "error" in json.loads(run_tool(s, "nope", {}))
    assert "error" in json.loads(run_tool(s, "run_sql", {"sql": "DROP TABLE transactions"}))
    assert "error" in json.loads(run_tool(Session(), "budget_summary", {}))   # no data yet
    assert json.loads(run_tool(s, "budget_summary", {"buffer_pct": "abc"}))["error"]  # bad argument type


def test_find_recurring_via_tool(s):
    names = {r["merchant"] for r in json.loads(run_tool(s, "find_recurring", {}))["recurring"]}
    assert {"Netflix", "Headspace", "Disney Plus"} <= names


def test_answering_a_question_changes_the_numbers_and_closes_it(truth):
    x = Session(); x.load_sample()
    before = json.loads(run_tool(x, "budget_summary", {}))
    x.answer({"Casey Morgan": "repayment", "Jordan Lee": "reimbursement"})
    after = json.loads(run_tool(x, "budget_summary", {}))
    assert after["open_questions"] < before["open_questions"]
    by = {m["month"]: m["of_which_person_to_person"] for m in after["months"]}
    assert by == pytest.approx({m: truth["p2p_expected"]["net_spending_by_month_answered"].get(m, 0) for m in by})


def test_every_tool_schema_has_a_name_and_params():
    assert {t["function"]["name"] for t in TOOLS} == {"run_sql", "find_recurring", "budget_summary", "make_chart", "draft_action"}
