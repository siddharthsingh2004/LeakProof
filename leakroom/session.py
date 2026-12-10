"""One user's data for one browser session: the uploaded files, their answers, and the DuckDB built from both.

Nothing is written to disk. Answering a question changes `tags` and rebuilds the database from the same files,
so the numbers always come from one deterministic path.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from leakroom.normalize import Report, Row, complete_months, load_duckdb, normalize

DATA = Path(__file__).resolve().parent.parent / "data"
SAMPLE_FILES = ("synthetic_checking.csv", "synthetic_card.csv")


@dataclass
class Session:
    files: list[tuple[str, str]] = field(default_factory=list)   # (filename, text)
    tags: dict[str, str] = field(default_factory=dict)           # payee -> the user's answer
    rows: list[Row] = field(default_factory=list)
    rep: Report | None = None
    con: duckdb.DuckDBPyConnection | None = None
    sample: bool = False
    actions: list[dict] = field(default_factory=list)          # drafted actions awaiting / past a user decision
    goals: dict = field(default_factory=dict)                   # approved savings target
    approved_cancellations: list[str] = field(default_factory=list)

    @property
    def loaded(self) -> bool:
        return self.con is not None

    def load(self, files: list[tuple[str, str]], sample: bool = False) -> None:
        """Raises UnknownLayout if a file is not a known layout (the caller turns that into a message)."""
        rows, rep = normalize(files, self.tags)
        self._swap(rows, rep)
        self.files, self.sample = files, sample

    def reset_actions(self) -> None:
        self.actions, self.goals, self.approved_cancellations = [], {}, []

    def load_sample(self) -> None:
        self.reset_actions()
        self.tags = {}
        self.load([(n, (DATA / n).read_text(encoding="utf-8")) for n in SAMPLE_FILES], sample=True)

    def answer(self, answers: dict[str, str]) -> None:
        self.tags.update({k: v for k, v in answers.items() if v})
        self.load(self.files, self.sample)

    def _swap(self, rows: list[Row], rep: Report) -> None:
        old = self.con
        self.rows, self.rep, self.con = rows, rep, load_duckdb(rows)
        if old is not None:
            old.close()

    def status(self) -> dict:
        """What the UI needs to draw the sidebar and the question cards."""
        if not self.loaded:
            return {"loaded": False}
        qs = [{k: v for k, v in q.items() if k != "txn_ids"} | {"n": len(q["txn_ids"])} for q in self.rep.questions]
        return {"loaded": True, "sample": self.sample, "files": self.rep.files, "coverage": self.rep.coverage,
                "complete_months": complete_months(self.rep.coverage), "warnings": self.rep.warnings,
                "questions": qs, "answered": dict(self.tags),
                "actions": [{k: v for k, v in a.items() if k != "key"} for a in self.actions]}
