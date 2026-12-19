"""SQLite run store. Holds each run's full state so a run can pause for questions and resume later,
plus an append-only event log that doubles as the audit trail and the evaluation's raw data."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

SCHEMA_VERSION = 1  # PRAGMA user_version; bump it and add a step to RunStore._migrate for every schema change
EXECUTING = ("planning", "working", "assembling")
FINISHED = ("done", "failed", "cancelled")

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


class SchemaTooNew(RuntimeError):
    """The database was written by a later version of Chain of Command, whose schema this one does not know."""


class RunStore:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._lock = threading.Lock()
        if path != ":memory:" and not os.path.exists(path):
            # Owner-only from the start: the file holds whole documents and the caller's answers. SQLite gives its
            # -wal and -shm files the same permissions. (Windows ignores the mode; the user profile protects it.)
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        self._db = sqlite3.connect(path, check_same_thread=False)
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")  # with WAL: durable, without a full flush per event
        self._migrate()

    def _migrate(self) -> None:
        """Create the tables, or bring a database made by an older version up to the current schema."""
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise SchemaTooNew(f"{self.path} was created by a newer version of chain-of-command "
                               f"(schema {version}; this version reads up to {SCHEMA_VERSION})")
        self._db.executescript(SCHEMA)
        with self._lock, self._db:
            if version < 1:  # 0 -> 1: columns added after 0.2.0, indexes, and the version stamp itself
                cols = {row[1] for row in self._db.execute("PRAGMA table_info(runs)")}
                if "owner" not in cols:
                    self._db.execute("ALTER TABLE runs ADD COLUMN owner TEXT")
                if "heartbeat" not in cols:
                    self._db.execute("ALTER TABLE runs ADD COLUMN heartbeat REAL")
                self._db.execute("CREATE INDEX IF NOT EXISTS runs_updated ON runs(updated)")
                self._db.execute("CREATE INDEX IF NOT EXISTS runs_phase ON runs(phase)")
            self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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

    def list_runs(self, limit: int = 20, owner: str | None = None, everyone: bool = True,
                  phases: tuple[str, ...] | list[str] | None = None, search: str | None = None) -> list[dict[str, Any]]:
        """Most recent runs. With everyone=False, only runs without an owner and runs of `owner`. `phases` keeps
        runs in those phases; `search` keeps runs whose task contains the text (case-insensitive)."""
        where: list[str] = []
        args: list[Any] = []
        if not everyone:
            where.append("(owner IS NULL OR owner = ?)")
            args.append(owner)
        if phases:
            where.append(f"phase IN ({','.join('?' * len(phases))})")
            args += list(phases)
        if search:
            where.append("LOWER(task) LIKE ? ESCAPE '\\'")
            escaped = search.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args.append(f"%{escaped}%")
        sql = "SELECT id, task, phase, created, updated FROM runs "
        sql += ("WHERE " + " AND ".join(where) + " ") if where else ""
        with self._lock:
            rows = self._db.execute(sql + "ORDER BY updated DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(zip(["id", "task", "phase", "created", "updated"], r)) for r in rows]

    def usage_rows(self, since: float = 0.0) -> list[dict[str, Any]]:
        """Each run updated since `since`, with its token usage (total and by role), for `coc usage`."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, phase, updated, json_extract(state, '$.usage'), json_extract(state, '$.usage_by_role') "
                "FROM runs WHERE updated >= ? ORDER BY updated", (since,)).fetchall()
        return [{"id": i, "phase": p, "updated": u, "usage": json.loads(us or "{}"), "by_role": json.loads(br or "{}")}
                for i, p, u, us, br in rows]

    # ------------------------------------------------------------------ housekeeping (coc runs delete/prune, coc db)

    def run_rows(self, ids: list[str]) -> list[dict[str, Any]]:
        """id, task, phase, updated of the given runs (unknown ids are left out)."""
        if not ids:
            return []
        with self._lock:
            rows = self._db.execute(
                f"SELECT id, task, phase, updated FROM runs WHERE id IN ({','.join('?' * len(ids))}) ORDER BY updated",
                ids).fetchall()
        return [dict(zip(["id", "task", "phase", "updated"], r)) for r in rows]

    def runs_to_prune(self, before: float, phases: tuple[str, ...] = FINISHED) -> list[dict[str, Any]]:
        """Runs in one of `phases` last updated before `before`, oldest first. Only finished phases are allowed:
        pruning never removes a run that is executing or waiting for answers."""
        phases = tuple(p for p in phases if p in FINISHED)
        if not phases:
            return []
        with self._lock:
            rows = self._db.execute(
                f"SELECT id, task, phase, updated FROM runs WHERE phase IN ({','.join('?' * len(phases))}) "
                "AND updated < ? ORDER BY updated", (*phases, before)).fetchall()
        return [dict(zip(["id", "task", "phase", "updated"], r)) for r in rows]

    def delete_runs(self, ids: list[str]) -> int:
        """Delete runs with their events and task handles, in one transaction. Returns how many runs went."""
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with self._lock, self._db:
            self._db.execute(f"DELETE FROM events WHERE run_id IN ({marks})", ids)
            self._db.execute(f"DELETE FROM tasks WHERE run_id IN ({marks})", ids)
            return self._db.execute(f"DELETE FROM runs WHERE id IN ({marks})", ids).rowcount

    def stats(self) -> dict[str, Any]:
        with self._lock:
            by_phase = dict(self._db.execute("SELECT phase, COUNT(*) FROM runs GROUP BY phase ORDER BY phase").fetchall())
            oldest, newest = self._db.execute("SELECT MIN(created), MAX(updated) FROM runs").fetchone()
            events = self._db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
        return {"path": self.path, "size": self.size(), "schema": version, "runs": sum(by_phase.values()),
                "by_phase": by_phase, "events": events, "oldest": oldest, "newest": newest}

    def size(self) -> int:
        """Bytes on disk, write-ahead log included (0 for an in-memory store)."""
        if self.path == ":memory:":
            return 0
        return sum(os.path.getsize(f) for f in (self.path, self.path + "-wal") if os.path.exists(f))

    def vacuum(self) -> None:
        """Give the space of deleted runs back to the file system."""
        with self._lock:
            self._db.execute("VACUUM")
            if self.path != ":memory:":
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def backup(self, dest: str) -> None:
        """A consistent, compacted copy, safe to take while runs are being written (SQLite VACUUM INTO)."""
        if os.path.exists(dest):
            raise FileExistsError(dest)
        with self._lock:
            self._db.execute("VACUUM INTO ?", (dest,))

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
