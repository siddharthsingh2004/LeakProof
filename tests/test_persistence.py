import json
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import app as A
from leakroom.normalize import Parsed, add_files, build, complete_months, normalize
from leakroom.session import Session
from leakroom.store import Codec, FileBackend, Store, make_store, user_key

DATA = Path(__file__).resolve().parent.parent / "data"
CARD = (DATA / "synthetic_card.csv").read_text()
CHECKING = (DATA / "synthetic_checking.csv").read_text()


def card_slice(first: str, last: str, name="card.csv") -> tuple[str, str]:
    """A valid Capital One file holding only the rows dated first..last."""
    lines = CARD.splitlines()
    keep = [l for l in lines[1:] if first <= l.split(",")[0] <= last]
    return name, "\n".join([lines[0], *keep]) + "\n"


# ---------------------------------------------------------------- merging uploads
def test_same_file_twice_adds_nothing():
    p = Parsed()
    first = add_files(p, [("card.csv", CARD)])
    n = len(p.rows)
    again = add_files(p, [("card_again.csv", CARD)])
    assert again == {"new": 0, "duplicates": n} and len(p.rows) == n and first["new"] == n


def test_overlapping_exports_equal_one_full_export():
    p = Parsed()
    add_files(p, [card_slice("2026-06-01", "2026-08-31", "a.csv")])
    res = add_files(p, [card_slice("2026-08-15", "2026-10-31", "b.csv")])
    assert res["duplicates"] > 0                                   # the overlap was recognised
    full = Parsed(); add_files(full, [("card.csv", CARD)])
    assert sorted(map(lambda r: (r.date, r.description_raw, r.amount), p.rows)) == sorted(map(lambda r: (r.date, r.description_raw, r.amount), full.rows))
    spend = lambda ps: round(sum(r.spend_amount for r in build(ps)[0]), 2)
    assert spend(p) == spend(full)                                 # no double counting in the money, not just the row count


def test_genuine_same_day_repeats_survive_a_remerge():
    line = "2026-09-01,2026-09-02,1234,MTA*NYCT PAYGO,Other Travel,3.00,\n"
    csv = "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n" + line * 3
    p = Parsed(); add_files(p, [("x.csv", csv)])
    assert len(p.rows) == 3                                        # three real taps in one file stay three
    add_files(p, [("x2.csv", csv)])
    assert len(p.rows) == 3                                        # the same export again adds none
    add_files(p, [("x3.csv", csv + line)])
    assert len(p.rows) == 4                                        # a later export with a fourth tap adds exactly one


def test_unknown_layout_changes_nothing():
    p = Parsed(); add_files(p, [("card.csv", CARD)])
    before = (len(p.rows), len(p.file_log))
    from leakroom.normalize import UnknownLayout
    with pytest.raises(UnknownLayout):
        add_files(p, [("ok.csv", CARD), ("bad.csv", "foo,bar\n1,2\n")])
    assert (len(p.rows), len(p.file_log)) == before


def test_gap_between_uploads_is_reported_and_not_counted():
    p = Parsed()
    add_files(p, [card_slice("2026-06-01", "2026-07-31", "a.csv"), card_slice("2026-09-01", "2026-10-31", "b.csv")])
    rows, rep = build(p)
    assert isinstance(rep.coverage["card"], list) and len(rep.coverage["card"]) == 2
    assert any("No card data between" in w for w in rep.warnings)
    assert "2026-08" not in complete_months(rep.coverage) and "2026-07" in complete_months(rep.coverage)


def test_touching_ranges_become_one_stretch():
    p = Parsed()
    add_files(p, [card_slice("2026-06-01", "2026-08-31", "a.csv"), card_slice("2026-09-01", "2026-10-31", "b.csv")])
    assert len(p.intervals["card"]) == 1


def test_normalize_wrapper_unchanged():
    rows, rep = normalize([("c.csv", CHECKING), ("d.csv", CARD)])
    assert rep.coverage["checking"] == ("2026-06-01", "2026-10-31") and not any("gap" in w for w in rep.warnings)


# ---------------------------------------------------------------- record round trip
def test_record_round_trip_keeps_numbers_and_preferences():
    s = Session(); s.load_sample()
    s.tags, s.budget, s.category_limits = {"Whole Foods": "Groceries"}, {"needs": 50, "wants": 30, "save": 20}, {"Dining": 300.0}
    s._rebuild()
    rec = json.loads(json.dumps(s.to_record()))                    # must survive real JSON
    t = Session.from_record(rec, "a@b.edu")
    q = "SELECT category, round(sum(spent),2) FROM spending GROUP BY 1 ORDER BY 1"
    assert t.con.execute(q).fetchall() == s.con.execute(q).fetchall()
    assert (t.budget, t.category_limits, t.tags, t.remember, t.resumed) == (s.budget, s.category_limits, s.tags, True, True)
    assert t.rep.coverage == s.rep.coverage


def test_unknown_record_version_is_refused():
    with pytest.raises(ValueError):
        Session.from_record({"v": 99})


# ---------------------------------------------------------------- the store
def test_codec_encrypts_and_wrong_key_fails():
    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    blob = Codec(k1).encode({"rows": [["secret merchant"]]})
    assert b"secret merchant" not in blob and Codec(k1).decode(blob) == {"rows": [["secret merchant"]]}
    with pytest.raises(Exception):
        Codec(k2).decode(blob)


def test_file_store_round_trip_and_delete(tmp_path):
    st = Store(FileBackend(str(tmp_path)), Codec(None), "file")
    st.put("A@B.edu", {"x": 1})
    assert st.get("a@b.edu") == {"x": 1}                           # emails are case-insensitive
    assert not any("b.edu" in f.name for f in tmp_path.iterdir()) and user_key("a@b.edu") in {f.stem for f in tmp_path.iterdir()}
    st.delete("a@b.edu"); assert st.get("a@b.edu") is None


def test_store_is_off_by_default_and_firestore_needs_a_key(monkeypatch):
    for k in ("LEAKROOM_STORE", "LEAKROOM_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert make_store()[0] is None
    monkeypatch.setenv("LEAKROOM_STORE", "firestore")
    st, why = make_store()
    assert st is None and "LEAKROOM_KEY" in why
    monkeypatch.setenv("LEAKROOM_STORE", "nonsense")
    assert make_store()[0] is None


# ---------------------------------------------------------------- the app
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "store", Store(FileBackend(str(tmp_path)), Codec(Fernet.generate_key().decode()), "file"))
    monkeypatch.setenv("LEAKROOM_DEV_USER", "sid@example.edu")
    A.sessions.clear()
    return TestClient(A.app)


def files(*pairs):
    return [("files", (n, t.encode(), "text/csv")) for n, t in pairs]


def test_identity_sources(monkeypatch):
    monkeypatch.delenv("LEAKROOM_DEV_USER", raising=False)
    monkeypatch.delenv("IAP_AUDIENCE", raising=False)
    monkeypatch.delenv("LEAKROOM_TRUST_IAP_HEADER", raising=False)
    c = TestClient(A.app)
    h = {"x-goog-authenticated-user-email": "accounts.google.com:Forged@evil.com"}
    assert c.get("/me", headers=h).json()["user"] is None                 # a header alone is not trusted
    monkeypatch.setenv("LEAKROOM_TRUST_IAP_HEADER", "1")
    assert c.get("/me", headers=h).json()["user"] == "forged@evil.com"
    monkeypatch.setenv("IAP_AUDIENCE", "/projects/1/x")
    assert c.get("/me", headers=h).json()["user"] is None                 # audience set: only a verified token counts


def test_save_resume_and_build_on_previous_spending(client):
    sid = client.post("/upload", files=files(("card.csv", card_slice("2026-06-01", "2026-08-31")[1]))).json()["session_id"]
    assert client.get("/me").json()["saved"] is None
    assert client.post("/remember", json={"session_id": sid, "remember": True}).status_code == 200
    client.post("/goals", json={"session_id": sid, "recommended": True})
    saved = client.get("/me").json()["saved"]
    assert saved["has_goals"] and saved["transactions"] > 0
    # a later visit: a brand new browser session resumes, then adds the next export
    r = client.post("/resume").json()
    sid2 = r["session_id"]; assert r["status"]["budget"] == {"needs": 50, "wants": 30, "save": 20} and r["status"]["remember"]
    up = client.post("/upload", files=files(("card2.csv", card_slice("2026-08-15", "2026-10-31")[1])), data={"session_id": sid2}).json()
    assert up["added"]["new"] > 0 and up["added"]["duplicates"] > 0
    assert client.get("/me").json()["saved"]["transactions"] == len(A.sessions[sid2].parsed.rows) > saved["transactions"]
    # and the goals are still there on a third visit
    assert client.post("/resume").json()["status"]["budget"]["save"] == 20


def test_never_saves_sample_and_never_overwrites_silently(client):
    sid = client.post("/demo").json()["session_id"]
    assert client.post("/remember", json={"session_id": sid, "remember": True}).status_code == 400
    s1 = client.post("/upload", files=files(("card.csv", CARD))).json()["session_id"]
    assert client.post("/remember", json={"session_id": s1, "remember": True}).status_code == 200
    s2 = client.post("/upload", files=files(("card.csv", card_slice("2026-06-01", "2026-06-30")[1]))).json()["session_id"]
    r = client.post("/remember", json={"session_id": s2, "remember": True})
    assert r.status_code == 409                                           # a fresh session may not replace the saved record
    n = client.get("/me").json()["saved"]["transactions"]
    assert n == len(A.sessions[s1].parsed.rows)


def test_forget_deletes_and_signed_out_cannot_save(client, monkeypatch):
    sid = client.post("/upload", files=files(("card.csv", CARD))).json()["session_id"]
    client.post("/remember", json={"session_id": sid, "remember": True})
    assert client.post("/forget", params={"session_id": sid}).json()["deleted"]
    assert client.get("/me").json()["saved"] is None and client.post("/resume").status_code == 404
    monkeypatch.delenv("LEAKROOM_DEV_USER")
    assert client.post("/remember", json={"session_id": sid, "remember": True}).status_code == 400


def test_unreadable_saved_record_is_reported_not_fatal(client, monkeypatch):
    sid = client.post("/upload", files=files(("card.csv", CARD))).json()["session_id"]
    client.post("/remember", json={"session_id": sid, "remember": True})
    monkeypatch.setattr(A, "store", Store(A.store.backend, Codec(Fernet.generate_key().decode()), "file"))   # the key changed
    assert client.get("/me").json()["saved"] == {"unreadable": True}
    assert client.post("/resume").status_code == 422
    assert client.post("/forget", params={"session_id": sid}).json()["deleted"]


def test_without_a_store_nothing_is_offered(monkeypatch):
    monkeypatch.setattr(A, "store", None)
    monkeypatch.setenv("LEAKROOM_DEV_USER", "sid@example.edu")
    c = TestClient(A.app)
    assert c.get("/me").json()["persistence"] is False
    sid = c.post("/upload", files=files(("card.csv", CARD))).json()["session_id"]
    assert c.post("/remember", json={"session_id": sid, "remember": True}).status_code == 400


def test_same_file_added_twice_is_listed_once_and_saved_files_are_private(tmp_path):
    p = Parsed(); add_files(p, [("card.csv", CARD)]); add_files(p, [("card.csv", CARD)])
    assert len(p.file_log) == 1
    st = Store(FileBackend(str(tmp_path / "s")), Codec(None), "file"); st.put("a@b.edu", {"x": 1})
    f = next((tmp_path / "s").iterdir())
    assert oct(f.stat().st_mode & 0o777) == "0o600" and oct((tmp_path / "s").stat().st_mode & 0o777) == "0o700"


class _Down:
    """A backend whose service is down, like Firestore with the API not enabled."""
    def get(self, k): raise RuntimeError("PermissionDenied")
    put = delete = get


def test_storage_outage_is_not_reported_as_a_bad_key(monkeypatch):
    monkeypatch.setattr(A, "store", Store(_Down(), Codec(None), "firestore"))
    monkeypatch.setenv("LEAKROOM_DEV_USER", "sid@example.edu")
    c = TestClient(A.app)
    me = c.get("/me").json()
    assert me["persistence"] is False and "unavailable" in me["note"] and me["saved"] is None     # not {"unreadable": True}
    sid = c.post("/upload", files=files(("card.csv", CARD))).json()["session_id"]              # the app itself keeps working
    r = c.post("/remember", json={"session_id": sid, "remember": True})
    assert r.status_code == 503 and "temporarily unavailable" in r.json()["error"]
    assert c.post("/resume").status_code == 503 and c.post("/forget", params={"session_id": sid}).status_code == 503


def test_save_failure_during_a_session_is_reported_not_raised(monkeypatch, tmp_path):
    st = Store(FileBackend(str(tmp_path)), Codec(None), "file")
    monkeypatch.setattr(A, "store", st)
    monkeypatch.setenv("LEAKROOM_DEV_USER", "sid@example.edu")
    c = TestClient(A.app); A.sessions.clear()
    sid = c.post("/upload", files=files(("card.csv", CARD))).json()["session_id"]
    assert c.post("/remember", json={"session_id": sid, "remember": True}).status_code == 200
    monkeypatch.setattr(A, "store", Store(_Down(), Codec(None), "firestore"))                   # goes down mid-session
    r = c.post("/answer", json={"session_id": sid, "answers": {"Whole Foods": "Groceries"}}).json()
    assert "temporarily unavailable" in r["save_error"] and r["status"]["loaded"]
