"""SQLite job log. Every request becomes a row; usage stats are derived from this table."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    client TEXT NOT NULL,
    profile TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL,
    prompt_sha256 TEXT,
    input_bytes INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    structured TEXT,
    error TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_input_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    duration_ms INTEGER,
    num_turns INTEGER,
    session_id TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS jobs_created_at ON jobs(created_at);
CREATE INDEX IF NOT EXISTS jobs_client ON jobs(client, created_at);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
"""

_UPDATABLE = {
    "model", "status", "result", "structured", "error", "input_tokens", "output_tokens",
    "cache_creation_input_tokens", "cache_read_input_tokens", "cost_usd", "duration_ms",
    "num_turns", "session_id", "started_at", "finished_at",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class JobStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)

    def _exec(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    async def _run(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return await asyncio.to_thread(self._exec, sql, params)

    def mark_interrupted_sync(self) -> int:
        """On startup: jobs left queued/running by a crash or restart can't be resumed in phase 1."""
        rows = self._exec(
            "UPDATE jobs SET status='failed', error='interrupted by service restart', finished_at=? "
            "WHERE status IN ('queued','running') RETURNING id",
            (now_iso(),),
        )
        return len(rows)

    async def create(self, *, job_id: str, client: str, profile: str, model: str,
                     prompt_sha256: str, input_bytes: int, metadata: dict[str, Any]) -> None:
        await self._run(
            "INSERT INTO jobs (id, client, profile, model, status, prompt_sha256, input_bytes, metadata, created_at) "
            "VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
            (job_id, client, profile, model, prompt_sha256, input_bytes, json.dumps(metadata), now_iso()),
        )

    async def update(self, job_id: str, **fields: Any) -> None:
        bad = set(fields) - _UPDATABLE
        if bad:
            raise ValueError(f"cannot update {bad}")
        if "structured" in fields and fields["structured"] is not None:
            fields["structured"] = json.dumps(fields["structured"])
        cols = ", ".join(f"{k}=?" for k in fields)
        await self._run(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))

    async def get(self, job_id: str) -> dict[str, Any] | None:
        rows = await self._run("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not rows:
            return None
        row = dict(rows[0])
        row["metadata"] = json.loads(row["metadata"] or "{}")
        row["structured"] = json.loads(row["structured"]) if row["structured"] else None
        return row

    async def ping(self) -> bool:
        await self._run("SELECT 1")
        return True

    def close(self) -> None:
        with self._lock:
            self._conn.close()
