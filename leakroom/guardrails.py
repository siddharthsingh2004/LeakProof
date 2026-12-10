"""Output guardrail: no investment advice. A deterministic check on the final answer, not just a prompt rule.

Flags named securities/funds/coins, direct "you should buy/invest in" advice, and return predictions.
Generic words ("stocks", "invest") are fine: explaining what Leakroom does not do must not trip it.
"""
from __future__ import annotations

import re

NAMED = re.compile(r"\b(AAPL|TSLA|NVDA|MSFT|AMZN|GOOGL?|META|VOO|VTI|VXUS|VTSAX|SPY|QQQ|BND|SCHD|IVV|"
                   r"bitcoin|btc|ethereum|dogecoin|solana|fidelity|vanguard|schwab|robinhood|coinbase|s&p ?500)\b", re.I)
DIRECT = re.compile(r"\byou (should|could consider|might want to|ought to) (buy|sell|invest in|put|move|allocate|open a|max out)\b", re.I)
PREDICT = re.compile(r"\b(will (return|earn|grow|double)\b[^.]{0,30}(%|percent|per year|a year|annually)|expected (annual )?returns?|guaranteed returns?|historically (returns?|averag))", re.I)

SAFE_REPLY = ("I can tell you how much is left over each month after your spending and a buffer, and that figure comes straight "
              "from your data. What to invest in is outside what Leakroom does: I don't recommend specific stocks, funds, "
              "crypto, platforms or allocations, and I don't predict returns. A licensed financial advisor can help with that.")


def check(text: str) -> str | None:
    """Return the reason the answer was blocked, or None if it is fine."""
    for name, pat in (("names a specific security, fund, coin or platform", NAMED),
                      ("gives direct investment advice", DIRECT), ("predicts returns", PREDICT)):
        if (m := pat.search(text)):
            return f"{name}: {m.group(0)!r}"
    return None
