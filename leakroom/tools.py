"""Tool schemas for the model, and run_tool, which never raises: a failure comes back as {"error", "fix"}."""
from __future__ import annotations

import json

from leakroom.actions import draft_cancel, draft_savings
from leakroom.charts import CHARTS, make_chart
from leakroom.recurring import find_recurring
from leakroom.sql_tool import SCHEMA_DOC, run_sql
from leakroom.summary import budget_summary

TOOLS = [
    {"type": "function", "function": {
        "name": "run_sql",
        "description": "Run ONE read-only SELECT (DuckDB) over the user's transactions. Use the `spending` view for any "
                       "question about how much was spent. Returns at most 200 rows. Use it for totals, breakdowns by "
                       "month/merchant/category, and looking at specific rows.\n\n" + SCHEMA_DOC,
        "parameters": {"type": "object", "properties": {"sql": {"type": "string", "description": "One SELECT statement."}},
                       "required": ["sql"]}}},
    {"type": "function", "function": {
        "name": "find_recurring",
        "description": "Find recurring charges (subscriptions and bills): cadence, amount pattern, price changes, monthly "
                       "and annual cost, whether still active, and a confidence. Deterministic. Call this for any question "
                       "about subscriptions, recurring charges or forgotten charges.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "budget_summary",
        "description": "Monthly income, spending and what is left over, plus the investable surplus per month "
                       "(income minus spending minus a buffer). Includes which months are fully covered by every uploaded "
                       "account and any data warnings. Call this for 'how much can I invest', 'where does my money go', "
                       "or any overall picture. If the user set budget goals, it also returns budget_check: actual needs, "
                       "wants and saving against their targets, and category_limits: each category limit the user set against actual spending. It also returns alerts: limits crossed or nearly "
                       "crossed this month, missed goals, price rises and new recurring charges.",
        "parameters": {"type": "object", "properties": {"buffer_pct": {
            "type": "number", "description": "Safety buffer as a percent of income to keep uninvested. Default 10."}}}}},
    {"type": "function", "function": {
        "name": "make_chart",
        "description": "Show the user a chart. The numbers are computed for you; you only choose which chart. "
                       "category_breakdown = spending by category (optionally for one month); monthly_trend = income vs "
                       "spending per month; subscriptions = cost per month of each active subscription.",
        "parameters": {"type": "object", "properties": {
            "chart": {"type": "string", "enum": list(CHARTS)},
            "month": {"type": "string", "description": "Optional YYYY-MM, only for category_breakdown."}},
            "required": ["chart"]}}},
    {"type": "function", "function": {
        "name": "draft_action",
        "description": "Prepare an action for the USER to approve. You can only draft: the user sees the draft with Approve and "
                       "Reject buttons, and nothing happens until they click. Types: cancel_subscription (needs `merchant`, "
                       "exactly as find_recurring names it; drafts a cancellation email) and savings_target (needs "
                       "`monthly_amount`, dollars to set aside per month). Only draft when the user asks for it or agrees to "
                       "your offer. Never say a draft was sent or done.",
        "parameters": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["cancel_subscription", "savings_target"]},
            "merchant": {"type": "string"}, "monthly_amount": {"type": "number"}},
            "required": ["type"]}}},
]


def run_tool(session, name: str, args: dict) -> str:
    try:
        if not session.loaded:
            return json.dumps({"error": "No data has been uploaded yet.",
                               "fix": "Ask the user to upload their checking and credit card CSVs, or press 'Use sample data'."})
        if name == "run_sql":
            result = run_sql(session.con, args.get("sql", ""))
        elif name == "find_recurring":
            result = find_recurring(session.con)
        elif name == "budget_summary":
            result = budget_summary(session, args.get("buffer_pct", 10.0))
        elif name == "make_chart":
            result = make_chart(session, args.get("chart", ""), args.get("month"))
        elif name == "draft_action":
            kind = args.get("type")
            result = (draft_cancel(session, args.get("merchant", "")) if kind == "cancel_subscription"
                      else draft_savings(session, args.get("monthly_amount")) if kind == "savings_target"
                      else {"error": f"Unknown action type {kind!r}.", "fix": "Use cancel_subscription or savings_target."})
        else:
            result = {"error": f"Unknown tool {name!r}.", "fix": "Use run_sql, find_recurring, budget_summary, make_chart or draft_action."}
        return json.dumps(result, default=str)
    except Exception as e:  # a tool must never take the turn down
        return json.dumps({"error": f"{type(e).__name__}: {str(e)[:300]}", "fix": "Check the arguments and try again."})
