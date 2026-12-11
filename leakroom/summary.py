"""budget_summary: income, spending and the investable surplus. Pure SQL + arithmetic, no LLM."""
from __future__ import annotations

from leakroom.normalize import complete_months

DISCLAIMER = ("This is arithmetic on the uploaded data, not advice. Leakroom does not recommend what to invest in.")


def budget_summary(session, buffer_pct: float = 10.0) -> dict:
    con, rep = session.con, session.rep
    buffer_pct = max(0.0, min(float(buffer_pct), 100.0))
    rows = con.execute("""
        SELECT strftime(date,'%Y-%m') m,
               round(coalesce(sum(amount) FILTER (WHERE kind='income'), 0), 2),
               round(-coalesce(sum(spend_amount), 0), 2),
               round(-coalesce(sum(spend_amount) FILTER (WHERE kind='p2p'), 0), 2)
        FROM transactions GROUP BY 1 ORDER BY 1""").fetchall()
    complete = set(complete_months(rep.coverage))
    months = [{"month": m, "income": inc, "spending": sp, "of_which_person_to_person": p2p,
               "left_over": round(inc - sp, 2), "fully_covered": m in complete} for m, inc, sp, p2p in rows]
    used = [x for x in months if x["fully_covered"]]
    out = {"months": months, "months_used_for_averages": [x["month"] for x in used], "coverage": rep.coverage,
           "warnings": rep.warnings, "open_questions": len(rep.questions)}
    if used:
        n = len(used)
        inc, sp = sum(x["income"] for x in used) / n, sum(x["spending"] for x in used) / n
        buf = inc * buffer_pct / 100
        out |= {"avg_monthly_income": round(inc, 2), "avg_monthly_spending": round(sp, 2),
                "avg_monthly_left_over": round(inc - sp, 2), "buffer_pct": buffer_pct, "buffer_per_month": round(buf, 2),
                "investable_surplus_per_month": round(max(0.0, inc - sp - buf), 2)}
    else:
        out["note"] = "No month is fully covered by every uploaded account, so no averages were computed."
    top = con.execute("""SELECT merchant, date, amount FROM transactions WHERE kind='income' ORDER BY amount DESC LIMIT 3""").fetchall()
    out["largest_income_items"] = [{"merchant": m, "date": d.isoformat(), "amount": round(a, 2)} for m, d, a in top]
    out["income_note"] = "Income includes one-time items such as tax refunds; see largest_income_items."
    unmatched = len(rep.card_payments.get("unmatched_checking_payments", []))
    if unmatched:
        out["card_payments_to_cards_not_uploaded"] = unmatched
    if session.goals.get("monthly_savings_target") is not None and "avg_monthly_left_over" in out:
        t = session.goals["monthly_savings_target"]
        out["approved_savings_target"] = {"per_month": t, "left_over_after_target": round(out["avg_monthly_left_over"] - t, 2)}
    if session.approved_cancellations:
        from leakroom.recurring import find_recurring
        rec = {r["merchant"]: r for r in find_recurring(con)["recurring"]}
        got = [rec[m] for m in session.approved_cancellations if m in rec]
        out["approved_cancellations"] = {"merchants": [r["merchant"] for r in got],
                                         "saved_per_month": round(sum(r["monthly_cost"] for r in got), 2),
                                         "saved_per_year": round(sum(r["annual_cost"] for r in got), 2)}
    from leakroom.goals import budget_check, limits_check
    check, lim = budget_check(session), limits_check(session)
    if check:
        out["budget_check"] = check
    if lim:
        out["category_limits"] = lim
    alerts = session.alerts()
    if alerts:
        out["alerts"] = alerts
    out["disclaimer"] = DISCLAIMER
    return out
