from datetime import date
from pathlib import Path

import pytest

import leakroom.alerts as AL
from leakroom.session import Session

DATA = Path(__file__).resolve().parent.parent / "data"
CARD = (DATA / "synthetic_card.csv").read_text()


def sample(**kw) -> Session:
    s = Session(); s.load_sample()
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def mtd(s, cat, first="2026-10-01", last="2026-10-28"):
    return float(s.con.execute("SELECT coalesce(sum(spent),0) FROM spending WHERE category=? AND date BETWEEN ? AND ?", [cat, first, last]).fetchone()[0])


def by_kind(alerts, kind):
    return [a for a in alerts if a["kind"] == kind]


def test_as_of_is_the_last_day_every_account_has_data():
    assert AL.as_of_date(sample()) == date(2026, 10, 28)            # checking runs to 10-31, the card only to 10-28


def test_limit_over_matches_independent_sql():
    s = sample(category_limits={"Dining": 300.0})
    a = by_kind(s.alerts(), "category_limit")[0]
    assert a["severity"] == "over" and a["spent_so_far"] > 300
    assert a["spent_so_far"] == pytest.approx(mtd(s, "Dining"), abs=0.01)
    assert f"${a['spent_so_far'] - 300:,.2f} over" in a["detail"] and "through 2026-10-28" in a["detail"]


def test_no_alert_when_comfortably_under_a_limit():
    assert by_kind(sample(category_limits={"Dining": 5000.0}).alerts(), "category_limit") == []


def test_heads_up_near_the_limit():
    s = sample(); spent = mtd(s, "Dining")
    s.category_limits = {"Dining": round(spent / 0.9, 2)}            # 90% used
    a = by_kind(s.alerts(), "category_limit")[0]
    assert a["severity"] == "warning" and 85 < a["percent_of_limit"] < 95


def test_fixed_bills_never_get_a_pace_alert():
    s = sample(category_limits={"Rent": 5000.0})                    # 1,450 paid on the 1st must not be read as a rate
    assert by_kind(s.alerts(), "category_limit") == []


def test_pace_alert_for_everyday_spending_early_in_the_month():
    lines = CARD.splitlines()
    early = "\n".join([lines[0], *[l for l in lines[1:] if l.split(",")[0] <= "2026-10-12"]]) + "\n"
    s = Session(); s.load([("card.csv", early)])
    spent = mtd(s, "Dining", last="2026-10-12")
    n = s.con.execute("SELECT count(*) FROM spending WHERE category='Dining' AND date >= '2026-10-01'").fetchone()[0]
    assert n >= AL.MIN_CHARGES_FOR_PACE and spent > 0
    s.category_limits = {"Dining": round(spent * 1.8, 2)}           # 55% used, but 12 days in
    a = by_kind(s.alerts(), "category_limit")[0]
    assert a["severity"] == "warning" and a["percent_of_limit"] < 60
    assert a["projected_month_total"] == pytest.approx(spent / 12 * 31, abs=0.02)
    assert a["projected_month_total"] > s.category_limits["Dining"]


def test_bucket_goal_alerts_use_the_latest_complete_month_and_say_why():
    s = sample(budget={"needs": 30, "wants": 20, "save": 50})
    kinds = {a["bucket"]: a for a in by_kind(s.alerts(), "bucket_goal")}
    assert set(kinds) == {"needs", "save"} and kinds["needs"]["month"] == "2026-10"      # wants (about 16%) is under its 20%
    assert kinds["save"]["actual_percent"] < 50 and "fell short" in kinds["save"]["title"] and "was $" in kinds["save"]["detail"]
    assert by_kind(sample(budget={"needs": 60, "wants": 30, "save": 10}).alerts(), "bucket_goal") == []


def test_price_rise_alert_and_its_window(monkeypatch):
    a = by_kind(sample().alerts(), "price_change")
    assert [x["merchant"] for x in a] == ["Disney Plus"] and (a[0]["from"], a[0]["to"]) == (9.99, 15.49)
    assert "$66.00 more a year" in a[0]["detail"]
    monkeypatch.setattr(AL, "PRICE_WINDOW", 30)                     # a rise from long ago is not news
    assert by_kind(sample().alerts(), "price_change") == []


def test_alerts_sorted_worst_first_and_never_invented_without_data():
    s = sample(category_limits={"Dining": 300.0, "Rent": 1500.0}, budget={"needs": 30, "wants": 20, "save": 50})
    sev = [a["severity"] for a in s.alerts()]
    assert sev == sorted(sev, key=lambda x: AL.ORDER[x]) and sev[0] == "over"
    assert Session().alerts() == []


def test_cache_follows_goals_and_limits_and_reaches_summary_and_status():
    s = sample()
    first = s.alerts()
    assert s.alerts() is first                                      # unchanged inputs: no recompute
    s.category_limits = {"Dining": 300.0}
    assert s.alerts() is not first and by_kind(s.alerts(), "category_limit")
    from leakroom.summary import budget_summary
    assert budget_summary(s)["alerts"] == s.alerts() == s.status()["alerts"]
