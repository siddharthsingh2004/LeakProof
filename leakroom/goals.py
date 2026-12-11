"""Budget goals: how much of income the user wants to spend on needs, on wants, and to save.

Pure arithmetic and a fixed category map, no LLM. Targets are percentages of income that sum to 100.
The default recommendation is the common 50/30/20 rule of thumb, shown next to the user's own split so they can see
how far apart the two are. It is a starting point, not advice.
"""
from __future__ import annotations

from leakroom.normalize import complete_months
from leakroom.p2p import CATEGORIES

RECOMMENDED = {"needs": 50, "wants": 30, "save": 20}
BUCKETS = ("needs", "wants", "save")

# Needs and wants follow from the CATEGORY (a fixed map, no LLM). The category is what the user is asked about.
CONFIDENT_NEEDS = {"Rent", "Student loan", "Utilities", "Bills & utilities", "Internet & phone", "Internet", "Phone/Cable", "Insurance"}
NEEDS = CONFIDENT_NEEDS | {"Health Care", "Groceries", "Transport", "Education", "Gas/Automotive", "Other Travel"}
UNCLASSIFIED = {"", "Uncategorized", "Uncategorized P2P", "Other", "Fee"}   # not guessed into needs or wants
# Bank categories too vague to budget with ("Merchandise" is groceries at Whole Foods and a TV at Best Buy): ask.
VAGUE = {"", "Merchandise", "Other", "Uncategorized", "Other Travel"}


def bucket_of(category: str, merchant: str, tags: dict) -> tuple[str, str]:
    """(bucket, source). source: 'user' = the user named the category, 'rule' = the category settles it,
    'default' = the bank's category was too vague, so this is a guess the user has not confirmed."""
    user = tags.get(merchant) in CATEGORIES
    bucket = "unclassified" if category in UNCLASSIFIED else "needs" if category in NEEDS else "wants"
    return bucket, "user" if user else "default" if category in VAGUE and bucket != "unclassified" else "rule"


def category_questions(session, max_n: int = 10, min_total: float = 15.0) -> list[dict]:
    """One 'what category is this?' question per merchant whose bank category is too vague, biggest spend first."""
    if not session.loaded:
        return []
    rows = session.con.execute("SELECT merchant, category, sum(spent), count(*) FROM spending GROUP BY 1, 2").fetchall()
    qs = []
    for merchant, cat, total, n in rows:
        if cat not in VAGUE or merchant in session.tags or float(total) < min_total:
            continue
        said = f"The bank calls it '{cat}'" if cat not in ("", "Uncategorized") else "The bank gave it no category"
        qs.append({"type": "merchant_category", "payee": merchant, "total": round(float(total), 2), "n": n, "category": cat,
                   "prompt": f"{merchant}: ${float(total):,.2f} across {n} charge(s). {said}. What category is it?",
                   "options": {c: c for c in CATEGORIES}})
    qs.sort(key=lambda q: -q["total"])
    return qs[:max_n]


def parse(payload: dict) -> tuple[dict | None, str | None]:
    """Validate targets from the UI. Returns (targets, None) or (None, a message the user can act on)."""
    if payload.get("recommended"):
        return dict(RECOMMENDED), None
    try:
        t = {b: payload[b] for b in BUCKETS}
    except KeyError:
        return None, "Send needs, wants and save, or recommended=true."
    if not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100 for v in t.values()):
        return None, "Each percentage must be a whole number from 0 to 100."
    if sum(t.values()) != 100:
        return None, f"The three percentages add up to {sum(t.values())}, they need to add up to 100."
    return t, None


def split(session) -> dict | None:
    """The user's actual split over fully covered months: average monthly income and spending per bucket."""
    if not session.loaded:
        return None
    months = complete_months(session.rep.coverage)
    if not months:
        return None
    con, n = session.con, len(months)
    ph = ",".join("?" * n)
    inc = con.execute(f"SELECT coalesce(sum(amount),0) FROM transactions WHERE kind='income' "
                      f"AND strftime(date,'%Y-%m') IN ({ph})", months).fetchone()[0] / n
    if inc <= 0:
        return None
    tot = {"needs": 0.0, "wants": 0.0, "unclassified": 0.0}
    assumed, assumed_merchants = 0.0, set()
    for cat, merchant, v in con.execute(f"SELECT category, merchant, sum(spent) FROM spending WHERE month IN ({ph}) GROUP BY 1, 2", months).fetchall():
        b, src = bucket_of(cat, merchant, session.tags)
        tot[b] += float(v)
        if src == "default":
            assumed += float(v); assumed_merchants.add(merchant)
    needs, wants, unc = tot["needs"] / n, tot["wants"] / n, tot["unclassified"] / n
    save = inc - (needs + wants + unc)
    pct = lambda x: round(100 * x / inc, 1)
    return {"months_used": months, "avg_monthly_income": round(inc, 2),
            "needs": {"amount": round(needs, 2), "pct": pct(needs)}, "wants": {"amount": round(wants, 2), "pct": pct(wants)},
            "save": {"amount": round(save, 2), "pct": pct(save)},
            "unclassified_spending": {"amount": round(unc, 2), "pct": pct(unc)},
            "still_assumed_from_category": {"amount_per_month": round(assumed / n, 2), "merchants": len(assumed_merchants)},
            "note": "Needs and wants follow from each transaction's category (rent, loans, utilities, phone/internet, insurance, "
                    "health, groceries, transport, education are needs; the rest are wants). A merchant whose bank category is "
                    "too vague counts by that category until the user names it (see still_assumed_from_category). 'save' is "
                    "income minus all spending. Unclassified spending is in neither bucket."}


def budget_check(session) -> dict | None:
    """Actual versus the user's targets, bucket by bucket. None until goals are set and a month is fully covered."""
    t = session.budget
    s = split(session)
    if not t or not s:
        return None
    out = {"targets_pct": t, "basis": {k: s[k] for k in ("months_used", "avg_monthly_income", "unclassified_spending", "still_assumed_from_category", "note")}}
    for b in BUCKETS:
        actual, target_amt = s[b], round(s["avg_monthly_income"] * t[b] / 100, 2)
        gap = round(actual["amount"] - target_amt, 2)
        over = gap > 0 if b != "save" else gap < 0
        out[b] = {"target_pct": t[b], "target_amount": target_amt, "actual_pct": actual["pct"], "actual_amount": actual["amount"],
                  "difference_amount": gap, "status": ("below_target" if over else "on_track") if b == "save"
                  else ("over_target" if over else "within_target")}
    return out


def parse_limits(raw, known: set[str]) -> tuple[dict | None, str | None]:
    """Validate per-category monthly limits (dollars). Categories must exist in the user's spending."""
    if not isinstance(raw, dict):
        return None, "limits must be an object of category: dollars per month."
    out = {}
    for cat, v in raw.items():
        if cat not in known:
            return None, f"'{cat}' is not a category in your spending."
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 1_000_000:
            return None, f"The limit for {cat} must be a dollar amount above 0."
        out[cat] = round(float(v), 2)
    return out, None


def category_spend(session, top: int = 10) -> list[dict]:
    """Top categories by average monthly spending over fully covered months, for the limits form."""
    months = complete_months(session.rep.coverage) if session.loaded else []
    if not months:
        return []
    ph = ",".join("?" * len(months))
    rows = session.con.execute(f"SELECT category, sum(spent) FROM spending WHERE month IN ({ph}) AND category <> 'Fee' "
                               f"GROUP BY 1 ORDER BY 2 DESC LIMIT {int(top)}", months).fetchall()
    return [{"category": c, "avg_monthly": round(float(v) / len(months), 2)} for c, v in rows]


def limits_check(session) -> dict | None:
    """Each category limit against what was actually spent: monthly average over fully covered months, and which months went over."""
    lim = session.category_limits
    if not lim or not session.loaded:
        return None
    complete = complete_months(session.rep.coverage)
    ph = ",".join("?" * len(lim))
    by: dict[str, dict[str, float]] = {c: {} for c in lim}
    for cat, month, v in session.con.execute(
            f"SELECT category, month, sum(spent) FROM spending WHERE category IN ({ph}) GROUP BY 1, 2 ORDER BY 2", list(lim)).fetchall():
        by[cat][month] = round(float(v), 2)
    out = []
    for cat, limit in lim.items():
        months = [{"month": m, "spent": v, "over_limit": v > limit, "fully_covered": m in complete} for m, v in sorted(by[cat].items())]
        avg = round(sum(x["spent"] for x in months if x["fully_covered"]) / len(complete), 2) if complete else None
        out.append({"category": cat, "limit_per_month": limit, "avg_monthly_spending": avg,
                    "difference_per_month": None if avg is None else round(avg - limit, 2),
                    "status": None if avg is None else "over_limit" if avg > limit else "within_limit",
                    "months_over_limit": [x["month"] for x in months if x["fully_covered"] and x["over_limit"]], "months": months})
    return {"limits": out, "months_used": complete,
            "note": "Averages use fully covered months only (a month with no spending in the category counts as 0)."}
