from pathlib import Path

from fastapi.testclient import TestClient

import app as A

DATA = Path(__file__).resolve().parent.parent / "data"
c = TestClient(A.app)


def test_index_and_health():
    r = c.get("/")
    assert r.status_code == 200 and "Leakroom" in r.text and r.headers["cache-control"] == "no-cache"
    assert c.get("/health").json() == {"status": "ok"}


def test_demo_then_answer_changes_status():
    d = c.post("/demo").json()
    sid = d["session_id"]
    assert d["status"]["loaded"] and d["status"]["sample"] and len(d["status"]["questions"]) == 4
    assert "txn_ids" not in d["status"]["questions"][0]          # the UI gets counts, not row ids
    a = c.post("/answer", json={"session_id": sid, "answers": {"Casey Morgan": "repayment", "Jordan Lee": "reimbursement"}}).json()
    assert len(a["status"]["questions"]) == 2 and a["status"]["answered"]["Jordan Lee"] == "reimbursement"


def test_upload_two_files_and_sessions_are_separate():
    files = [("files", (n, (DATA / n).read_bytes(), "text/csv")) for n in ("synthetic_checking.csv", "synthetic_card.csv")]
    a = c.post("/upload", files=files).json()
    b = c.post("/demo").json()
    assert a["status"]["loaded"] and a["session_id"] != b["session_id"]
    c.post("/answer", json={"session_id": a["session_id"], "answers": {"Sam Patel": "not_spending"}})
    assert "Sam Patel" not in {q["payee"] for q in c.post("/demo", params={"session_id": b["session_id"]}).json()["status"]["answered"]}


def test_unknown_layout_is_a_clear_422_not_a_crash():
    r = c.post("/upload", files=[("files", ("x.csv", b"foo,bar\n1,2\n", "text/csv"))])
    assert r.status_code == 422 and "recognize" in r.json()["error"]


def test_garbage_and_oversize_uploads_are_rejected_cleanly():
    r = c.post("/upload", files=[("files", ("x.csv", b"\x00\xff\xfe garbage", "text/csv"))])
    assert r.status_code in (400, 422)
    r = c.post("/upload", files=[("files", ("big.csv", b"a" * 5_000_100, "text/csv"))])
    assert r.status_code == 400


def test_answer_without_data_is_a_400():
    assert c.post("/answer", json={"session_id": "nope", "answers": {}}).status_code == 400


def test_session_cap_evicts_oldest():
    for _ in range(A.MAX_SESSIONS + 5):
        A.get_session(None)
    assert len(A.sessions) <= A.MAX_SESSIONS
