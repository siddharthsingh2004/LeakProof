import json
from collections import Counter
from pathlib import Path

from leakroom.normalize import normalize, load_duckdb, detect_layout, UnknownLayout
import pytest

DATA = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(scope="module")
def result():
    files = [(p.name, p.read_bytes().decode()) for p in (DATA / "synthetic_checking.csv", DATA / "synthetic_card.csv")]
    return normalize(files)


@pytest.fixture(scope="module")
def truth():
    return json.loads((DATA / "ground_truth.json").read_text())


def key(account, date, amount, desc):
    return (account, str(date), round(amount, 2), desc)


def test_row_count_and_no_skipped_lines(result, truth):
    rows, rep = result
    assert rep.skipped_lines == 0
    assert len(rows) == len(truth["transactions"])


def test_every_kind_matches_ground_truth(result, truth):
    rows, _ = result
    want = {key(t["account"], t["date"], t["amount"], t["description_raw"]): t["kind"] for t in truth["transactions"]}
    wrong = [(r.description_raw, r.kind, want[key(r.account, r.date, r.amount, r.description_raw)])
             for r in rows if r.kind != want[key(r.account, r.date, r.amount, r.description_raw)]]
    assert wrong == []


def test_monthly_spending_matches_truth(result, truth):
    con = load_duckdb(result[0])
    got = dict(con.execute("""SELECT strftime(date,'%Y-%m'), round(-sum(amount),2) FROM transactions
                              WHERE kind IN ('spend','fee','refund') GROUP BY 1 ORDER BY 1""").fetchall())
    assert got == pytest.approx(truth["monthly_spending"])


def test_card_payments_all_matched(result):
    _, rep = result
    assert rep.card_payments["matched"] == 5 and not rep.warnings


def test_entity_matching_against_truth(result, truth):
    rows, _ = result
    want = {key(t["account"], t["date"], t["amount"], t["description_raw"]): t["merchant"] for t in truth["transactions"]}
    # Merchants we promise to unify. (Corner Market is two unrelated strings: left for the LLM step.)
    for name in ("Netflix", "Disney Plus", "Wellhub", "Spotify", "Headspace", "DoorDash", "Whole Foods"):
        got = Counter(r.merchant for r in rows if want[key(r.account, r.date, r.amount, r.description_raw)] == name)
        assert list(got) == [name], (name, got)


def test_unknown_layout_raises():
    with pytest.raises(UnknownLayout):
        detect_layout("Foo,Bar,Baz\n1,2,3\n")


def _p2p_by_month(rows):
    got = {}
    for r in rows:
        if r.kind == "p2p" or r.merchant in ("Jordan Lee", "Casey Morgan", "Riley Chen", "Sam Patel"):
            m = f"{r.date.year}-{r.date.month:02d}"
            got[m] = got.get(m, 0) - r.spend_amount
    return {m: round(v, 2) for m, v in sorted(got.items()) if abs(v) > 0.001}


def _files():
    return [(p.name, p.read_bytes().decode()) for p in (DATA / "synthetic_checking.csv", DATA / "synthetic_card.csv")]


def test_p2p_untagged_matches_truth_and_asks_about_casey_and_jordan(truth):
    rows, rep = normalize(_files())
    assert _p2p_by_month(rows) == truth["p2p_expected"]["net_spending_by_month_untagged"]
    asked = {q["payee"] for q in rep.questions if q["type"] == "inflow_role"}
    assert asked == set(truth["p2p_expected"]["open_inflow_question_payees"])


def test_p2p_answers_match_truth_and_close_the_questions(truth):
    rows, rep = normalize(_files(), tags={"Casey Morgan": "repayment", "Jordan Lee": "reimbursement"})
    assert _p2p_by_month(rows) == truth["p2p_expected"]["net_spending_by_month_answered"]
    assert not [q for q in rep.questions if q["type"] == "inflow_role"]


def test_income_and_not_spending_tags():
    rows, _ = normalize(_files(), tags={"Sam Patel": "not_spending", "Casey Morgan": "income"})
    assert all(r.spend_amount == 0 for r in rows if r.merchant == "Sam Patel")
    assert next(r for r in rows if r.merchant == "Casey Morgan").kind == "income"


def test_checking_rows_get_categories_and_unknowns_say_so(result):
    rows, _ = result
    by = {r.merchant: r.category for r in rows if r.account == "checking" and r.kind == "spend"}
    assert by["Parkview Properties"] == "Rent" and by["Navient"] == "Student loan"
    assert by["City Power And Light"] == "Utilities" and by["Fibernet Comm"] == "Internet & phone"
    assert all(r.category for r in rows if r.kind in ("spend", "fee"))   # nothing blank: unknown is 'Uncategorized'
