"""One user's data for one browser session: what was read from their CSVs, their answers, and the DuckDB built from both.

Nothing is written to disk by this module. Answering a question changes `tags` and rebuilds the database from the same
parsed rows, so the numbers always come from one deterministic path. `to_record` / `from_record` are how a signed-in user
who opted in keeps their data between visits; where the bytes go is store.py's job.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from leakroom.normalize import Parsed, Report, Row, add_files, build, complete_months, load_duckdb

DATA = Path(__file__).resolve().parent.parent / "data"
SAMPLE_FILES = ("synthetic_checking.csv", "synthetic_card.csv")
RECORD_VERSION = 1
MAX_SAVED_ROWS = 20000


@dataclass
class Session:
    parsed: Parsed = field(default_factory=Parsed)               # what was read from the CSVs (this is what gets saved)
    tags: dict[str, str] = field(default_factory=dict)           # the user's answers: payee or merchant -> choice
    rows: list[Row] = field(default_factory=list)
    rep: Report | None = None
    con: duckdb.DuckDBPyConnection | None = None
    sample: bool = False
    actions: list[dict] = field(default_factory=list)          # drafted actions awaiting / past a user decision
    goals: dict = field(default_factory=dict)                   # approved savings target
    approved_cancellations: list[str] = field(default_factory=list)
    category_limits: dict[str, float] = field(default_factory=dict)   # category -> dollars per month, set from the UI
    budget: dict | None = None                                   # {needs, wants, save} percent targets, set from the UI
    uid: str | None = None          # the signed-in user, set by the server from the hosting's identity, never from the browser
    remember: bool = False          # the user chose to keep their data, goals and answers between visits
    resumed: bool = False           # this session started from the user's saved record
    _ver: int = 0                   # bumps on every rebuild; part of the alerts cache key
    _alerts_key: tuple | None = None
    _alerts: list = field(default_factory=list)

    @property
    def loaded(self) -> bool:
        return self.con is not None

    def load(self, files: list[tuple[str, str]], sample: bool = False) -> dict:
        """Start from these files, replacing whatever was loaded. Raises UnknownLayout if a file is not a known layout."""
        parsed = Parsed()
        result = add_files(parsed, files)
        self.parsed, self.sample, self.resumed = parsed, sample, False
        self._rebuild()
        return result

    def add(self, files: list[tuple[str, str]]) -> dict:
        """Merge more files into what is loaded. Rows already held are skipped, so overlapping exports do not double count.
        UnknownLayout is raised before anything changes."""
        result = add_files(self.parsed, files)
        self._rebuild()
        return result

    def reset_actions(self) -> None:
        self.actions, self.goals, self.approved_cancellations = [], {}, []

    def load_sample(self) -> None:
        self.reset_actions()
        self.tags, self.budget, self.category_limits, self.remember = {}, None, {}, False
        self.load([(n, (DATA / n).read_text(encoding="utf-8")) for n in SAMPLE_FILES], sample=True)

    def answer(self, answers: dict[str, str]) -> None:
        self.tags.update({k: v for k, v in answers.items() if v})
        self._rebuild()

    def _rebuild(self) -> None:
        rows, rep = build(self.parsed, self.tags)
        self._ver += 1
        old = self.con
        self.rows, self.rep, self.con = rows, rep, load_duckdb(rows)
        if old is not None:
            old.close()

    def alerts(self) -> list[dict]:
        """Check-in alerts for the current data, goals and limits. Cached until one of them changes."""
        if not self.loaded:
            return []
        key = (self._ver, json.dumps(self.budget, sort_keys=True), json.dumps(self.category_limits, sort_keys=True))
        if key != self._alerts_key:
            from leakroom.alerts import compute_alerts
            self._alerts, self._alerts_key = compute_alerts(self), key
        return self._alerts

    # ---- saving and resuming (the store decides where the bytes go; see store.py)
    def to_record(self) -> dict:
        """Everything needed to rebuild this session later. Contains the user's transactions: treat it as private."""
        return {"v": RECORD_VERSION,
                "rows": [[r.date.isoformat(), r.account, r.description_raw, r.amount, r.bank_category, r.source_file] for r in self.parsed.rows],
                "intervals": {a: [list(i) for i in ivs] for a, ivs in self.parsed.intervals.items()},
                "file_log": self.parsed.file_log, "skipped_lines": self.parsed.skipped_lines,
                "tags": self.tags, "budget": self.budget, "limits": self.category_limits,
                "goals": self.goals, "approved_cancellations": self.approved_cancellations}

    @classmethod
    def from_record(cls, rec: dict, uid: str | None = None) -> "Session":
        if rec.get("v") != RECORD_VERSION:
            raise ValueError("saved record has an unknown version")
        from datetime import date
        p = Parsed(rows=[Row(date.fromisoformat(d), acct, desc, float(amt), cat, src) for d, acct, desc, amt, cat, src in rec["rows"]],
                   intervals={a: [tuple(i) for i in ivs] for a, ivs in rec["intervals"].items()},
                   file_log=rec["file_log"], skipped_lines=rec.get("skipped_lines", 0))
        s = cls(parsed=p, tags=dict(rec.get("tags", {})), budget=rec.get("budget"), category_limits=dict(rec.get("limits", {})),
                goals=dict(rec.get("goals", {})), approved_cancellations=list(rec.get("approved_cancellations", [])),
                uid=uid, remember=True, resumed=True)
        s._rebuild()
        return s

    def status(self) -> dict:
        """What the UI needs to draw the sidebar and the question cards."""
        if not self.loaded:
            return {"loaded": False}
        from leakroom.goals import RECOMMENDED, category_questions, category_spend, split
        qs = [{k: v for k, v in q.items() if k != "txn_ids"} | {"n": len(q["txn_ids"])} for q in self.rep.questions]
        return {"loaded": True, "sample": self.sample, "remember": self.remember, "resumed": self.resumed, "files": self.rep.files, "coverage": self.rep.coverage,
                "complete_months": complete_months(self.rep.coverage), "warnings": self.rep.warnings,
                "questions": qs, "answered": dict(self.tags),
                "budget": self.budget, "budget_recommended": RECOMMENDED, "budget_actual": split(self), "category_questions": category_questions(self),
                "limits": self.category_limits, "category_spend": category_spend(self), "alerts": self.alerts(),
                "actions": [{k: v for k, v in a.items() if k != "key"} for a in self.actions]}
