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
    updated REAL NOT NULL,
    owner TEXT,
    heartbeat REAL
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
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    owner TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    ttl_ms INTEGER,
    status_message TEXT,
    answers TEXT NOT NULL DEFAULT '{}',
    error TEXT
);
"""

_TASK_COLUMNS = ("id", "run_id", "owner", "created", "updated", "ttl_ms", "status_message", "answers", "error")


class RunStore:
    def __init__(self, path: str = ":memory:"):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Bring a database made by an older version up to date (columns are only ever added)."""
        with self._lock, self._db:
            cols = {row[1] for row in self._db.execute("PRAGMA table_info(runs)")}
            if "owner" not in cols:
                self._db.execute("ALTER TABLE runs ADD COLUMN owner TEXT")
            if "heartbeat" not in cols:
                self._db.execute("ALTER TABLE runs ADD COLUMN heartbeat REAL")

    @staticmethod
    def new_run_id() -> str:
        return "run_" + uuid.uuid4().hex[:12]

    def save(self, run_id: str, task: str, phase: str, state: dict[str, Any], owner: str | None = None) -> None:
        """Insert or update a run. The owner is set when the run is created and never changes. A cancelled run
        is final: later saves (e.g. from a worker round that was still in flight on another server instance)
        leave it untouched."""
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO runs(id, task, phase, state, created, updated, owner) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET phase=excluded.phase, state=excluded.state, updated=excluded.updated "
                "WHERE runs.phase != 'cancelled'",
                (run_id, task, phase, json.dumps(state), now, now, owner),
            )

    def load(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def phase(self, run_id: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT phase FROM runs WHERE id=?", (run_id,)).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------ liveness

    def touch(self, run_id: str, now: float | None = None) -> None:
        """Record that the process executing this run is still alive."""
        with self._lock, self._db:
            self._db.execute("UPDATE runs SET heartbeat=? WHERE id=?", (time.time() if now is None else now, run_id))

    def last_alive(self, run_id: str) -> float | None:
        """When the run last showed a sign of life: its heartbeat, or its last save."""
        with self._lock:
            row = self._db.execute("SELECT COALESCE(heartbeat, updated) FROM runs WHERE id=?", (run_id,)).fetchone()
        return row[0] if row else None

    def stale_runs(self, older_than_s: float, now: float | None = None) -> list[str]:
        """Runs that are executing (not waiting for answers, not finished) but have shown no sign of life for
        `older_than_s` seconds: the process running them is gone."""
        cutoff = (time.time() if now is None else now) - older_than_s
        with self._lock:
            rows = self._db.execute(
                "SELECT id FROM runs WHERE phase IN ('planning', 'working', 'assembling') "
                "AND COALESCE(heartbeat, updated) < ?", (cutoff,)
            ).fetchall()
        return [r[0] for r in rows]

    def list_runs(self, limit: int = 20, owner: str | None = None, everyone: bool = True) -> list[dict[str, Any]]:
        """Most recent runs. With everyone=False, only runs without an owner and runs of `owner`."""
        where = "" if everyone else "WHERE owner IS NULL OR owner = ? "
        args: tuple = (limit,) if everyone else (owner, limit)
        with self._lock:
            rows = self._db.execute(
                f"SELECT id, task, phase, created, updated FROM runs {where}ORDER BY updated DESC LIMIT ?", args
            ).fetchall()
        return [dict(zip(["id", "task", "phase", "created", "updated"], r)) for r in rows]

    # ------------------------------------------------------------------ tasks (MCP tasks extension)

    def create_task(self, task_id: str, run_id: str, *, owner: str | None, ttl_ms: int | None,
                    status_message: str | None = None, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO tasks(id, run_id, owner, created, updated, ttl_ms, status_message) VALUES (?,?,?,?,?,?,?)",
                (task_id, run_id, owner, now, now, ttl_ms, status_message),
            )

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """The task row (answers and error decoded) plus `run_updated`, when its run last changed."""
        cols = ", ".join(f"t.{c}" for c in _TASK_COLUMNS)
        with self._lock:
            row = self._db.execute(
                f"SELECT {cols}, r.updated FROM tasks t LEFT JOIN runs r ON r.id = t.run_id WHERE t.id=?", (task_id,)
            ).fetchone()
        if row is None:
            return None
        task = dict(zip(_TASK_COLUMNS, row[:-1]))
        task["run_updated"] = row[-1]
        task["answers"] = json.loads(task["answers"] or "{}")
        task["error"] = json.loads(task["error"]) if task["error"] else None
        return task

    def update_task(self, task_id: str, **fields: Any) -> None:
        """Set any of status_message, answers (dict), error (dict); `updated` is stamped automatically."""
        allowed = {"status_message", "answers", "error"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"update_task takes {sorted(allowed)}")
        values = {k: (json.dumps(v) if k in ("answers", "error") and v is not None else v) for k, v in fields.items()}
        sets = ", ".join(f"{k}=?" for k in values)
        with self._lock, self._db:
            self._db.execute(f"UPDATE tasks SET {sets}, updated=? WHERE id=?", (*values.values(), time.time(), task_id))

    def delete_task(self, task_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM tasks WHERE id=?", (task_id,))

    def expired_tasks(self, now: float | None = None) -> list[tuple[str, str]]:
        """(task id, run id) of every task handle whose TTL has passed."""
        now = time.time() if now is None else now
        with self._lock:
            rows = self._db.execute(
                "SELECT id, run_id FROM tasks WHERE ttl_ms IS NOT NULL AND created + ttl_ms / 1000.0 < ?", (now,)
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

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
