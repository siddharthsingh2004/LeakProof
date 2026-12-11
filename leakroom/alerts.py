"""Check-in alerts: what changed or is about to go wrong, computed from the latest data. Pure Python and SQL, no LLM.

"As of" is the last day EVERY uploaded account has data through, not today's date, so an old or partly covered upload
can never produce a false alarm about a month that is not over. Each alert says what it was computed from.
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

from leakroom.goals import BUCKETS, CONFIDENT_NEEDS, bucket_of
from leakroom.normalize import _ranges, complete_months
from leakroom.recurring import find_recurring

NEAR = 80            # percent of a limit at which a heads-up starts
PRICE_WINDOW = 90    # days back from "as of" in which a price change still counts as news
NEW_WINDOW = 45      # days back in which a first charge still counts as a new recurring charge
MIN_DAYS_FOR_PACE = 7
MIN_CHARGES_FOR_PACE = 3   # a pace needs a pattern: one big purchase or one bill is not a rate
ORDER = {"over": 0, "warning": 1, "info": 2}


def as_of_date(session) -> date | None:
    cov = session.rep.coverage if session.loaded else {}
    ends = [max(e for _, e in _ranges(v)) for v in cov.values()]
    return min(ends) if ends else None


def _limit_alerts(session, as_of: date) -> list[dict]:
    if not session.category_limits:
        return []
    start = as_of.replace(day=1)
    total_days = calendar.monthrange(as_of.year, as_of.month)[1]
    got = session.con.execute("SELECT category, sum(spent), count(*) FROM spending WHERE date >= ? AND date <= ? GROUP BY 1", [start, as_of]).fetchall()
    spent, count = {c: float(v) for c, v, _ in got}, {c: n for c, _, n in got}
    final = as_of.day == total_days
    month = as_of.strftime("%B %Y")
    out = []
    for cat, limit in session.category_limits.items():
        s = round(spent.get(cat, 0.0), 2)
        pct = round(100 * s / limit, 1)
        # A pace only makes sense for everyday spending. Rent, loans and utilities are one payment a month, so a
        # straight line through them would be a false alarm.
        steady = cat not in CONFIDENT_NEEDS and count.get(cat, 0) >= MIN_CHARGES_FOR_PACE
        pace = round(s / as_of.day * total_days, 2) if steady and not final and as_of.day >= MIN_DAYS_FOR_PACE else None
        base = {"kind": "category_limit", "category": cat, "limit": limit, "spent_so_far": s, "percent_of_limit": pct,
                "month": as_of.strftime("%Y-%m"), "as_of": as_of.isoformat(), "projected_month_total": pace}
        through = f"through {as_of.isoformat()}" if not final else "for the full month"
        if s > limit:
            out.append(base | {"severity": "over", "title": f"{cat} is over its limit",
                               "detail": f"${s:,.2f} spent on {cat} in {month} ({through}) against your ${limit:,.2f} limit: ${s - limit:,.2f} over."})
        elif pace is not None and pace > limit:
            out.append(base | {"severity": "warning", "title": f"{cat} is on pace to go over",
                               "detail": f"${s:,.2f} of ${limit:,.2f} ({pct}%) spent on {cat} in {month} ({through}). If spending continues "
                                         f"at this rate, the month ends near ${pace:,.2f}."})
        elif pct >= NEAR:
            out.append(base | {"severity": "warning", "title": f"{cat} is close to its limit",
                               "detail": f"${s:,.2f} of ${limit:,.2f} ({pct}%) spent on {cat} in {month} ({through})."})
    return out


def _bucket_alerts(session) -> list[dict]:
    """Latest complete month against the percent-of-income goals. Complete months only: a half month of income misleads."""
    if not session.budget:
        return []
    months = complete_months(session.rep.coverage)
    if not months:
        return []
    m, con = months[-1], session.con
    inc = con.execute("SELECT coalesce(sum(amount),0) FROM transactions WHERE kind='income' AND strftime(date,'%Y-%m') = ?", [m]).fetchone()[0]
    if inc <= 0:
        return []
    tot = {"needs": 0.0, "wants": 0.0, "unclassified": 0.0}
    for cat, merchant, v in con.execute("SELECT category, merchant, sum(spent) FROM spending WHERE month = ? GROUP BY 1, 2", [m]).fetchall():
        tot[bucket_of(cat, merchant, session.tags)[0]] += float(v)
    tot["save"] = inc - sum(tot.values())
    out = []
    for b in BUCKETS:
        target = session.budget[b]
        actual = round(100 * tot[b] / inc, 1)
        bad = actual < target if b == "save" else actual > target
        if bad:
            name = date.fromisoformat(m + "-01").strftime("%B %Y")
            label, verb = {"needs": ("Needs", "were"), "wants": ("Wants", "were"), "save": ("Saving", "was")}[b]
            title = f"Saving fell short of your goal in {name}" if b == "save" else f"{label} ran over your goal in {name}"
            out.append({"kind": "bucket_goal", "bucket": b, "severity": "warning", "month": m, "actual_percent": actual,
                        "target_percent": target, "actual_amount": round(tot[b], 2), "income": round(inc, 2), "title": title,
                        "detail": f"{label} {verb} ${tot[b]:,.2f}, {actual}% of that month's income of ${inc:,.2f}, against your {target}% goal."})
    return out


def _recurring_alerts(session, as_of: date) -> list[dict]:
    out = []
    for r in find_recurring(session.con)["recurring"]:
        pc = r.get("price_change")
        if pc and as_of - date.fromisoformat(pc["first_new_charge"]) <= timedelta(days=PRICE_WINDOW):
            out.append({"kind": "price_change", "severity": "warning", "merchant": r["merchant"], "from": pc["from"], "to": pc["to"],
                        "pct": pc["pct"], "since": pc["first_new_charge"], "title": f"{r['merchant']} went up in price",
                        "detail": f"{r['merchant']} charged ${pc['from']:,.2f} before and ${pc['to']:,.2f} since {pc['first_new_charge']} "
                                  f"(+{pc['pct']}%), about ${(pc['to'] - pc['from']) * 12:,.2f} more a year if it is monthly."
                        if r["cadence"] == "monthly" else
                        f"{r['merchant']} charged ${pc['from']:,.2f} before and ${pc['to']:,.2f} since {pc['first_new_charge']} (+{pc['pct']}%)."})
        elif (r["type"] == "subscription" and r["confidence"] != "low" and r["still_active"]
              and as_of - date.fromisoformat(r["first_date"]) <= timedelta(days=NEW_WINDOW)):
            out.append({"kind": "new_recurring", "severity": "info", "merchant": r["merchant"], "first_charge": r["first_date"],
                        "monthly_cost": r["monthly_cost"], "title": f"New recurring charge: {r['merchant']}",
                        "detail": f"{r['merchant']} first charged on {r['first_date']} and has repeated {r['charges']} times, about "
                                  f"${r['monthly_cost']:,.2f} a month. Still using it?"})
    return out


def compute_alerts(session) -> list[dict]:
    as_of = as_of_date(session)
    if as_of is None:
        return []
    alerts = _limit_alerts(session, as_of) + _bucket_alerts(session) + _recurring_alerts(session, as_of)
    return sorted(alerts, key=lambda a: (ORDER[a["severity"]], -a.get("percent_of_limit", 0)))
