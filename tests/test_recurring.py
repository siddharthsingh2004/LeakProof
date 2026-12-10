import json
from pathlib import Path

import pytest

from leakroom.normalize import load_duckdb, normalize
from leakroom.recurring import find_recurring

DATA = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(scope="module")
def out():
    rows, _ = normalize([(p.name, p.read_bytes().decode()) for p in (DATA / "synthetic_checking.csv", DATA / "synthetic_card.csv")])
    return {r["merchant"]: r for r in find_recurring(load_duckdb(rows))["recurring"]}


@pytest.fixture(scope="module")
def truth():
    return json.loads((DATA / "ground_truth.json").read_text())


def test_all_planted_subscriptions_found_and_nothing_extra(out, truth):
    subs = {m for m, r in out.items() if r["type"] == "subscription"}
    assert subs == {s["merchant"] for s in truth["subscriptions"]}


def test_every_planted_subscription_is_monthly_and_active(out, truth):
    for s in truth["subscriptions"]:
        r = out[s["merchant"]]
        assert r["cadence"] == "monthly" and r["still_active"] and r["charges"] == 5
        assert r["latest_amount"] == s["amounts"][-1]


def test_only_the_price_hike_is_flagged(out, truth):
    hiked = {m for m, r in out.items() if r["price_change"]}
    assert hiked == {truth["price_hike"]}
    pc = out[truth["price_hike"]]["price_change"]
    assert (pc["from"], pc["to"], pc["charges_at_new_price"]) == (9.99, 15.49, 3)


def test_habits_are_not_subscriptions(out):
    for habit in ("Transit", "Whole Foods", "DoorDash", "Uber", "Trader Joe's", "Amazon"):
        assert habit not in out


def test_fixed_bills_found_in_checking(out):
    assert out["Parkview Properties"]["type"] == "bill" and out["Parkview Properties"]["amount_pattern"] == "fixed"  # 1450 -> 1451.25 is inside the 3% band
    assert out["Navient"]["amount_pattern"] == "fixed"
    assert out["City Power And Light"]["amount_pattern"] == "variable"


def test_cost_math(out):
    assert out["Netflix"]["monthly_cost"] == 15.49 and out["Netflix"]["annual_cost"] == round(15.49 * 12, 2)


def test_two_charges_are_low_confidence_only_when_monthly_and_identical():
    import duckdb
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE transactions (txn_id VARCHAR, date DATE, merchant VARCHAR, amount DOUBLE, kind VARCHAR, spend_amount DOUBLE, account VARCHAR)")
    rows = [("1", "2026-09-10", "Gym", -16.32), ("2", "2026-10-10", "Gym", -16.32),        # monthly, identical
            ("3", "2026-09-10", "Shop", -20.00), ("4", "2026-10-10", "Shop", -35.00),       # monthly, different amounts
            ("5", "2026-10-01", "Cafe", -4.00), ("6", "2026-10-08", "Cafe", -4.00)]        # weekly, identical
    for i, d, m, a in rows:
        con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?,?)", [i, d, m, a, "spend", a, "card"])
    got = {r["merchant"]: r for r in find_recurring(con)["recurring"]}
    assert set(got) == {"Gym"} and got["Gym"]["confidence"].startswith("low")


def test_tool_gives_the_bills_total_so_the_model_never_adds(out):
    rows, _ = normalize([(p.name, p.read_bytes().decode()) for p in (DATA / "synthetic_checking.csv", DATA / "synthetic_card.csv")])
    res = find_recurring(load_duckdb(rows))
    assert res["total_monthly_active_bills"] == round(sum(r["monthly_cost"] for r in res["recurring"] if r["type"] == "bill" and r["still_active"]), 2)
