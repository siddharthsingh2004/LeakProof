"""Turn two bank exports into one normalized table, then load it into DuckDB.

No LLM in here. Everything is rules, so the same input always gives the same output.
Sign convention for BOTH accounts: money out is negative, money in is positive.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field, asdict, replace
from datetime import date, datetime, timedelta

import duckdb

from leakroom.p2p import CATEGORIES, net_p2p, build_questions

KINDS = ("spend", "income", "fee", "refund", "card_payment", "internal_transfer", "p2p")


class UnknownLayout(Exception):
    """The file is not a layout we know. Later: the LLM proposes a column mapping."""

    def __init__(self, header: str):
        super().__init__(f"unrecognized layout, first line: {header[:120]!r}")
        self.header = header


@dataclass
class Row:
    date: date
    account: str            # "checking" or "card"
    description_raw: str
    amount: float           # signed from the user's view
    bank_category: str = ""
    source_file: str = ""
    merchant: str = ""
    kind: str = ""
    txn_id: str = ""
    category: str = ""       # bank category, or the user's answer for p2p payees
    spend_amount: float = 0.0  # what this row contributes to spending: negative = spending, positive = reduces it


# ------------------------------------------------------------------ 1. parsing

def detect_layout(text: str) -> str:
    lines = text.lstrip("﻿").splitlines()
    if any(l.startswith("Date,Description,Amount,Running Bal.") for l in lines[:20]):
        return "bofa_checking"
    if lines and lines[0].startswith("Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit"):
        return "capone_card"
    raise UnknownLayout(lines[0] if lines else "")


_NUM = r'(?:"-?[\d,]+\.\d{2}"|-?\d+\.\d{2})'
# date , description (anything, non-greedy) , amount (maybe empty) , running balance
_BOFA = re.compile(rf"^(\d\d/\d\d/\d{{4}}),(.*?),({_NUM}|),({_NUM})\s*$")


def _num(s: str) -> float:
    return float(s.strip('"').replace(",", ""))


def parse_bofa(text: str, source: str) -> tuple[list[Row], list[str]]:
    lines = text.lstrip("﻿").splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("Date,Description,Amount,Running Bal."))
    rows, skipped = [], []
    for ln in lines[start + 1:]:
        if not ln.strip():
            continue
        m = _BOFA.match(ln)
        if not m:
            skipped.append(ln)
            continue
        d, desc, amt, _bal = m.groups()
        if amt == "":  # the "Beginning balance" row
            continue
        if desc.startswith('"') and desc.endswith('"') and len(desc) >= 2:
            desc = desc[1:-1]
        rows.append(Row(datetime.strptime(d, "%m/%d/%Y").date(), "checking", desc, _num(amt), "", source))
    return rows, skipped


def bofa_statement_range(text: str) -> tuple[date, date] | None:
    """The summary block states the export's own date range. Better than guessing from the first/last transaction."""
    b = re.search(r"Beginning balance as of (\d\d/\d\d/\d{4})", text)
    e = re.search(r"Ending balance as of (\d\d/\d\d/\d{4})", text)
    if not (b and e):
        return None
    f = lambda s: datetime.strptime(s, "%m/%d/%Y").date()  # noqa: E731
    return f(b.group(1)), f(e.group(1))


def parse_capone(text: str, source: str) -> tuple[list[Row], list[str]]:
    rows, skipped = [], []
    for rec in csv.DictReader(io.StringIO(text.lstrip("﻿"))):
        try:
            debit, credit = rec["Debit"].strip(), rec["Credit"].strip()
            amount = -float(debit) if debit else float(credit)  # charges become negative
            rows.append(Row(date.fromisoformat(rec["Transaction Date"]), "card", rec["Description"].strip(),
                            amount, rec["Category"].strip(), source))
        except (ValueError, KeyError):
            skipped.append(str(rec))
    return rows, skipped


# ----------------------------------------------------------- 2. classification

_CARD_PMT = re.compile(r"(CAPITAL ONE.*(MOBILE|ONLINE) PMT|MOBILE PYMT|ONLINE PYMT|PAYMENT TO CRD|BARCLAYCARD|"
                       r"CRCARDPMT|AUTOPAY|RETURNED MOBILE ACH)", re.I)
_PAYROLL = re.compile(r"(DES:PAYROLL|DIRECT DEP|DES:DIRECT|IRS TREAS|TAX REF)", re.I)
_BROKER = re.compile(r"(ROBINHOOD|FIDELITY|SCHWAB|VANGUARD|COINBASE|DRAFTKINGS|FANDUEL|FD SPTSBK|SPORTSBK|CASINO|KALSHI|POLYMARKET)", re.I)
_FEE = re.compile(r"(INTEREST CHARGE|MEMBER FEE|ANNUAL FEE|LATE FEE|PAST DUE FEE|OVERDRAFT|MAINTENANCE FEE)", re.I)


def classify(r: Row) -> str:
    d = r.description_raw
    if _CARD_PMT.search(d) or r.bank_category == "Payment/Credit":
        return "card_payment"
    if r.account == "checking":
        if d.lower().startswith("zelle") or re.search(r"VENMO|CASH ?APP|PAYPAL DES:", d, re.I):
            return "p2p"
        if d.lower().startswith("online banking transfer") or _BROKER.search(d):
            return "internal_transfer"
        if _FEE.search(d) or r.amount == 0:
            return "fee"
        if r.amount > 0:
            return "refund" if re.search(r"REFUND|REVERSAL|RETURN", d, re.I) and not _PAYROLL.search(d) else "income"
        return "spend"
    # card
    if _FEE.search(d):
        return "fee"  # a fee waiver is a positive fee row, so it nets against fees
    if r.amount > 0:
        return "refund"
    return "spend"


# Checking rows have no bank category, so these rules give the obvious bills one. Names follow the card's style.
CHECKING_CATEGORIES = [
    (r"PROPERT|APARTMENT|REALTY|LEASING|RENT\b|LANDLORD", "Rent"),
    (r"NAVIENT|NELNET|ASCENT|SALLIE|MOHELA|AIDVANTAGE|STUDENT LOAN|LOAN PMT|ACCT PAYMT", "Student loan"),
    (r"POWER|ELECTRIC|WATER|UTILIT|\bGAS\b|CON ?ED|PG&E", "Utilities"),
    (r"FIBER|INTERNET|COMCAST|XFINITY|VERIZON|AT&T|SPECTRUM|T-MOBILE", "Internet & phone"),
    (r"INSURANCE|GEICO|STATE FARM|PROGRESSIVE", "Insurance"),
]
UNCATEGORIZED = "Uncategorized"


BANK_CATEGORY_ALIASES = {"Internet": "Internet & phone", "Phone/Cable": "Internet & phone"}


def assign_category(r: Row) -> str:
    """Card rows keep the bank's category. Checking rows use the rules above. Unknown stays 'Uncategorized':
    saying we do not know is better than inventing a category."""
    if r.bank_category and r.bank_category != "Payment/Credit":
        return BANK_CATEGORY_ALIASES.get(r.bank_category, r.bank_category)
    for pat, cat in CHECKING_CATEGORIES:
        if re.search(pat, r.description_raw, re.I):
            return cat
    return UNCATEGORIZED if r.kind in ("spend", "fee") else r.bank_category


# --------------------------------------------------------- 3. merchant cleanup

# (regex, canonical). First match wins. Handles the cases that string cleaning cannot.
ALIASES = [
    (r"NETFLIX|NFLX", "Netflix"), (r"DISNEY ?PLUS", "Disney Plus"), (r"SPOTIFY", "Spotify"),
    (r"GYMPASS|WELLHUB", "Wellhub"), (r"APPLE\.COM", "Apple"), (r"NYTIMES|NY TIMES", "NYTimes"),
    (r"HEADSPACE", "Headspace"), (r"DOORDASH", "DoorDash"), (r"SWIGGY", "Swiggy"),
    (r"UBER", "Uber"), (r"AMAZON|AMZN", "Amazon"), (r"WHOLEFDS|WHOLE FOODS", "Whole Foods"),
    (r"TRADER JOE", "Trader Joe's"), (r"METRO FAREPAY|MTA\*", "Transit"),
    (r"BESTBUY|BEST BUY", "Best Buy"),
]
_PREFIX = re.compile(r"^(SQ \*|TST\*\s*|DD \*|PYU\*|SP |PAYPAL \*|GOOGLE \*)", re.I)
_NOISE = re.compile(r"(^\d{3,}\s+|\s*\*\s*(?=\S*\d)[A-Za-z0-9]{8,}$|#\s*\d+|\b\d{3}-\d{3}-\d{4}\b|\s\d{3,}\b|\s[A-Z]{2}$)")


def clean_merchant(desc: str) -> str:
    if desc.lower().startswith("zelle"):
        m = re.match(r"zelle payment (?:to|from) (.+?)(?: for |;| Conf#|$)", desc, re.I)
        return m.group(1).title() if m else "Zelle"
    s = desc.split(" DES:")[0]            # bank ACH lines: merchant is the text before DES:
    s = _PREFIX.sub("", s.strip())
    for pat, canon in ALIASES:
        if re.search(pat, s, re.I):
            return canon
    s = _NOISE.sub("", s)
    return re.sub(r"\s+", " ", s).strip().title() or desc.title()


# ------------------------------------------------- 4. card payment matching

def match_card_payments(rows: list[Row], window_days: int = 3) -> dict:
    """Pair '-X in checking' with '+X on the card'. Both stay excluded from spending either way;
    the pairing tells us which payments went to a card we do NOT have (spending there is unknown)."""
    chk = [r for r in rows if r.kind == "card_payment" and r.account == "checking"]
    crd = [r for r in rows if r.kind == "card_payment" and r.account == "card" and r.amount > 0]
    used, pairs, unmatched = set(), [], []
    for c in sorted(chk, key=lambda r: r.date):
        hit = next((k for k in sorted(crd, key=lambda r: r.date)
                    if id(k) not in used and abs(k.amount + c.amount) < 0.005
                    and abs((k.date - c.date).days) <= window_days), None)
        if hit:
            used.add(id(hit))
            pairs.append((c.txn_id, hit.txn_id))
        else:
            unmatched.append(c.txn_id)
    return {"matched": len(pairs), "pairs": pairs, "unmatched_checking_payments": unmatched}


def _ranges(v) -> list[tuple[date, date]]:
    """One (first, last) pair, or a list of them, as dates."""
    pairs = [v] if isinstance(v[0], str) else list(v)
    return [(date.fromisoformat(x), date.fromisoformat(y)) for x, y in pairs]


def complete_months(coverage: dict, tol_days: int = 7) -> list[str]:
    """Months fully covered by EVERY account in `coverage` (account -> a (first, last) ISO pair, or a list of pairs
    when uploads left gaps). An edge month counts as covered if one range starts/ends within tol_days of its edge."""
    if not coverage:
        return []
    per = [_ranges(v) for v in coverage.values()]
    lo, hi = max(min(a for a, _ in iv) for iv in per), min(max(b for _, b in iv) for iv in per)
    out, y, m = [], lo.year, lo.month
    while (y, m) <= (hi.year, hi.month):
        start = date(y, m, 1)
        end = (date(y + (m == 12), m % 12 + 1, 1)) - timedelta(days=1)
        if all(any(a <= start + timedelta(days=tol_days) and b >= end - timedelta(days=tol_days) for a, b in iv) for iv in per):
            out.append(f"{y}-{m:02d}")
        y, m = (y + (m == 12), m % 12 + 1)
    return out


# ------------------------------------------------------------- 5. orchestration

@dataclass
class Report:
    files: list[dict] = field(default_factory=list)
    skipped_lines: int = 0
    card_payments: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)   # account -> (first date, last date)
    p2p: dict = field(default_factory=dict)
    questions: list = field(default_factory=list)   # multiple-choice questions for the user
    warnings: list[str] = field(default_factory=list)


GAP_DAYS = 7   # ranges closer than this are one stretch (card files have no stated range, so a quiet week is not a gap)


@dataclass
class Parsed:
    """What was read from the CSVs, before any judgement: raw rows, the date range each file covers, a log of files.
    This is what gets saved for a returning user. Everything else is rebuilt from it, so numbers come from one path."""
    rows: list[Row] = field(default_factory=list)
    intervals: dict = field(default_factory=dict)     # account -> list of (first, last) ISO dates, merged
    file_log: list[dict] = field(default_factory=list)
    skipped_lines: int = 0


def row_key(r: Row) -> tuple:
    return (r.date.isoformat(), r.account, r.description_raw, round(r.amount, 2))


def merge_intervals(ivs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for a, b in sorted(ivs):
        if out and date.fromisoformat(a) <= date.fromisoformat(out[-1][1]) + timedelta(days=GAP_DAYS):
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return out


def add_files(parsed: Parsed, files: list[tuple[str, str]]) -> dict:
    """Parse CSVs and merge them into `parsed`. Raises UnknownLayout BEFORE changing anything.
    Rows already present are not added again: an overlapping export must not double count. Two identical same-day rows
    are kept when the file really has two, so the merge keeps max(copies already held, copies in the new file)."""
    staged = []
    for name, text in files:
        layout = detect_layout(text)
        rows, skipped = (parse_bofa if layout == "bofa_checking" else parse_capone)(text, name)
        rng = bofa_statement_range(text) if layout == "bofa_checking" else None
        if rng is None and rows:
            rng = (min(r.date for r in rows), max(r.date for r in rows))
        staged.append((name, layout, rows, skipped, rng))
    new = dup = 0
    for name, layout, rows, skipped, rng in staged:
        have, incoming, taken = Counter(row_key(r) for r in parsed.rows), Counter(row_key(r) for r in rows), Counter()
        added = []
        for r in rows:
            k = row_key(r)
            if taken[k] < incoming[k] - have[k]:
                taken[k] += 1
                added.append(r)
        parsed.rows += added
        new, dup = new + len(added), dup + len(rows) - len(added)
        parsed.skipped_lines += len(skipped)
        entry = {"file": name, "layout": layout, "rows": len(rows), "skipped": len(skipped)}
        if entry not in parsed.file_log:           # the same export added twice is listed once
            parsed.file_log.append(entry)
        if rng:
            acct = "checking" if layout == "bofa_checking" else "card"
            parsed.intervals[acct] = merge_intervals(parsed.intervals.get(acct, []) + [(rng[0].isoformat(), rng[1].isoformat())])
    return {"new": new, "duplicates": dup}


def build(parsed: Parsed, tags: dict[str, str] | None = None) -> tuple[list[Row], Report]:
    """Judge the parsed rows: classify, name merchants, match card payments, net person-to-person money, find gaps.
    `parsed` is not changed, so this can run again whenever the user answers a question."""
    rows = sorted((replace(r) for r in parsed.rows), key=lambda r: (r.date, r.account))
    rep = Report(files=[dict(f) for f in parsed.file_log], skipped_lines=parsed.skipped_lines)
    for i, r in enumerate(rows):
        r.txn_id = f"t{i:05d}"
        r.kind = classify(r)
        r.merchant = clean_merchant(r.description_raw)
        r.category = assign_category(r)
        if r.kind == "spend" and (tags or {}).get(r.merchant) in CATEGORIES:   # the user told us what this merchant is
            r.category = tags[r.merchant]
        r.spend_amount = r.amount if r.kind in ("spend", "fee", "refund") else 0.0
    rep.card_payments = match_card_payments(rows)
    rep.p2p = net_p2p(rows, tags)
    rep.questions = build_questions(rows, rep.p2p, tags)
    for acct in ("checking", "card"):
        ivs = parsed.intervals.get(acct)
        if ivs:
            rep.coverage[acct] = tuple(ivs[0]) if len(ivs) == 1 else [tuple(i) for i in ivs]
            for (_, end1), (start2, _) in zip(ivs, ivs[1:]):
                rep.warnings.append(f"No {acct} data between {end1} and {start2}. Months in that gap are not counted.")
    if len(rep.coverage) == 2:
        full = set(complete_months(rep.coverage))  # months every account covers
        span = set(complete_months({"checking": rep.coverage["checking"]})) | set(complete_months({"card": rep.coverage["card"]}))
        partial = sorted(span - full)
        if partial:
            rep.warnings.append(f"Not every account covers these months: {', '.join(partial)}. Spending in them is "
                                "incomplete and will look lower than it was.")
    if rep.card_payments["unmatched_checking_payments"]:
        rep.warnings.append(f"{len(rep.card_payments['unmatched_checking_payments'])} card payment(s) in checking "
                            "have no match in an uploaded card file; spending on those cards is unknown.")
    return rows, rep


def normalize(files: list[tuple[str, str]], tags: dict[str, str] | None = None) -> tuple[list[Row], Report]:
    """files: [(filename, text)]. tags: the user's answers to earlier questions (payee -> choice).
    Returns normalized rows and a report of what happened."""
    parsed = Parsed()
    add_files(parsed, files)
    return build(parsed, tags)


def load_duckdb(rows: list[Row], con: duckdb.DuckDBPyConnection | None = None) -> duckdb.DuckDBPyConnection:
    con = con or duckdb.connect(":memory:")
    con.execute("""CREATE OR REPLACE TABLE transactions (
        txn_id VARCHAR, date DATE, account VARCHAR, description_raw VARCHAR, merchant VARCHAR,
        amount DOUBLE, bank_category VARCHAR, kind VARCHAR, source_file VARCHAR,
        category VARCHAR, spend_amount DOUBLE)""")
    con.executemany("INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [(r.txn_id, r.date, r.account, r.description_raw, r.merchant, r.amount,
                      r.bank_category, r.kind, r.source_file, r.category, r.spend_amount) for r in rows])
    # One row per thing that counts as spending. `spent` is positive when you spent, negative for a refund/reimbursement.
    con.execute("""CREATE OR REPLACE VIEW spending AS
        SELECT txn_id, date, strftime(date, '%Y-%m') AS month, account, merchant, category, kind,
               CAST(-spend_amount AS DECIMAL(12,2)) AS spent, description_raw
        FROM transactions WHERE spend_amount <> 0""")
    lock_down(con)
    return con


def lock_down(con: duckdb.DuckDBPyConnection) -> None:
    """After this the SQL tool cannot read or write files or change settings, even with a crafted query."""
    if con.execute("SELECT current_setting('lock_configuration')").fetchone()[0]:
        return
    con.execute("SET enable_external_access=false")
    con.execute("SET lock_configuration=true")
