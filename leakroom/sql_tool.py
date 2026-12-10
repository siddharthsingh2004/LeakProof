"""run_sql: the only way the LLM touches the data. Read-only, capped, time-limited, per-session.

Never raises. On failure it returns {"error": ..., "fix": ..., "schema": ...} so the model can correct itself.
"""
from __future__ import annotations

import threading
from decimal import Decimal

import duckdb

MAX_ROWS = 200
TIMEOUT_S = 5.0

SCHEMA_DOC = """Tables/views (DuckDB). Use `spending` for any question about how much was spent.

spending(txn_id, date, month 'YYYY-MM', account 'checking'|'card', merchant, category, kind, spent, description_raw)
  One row per thing that counts as spending. `spent` is POSITIVE money spent; negative = refund or reimbursement.
  Total spending = sum(spent). Card payments, transfers and income are NOT in this view.

transactions(txn_id, date, account, description_raw, merchant, amount, bank_category, kind, source_file, category, spend_amount)
  Every row from the uploaded files. `amount` is signed (money out negative, money in positive, both accounts).
  kind: spend | income | fee | refund | card_payment | internal_transfer | p2p
  Use it for income (kind='income'), transfers, or looking at raw rows. Do NOT sum `amount` to get spending."""

_FIX = {
    "Catalog Error": "A table, view or column name is wrong. Use only the names in `schema`.",
    "Binder Error": "A column or function is wrong or ambiguous. Check the column names in `schema`.",
    "Parser Error": "The SQL did not parse. Send one plain SELECT statement.",
    "Conversion Error": "A value could not be cast. Check column types in `schema`.",
}


def _err(msg: str, fix: str) -> dict:
    return {"error": msg, "fix": fix, "schema": SCHEMA_DOC}


def run_sql(con: duckdb.DuckDBPyConnection, sql: str, max_rows: int = MAX_ROWS, timeout_s: float = TIMEOUT_S) -> dict:
    if not isinstance(sql, str) or not sql.strip():
        return _err("Empty query.", "Send one SELECT statement.")
    sql = sql.strip().rstrip(";").strip()
    try:
        stmts = con.extract_statements(sql)
    except Exception as e:  # unparseable
        return _err(f"Parser Error: {str(e)[:300]}", _FIX["Parser Error"])
    if len(stmts) != 1:
        return _err("Only one statement per call.", "Send a single SELECT statement without semicolons in the middle.")
    if stmts[0].type != duckdb.StatementType.SELECT:
        return _err(f"Only SELECT is allowed (got {stmts[0].type.name}).",
                    "This tool is read-only. Rewrite as a SELECT, or tell the user the change needs their approval.")

    cur = con.cursor()  # own cursor: an interrupt cannot disturb other work on the connection
    timer = threading.Timer(timeout_s, cur.interrupt)
    timer.start()
    try:
        res = cur.execute(f"SELECT * FROM ({sql}) AS q LIMIT {int(max_rows) + 1}")
        cols = [c[0] for c in res.description]
        fetched = res.fetchall()
    except duckdb.InterruptException:
        return _err(f"Query took longer than {timeout_s:g}s and was stopped.", "Filter by date or aggregate first, then retry.")
    except Exception as e:
        msg = str(e)
        fix = next((v for k, v in _FIX.items() if k in msg), "Check the query against `schema` and retry.")
        if "permission" in msg.lower() or "external access" in msg.lower() or "disabled" in msg.lower():
            fix = "File and network access is disabled. Query only the tables in `schema`."
        return _err(msg[:400], fix)
    finally:
        timer.cancel()
        cur.close()

    truncated = len(fetched) > max_rows
    def plain(v):  # JSON-safe: dates to ISO strings, exact DECIMAL sums to ordinary numbers
        return v.isoformat() if hasattr(v, "isoformat") else float(v) if isinstance(v, Decimal) else v
    rows = [[plain(v) for v in r] for r in fetched[:max_rows]]
    return {"columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated,
            "note": f"Showing the first {max_rows} rows; aggregate or filter to see the rest." if truncated else ""}
