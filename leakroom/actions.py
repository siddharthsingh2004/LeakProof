"""Human-in-the-loop actions. The model can only DRAFT; a user click (POST /action) is the only way to approve.

Everything in a draft is built here from the user's data: the model supplies a merchant name or an amount, and
Python validates it and writes the text. Nothing is ever sent anywhere. Approving a cancellation or a savings
target changes the numbers budget_summary reports, by Python arithmetic.
"""
from __future__ import annotations

from leakroom.recurring import find_recurring
from leakroom.summary import budget_summary

EMAIL = """Hello {merchant} support,

Please cancel my subscription now so that I am not charged again. My most recent charge was ${amount:,.2f} on {date} ({cadence} billing).

Please confirm the cancellation in writing, and let me know whether any unused part of the current period can be refunded.

Thank you,
[Your name]
[Email address on the account]"""


def _find_existing(session, kind: str, key: str):
    return next((a for a in session.actions if a["type"] == kind and a["key"] == key and a["status"] == "pending"), None)


def _new(session, kind: str, key: str, title: str, **body) -> dict:
    action = {"id": f"a{len(session.actions) + 1}", "type": kind, "key": key, "status": "pending", "title": title, **body}
    session.actions.append(action)
    return action


def draft_cancel(session, merchant: str) -> dict:
    subs = [r for r in find_recurring(session.con)["recurring"] if r["type"] == "subscription" and r["still_active"]]
    hit = next((r for r in subs if r["merchant"].lower() == str(merchant).strip().lower()), None)
    if not hit:
        return {"error": f"There is no active subscription named {merchant!r} in the data.",
                "fix": "Use exactly one of: " + ", ".join(r["merchant"] for r in subs) if subs else "No active subscriptions were found."}
    if (dup := _find_existing(session, "cancel_subscription", hit["merchant"])):
        return {"action_id": dup["id"], "status": "pending_approval", "note": "Already drafted and waiting for the user."}
    email = {"subject": f"Request to cancel my {hit['merchant']} subscription",
             "body": EMAIL.format(merchant=hit["merchant"], amount=hit["latest_amount"], date=hit["last_date"], cadence=hit["cadence"])}
    a = _new(session, "cancel_subscription", hit["merchant"], f"Cancel {hit['merchant']}", email=email,
             monthly_cost=hit["monthly_cost"], annual_cost=hit["annual_cost"])
    return {"action_id": a["id"], "status": "pending_approval", "merchant": hit["merchant"],
            "monthly_cost": hit["monthly_cost"], "annual_cost": hit["annual_cost"],
            "note": "A draft email is now shown to the user with Approve and Reject buttons. Nothing has been sent or changed. "
                    "Tell the user it is waiting for their approval; never say it was sent or done."}


def draft_savings(session, monthly_amount) -> dict:
    try:
        amount = round(float(monthly_amount), 2)
    except (TypeError, ValueError):
        return {"error": "monthly_amount must be a number.", "fix": "Pass a dollar amount per month, e.g. 500."}
    b = budget_summary(session)
    if "avg_monthly_left_over" not in b:
        return {"error": "No fully covered month to base a target on.", "fix": "Upload more complete months first."}
    left = b["avg_monthly_left_over"]
    if amount <= 0 or amount > left:
        return {"error": f"A target of ${amount:,.2f}/month is not possible: the average left over is ${left:,.2f}/month.",
                "fix": f"Choose an amount between 1 and {left:,.2f}."}
    if (dup := _find_existing(session, "savings_target", f"{amount:.2f}")):
        return {"action_id": dup["id"], "status": "pending_approval", "note": "Already drafted and waiting for the user."}
    target = {"monthly_amount": amount, "pct_of_avg_income": round(amount / b["avg_monthly_income"] * 100, 1),
              "avg_monthly_left_over": left, "left_over_after_target": round(left - amount, 2),
              "based_on_months": b["months_used_for_averages"]}
    a = _new(session, "savings_target", f"{amount:.2f}", f"Set aside ${amount:,.2f} a month", target=target)
    return {"action_id": a["id"], "status": "pending_approval", **target,
            "note": "A savings target is now shown to the user with Approve and Reject buttons. It is only a number they set aside; "
                    "it is not a recommendation about what to invest in. Say it is waiting for their approval."}


def decide(session, action_id: str, decision: str) -> dict:
    """Called only by the HTTP endpoint, i.e. by the user's click. The model has no tool that reaches this."""
    a = next((x for x in session.actions if x["id"] == action_id), None)
    if a is None:
        return {"error": "No such action."}
    if a["status"] != "pending":
        return {"error": f"Already {a['status']}."}
    if decision not in ("approve", "reject"):
        return {"error": "decision must be 'approve' or 'reject'."}
    a["status"] = "approved" if decision == "approve" else "rejected"
    if decision == "approve":
        if a["type"] == "savings_target":
            session.goals["monthly_savings_target"] = a["target"]["monthly_amount"]
        elif a["type"] == "cancel_subscription" and a["key"] not in session.approved_cancellations:
            session.approved_cancellations.append(a["key"])
    return {"ok": True, "status": a["status"]}
