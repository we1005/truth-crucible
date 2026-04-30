"""持久化：JSONL 事件流 + SQLite 论据图 + Markdown 输出。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

from .models import Claim, ClaimScore, ConflictPoint, Event, FinalScores


SCHEMA = """
CREATE TABLE IF NOT EXISTS claims (
  id TEXT PRIMARY KEY,
  side TEXT NOT NULL,
  round INTEGER NOT NULL,
  text TEXT NOT NULL,
  vulnerability TEXT,
  confidence REAL,
  emitted_at TEXT,
  data JSON NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence (
  claim_id TEXT NOT NULL,
  ord INTEGER NOT NULL,
  file_id TEXT,
  line_start INTEGER,
  line_end INTEGER,
  excerpt TEXT,
  source_class TEXT,
  verified INTEGER NOT NULL DEFAULT 0,
  verify_failure_reason TEXT,
  PRIMARY KEY (claim_id, ord)
);
CREATE TABLE IF NOT EXISTS conflicts (
  id TEXT PRIMARY KEY,
  description TEXT,
  nature TEXT,
  data JSON
);
CREATE TABLE IF NOT EXISTS scores (
  claim_id TEXT NOT NULL,
  judge_id TEXT NOT NULL,
  weighted_total REAL,
  data JSON NOT NULL,
  PRIMARY KEY (claim_id, judge_id)
);
"""


class Persistence:
    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        self.events_path = run_dir / "events.jsonl"
        self.db_path = run_dir / "claims.db"
        self.rounds_dir = run_dir / "rounds"
        self.rounds_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with self._db() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ----- events -----

    def append_event(self, actor: str, type_: str, payload: dict[str, Any] | None = None) -> None:
        ev = Event(actor=actor, type=type_, payload=payload or {})
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(
                {"ts": ev.ts.isoformat(), "actor": ev.actor, "type": ev.type, "payload": ev.payload},
                ensure_ascii=False,
            ) + "\n")

    # ----- claims -----

    def save_claim(self, claim: Claim) -> None:
        with self._db() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO claims
                   (id, side, round, text, vulnerability, confidence, emitted_at, data)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    claim.id, claim.side.value, claim.round, claim.text,
                    claim.vulnerability, claim.confidence,
                    claim.emitted_at.isoformat(),
                    claim.model_dump_json(),
                ),
            )
            conn.execute("DELETE FROM evidence WHERE claim_id = ?", (claim.id,))
            for i, ev in enumerate(claim.evidence):
                conn.execute(
                    """INSERT INTO evidence
                       (claim_id, ord, file_id, line_start, line_end, excerpt,
                        source_class, verified, verify_failure_reason)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        claim.id, i, ev.file_id, ev.line_start, ev.line_end,
                        ev.excerpt, ev.source_class.value,
                        1 if ev.verified else 0, ev.verify_failure_reason,
                    ),
                )

    def save_claims(self, claims: Iterable[Claim]) -> None:
        for c in claims:
            self.save_claim(c)

    def get_all_claims(self) -> list[Claim]:
        with self._db() as conn:
            rows = conn.execute("SELECT data FROM claims ORDER BY round, side, id").fetchall()
        return [Claim.model_validate_json(r["data"]) for r in rows]

    def get_claims_by_round(self, round_num: int) -> list[Claim]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT data FROM claims WHERE round = ? ORDER BY side, id",
                (round_num,),
            ).fetchall()
        return [Claim.model_validate_json(r["data"]) for r in rows]

    def get_claims_by_side(self, side: str) -> list[Claim]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT data FROM claims WHERE side = ? ORDER BY round, id",
                (side,),
            ).fetchall()
        return [Claim.model_validate_json(r["data"]) for r in rows]

    # ----- conflicts -----

    def save_conflicts(self, conflicts: list[ConflictPoint]) -> None:
        with self._db() as conn:
            for c in conflicts:
                conn.execute(
                    """INSERT OR REPLACE INTO conflicts (id, description, nature, data)
                       VALUES (?, ?, ?, ?)""",
                    (c.id, c.description, c.nature, c.model_dump_json()),
                )

    def get_conflicts(self) -> list[ConflictPoint]:
        with self._db() as conn:
            rows = conn.execute("SELECT data FROM conflicts ORDER BY id").fetchall()
        return [ConflictPoint.model_validate_json(r["data"]) for r in rows]

    # ----- scores -----

    def save_scores(self, scores: Iterable[ClaimScore]) -> None:
        with self._db() as conn:
            for s in scores:
                conn.execute(
                    """INSERT OR REPLACE INTO scores
                       (claim_id, judge_id, weighted_total, data)
                       VALUES (?, ?, ?, ?)""",
                    (s.claim_id, s.judge_id, s.weighted_total, s.model_dump_json()),
                )

    def get_scores(self) -> list[ClaimScore]:
        with self._db() as conn:
            rows = conn.execute("SELECT data FROM scores").fetchall()
        return [ClaimScore.model_validate_json(r["data"]) for r in rows]

    # ----- markdown -----

    def write_round_md(self, round_num: int, content: str) -> Path:
        p = self.rounds_dir / f"round_{round_num:02d}.md"
        p.write_text(content, encoding="utf-8")
        return p

    def write_md(self, name: str, content: str) -> Path:
        p = self.run_dir / name
        p.write_text(content, encoding="utf-8")
        return p
