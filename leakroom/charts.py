"""make_chart: the model picks one of three fixed charts; Python computes every number in it."""
from __future__ import annotations

from leakroom.recurring import find_recurring
from leakroom.summary import budget_summary

CHARTS = ("category_breakdown", "monthly_trend", "subscriptions")


def make_chart(session, chart: str, month: str | None = None) -> dict:
    con = session.con
    if chart == "category_breakdown":
        used = budget_summary(session)["months_used_for_averages"]
        if month:
            where, params, scope = "month = ?", [month], month
        elif used:
            where, params, scope = f"month IN ({','.join('?' * len(used))})", used, f"{used[0]} to {used[-1]} (fully covered months, total)"
        else:
            where, params, scope = "TRUE", [], "all months (not every month is fully covered)"
        rows = con.execute(f"SELECT category, CAST(sum(spent) AS DOUBLE) FROM spending WHERE {where} GROUP BY 1 "
                           "HAVING sum(spent) > 0 ORDER BY 2 DESC", params).fetchall()
        if not rows:
            return {"error": f"No spending found for {scope}.", "fix": "Pick a month that appears in the data."}
        spec = {"orientation": "h", "title": f"Spending by category, {scope}", "labels": [r[0] for r in rows],
                "series": [{"name": "Spent", "values": [round(r[1], 2) for r in rows]}],
                "footnote": "Includes person-to-person payments you have not yet answered questions about (Uncategorized P2P)."}
    elif chart == "monthly_trend":
        months = budget_summary(session)["months"]
        spec = {"orientation": "v", "title": "Income and spending by month", "labels": [m["month"] for m in months],
                "series": [{"name": "Income", "values": [m["income"] for m in months]},
                           {"name": "Spending", "values": [m["spending"] for m in months]}],
                "footnote": "Months not fully covered by every uploaded account: "
                            + (", ".join(m["month"] for m in months if not m["fully_covered"]) or "none") + "."}
    elif chart == "subscriptions":
        subs = [r for r in find_recurring(con)["recurring"] if r["type"] == "subscription" and r["still_active"]]
        if not subs:
            return {"error": "No active subscriptions were found.", "fix": "Nothing to chart."}
        subs.sort(key=lambda r: -r["monthly_cost"])
        spec = {"orientation": "h", "title": "Active subscriptions, cost per month", "labels": [r["merchant"] for r in subs],
                "series": [{"name": "Per month", "values": [r["monthly_cost"] for r in subs]}],
                "footnote": "Some are low confidence (only two charges so far)." if any(r["confidence"].startswith("low") for r in subs) else ""}
    else:
        return {"error": f"Unknown chart {chart!r}.", "fix": "Use one of: " + ", ".join(CHARTS)}
    return {"chart": spec, "unit": "$",
            "note": "The chart is displayed to the user below your answer. Describe what it shows briefly; do not repeat every value."}
