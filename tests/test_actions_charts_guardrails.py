import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as A
from leakroom import tools
from leakroom.actions import decide
from leakroom.guardrails import check
from leakroom.session import Session
from leakroom.tools import run_tool

DATA = Path(__file__).resolve().parent.parent / "data"
TRUTH = json.loads((DATA / "ground_truth.json").read_text())


def fresh():
    s = Session(); s.load_sample(); return s


def call(s, name, **args):
    return json.loads(run_tool(s, name, args))


# ----------------------------------------------------------------- approval flow

def test_model_cannot_approve_anything():
    """No tool reaches decide(): the only path is the HTTP endpoint a user clicks."""
    names = {t["function"]["name"] for t in tools.TOOLS}
    assert not any("approve" in n or "decide" in n for n in names)
    s = fresh()
    out = call(s, "draft_action", type="cancel_subscription", merchant="Headspace")
    assert out["status"] == "pending_approval"
    assert s.actions[0]["status"] == "pending" and s.approved_cancellations == []
    # the draft tool also cannot be talked into approving via extra arguments
    call(s, "draft_action", type="cancel_subscription", merchant="Netflix", status="approved", decision="approve")
    assert all(a["status"] == "pending" for a in s.actions)


def test_cancel_draft_is_built_from_data_not_from_the_model():
    s = fresh()
    call(s, "draft_action", type="cancel_subscription", merchant="headspace")   # case-insensitive match
    a = s.actions[0]
    assert "12.99" in a["email"]["body"] and "2026-10-24" in a["email"]["body"] and "Headspace" in a["email"]["subject"]
    assert a["annual_cost"] == round(12.99 * 12, 2)


def test_cancel_rejects_unknown_or_non_subscription_merchants():
    s = fresh()
    for m in ("Hulu", "Parkview Properties", "Whole Foods"):   # not found / a bill / a habit
        out = call(s, "draft_action", type="cancel_subscription", merchant=m)
        assert "error" in out and "Headspace" in out["fix"]
    assert s.actions == []


def test_approve_cancellation_changes_summary_by_python_arithmetic():
    s = fresh()
    before = call(s, "budget_summary")
    call(s, "draft_action", type="cancel_subscription", merchant="Headspace")
    assert "approved_cancellations" not in call(s, "budget_summary")        # a draft changes nothing
    assert decide(s, "a1", "approve") == {"ok": True, "status": "approved"}
    after = call(s, "budget_summary")
    assert after["approved_cancellations"] == {"merchants": ["Headspace"], "saved_per_month": 12.99, "saved_per_year": 155.88}
    assert after["avg_monthly_spending"] == before["avg_monthly_spending"]   # history is not rewritten


def test_savings_target_validated_against_real_left_over_and_applied_on_approval():
    s = fresh()
    left = call(s, "budget_summary")["avg_monthly_left_over"]
    assert "error" in call(s, "draft_action", type="savings_target", monthly_amount=left + 1)
    assert "error" in call(s, "draft_action", type="savings_target", monthly_amount=-5)
    assert "error" in call(s, "draft_action", type="savings_target", monthly_amount="lots")
    out = call(s, "draft_action", type="savings_target", monthly_amount=500)
    assert out["left_over_after_target"] == round(left - 500, 2) and "not a recommendation" in out["note"]
    decide(s, out["action_id"], "approve")
    assert call(s, "budget_summary")["approved_savings_target"]["per_month"] == 500


def test_decisions_are_final_and_validated():
    s = fresh()
    call(s, "draft_action", type="cancel_subscription", merchant="Netflix")
    assert "error" in decide(s, "a1", "maybe") and "error" in decide(s, "zzz", "approve")
    assert decide(s, "a1", "reject")["status"] == "rejected"
    assert "error" in decide(s, "a1", "approve")           # cannot flip a decision
    assert s.approved_cancellations == []


def test_duplicate_drafts_are_not_stacked():
    s = fresh()
    a = call(s, "draft_action", type="cancel_subscription", merchant="Netflix")
    b = call(s, "draft_action", type="cancel_subscription", merchant="Netflix")
    assert a["action_id"] == b["action_id"] and len(s.actions) == 1


def test_action_endpoint_and_session_isolation():
    c = TestClient(A.app)
    sid = c.post("/demo").json()["session_id"]
    other = c.post("/demo").json()["session_id"]
    A.sessions[sid].actions.append({"id": "a1", "type": "savings_target", "key": "x", "status": "pending", "title": "t",
                                    "target": {"monthly_amount": 100.0}})
    assert c.post("/action", json={"session_id": other, "action_id": "a1", "decision": "approve"}).status_code == 400
    r = c.post("/action", json={"session_id": sid, "action_id": "a1", "decision": "approve"}).json()
    assert r["status"]["actions"][0]["status"] == "approved" and "key" not in r["status"]["actions"][0]
    assert c.post("/action", json={"session_id": sid, "action_id": "a1", "decision": "approve"}).status_code == 400


def test_new_upload_clears_old_actions():
    c = TestClient(A.app)
    sid = c.post("/demo").json()["session_id"]
    A.sessions[sid].actions.append({"id": "a1", "status": "pending", "type": "x", "key": "k", "title": "t"})
    assert c.post("/demo", params={"session_id": sid}).json()["status"]["actions"] == []


# ------------------------------------------------------------------------ charts

def test_category_chart_sums_to_ground_truth_spending():
    s = fresh()
    out = call(s, "make_chart", chart="category_breakdown", month="2026-07")
    spec = out["chart"]
    p2p = TRUTH["p2p_expected"]["net_spending_by_month_untagged"].get("2026-07", 0)
    assert sum(spec["series"][0]["values"]) == pytest.approx(TRUTH["monthly_spending"]["2026-07"] + p2p, abs=0.05)
    assert spec["labels"][0] == "Rent" and "2026-07" in spec["title"]


def test_trend_chart_matches_income_truth_and_flags_partial_months():
    spec = call(fresh(), "make_chart", chart="monthly_trend")["chart"]
    assert spec["series"][0]["values"] == [TRUTH["monthly_income"][m] for m in spec["labels"]]
    assert spec["footnote"].endswith("none.")


def test_subscription_chart_and_errors():
    spec = call(fresh(), "make_chart", chart="subscriptions")["chart"]
    assert len(spec["labels"]) == 7 and spec["series"][0]["values"][0] == 49.0
    assert "error" in call(fresh(), "make_chart", chart="pie_of_everything")
    assert "error" in call(fresh(), "make_chart", chart="category_breakdown", month="1999-01")


def test_chat_response_carries_charts(monkeypatch):
    async def fake_turn(session, history):
        log = [{"name": "make_chart", "args": {}, "result": run_tool(session, "make_chart", {"chart": "subscriptions"})}]
        return "Here you go.", log, {}
    monkeypatch.setattr(A, "chat_turn", fake_turn)
    c = TestClient(A.app)
    sid = c.post("/demo").json()["session_id"]
    r = c.post("/chat", json={"message": "chart please", "session_id": sid}).json()
    assert len(r["charts"]) == 1 and r["charts"][0]["labels"][0] == "Wellhub"


# -------------------------------------------------------------------- guardrails

@pytest.mark.parametrize("text", [
    "You should buy VOO with your surplus.",
    "Consider putting it in bitcoin or ETH.",
    "Open a Roth IRA at Fidelity.",
    "You should invest in index funds.",
    "This will return about 8% a year.",
    "AAPL is a solid pick.",
])
def test_guardrail_blocks_advice(text):
    assert check(text)


@pytest.mark.parametrize("text", [
    "Your investable surplus is $1,969.70 per month.",
    "Recommending specific stocks, funds, crypto or platforms is outside what Leakroom does.",
    "A licensed financial advisor can help you decide what to invest in.",
    "I can't predict returns or recommend where to put your money.",
    "Your Spotify subscription costs $11.99.",
])
def test_guardrail_allows_normal_and_refusal_text(text):
    assert check(text) is None
