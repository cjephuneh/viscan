"""SQLite state: access tokens and training jobs. One file, one process."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

QUEUED = "queued"
STARTING = "starting"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
TIMED_OUT = "timed_out"
ACTIVE = (QUEUED, STARTING, RUNNING)
FINISHED = (SUCCEEDED, FAILED, CANCELLED, TIMED_OUT)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL UNIQUE,
    admin INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    revoked_at REAL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    status TEXT NOT NULL,
    spec TEXT NOT NULL,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    exit_code INTEGER,
    error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_by_status ON jobs (status, created_at);
"""


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)

    # ---- tokens -------------------------------------------------------------
    def create_token(self, name: str, admin: bool = False) -> str:
        secret = "vt_" + secrets.token_urlsafe(32)
        with self._lock:
            self._db.execute(
                "INSERT INTO tokens (name, token_hash, admin, created_at) VALUES (?, ?, ?, ?)",
                (name, _hash(secret), int(admin), time.time()),
            )
        return secret

    def token_owner(self, secret: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT name, admin FROM tokens WHERE token_hash = ? AND revoked_at IS NULL",
                (_hash(secret),),
            ).fetchone()
        return {"name": row["name"], "admin": bool(row["admin"])} if row else None

    def list_tokens(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT name, admin, created_at, revoked_at FROM tokens ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_token(self, name: str) -> bool:
        with self._lock:
            cur = self._db.execute(
                "UPDATE tokens SET revoked_at = ? WHERE name = ? AND revoked_at IS NULL",
                (time.time(), name),
            )
        return cur.rowcount > 0

    # ---- jobs ---------------------------------------------------------------
    def create_job(self, job_id: str, owner: str, spec: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO jobs (id, owner, status, spec, created_at) VALUES (?, ?, ?, ?, ?)",
                (job_id, owner, QUEUED, json.dumps(spec), time.time()),
            )

    @staticmethod
    def _job(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        job = dict(row)
        job["spec"] = json.loads(job["spec"])
        job["cancel_requested"] = bool(job["cancel_requested"])
        end = job["finished_at"] or (time.time() if job["started_at"] else None)
        job["duration_seconds"] = round(end - job["started_at"], 1) if job["started_at"] and end else None
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._job(row)

    def list_jobs(self, owner: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM jobs"
        params: list[Any] = []
        if owner:
            sql += " WHERE owner = ?"
            params.append(owner)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        return [self._job(r) for r in rows]  # type: ignore[misc]

    def queue_position(self, job_id: str) -> int | None:
        with self._lock:
            rows = self._db.execute(
                "SELECT id FROM jobs WHERE status = ? ORDER BY created_at", (QUEUED,)
            ).fetchall()
        ids = [r["id"] for r in rows]
        return ids.index(job_id) + 1 if job_id in ids else None

    def claim_next(self) -> dict[str, Any] | None:
        """Move the oldest queued job to 'starting'. One GPU, so one job at a time."""
        with self._lock:
            busy = self._db.execute(
                "SELECT 1 FROM jobs WHERE status IN (?, ?) LIMIT 1", (STARTING, RUNNING)
            ).fetchone()
            if busy:
                return None
            row = self._db.execute(
                "SELECT * FROM jobs WHERE status = ? ORDER BY created_at LIMIT 1", (QUEUED,)
            ).fetchone()
            if row is None:
                return None
            self._db.execute("UPDATE jobs SET status = ? WHERE id = ?", (STARTING, row["id"]))
            row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
        return self._job(row)

    def mark_running(self, job_id: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE jobs SET status = ?, started_at = ? WHERE id = ?", (RUNNING, time.time(), job_id)
            )

    def finish(self, job_id: str, status: str, exit_code: int | None = None, error: str | None = None) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, exit_code = ?, error = ? WHERE id = ?",
                (status, time.time(), exit_code, error, job_id),
            )

    def request_cancel(self, job_id: str) -> str | None:
        """Queued jobs are cancelled at once; running ones are stopped by the runner."""
        with self._lock:
            row = self._db.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            if row["status"] == QUEUED:
                self._db.execute(
                    "UPDATE jobs SET status = ?, finished_at = ?, cancel_requested = 1 WHERE id = ?",
                    (CANCELLED, time.time(), job_id),
                )
                return CANCELLED
            if row["status"] in (STARTING, RUNNING):
                self._db.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
            return row["status"]

    def fail_unfinished(self, reason: str) -> list[str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id FROM jobs WHERE status IN (?, ?)", (STARTING, RUNNING)
            ).fetchall()
            ids = [r["id"] for r in rows]
            for job_id in ids:
                self._db.execute(
                    "UPDATE jobs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                    (FAILED, time.time(), reason, job_id),
                )
        return ids

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}
