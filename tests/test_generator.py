"""Checks that the synthetic files are internally consistent and contain the planted answers."""
import csv
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

# Peel the last two fields (amount, running balance) off the right; the date is everything
# before the first comma. Whatever is in between is the description, quotes and commas included.
TAIL = re.compile(r'^(\d\d/\d\d/\d{4}),(.*?),("[^"]*"|[^,"]*),("[^"]*"|[^,"]*)$')


def num(s: str) -> float:
    return float(s.strip('"').replace(",", ""))


def setup_module():
    subprocess.run([sys.executable, str(ROOT / "scripts" / "generate_synthetic.py")], check=True, capture_output=True)


def checking_rows():
    lines = (DATA / "synthetic_checking.csv").read_bytes().decode().split("\r\n")
    start = lines.index("Date,Description,Amount,Running Bal.")
    rows = []
    for ln in lines[start + 1:]:
        if ln:
            m = TAIL.match(ln)
            assert m, f"unparseable line: {ln}"
            rows.append((m.group(1), m.group(2), m.group(3), m.group(4)))
    return lines, rows


def test_running_balance_and_summary_match():
    lines, rows = checking_rows()
    assert rows[0][2] == ""  # beginning balance row has no amount
    bal = num(rows[0][3])
    credits = debits = 0.0
    for _, _, amt, run in rows[1:]:
        a = num(amt)
        bal = round(bal + a, 2)
        assert abs(bal - num(run)) < 0.005
        credits += a if a > 0 else 0
        debits += a if a < 0 else 0
    assert f'Total credits,,{num(lines[2].split(",,")[1]):,.2f}' == f"Total credits,,{credits:,.2f}"
    assert abs(num(lines[3].split(",,")[1]) - debits) < 0.005
    assert abs(num(lines[4].split(",,")[1]) - bal) < 0.005


def test_naive_csv_parser_really_breaks_on_checking():
    # This is the trap: if python's csv module can read it cleanly, we are not reproducing the bank.
    lines, _ = checking_rows()
    bad = [r for r in csv.reader(lines[7:]) if r and len(r) != 4]
    assert bad, "expected the comma-in-memo row to split into >4 fields"


def test_card_payments_appear_in_both_files_with_same_amount():
    truth = json.loads((DATA / "ground_truth.json").read_text())
    card = list(csv.DictReader((DATA / "synthetic_card.csv").open()))
    card_credits = Counter(round(float(r["Credit"]), 2) for r in card if r["Credit"] and "PYMT" in r["Description"])
    _, rows = checking_rows()
    chk = Counter(round(-num(r[2]), 2) for r in rows[1:] if "CAPITAL ONE" in r[1])
    assert card_credits == chk
    assert len(truth["card_payment_pairs"]) == 5


def test_planted_items_present():
    truth = json.loads((DATA / "ground_truth.json").read_text())
    card = list(csv.DictReader((DATA / "synthetic_card.csv").open()))
    same_day = Counter((r["Transaction Date"], r["Description"], r["Debit"]) for r in card if r["Debit"])
    dupes = [k for k, v in same_day.items() if v > 1]
    assert ("2026-08-09", "TST* LUNA PIZZERIA", "38.40") in dupes
    assert any("TRANSIT" in k[1] for k in dupes)  # the legit-repeat decoy exists too
    assert any(r["Debit"] == "1249.99" for r in card)
    assert any(r["Description"] == "ANNUAL MEMBER FEE" for r in card)
    assert truth["forgotten_subscription"] == "Headspace" and truth["price_hike"] == "Disney Plus"
    assert truth["unpaid_card_balance_at_end"] > 0
    assert len(truth["subscriptions"]) == 7
    # card export is newest first
    dates = [r["Transaction Date"] for r in card]
    assert dates == sorted(dates, reverse=True)


def test_double_counting_trap_is_large():
    truth = json.loads((DATA / "ground_truth.json").read_text())
    for m, true_spend in truth["monthly_spending"].items():
        assert truth["monthly_naive_outflow_double_counted"][m] > true_spend * 1.2
