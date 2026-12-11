"""Recurring-charge detection. Pure Python + SQL, no LLM.

A merchant is 'recurring' when its charge DATES repeat on a regular cadence and (for fast cadences)
the amount is stable. Subscriptions drift and jump (a price hike), so amounts are classified, not required equal.
"""
from __future__ import annotations

import statistics
from datetime import date, timedelta

# name: (center days, lo, hi, charges per month)
CADENCES = {
    "weekly": (7, 5, 9, 52 / 12),
    "biweekly": (14, 12, 16, 26 / 12),
    "monthly": (30, 25, 35, 1.0),
    "quarterly": (91, 80, 100, 1 / 3),
    "annual": (365, 330, 400, 1 / 12),
}
GAP_SHARE = 0.70      # at least this share of gaps must sit inside the cadence band
FIXED_TOL = 0.03      # within 3% of the median = fixed
DRIFT_TOL = 0.10      # within 10% = small drift (rent with a fee, a currency wobble)
STEP_TOL = 0.10       # a change of 10%+ between consecutive charges is a candidate price change
LEVEL_TOL = 0.05      # before and after a step, amounts must hold within 5% of their level


def _cadence(gaps: list[int]) -> str | None:
    med = statistics.median(gaps)
    for name, (_, lo, hi, _) in CADENCES.items():
        if lo <= med <= hi and sum(lo <= g <= hi for g in gaps) / len(gaps) >= GAP_SHARE:
            return name
    return None


def _amount_pattern(amts: list[float], dts: list[date]) -> tuple[str, dict | None]:
    med = statistics.median(amts)
    if all(abs(a - med) / med <= FIXED_TOL for a in amts):
        return "fixed", None
    for i in range(1, len(amts)):
        if abs(amts[i] - amts[i - 1]) / amts[i - 1] >= STEP_TOL:
            before, after = amts[:i], amts[i:]
            if (all(abs(a - before[0]) / before[0] <= LEVEL_TOL for a in before)
                    and all(abs(a - after[0]) / after[0] <= LEVEL_TOL for a in after)):
                old, new = statistics.median(before), statistics.median(after)
                return "stepped", {"from": round(old, 2), "to": round(new, 2),
                                   "pct": round((new - old) / old * 100, 1),
                                   "first_new_charge": dts[i].isoformat(),
                                   "charges_at_new_price": len(after)}
            break
    if all(abs(a - med) / med <= DRIFT_TOL for a in amts):
        return "drifts", None
    return "variable", None


def find_recurring(con, min_occurrences: int = 2) -> dict:
    """Return recurring charges found in the session's `transactions` table.

    Uses rows that count as spending (spend_amount < 0), by merchant. Same-day repeats are not treated as
    extra cycles: the first charge of each day is the cycle, the rest are counted as same_day_repeats.
    Two charges are enough only for a monthly-or-slower cadence with a fixed amount, and are marked confidence 'low'.
    """
    rows = con.execute("""SELECT merchant, date, -amount AS amt, account FROM transactions
                          WHERE spend_amount < 0 AND kind IN ('spend','fee','p2p') AND amount < 0
                          ORDER BY merchant, date, txn_id""").fetchall()
    as_of = con.execute("SELECT max(date) FROM transactions").fetchone()[0]
    by_m: dict[str, list] = {}
    for m, d, a, acct in rows:
        by_m.setdefault(m, []).append((d, a, acct))

    found = []
    for merchant, charges in by_m.items():
        per_day: dict[date, list] = {}
        for d, a, acct in charges:
            per_day.setdefault(d, []).append(a)
        dts = sorted(per_day)
        if len(dts) < min_occurrences:
            continue
        gaps = [(b - a).days for a, b in zip(dts, dts[1:])]
        cad = _cadence(gaps)
        if not cad:
            continue
        amts = [per_day[d][0] for d in dts]
        pattern, change = _amount_pattern(amts, dts)
        if cad in ("weekly", "biweekly") and pattern == "variable":
            continue  # varying amounts at a fast cadence is a habit (groceries, coffee), not a subscription
        if len(dts) == 2 and (cad in ("weekly", "biweekly") or pattern != "fixed"):
            continue  # two charges prove nothing unless they are a slow cadence with the same amount
        center = CADENCES[cad][0]
        last = dts[-1]
        accounts = {acct for _, _, acct in charges}
        latest = amts[-1]
        found.append({
            "merchant": merchant,
            "cadence": cad,
            "type": "subscription" if accounts == {"card"} and pattern != "variable"
                    else "bill" if "checking" in accounts else "other",
            "charges": len(dts),
            "confidence": "high" if len(dts) >= 3 else "low (only 2 charges so far)",
            "first_date": dts[0].isoformat(),
            "last_date": last.isoformat(),
            "next_expected": (last + timedelta(days=center)).isoformat(),
            "still_active": (as_of - last).days <= 1.5 * center,
            "amount_pattern": pattern,
            "latest_amount": round(latest, 2),
            "typical_amount": round(statistics.median(amts), 2),
            "price_change": ({**change, "increase": round(change["to"] - change["from"], 2)} if change else change),
            "monthly_cost": round(latest * CADENCES[cad][3], 2),
            "annual_cost": round(latest * CADENCES[cad][3] * 12, 2),
            "same_day_repeats": sum(len(v) - 1 for v in per_day.values()),
            "accounts": sorted(accounts),
        })
    found.sort(key=lambda r: (not r["still_active"], -r["monthly_cost"]))
    active = [r for r in found if r["still_active"]]
    return {
        "as_of": as_of.isoformat() if as_of else None,
        "recurring": found,
        "total_monthly_active": round(sum(r["monthly_cost"] for r in active), 2),
        "total_monthly_active_bills": round(sum(r["monthly_cost"] for r in active if r["type"] == "bill"), 2),
        "total_monthly_active_subscriptions": round(sum(r["monthly_cost"] for r in active if r["type"] == "subscription"), 2),
        "total_annual_active_subscriptions": round(sum(r["annual_cost"] for r in active if r["type"] == "subscription"), 2),
        "total_annual_active_bills": round(sum(r["annual_cost"] for r in active if r["type"] == "bill"), 2),
        "notes": ["A charge pattern is not proof of use. Whether a subscription is forgotten is the user's call.",
                  "Needs 2+ charges (3+ for high confidence), so an annual charge in a short export cannot be detected as recurring."],
    }
