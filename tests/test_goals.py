import pytest
from fastapi.testclient import TestClient

import app as A
from leakroom.goals import RECOMMENDED, budget_check, parse, split
from leakroom.session import Session

c = TestClient(A.app)


@pytest.fixture(scope="module")
def sample():
    s = Session()
    s.load_sample()
    return s


def test_parse_accepts_valid_and_recommended():
    assert parse({"recommended": True}) == (RECOMMENDED, None)
    assert parse({"needs": 40, "wants": 20, "save": 40}) == ({"needs": 40, "wants": 20, "save": 40}, None)


@pytest.mark.parametrize("bad", [{"needs": 50, "wants": 30, "save": 30}, {"needs": 50, "wants": 50, "save": 0.5 + 0},
                                 {"needs": 120, "wants": -10, "save": -10}, {"needs": 100}, {"needs": True, "wants": 0, "save": 99}])
def test_parse_rejects_bad_input_with_a_message(bad):
    t, err = parse(bad)
    assert t is None and err


def test_split_buckets_add_up_to_income(sample):
    s = split(sample)
    parts = s["needs"]["amount"] + s["wants"]["amount"] + s["unclassified_spending"]["amount"] + s["save"]["amount"]
    assert parts == pytest.approx(s["avg_monthly_income"], abs=0.05)       # nothing lost or double counted
    assert s["needs"]["pct"] > s["wants"]["pct"] > 0                        # rent, loans, utilities dominate the sample persona


def test_budget_check_statuses(sample):
    s = Session(); s.load_sample(); s.budget = {"needs": 10, "wants": 10, "save": 80}
    chk = budget_check(s)
    assert chk["needs"]["status"] == "over_target" and chk["wants"]["status"] == "over_target" and chk["save"]["status"] == "below_target"
    s.budget = {"needs": 60, "wants": 30, "save": 10}
    assert budget_check(s)["save"]["status"] == "on_track"
    s.budget = None
    assert budget_check(s) is None


def test_goals_endpoint_and_summary():
    sid = c.post("/demo").json()["session_id"]
    assert c.post("/goals", json={"session_id": sid, "needs": 50, "wants": 30, "save": 30}).status_code == 400
    ok = c.post("/goals", json={"session_id": sid, "recommended": True}).json()
    assert ok["status"]["budget"] == RECOMMENDED and ok["status"]["budget_actual"]["needs"]["pct"] > 0
    from leakroom.summary import budget_summary
    assert "budget_check" in budget_summary(A.sessions[sid])
    assert c.post("/goals", json={"session_id": "nope", "recommended": True}).status_code == 400


def test_bucket_of_follows_the_category():
    from leakroom.goals import bucket_of
    assert bucket_of("Rent", "X", {}) == ("needs", "rule")
    assert bucket_of("Dining", "Taqueria Sol", {}) == ("wants", "rule")                     # specific bank category: trusted
    assert bucket_of("Merchandise", "Whole Foods", {}) == ("wants", "default")              # vague: a guess, flagged as one
    assert bucket_of("Groceries", "Whole Foods", {"Whole Foods": "Groceries"}) == ("needs", "user")
    assert bucket_of("Other", "Mystery", {"Mystery": "Other"}) == ("unclassified", "user")
    assert bucket_of("Uncategorized", "Mystery", {}) == ("unclassified", "rule")            # never guessed


def test_category_questions_only_for_vague_bank_categories():
    from leakroom.goals import VAGUE, category_questions
    s = Session(); s.load_sample()
    qs = category_questions(s)
    assert qs and all(q["category"] in VAGUE for q in qs)
    assert "Dining" not in {q["category"] for q in qs}                                      # the bank's Dining is specific enough
    assert [q["total"] for q in qs] == sorted((q["total"] for q in qs), reverse=True)       # biggest first
    s.answer({qs[0]["payee"]: "Other"})                                                     # even "Other" must not be asked again
    assert qs[0]["payee"] not in {q["payee"] for q in category_questions(s)}


def test_category_answer_changes_the_data_everywhere():
    from leakroom.goals import category_questions
    s = Session(); s.load_sample()
    before = split(s)
    s.answer({"Whole Foods": "Groceries"})
    cats = dict(s.con.execute("SELECT merchant, category FROM spending WHERE merchant='Whole Foods' GROUP BY 1, 2").fetchall())
    assert cats == {"Whole Foods": "Groceries"}                                              # SQL and charts see it, not just the budget
    after = split(s)
    assert after["needs"]["amount"] > before["needs"]["amount"] and after["wants"]["amount"] < before["wants"]["amount"]
    assert after["still_assumed_from_category"]["amount_per_month"] < before["still_assumed_from_category"]["amount_per_month"]
    assert after["save"]["amount"] == before["save"]["amount"]                               # total spending is unchanged
    assert "Whole Foods" not in {q["payee"] for q in category_questions(s)}


def test_status_carries_category_questions_and_answers_use_the_existing_route():
    sid = c.post("/demo").json()["session_id"]
    st = c.post("/goals", json={"session_id": sid, "recommended": True}).json()["status"]
    first = st["category_questions"][0]["payee"]
    ok = c.post("/answer", json={"session_id": sid, "answers": {first: "Shopping"}}).json()
    assert first not in {q["payee"] for q in ok["status"]["category_questions"]}


def test_parse_limits_validates_category_and_amount():
    from leakroom.goals import parse_limits
    known = {"Dining", "Groceries"}
    assert parse_limits({"Dining": 300}, known) == ({"Dining": 300.0}, None)
    assert parse_limits({}, known) == ({}, None)                                   # empty clears
    for bad in ({"Banana": 10}, {"Dining": 0}, {"Dining": -5}, {"Dining": "lots"}, {"Dining": True}, {"Dining": 9e9}):
        t, err = parse_limits(bad, known)
        assert t is None and err


def test_limits_check_over_and_within():
    s = Session(); s.load_sample()
    s.category_limits = {"Dining": 100, "Rent": 5000}
    r = {x["category"]: x for x in __import__("leakroom.goals", fromlist=["x"]).limits_check(s)["limits"]}
    assert r["Dining"]["status"] == "over_limit" and r["Dining"]["difference_per_month"] > 0 and r["Dining"]["months_over_limit"]
    assert r["Rent"]["status"] == "within_limit" and r["Rent"]["months_over_limit"] == []
    assert r["Dining"]["avg_monthly_spending"] == pytest.approx(
        sum(m["spent"] for m in r["Dining"]["months"] if m["fully_covered"]) / 5, abs=0.01)    # 5 fully covered sample months


def test_goals_endpoint_saves_limits_and_bad_input_changes_nothing():
    sid = c.post("/demo").json()["session_id"]
    ok = c.post("/goals", json={"session_id": sid, "recommended": True, "limits": {"Dining": 300}}).json()
    assert ok["status"]["limits"] == {"Dining": 300.0} and ok["status"]["category_spend"][0]["avg_monthly"] > 0
    bad = c.post("/goals", json={"session_id": sid, "needs": 10, "wants": 10, "save": 80, "limits": {"Banana": 5}})
    assert bad.status_code == 400
    st = c.post("/goals", json={"session_id": sid, "recommended": True}).json()["status"]   # limits omitted: unchanged
    assert st["limits"] == {"Dining": 300.0} and st["budget"] == {"needs": 50, "wants": 30, "save": 20}
    assert c.post("/goals", json={"session_id": sid, "recommended": True, "limits": {}}).json()["status"]["limits"] == {}
    from leakroom.summary import budget_summary
    A.sessions[sid].category_limits = {"Dining": 300.0}
    assert "category_limits" in budget_summary(A.sessions[sid])
