"""Concurrent patrols share one MetricsDB; none may lose a write.

2026-12-22: overlapping patrols hit asyncpg's "another operation is in
progress" on the shared connection, dropping trends and, silently, audit rows.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from guardian_hc import core, db as db_module
from guardian_hc.db import MetricsDB


class FakePgConn:
    """Rejects overlapping operations, as a real asyncpg connection does."""

    def __init__(self):
        self.busy = False
        self.closed = False
        self.calls = []

    async def _op(self, sql, result):
        if self.busy:
            raise RuntimeError("another operation is in progress")
        self.busy = True
        try:
            await asyncio.sleep(0.001)
            self.calls.append(sql.split()[0])
            return result
        finally:
            self.busy = False

    async def execute(self, sql, *args):
        return await self._op(sql, "DELETE 0")

    async def executemany(self, sql, rows):
        return await self._op(sql, None)

    async def fetch(self, sql, *args):
        return await self._op(sql, [])

    async def fetchrow(self, sql, *args):
        return await self._op(sql, None)

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


@pytest.fixture
def connections(monkeypatch):
    made = []

    async def connect(dsn, **kwargs):
        await asyncio.sleep(0.001)
        made.append(FakePgConn())
        return made[-1]

    monkeypatch.setattr(db_module.asyncpg, "connect", connect)
    return made


async def test_overlapping_operations_all_succeed(connections):
    db = MetricsDB("postgresql://fake")
    await db.connect()
    assert db.is_pg
    await asyncio.gather(*(
        op
        for i in range(5)
        for op in (
            db.write_metric("m", i),
            db.write_batch([("m", i, "", {})]),
            db.write_action("redis", "restart_tcp_unhealthy", success=True),
            db.query_metrics("m"),
            db.get_latest("m"),
            db.purge_raw_metrics(),
        )
    ))
    assert len(connections) == 1
    assert len(connections[0].calls) == 1 + 5 * 6  # schema + every operation


async def test_concurrent_reconnect_opens_one_connection(connections):
    db = MetricsDB("postgresql://fake")
    await db.connect()
    connections[0].closed = True
    await asyncio.gather(*(db.write_metric("m", i) for i in range(5)))
    assert len(connections) == 2
    assert len(connections[1].calls) == 5


async def test_lost_audit_write_is_logged(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        core.logger, "warning", lambda event, **kw: warnings.append((event, kw)))
    failing = AsyncMock()
    failing.write_action.side_effect = RuntimeError("boom")
    await core.GuardianHC._audit_action(failing, {"target": "redis", "action": "x"})
    assert warnings and warnings[0][0] == "heal_audit.write_failed"
    assert warnings[0][1]["target"] == "redis"
