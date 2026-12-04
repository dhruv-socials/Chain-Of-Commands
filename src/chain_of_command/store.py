"""SQLite run store. Holds each run's full state so a run can pause for questions and resume later,
plus an append-only event log that doubles as the audit trail and the evaluation's raw data."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    task TEXT NOT NULL,
    phase TEXT NOT NULL,
    state TEXT NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    agent TEXT,
    data TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
"""


class RunStore:
    def __init__(self, path: str = ":memory:"):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    @staticmethod
    def new_run_id() -> str:
        return "run_" + uuid.uuid4().hex[:12]

    def save(self, run_id: str, task: str, phase: str, state: dict[str, Any]) -> None:
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO runs(id, task, phase, state, created, updated) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET phase=excluded.phase, state=excluded.state, updated=excluded.updated",
                (run_id, task, phase, json.dumps(state), now, now),
            )

    def load(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def phase(self, run_id: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT phase FROM runs WHERE id=?", (run_id,)).fetchone()
        return row[0] if row else None

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, task, phase, created, updated FROM runs ORDER BY updated DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(zip(["id", "task", "phase", "created", "updated"], r)) for r in rows]

    def log(self, run_id: str, kind: str, agent: str | None = None, **data: Any) -> None:
        with self._lock, self._db:
            seq = self._db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
            self._db.execute(
                "INSERT INTO events(run_id, seq, ts, kind, agent, data) VALUES (?,?,?,?,?,?)",
                (run_id, seq, time.time(), kind, agent, json.dumps(data, default=str)),
            )

    def events(self, run_id: str, kinds: list[str] | None = None, limit: int = 500) -> list[dict[str, Any]]:
        q = "SELECT seq, ts, kind, agent, data FROM events WHERE run_id=?"
        args: list[Any] = [run_id]
        if kinds:
            q += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += kinds
        q += " ORDER BY seq LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return [{"seq": s, "ts": t, "kind": k, "agent": a, **json.loads(d)} for s, t, k, a, d in rows]
