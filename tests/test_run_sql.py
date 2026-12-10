import json
from pathlib import Path

import pytest

from leakroom.normalize import load_duckdb, normalize
from leakroom.sql_tool import run_sql, MAX_ROWS

DATA = Path(__file__).resolve().parent.parent / "data"


def make_con():
    rows, _ = normalize([(p.name, p.read_bytes().decode()) for p in (DATA / "synthetic_checking.csv", DATA / "synthetic_card.csv")])
    return load_duckdb(rows)


@pytest.fixture()
def con():
    return make_con()


def test_monthly_spending_via_view_matches_truth(con):
    truth = json.loads((DATA / "ground_truth.json").read_text())
    out = run_sql(con, "SELECT month, round(sum(spent),2) AS total FROM spending WHERE kind IN ('spend','fee','refund') GROUP BY 1 ORDER BY 1")
    assert dict(out["rows"]) == pytest.approx(truth["monthly_spending"])


def test_with_cte_is_allowed(con):
    out = run_sql(con, "WITH m AS (SELECT merchant, sum(spent) s FROM spending GROUP BY 1) SELECT * FROM m ORDER BY s DESC LIMIT 3;")
    assert out["row_count"] == 3 and "error" not in out


@pytest.mark.parametrize("sql", [
    "DROP TABLE transactions",
    "DELETE FROM transactions",
    "UPDATE transactions SET amount = 0",
    "INSERT INTO transactions SELECT * FROM transactions",
    "CREATE TABLE x AS SELECT 1",
    "SELECT 1; DROP TABLE transactions",
    "COPY transactions TO '/tmp/leak.csv'",
    "ATTACH '/tmp/other.db'",
    "PRAGMA database_list",
    "INSTALL httpfs",
    "SET enable_external_access=true",
    "CALL pragma_version()",
    "EXPLAIN SELECT 1",
])
def test_non_select_is_refused_and_data_survives(con, sql):
    out = run_sql(con, sql)
    assert "error" in out and "rows" not in out
    assert con.execute("SELECT count(*) FROM transactions").fetchone()[0] > 0


@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('/etc/hosts')",
    "SELECT * FROM read_text('/etc/hosts')",
    "SELECT * FROM glob('/*')",
    "SELECT * FROM read_csv('https://example.com/x.csv')",
])
def test_file_and_network_access_blocked_inside_a_select(con, sql):
    out = run_sql(con, sql)
    assert "error" in out and "rows" not in out


def test_settings_cannot_be_reenabled_even_directly(con):
    with pytest.raises(Exception):
        con.execute("SET enable_external_access=true")


def test_row_cap_and_truncation_flag(con):
    out = run_sql(con, "SELECT * FROM range(1000)")
    assert out["row_count"] == MAX_ROWS and out["truncated"] is True and out["note"]


def test_timeout_stops_runaway_query(con):
    out = run_sql(con, "SELECT count(*) FROM range(100000000) a, range(100000000) b", timeout_s=1.0)
    assert "error" in out and "stopped" in out["error"]


def test_errors_carry_a_fix_and_the_schema(con):
    out = run_sql(con, "SELECT nonexistent_col FROM spending")
    assert "error" in out and out["fix"] and "spending(" in out["schema"]
    out = run_sql(con, "   ")
    assert "error" in out


def test_sessions_are_isolated():
    a, b = make_con(), make_con()
    a.execute("CREATE TABLE only_in_a AS SELECT 1 AS x")
    assert "error" in run_sql(b, "SELECT * FROM only_in_a")
    assert run_sql(a, "SELECT * FROM only_in_a")["rows"] == [[1]]


def test_sums_are_exact_not_float_noise(con):
    out = run_sql(con, "SELECT month, sum(spent) FROM spending GROUP BY 1 ORDER BY 1")
    assert all(round(v, 2) == v for _, v in out["rows"])
    json.dumps(out)  # the whole result must be JSON-serializable for the LLM
