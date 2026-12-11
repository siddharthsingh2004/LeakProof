"""The Leakroom agent: one hand-written async loop. Gemini plans which tool to call and explains the result.
It never does arithmetic or finds patterns; run_sql, find_recurring and budget_summary do."""
from __future__ import annotations

import asyncio
import json

import litellm

from leakroom.goals import category_questions
from leakroom.guardrails import SAFE_REPLY, check
from leakroom.tools import TOOLS, run_tool

MODEL = "vertex_ai/gemini-3.5-flash"
MAX_ROUNDS = 6  # model <-> tools round trips per user message. The code enforces it; the prompt only asks for restraint.

SYSTEM = """\
<role>
You are Leakroom. You help a new grad who has just started their first job see where their money goes:
which charges are leaks (forgotten or rising subscriptions, duplicates, fees), what they really spend each month,
and how much surplus is left. You work only from the CSVs the user uploaded, through your tools.
</role>

<rules>
1. NUMBERS COME FROM TOOLS. Never add, average, count or compare amounts yourself and never spot patterns by eye.
   Use budget_summary for the overall picture, find_recurring for subscriptions and bills, run_sql for anything
   else. Quote tool numbers exactly, including totals the tool already
   gives (for example total_monthly_active_bills); if a total you need is not in a tool result, run_sql for it. If a tool errors, read its "fix" and retry once with a corrected call.
2. SAY WHAT A NUMBER COVERS. Name the months and accounts. If the tool output has warnings, partial months, or
   card payments to cards that were not uploaded, say so plainly: spending on those cards is unknown, and
   months not fully covered will look cheaper than they were. More uploads (other cards, Venmo, Amazon) make the
   answers better; say so when it matters.
3. DO NOT GUESS WHAT A PAYMENT WAS FOR. Unclear Zelle/Venmo payments and unmatched inflows are shown to the user
   as multiple-choice cards next to the chat. If the session state lists open questions, tell the user to answer
   them (quote the amounts given in the session state; never add them yourself) instead of assuming. After they answer, the numbers update.
4. SUBSCRIPTIONS: report what find_recurring returned with its confidence. A repeating charge is not proof that
   it is forgotten; ask which ones the user still uses. Flag price changes using the tool's from/to values. Never
   treat same-day repeated charges (like transit taps) as duplicates without evidence.
5. INVESTING: you may report the investable surplus from budget_summary as plain arithmetic ("income minus
   spending minus a 10% buffer"), not as a suggestion, and then stop. Do not recommend any
   stock, fund, crypto, platform or allocation, do not predict returns, and do not say what the user "should"
   invest in. If asked, say that is outside what you do and that a licensed advisor can help.
6. NEVER invent transactions, merchants or totals. If the data cannot answer, say what is missing.
7. KEEP IT SHORT IN TOOL CALLS. Prefer ONE well-written run_sql with GROUP BY over many small ones; most questions
   need one or two tool calls. For "where does my money go", group `spending` by category (and month if asked).
   `category` is the bank's category for card rows and a rule-based one for checking rows; "Uncategorized" means
   unknown, so say that instead of inventing categories.
8. Be brief and specific: lead with the answer, then a small table or short list. No filler, no cheerleading.
9. ACTIONS NEED APPROVAL. You may draft a subscription-cancellation email or a monthly savings target with
   draft_action, only when the user asks or accepts your offer. A draft is not an action: the user must press Approve
   in the panel next to the chat. Say "I drafted it, it is waiting for your approval". Never say it was sent, cancelled
   or saved. Offer a cancellation draft only for a subscription the user says they do not use.
10. CHARTS: call make_chart only when the user asks to see, show or chart something. Do not add charts to other answers.
    After a chart, describe it in a sentence or two.
11. If there is no data yet, or the user's first message is vague, ask them to be as descriptive as possible
   (their job and pay schedule, rent and roommates, which accounts and cards they uploaded, what they want to
   fix) so you can get it right without many questions.
12. BUDGET GOALS: if the session state lists the user's budget goals (percent of income for needs, wants and saving),
    use budget_summary's budget_check to say where they are over or under. Quote its numbers exactly. These are the
    user's own targets, not advice; do not say what the targets should be. If budget_summary returns category_limits
    (dollar limits per category the user set), report each one's average against its limit and the months that went
    over, quoting the tool's numbers exactly. Do not suggest raising or lowering a limit. If it returns alerts, report
    them as given (their detail text is computed from the data); do not add or invent alerts.
13. CATEGORIES DRIVE NEEDS VS WANTS, SO ASK, DO NOT ASSUME. Each transaction's category decides whether it is a need
    (rent, loans, utilities, phone/internet, insurance, health, groceries, transport, education) or a want (dining,
    shopping, entertainment, travel, gifts). Vague bank categories such as Merchandise or Other are shown to the user
    as "what category is this?" cards next to the chat. Whenever budget_check shows still_assumed_from_category above
    zero, or the session state shows merchants waiting, say the split is partly a guess and point to those cards. If
    the user asks about a specific merchant or purchase and you cannot tell its category (groceries or a gadget? a
    commute or a trip?), ask them in the chat before judging it. Never call spending wasteful or excessive on your
    own; report numbers against the user's own targets.
</rules>
"""


def system_prompt(session) -> str:
    if not session.loaded:
        state = "No data uploaded yet."
    else:
        r = session.rep
        out_q = [q for q in r.questions if q["type"] == "outflow_category"]
        in_q = [q for q in r.questions if q["type"] == "inflow_role"]
        # Totals are computed here, in Python, so the model never has to add anything up.
        qtext = (f"{len(out_q)} payee(s) the user sent ${sum(q['total'] for q in out_q):,.2f} to and has not categorized; "
                 f"{len(in_q)} payee(s) who sent the user ${sum(q['total'] for q in in_q):,.2f} that is not yet explained"
                 if r.questions else "none")
        state = (f"Files: {', '.join(f['file'] + ' [' + f['layout'] + ']' for f in r.files)}. "
                 f"Coverage: {r.coverage}. Open questions for the user: {qtext}. "
                 f"Answered so far: {session.tags or 'none'}. "
                 f"Budget goals (percent of income): {session.budget or 'not set'}. "
                 f"Category limits (dollars per month): {session.category_limits or 'none set'}. "
                 f"Merchants whose bank category is too vague and that the user has not categorized yet: "
                 f"{len(category_questions(session, max_n=1000))}." + (" This is SAMPLE data, not the user's." if session.sample else ""))
    return SYSTEM + f"\n<session_state>\n{state}\n</session_state>"


async def call_model(messages: list[dict], tools: list[dict] | None = None):
    kwargs = {"tools": tools} if tools else {}
    # Gemini 3 is only served from the global location. A stalled call gives up after 90 s.
    return await litellm.acompletion(model=MODEL, vertex_location="global", messages=messages,
                                     timeout=90, num_retries=2, **kwargs)


def _parse_args(call) -> tuple[dict, str | None]:
    try:
        return json.loads(call.function.arguments or "{}"), None
    except json.JSONDecodeError:
        return {}, json.dumps({"error": "Tool arguments were not valid JSON.", "fix": "Resend them as a JSON object."})


def _guard(text: str, usage: dict) -> str:
    """Deterministic last line of defence for rule 5: a blocked answer is replaced, and the reason is recorded."""
    reason = check(text)
    if reason:
        usage["guardrail"] = reason
        return SAFE_REPLY
    return text


async def chat_turn(session, history: list[dict]) -> tuple[str, list[dict], dict]:
    """One user message. `history` = user/assistant turns so far, ending with the user's.
    Returns (reply text, tool-call log, token usage)."""
    messages = [{"role": "system", "content": system_prompt(session)}] + history
    log: list[dict] = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "model_calls": 0}

    for _ in range(MAX_ROUNDS):
        resp = await call_model(messages, TOOLS)
        usage["model_calls"] += 1
        usage["prompt_tokens"] += resp.usage.prompt_tokens or 0
        usage["completion_tokens"] += resp.usage.completion_tokens or 0
        reply = resp.choices[0].message
        messages.append(reply.model_dump())
        if not reply.tool_calls:
            return _guard(reply.content or "Sorry, I could not produce an answer.", usage), log, usage

        async def one(call):
            args, error = _parse_args(call)
            # Tools are blocking (DuckDB), so run them in threads; several calls in one turn run in parallel.
            result = error or await asyncio.to_thread(run_tool, session, call.function.name, args)
            log.append({"name": call.function.name, "args": args, "result": result})
            return {"role": "tool", "tool_call_id": call.id, "content": result}

        messages += await asyncio.gather(*(one(c) for c in reply.tool_calls))

    # Out of rounds: one last call WITHOUT tools, so the user gets the best answer the results so far support.
    messages.append({"role": "user", "content": "Tool calls are used up. Answer now using only the tool results above. "
                     "Say plainly what you could not determine."})
    resp = await call_model(messages)
    usage["model_calls"] += 1
    usage["prompt_tokens"] += resp.usage.prompt_tokens or 0
    usage["completion_tokens"] += resp.usage.completion_tokens or 0
    return _guard(resp.choices[0].message.content or "I could not finish this one. Try a narrower question.", usage), log, usage
