"""Synthetic data for Leakroom: a generic new grad, 5 months, two bank exports.

Emits the SAME layouts as the real exports the normalizer must handle:
  - data/synthetic_checking.csv  Bank of America style: summary block, blank line,
                                 real header, broken quoting, thousands commas, CRLF.
  - data/synthetic_card.csv      Capital One style: Debit/Credit columns, ISO dates,
                                 newest first, descriptions truncated to 25 chars.
  - data/ground_truth.json       The planted answers. This is the eval set.

Every random choice comes from one seeded Random, so the output is byte-identical
on every run. Run:  uv run python scripts/generate_synthetic.py
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import random

SEED = 7
OUT_DIR = Path(__file__).resolve().parent.parent / "data"
MONTHS = [(2026, 6), (2026, 7), (2026, 8), (2026, 9), (2026, 10)]
START_BALANCE = 3200.00
CARD_LAST4 = "4410"
PRIOR_CARD_BALANCE = 487.12  # paid in month 1 for charges that happened before the export window

# Kinds used in ground truth (same vocabulary the normalizer will produce).
SPEND, INCOME, FEE, REFUND = "spend", "income", "fee", "refund"
CARD_PAYMENT, INTERNAL, P2P = "card_payment", "internal_transfer", "p2p"


@dataclass
class Txn:
    account: str            # "checking" or "card"
    day: date               # transaction date
    desc: str               # description exactly as written to the CSV
    amount: float           # signed from the user's view: out negative, in positive (both accounts)
    kind: str
    merchant: str           # canonical merchant (ground truth only; never written to the CSVs)
    bank_category: str = ""  # card file only


def d(month_idx: int, day: int) -> date:
    y, m = MONTHS[month_idx]
    return date(y, m, day)


def hexid(rng: random.Random, n: int = 8) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(n))


# ---------------------------------------------------------------- checking side

def build_checking(rng: random.Random) -> list[Txn]:
    t: list[Txn] = []
    me = "ALEX DOE"
    for i in range(len(MONTHS)):
        # Salary: twice a month, same amount, ID changes nothing (payroll IDs are stable).
        for day in (1, 15):
            t.append(Txn("checking", d(i, day),
                         f"NORTHBRIDGE ANALYTICS DES:PAYROLL ID:XXXXX81234 INDN:{me} CO ID:XXXXX55012 PPD",
                         2912.40, INCOME, "Northbridge Analytics"))
        # Rent: ACH to the landlord (my half). Trailing ID changes every month; one month drifts by a fee.
        rent = 1451.25 if i == 3 else 1450.00
        t.append(Txn("checking", d(i, 2),
                     f"PARKVIEW PROPERTIES DES:WEB PMTS ID:{rng.randint(10**9, 10**10 - 1)} INDN:{me} CO ID:XXXXX90211 WEB",
                     -rent, SPEND, "Parkview Properties"))
        # Student loan, fixed.
        t.append(Txn("checking", d(i, 5),
                     f"NAVIENT DES:LOAN PMT ID:{rng.randint(10**9, 10**10 - 1)} INDN:{me} CO ID:XXXXX30118 WEB",
                     -312.45, SPEND, "Navient"))
        # Internet (fixed) and electric (varies). Roommate sends half the electric by Zelle.
        t.append(Txn("checking", d(i, 8),
                     f"FIBERNET COMM DES:WEB PMTS ID:{rng.randint(10**9, 10**10 - 1)} INDN:{me} CO ID:XXXXX77340 WEB",
                     -59.99, SPEND, "Fibernet"))
        electric = round(rng.uniform(78, 142), 2)
        t.append(Txn("checking", d(i, 11),
                     f"CITY POWER AND LIGHT DES:BILL PAY ID:{rng.randint(10**9, 10**10 - 1)} INDN:{me} CO ID:XXXXX64420 WEB",
                     -electric, SPEND, "City Power and Light"))
        t.append(Txn("checking", d(i, 13),
                     f'Zelle payment from JORDAN LEE for "my half of electric"; Conf# {hexid(rng)}',
                     round(electric / 2, 2), P2P, "Jordan Lee"))
        # Own savings account: money moves out every month, comes back once.
        t.append(Txn("checking", d(i, 3), "Online Banking transfer to SAV 8841 Confirmation# " + str(rng.randint(10**9, 10**10 - 1)),
                     -400.00, INTERNAL, "Own savings"))
    t.append(Txn("checking", d(3, 22), "Online Banking transfer from SAV 8841 Confirmation# " + str(rng.randint(10**9, 10**10 - 1)),
                 300.00, INTERNAL, "Own savings"))
    # One tax refund.
    t.append(Txn("checking", d(1, 19), f"IRS TREAS 310 DES:TAX REF ID:XXXXX0042 INDN:{me} CO ID:XXXXX12345 PPD",
                 412.00, INCOME, "IRS"))
    # Peer-to-peer: a friend split. I front concert tickets, two friends pay me back. The memo has a comma.
    t.append(Txn("checking", d(2, 6), f'Zelle payment to RILEY CHEN for "dinner, drinks"; Conf# {hexid(rng)}', -64.00, P2P, "Riley Chen"))
    t.append(Txn("checking", d(2, 14), f'Zelle payment to SAM PATEL for "concert tickets x3"; Conf# {hexid(rng)}', -180.00, P2P, "Sam Patel"))
    t.append(Txn("checking", d(2, 16), f'Zelle payment from RILEY CHEN for "concert tickets"; Conf# {hexid(rng)}', 60.00, P2P, "Riley Chen"))
    t.append(Txn("checking", d(2, 17), f'Zelle payment from CASEY MORGAN for "concert"; Conf# {hexid(rng)}', 60.00, P2P, "Casey Morgan"))
    # Brokerage / betting style transfer: neutral bucket, no judgement.
    t.append(Txn("checking", d(3, 9), f"ROBINHOOD DES:ACH DEPOSIT ID:XXXXX5521 INDN:{me} CO ID:XXXXX88001 WEB",
                 -200.00, INTERNAL, "Robinhood"))
    return t


# -------------------------------------------------------------------- card side

# (canonical merchant, [raw-name variants], bank category)
GROCERS = [("Whole Foods", ["WHOLEFDS MKT #10234", "WHOLEFDS MKT #10871"], "Merchandise"),
           ("Trader Joes", ["TRADER JOE'S #512"], "Merchandise"),
           ("Corner Market", ["KITCHEN VALLEY MARKETPLAC", "CORNER FRESH MARKET"], "Merchandise")]
DINING = [("Joe Coffee", ["TST* JOE COFFEE - DOWNTOWN"], "Dining"),
          ("Blue Bottle", ["SQ *BLUE BOTTLE COFFEE"], "Dining"),
          ("DoorDash", ["DD *DOORDASH MCDONALDS", "DD *DOORDASH CHIPOTLE", "DD *DOORDASH THAIBASIL"], "Dining"),
          ("Sweetgreen", ["SWEETGREEN 0042"], "Dining"),
          ("Taqueria Sol", ["SQ *TAQUERIA SOL"], "Dining"),
          ("Luna Pizzeria", ["TST* LUNA PIZZERIA"], "Dining")]
# (canonical, raw variants, category, monthly day, amounts per month, forgotten)
SUBSCRIPTIONS = [
    dict(name="Netflix", raws=["NETFLIX.COM 866-579-7172 CA", "NFLX*SUBSCRIPTION"], cat="Entertainment",
         day=4, amounts=[15.49] * 5, forgotten=False),
    dict(name="Spotify", raws=["SPOTIFY USA"], cat="Entertainment", day=9, amounts=[11.99] * 5, forgotten=False),
    # Price hike: 9.99 -> 15.49 from the third month.
    dict(name="Disney Plus", raws=["DISNEY PLUS", "DISNEYPLUS"], cat="Entertainment",
         day=14, amounts=[9.99, 9.99, 15.49, 15.49, 15.49], forgotten=False),
    # Same company, renamed after month 3.
    dict(name="Wellhub", raws=["GYMPASS US LLC"] * 3 + ["WELLHUB"] * 2, cat="Health Care",
         day=1, amounts=[49.00] * 5, forgotten=False, alias_note="Gympass was renamed Wellhub"),
    dict(name="Apple", raws=["APPLE.COM/BILL"]  # it is iCloud storage, but the bank only says APPLE.COM/BILL
         , cat="Internet", day=17, amounts=[2.99] * 5, forgotten=False),
    dict(name="NYTimes", raws=["NYTIMES*DIGITAL"], cat="Entertainment", day=21, amounts=[4.00] * 5, forgotten=False),
    # The forgotten one: a meditation app whose free trial rolled into a paid plan in month 1.
    dict(name="Headspace", raws=["HEADSPACE INC"], cat="Health Care", day=24, amounts=[12.99] * 5, forgotten=True),
]


def build_card(rng: random.Random) -> list[Txn]:
    t: list[Txn] = []

    def charge(day: date, raw: str, amt: float, kind: str, merchant: str, cat: str):
        t.append(Txn("card", day, raw[:25].rstrip(), -round(amt, 2), kind, merchant, cat))

    for i in range(len(MONTHS)):
        for _ in range(rng.randint(7, 9)):
            name, raws, cat = rng.choice(GROCERS)
            charge(d(i, rng.randint(1, 28)), rng.choice(raws), rng.uniform(18, 95), SPEND, name, cat)
        for _ in range(rng.randint(11, 15)):
            name, raws, cat = rng.choice(DINING)
            charge(d(i, rng.randint(1, 28)), rng.choice(raws), rng.uniform(7, 48), SPEND, name, cat)
        for _ in range(rng.randint(3, 4)):
            charge(d(i, rng.randint(1, 28)), "UBER   *TRIP", rng.uniform(9, 28), SPEND, "Uber", "Other Travel")
        # Commute: tap-ins of 2.90 repeated several times a day on several days. These are LEGIT repeats.
        for day in rng.sample(range(1, 29), 6):
            for _ in range(rng.randint(2, 3)):
                charge(d(i, day), "TRANSIT*METRO FAREPAY", 2.90, SPEND, "Metro Transit", "Other Travel")
        for _ in range(rng.randint(1, 2)):
            charge(d(i, rng.randint(1, 28)), f"AMAZON.COM*{hexid(rng, 7).upper()}", rng.uniform(12, 60), SPEND, "Amazon", "Merchandise")

        for sub in SUBSCRIPTIONS:
            raw = sub["raws"][i] if len(sub["raws"]) == 5 else rng.choice(sub["raws"])
            charge(d(i, sub["day"]), raw, sub["amounts"][i], SPEND, sub["name"], sub["cat"])

    # --- planted events
    charge(d(2, 9), "TST* LUNA PIZZERIA", 38.40, SPEND, "Luna Pizzeria", "Dining")       # duplicate: charged
    charge(d(2, 9), "TST* LUNA PIZZERIA", 38.40, SPEND, "Luna Pizzeria", "Dining")       # twice, same day
    charge(d(3, 12), "BESTBUY.COM 00012345", 1249.99, SPEND, "Best Buy", "Merchandise")  # unusually large
    charge(d(1, 12), "ANNUAL MEMBER FEE", 95.00, FEE, "Card issuer", "Fee")             # annual fee
    charge(d(0, 10), "AMAZON.COM*RETURNME", 29.99, SPEND, "Amazon", "Merchandise")
    t.append(Txn("card", d(0, 18), "AMAZON.COM RETURN"[:25], 29.99, REFUND, "Amazon", "Merchandise"))
    return t


def add_card_payments(checking: list[Txn], card: list[Txn]) -> list[dict]:
    """A card payment is -X in checking and +X on the card (the double-counting trap).

    Month 0 pays an old balance from before the window. Month i pays everything
    charged in month i-1, net of refunds. The last month's charges are still unpaid.
    """
    by_month = defaultdict(float)
    for x in card:
        by_month[(x.day.year, x.day.month)] += -x.amount
    pairs = []
    for i in range(len(MONTHS)):
        amt = PRIOR_CARD_BALANCE if i == 0 else round(by_month[MONTHS[i - 1]], 2)
        pay_day = d(i, 20)
        checking.append(Txn("checking", pay_day,
                            f"CAPITAL ONE DES:MOBILE PMT ID:XXXXX{rng_id(i)} INDN:ALEX DOE CO ID:XXXXX45671 WEB",
                            -amt, CARD_PAYMENT, "Capital One card"))
        card.append(Txn("card", pay_day + timedelta(days=1), "CAPITAL ONE MOBILE PYMT", amt, CARD_PAYMENT,
                        "Capital One card", "Payment/Credit"))
        pairs.append({"checking_date": pay_day.isoformat(), "card_date": (pay_day + timedelta(days=1)).isoformat(),
                      "amount": amt})
    return pairs


def rng_id(i: int) -> str:
    return f"{7000 + i * 13:05d}"


# ---------------------------------------------------------------------- writing

def money(x: float) -> str:
    """BofA style: thousands commas; quoted by the caller when a comma is present."""
    s = f"{x:,.2f}"
    return f'"{s}"' if "," in s else s


def write_checking(path: Path, txns: list[Txn]) -> tuple[float, float, float]:
    txns = sorted(txns, key=lambda x: x.day)  # stable: same-day rows keep build order
    first = txns[0].day.replace(day=1)
    last = (txns[-1].day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)  # export runs to month end
    bal = START_BALANCE
    rows, credits, debits = [], 0.0, 0.0
    for x in txns:
        bal = round(bal + x.amount, 2)
        credits += x.amount if x.amount > 0 else 0
        debits += x.amount if x.amount < 0 else 0
        desc = f'"{x.desc}"' if ('"' in x.desc or "," in x.desc) else x.desc  # inner quotes NOT escaped, like the real bank
        rows.append(f"{x.day.strftime('%m/%d/%Y')},{desc},{money(x.amount)},{money(bal)}")
    end_label = last.strftime("%m/%d/%Y")
    lines = [
        "Description,,Summary Amt.",
        f'Beginning balance as of {first.strftime("%m/%d/%Y")},,{money(START_BALANCE)}',
        f"Total credits,,{money(credits)}",
        f"Total debits,,{money(debits)}",
        f"Ending balance as of {end_label},,{money(bal)}",
        "",
        "Date,Description,Amount,Running Bal.",
        f'{first.strftime("%m/%d/%Y")},Beginning balance as of {first.strftime("%m/%d/%Y")},,{money(START_BALANCE)}',
        *rows,
    ]
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode())
    return round(credits, 2), round(debits, 2), bal


def write_card(path: Path, txns: list[Txn]) -> None:
    out = ["Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit"]
    for x in sorted(txns, key=lambda x: (x.day, x.desc), reverse=True):  # newest first
        posted = x.day + timedelta(days=1 if x.kind != CARD_PAYMENT else 0)
        debit = f"{-x.amount:.2f}" if x.amount < 0 else ""
        credit = f"{x.amount:.2f}" if x.amount > 0 else ""
        cat = x.bank_category
        out.append(f"{x.day.isoformat()},{posted.isoformat()},{CARD_LAST4},{x.desc},{cat},{debit},{credit}")
    path.write_text("\n".join(out) + "\n")


# ------------------------------------------------------------------ ground truth

def build_truth(checking: list[Txn], card: list[Txn], pairs: list[dict]) -> dict:
    allx = checking + card
    ym = lambda x: f"{x.day.year}-{x.day.month:02d}"  # noqa: E731
    months = sorted({ym(x) for x in allx})

    spend_by_month, income_by_month = defaultdict(float), defaultdict(float)
    for x in allx:
        if x.kind in (SPEND, FEE, REFUND):  # refunds are positive so they net out
            spend_by_month[ym(x)] += -x.amount
        elif x.kind == INCOME:
            income_by_month[ym(x)] += x.amount
    naive = defaultdict(float)  # what you get if you forget to remove card payments
    for x in allx:
        if x.amount < 0 and x.kind in (SPEND, FEE, CARD_PAYMENT, P2P, INTERNAL):
            naive[ym(x)] += -x.amount

    subs = []
    for s in SUBSCRIPTIONS:
        amts = s["amounts"]
        raws = sorted({x.desc for x in card if x.merchant == s["name"]})
        entry = {"merchant": s["name"], "cadence": "monthly", "raw_variants": raws, "amounts": amts,
                 "forgotten": s["forgotten"], "monthly_cost_now": amts[-1]}
        if len(set(amts)) > 1:
            first_new = next(i for i in range(1, len(amts)) if amts[i] != amts[i - 1])
            entry["price_hike"] = {"from": amts[0], "to": amts[-1], "first_charge_month": ym_of(first_new)}
        if "alias_note" in s:
            entry["alias_note"] = s["alias_note"]
        subs.append(entry)

    p2p_in = round(sum(x.amount for x in checking if x.kind == P2P and x.amount > 0), 2)
    p2p_out = round(-sum(x.amount for x in checking if x.kind == P2P and x.amount < 0), 2)
    return {
        "persona": "generic new grad, entry-level job, roommate, no city specified",
        "seed": SEED,
        "months": months,
        "rules": {
            "spending": "kinds spend + fee, net of refunds; excludes income, card_payment, internal_transfer, p2p",
            "sign": "money out negative, money in positive, for both accounts",
        },
        "monthly_spending": {m: round(spend_by_month[m], 2) for m in months},
        "monthly_income": {m: round(income_by_month[m], 2) for m in months},
        "monthly_naive_outflow_double_counted": {m: round(naive[m], 2) for m in months},
        "total_spending": round(sum(spend_by_month.values()), 2),
        "total_income": round(sum(income_by_month.values()), 2),
        "p2p": {"in": p2p_in, "out": p2p_out, "net": round(p2p_in - p2p_out, 2)},
        "p2p_expected": {
            "note": "Riley is two-way (sent and received), so Riley's 60 offsets automatically. Casey (concert share) and Jordan "
                    "(half of the electric bill) are one-way inflows, so they are questions. Answers: Casey Morgan='repayment', "
                    "Jordan Lee='reimbursement'.",
            "net_spending_by_month_untagged": p2p_net(checking, answered=False),
            "net_spending_by_month_answered": p2p_net(checking, answered=True),
            "open_inflow_question_payees": ["Casey Morgan", "Jordan Lee"],
        },
        "card_payment_pairs": pairs,
        "unpaid_card_balance_at_end": round(sum(-x.amount for x in card if ym(x) == months[-1] and x.kind != CARD_PAYMENT), 2),
        "subscriptions": subs,
        "forgotten_subscription": next(s["name"] for s in SUBSCRIPTIONS if s["forgotten"]),
        "price_hike": next(s for s in subs if "price_hike" in s)["merchant"],
        "duplicate_charge": {"merchant": "Luna Pizzeria", "date": d(2, 9).isoformat(), "amount": 38.40, "count": 2,
                             "recoverable": 38.40},
        "legit_repeats_not_duplicates": {"merchant": "Metro Transit", "amount": 2.90,
                                         "note": "same-day identical charges are normal here"},
        "annual_fee": {"merchant": "Card issuer", "date": d(1, 12).isoformat(), "amount": 95.00},
        "large_purchase": {"merchant": "Best Buy", "date": d(3, 12).isoformat(), "amount": 1249.99},
        "refund": {"merchant": "Amazon", "date": d(0, 18).isoformat(), "amount": 29.99},
        "transactions": [
            {"account": x.account, "date": x.day.isoformat(), "description_raw": x.desc,
             "amount": x.amount, "kind": x.kind, "merchant": x.merchant}
            for x in sorted(allx, key=lambda x: (x.account, x.day))
        ],
    }


def p2p_net(checking: list[Txn], answered: bool) -> dict:
    """p2p net spending by month. Repayments are credited to the month of the original payment (all August here).
    Jordan's reimbursements reduce spending in their own month. Both only once answered, except Riley (two-way)."""
    out = defaultdict(float)
    for x in checking:
        if x.kind != P2P:
            continue
        m = f"{x.day.year}-{x.day.month:02d}"
        if x.amount < 0:
            out[m] += -x.amount
        elif x.merchant == "Riley Chen" or (x.merchant == "Casey Morgan" and answered):
            out["2026-08"] -= x.amount
        elif x.merchant == "Jordan Lee" and answered:
            out[m] -= x.amount
    return {m: round(v, 2) for m, v in sorted(out.items())}


def ym_of(i: int) -> str:
    y, m = MONTHS[i]
    return f"{y}-{m:02d}"


def main() -> None:
    rng = random.Random(SEED)
    OUT_DIR.mkdir(exist_ok=True)
    checking = build_checking(rng)
    card = build_card(rng)
    pairs = add_card_payments(checking, card)
    credits, debits, end_bal = write_checking(OUT_DIR / "synthetic_checking.csv", checking)
    write_card(OUT_DIR / "synthetic_card.csv", card)
    truth = build_truth(checking, card, pairs)
    (OUT_DIR / "ground_truth.json").write_text(json.dumps(truth, indent=2) + "\n")
    print(f"checking rows: {len(checking)}  card rows: {len(card)}")
    print(f"credits {credits:,.2f}  debits {debits:,.2f}  ending balance {end_bal:,.2f}")
    print("monthly spending:", truth["monthly_spending"])
    print("monthly income:  ", truth["monthly_income"])


if __name__ == "__main__":
    main()
