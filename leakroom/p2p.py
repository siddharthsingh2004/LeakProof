"""Peer-to-peer money (Zelle, Venmo): net it into spending, and ask about what is unclear.

Rules, in plain words:
  * Money you send to a person counts as spending (unless you tag the payee 'not_spending').
  * Money people send you offsets recent money you sent (within window_days), whoever they are,
    because a friend can repay a split that someone else fronted. The offset is credited to the
    month of the ORIGINAL payment so a late repayment does not make one month look expensive.
  * Only inflows from someone you ALSO sent money to are matched automatically. Every other inflow
    does nothing until you say what it was, so spending is never understated while a question is open.
    'repayment' = matches recent outflows. 'reimbursement' = their share of a bill: reduces spending
    in its own month. 'income' = gift or sale. 'not_spending' = ignore.
Pure Python, deterministic. The LLM never touches these numbers.
"""
from __future__ import annotations

import re
from collections import defaultdict

CATEGORIES = ["Rent", "Groceries", "Dining", "Transport", "Shopping", "Entertainment", "Health Care", "Travel",
              "Bills & utilities", "Education", "Gifts & social", "Other"]   # the user's choices; names match the bank's where they overlap
NOT_SPENDING = "not_spending"
INFLOW_ROLES = {"repayment": "Paying me back for something I sent them money for (a split I fronted)",
                "reimbursement": "Their share of a bill I paid myself (rent, utilities, groceries)",
                "income": "Income or a gift (not a repayment)",
                NOT_SPENDING: "Ignore it (e.g. money moved between my own accounts)"}
UNCATEGORIZED = "Uncategorized P2P"
_MEMO = re.compile(r'for "(.*)"', re.I)


def _memo(desc: str) -> str:
    m = _MEMO.search(desc)
    return m.group(1).split('"; Conf')[0] if m else ""


def net_p2p(rows, tags: dict[str, str] | None = None, window_days: int = 30) -> dict:
    """Sets spend_amount / category / kind on p2p rows in place. Returns a summary.

    tags: payee -> one of CATEGORIES, 'not_spending', 'repayment', or 'income'.
    spend_amount convention everywhere: negative = counts as spending, positive = reduces spending.
    """
    tags = tags or {}
    p2p = [r for r in rows if r.kind == "p2p"]
    outs, ins = [], []
    for r in sorted(p2p, key=lambda r: r.date):
        tag = tags.get(r.merchant)
        if r.amount < 0:
            if tag == NOT_SPENDING:
                r.kind, r.spend_amount = "internal_transfer", 0.0
            else:
                r.category = tag if tag in CATEGORIES else UNCATEGORIZED
                outs.append(r)
        else:
            if tag == "income":
                r.kind = "income"
            elif tag == NOT_SPENDING:
                r.kind = "internal_transfer"
            else:
                ins.append(r)

    out_payees = {o.merchant for o in outs}
    left = {id(o): -o.amount for o in outs}   # how much of each outflow is not yet offset
    unresolved: dict[str, dict] = defaultdict(lambda: {"n": 0, "total": 0.0, "txn_ids": []})
    offset_total = reimb_total = 0.0
    for i in ins:
        tag = tags.get(i.merchant)
        if tag == "reimbursement":
            i.spend_amount = round(i.amount, 2)
            reimb_total += i.amount
            continue
        avail = i.amount
        matchable = tag == "repayment" or (tag is None and i.merchant in out_payees)
        for o in outs if matchable else []:  # oldest first
            if avail < 0.005:
                break
            if o.date <= i.date and (i.date - o.date).days <= window_days and left[id(o)] > 0.005:
                take = min(avail, left[id(o)])
                left[id(o)] -= take
                avail -= take
                offset_total += take
        if avail > 0.005:
            if tag == "repayment":
                i.spend_amount = round(avail, 2)       # no outflow left to match: reduces spending in its own month
                reimb_total += avail
            else:
                u = unresolved[i.merchant]
                u["n"] += 1; u["total"] += avail; u["txn_ids"].append(i.txn_id)
    for o in outs:
        o.spend_amount = -round(left[id(o)], 2)
    return {"p2p_out": round(-sum(o.amount for o in outs), 2),
            "p2p_in": round(sum(i.amount for i in ins), 2),
            "offset_by_inflows": round(offset_total, 2),
            "reimbursements_without_match": round(reimb_total, 2),
            "unresolved_inflows": {k: {**v, "total": round(v["total"], 2)} for k, v in unresolved.items()}}


def build_questions(rows, summary: dict, tags: dict[str, str] | None = None,
                    min_total: float = 50.0, max_questions: int = 8) -> list[dict]:
    """Multiple-choice questions, one per payee, biggest first. Answer by putting payee -> choice in tags."""
    tags = tags or {}
    qs = []
    for payee, u in summary["unresolved_inflows"].items():
        qs.append({"type": "inflow_role", "payee": payee, "total": u["total"], "txn_ids": u["txn_ids"],
                   "prompt": f"{payee} sent you ${u['total']:,.2f} ({u['n']} payment(s)) that did not match anything you sent. What was it?",
                   "options": INFLOW_ROLES})
    by_payee = defaultdict(list)
    for r in rows:
        if r.kind == "p2p" and r.amount < 0 and r.merchant not in tags:
            by_payee[r.merchant].append(r)
    for payee, rs in by_payee.items():
        total = -sum(r.amount for r in rs)
        if total >= min_total:
            memos = sorted({m for m in (_memo(r.description_raw) for r in rs) if m})[:3]
            hint = f' Notes you wrote: {", ".join(repr(m) for m in memos)}.' if memos else " There was no note on them."
            qs.append({"type": "outflow_category", "payee": payee, "total": round(total, 2),
                       "txn_ids": [r.txn_id for r in rs],
                       "prompt": f"You sent {payee} ${total:,.2f} in {len(rs)} payment(s).{hint} What was it for?",
                       "options": {c: c for c in CATEGORIES} | {NOT_SPENDING: "Not spending (e.g. to myself, a loan I will get back)"}})
    qs.sort(key=lambda q: -q["total"])
    return qs[:max_questions]
