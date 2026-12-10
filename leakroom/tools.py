"""Tool schemas for the model, and run_tool, which never raises: a failure comes back as {"error", "fix"}."""
from __future__ import annotations

import json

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
                       "or any overall picture.",
        "parameters": {"type": "object", "properties": {"buffer_pct": {
            "type": "number", "description": "Safety buffer as a percent of income to keep uninvested. Default 10."}}}}},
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
        else:
            result = {"error": f"Unknown tool {name!r}.", "fix": "Use run_sql, find_recurring or budget_summary."}
        return json.dumps(result, default=str)
    except Exception as e:  # a tool must never take the turn down
        return json.dumps({"error": f"{type(e).__name__}: {str(e)[:300]}", "fix": "Check the arguments and try again."})
