"""SQLite persistence layer via aiosqlite."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    scenario_name TEXT NOT NULL,
    scenario_path TEXT NOT NULL,
    seed INTEGER NOT NULL,
    max_ticks INTEGER NOT NULL,
    config_overrides TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','running','completed','failed','cancelled')),
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    result_json TEXT,
    events_json TEXT,
    snapshots_json TEXT,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    scenario_name TEXT NOT NULL,
    scenario_path TEXT NOT NULL,
    num_iterations INTEGER NOT NULL,
    base_seed INTEGER NOT NULL,
    max_ticks INTEGER NOT NULL,
    completed_iterations INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','running','completed','failed','cancelled')),
    created_at TEXT NOT NULL,
    completed_at TEXT,
    metrics_json TEXT,
    error_message TEXT
);
"""


class Database:
    """Async SQLite database wrapper for run/batch persistence."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        """Open connection and create tables."""
        self._conn = await aiosqlite.connect(self._db_path)
        self._conn.row_factory = aiosqlite.Row
        # Enable WAL mode + busy timeout for concurrent access
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.executescript(_SCHEMA)
        await self._conn.commit()
        # Migrate: add Phase 35 map data columns if missing
        for col in ("terrain_json", "frames_json"):
            try:
                await self._conn.execute(f"ALTER TABLE runs ADD COLUMN {col} TEXT")
                await self._conn.commit()
            except Exception as exc:
                logger.debug("Migration column %s: %s", col, exc)

    async def close(self) -> None:
        """Close the database connection."""
        async with self._write_lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not initialized — call initialize() first")
        return self._conn

    async def _execute_write(
        self,
        sql: str,
        parameters: tuple[Any, ...],
        *,
        missing_message: str | None = None,
    ) -> int:
        """Serialize one statement and its commit/rollback transaction."""
        async with self._write_lock:
            conn = self.conn
            try:
                cursor = await conn.execute(sql, parameters)
                if missing_message is not None and cursor.rowcount != 1:
                    raise KeyError(missing_message)
                await conn.commit()
            except BaseException:
                try:
                    await conn.rollback()
                except Exception:
                    logger.exception("Failed to roll back database write")
                raise
            return cursor.rowcount

    # ── Run CRUD ─────────────────────────────────────────────────────

    async def create_run(
        self,
        run_id: str,
        scenario_name: str,
        scenario_path: str,
        seed: int,
        max_ticks: int,
        config_overrides: dict[str, Any] | None = None,
    ) -> None:
        await self._execute_write(
            """INSERT INTO runs (id, scenario_name, scenario_path, seed,
               max_ticks, config_overrides, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                run_id,
                scenario_name,
                scenario_path,
                seed,
                max_ticks,
                json.dumps(config_overrides or {}),
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    async def update_run_status(
        self,
        run_id: str,
        status: str,
        *,
        started_at: str | None = None,
        completed_at: str | None = None,
        result_json: str | None = None,
        events_json: str | None = None,
        snapshots_json: str | None = None,
        error_message: str | None = None,
        terrain_json: str | None = None,
        frames_json: str | None = None,
    ) -> None:
        fields = ["status = ?"]
        values: list[Any] = [status]
        if started_at is not None:
            fields.append("started_at = ?")
            values.append(started_at)
        if completed_at is not None:
            fields.append("completed_at = ?")
            values.append(completed_at)
        if result_json is not None:
            fields.append("result_json = ?")
            values.append(result_json)
        if events_json is not None:
            fields.append("events_json = ?")
            values.append(events_json)
        if snapshots_json is not None:
            fields.append("snapshots_json = ?")
            values.append(snapshots_json)
        if error_message is not None:
            fields.append("error_message = ?")
            values.append(error_message)
        if terrain_json is not None:
            fields.append("terrain_json = ?")
            values.append(terrain_json)
        if frames_json is not None:
            fields.append("frames_json = ?")
            values.append(frames_json)
        values.append(run_id)
        await self._execute_write(
            f"UPDATE runs SET {', '.join(fields)} WHERE id = ?",
            tuple(values),
            missing_message=f"Run {run_id!r} does not exist",
        )

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        cursor = await self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return dict(row)

    async def get_run_detail(self, run_id: str) -> dict[str, Any] | None:
        """Fetch run detail, including the result but not the replay archives."""
        cursor = await self.conn.execute(
            """SELECT id, scenario_name, scenario_path, seed, max_ticks, config_overrides,
                      status, created_at, started_at, completed_at, result_json, error_message
               FROM runs WHERE id = ?""",
            (run_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def get_run_events_json(self, run_id: str) -> tuple[bool, str | None]:
        """Fetch only events_json without touching unrelated columns like result_json."""
        cursor = await self.conn.execute(
            "SELECT events_json FROM runs WHERE id = ?",
            (run_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False, None
        return True, row["events_json"]

    async def list_runs(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        scenario: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        page, params = self._run_list_page(limit, offset, scenario, status)
        cursor = await self.conn.execute("SELECT * FROM runs" + page, params)
        return [dict(row) for row in await cursor.fetchall()]

    async def list_run_summaries(
        self, *, limit: int, offset: int, scenario: str | None, status: str | None,
    ) -> list[dict[str, Any]]:
        """Fetch only the public listing fields for a page of runs."""
        page, params = self._run_list_page(limit, offset, scenario, status)
        cursor = await self.conn.execute(
            """SELECT id, scenario_name, seed, status, created_at, completed_at, error_message
               FROM runs""" + page,
            params,
        )
        return [dict(row) for row in await cursor.fetchall()]

    @staticmethod
    def _run_list_page(
        limit: int, offset: int, scenario: str | None, status: str | None,
    ) -> tuple[str, tuple[Any, ...]]:
        conditions: list[str] = []
        params: list[Any] = []
        if scenario:
            conditions.append("scenario_name = ?")
            params.append(scenario)
        if status:
            conditions.append("status = ?")
            params.append(status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        params.extend([limit, offset])
        return where + " ORDER BY created_at DESC LIMIT ? OFFSET ?", tuple(params)

    async def delete_run(self, run_id: str) -> bool:
        rowcount = await self._execute_write(
            "DELETE FROM runs WHERE id = ?",
            (run_id,),
        )
        return rowcount > 0

    async def count_runs(self) -> int:
        cursor = await self.conn.execute("SELECT COUNT(*) FROM runs")
        row = await cursor.fetchone()
        return row[0] if row else 0

    # ── Batch CRUD ───────────────────────────────────────────────────

    async def create_batch(
        self,
        batch_id: str,
        scenario_name: str,
        scenario_path: str,
        num_iterations: int,
        base_seed: int,
        max_ticks: int,
    ) -> None:
        await self._execute_write(
            """INSERT INTO batches (id, scenario_name, scenario_path,
               num_iterations, base_seed, max_ticks, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                batch_id,
                scenario_name,
                scenario_path,
                num_iterations,
                base_seed,
                max_ticks,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    async def update_batch(
        self,
        batch_id: str,
        *,
        status: str | None = None,
        completed_iterations: int | None = None,
        completed_at: str | None = None,
        metrics_json: str | None = None,
        error_message: str | None = None,
    ) -> None:
        fields: list[str] = []
        values: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if completed_iterations is not None:
            fields.append("completed_iterations = ?")
            values.append(completed_iterations)
        if completed_at is not None:
            fields.append("completed_at = ?")
            values.append(completed_at)
        if metrics_json is not None:
            fields.append("metrics_json = ?")
            values.append(metrics_json)
        if error_message is not None:
            fields.append("error_message = ?")
            values.append(error_message)
        if not fields:
            return
        values.append(batch_id)
        await self._execute_write(
            f"UPDATE batches SET {', '.join(fields)} WHERE id = ?",
            tuple(values),
            missing_message=f"Batch {batch_id!r} does not exist",
        )

    async def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        cursor = await self.conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return dict(row)
