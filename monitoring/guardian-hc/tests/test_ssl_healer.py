"""Tests for SslHealer maintenance gating and normal renewal."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from guardian_hc.healers.ssl_healer import SslHealer


def _proc(returncode: int = 0):
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate = AsyncMock(return_value=(b"", b""))
    return proc


def test_gate_blocks_before_certbot_when_gated(tmp_path, monkeypatch):
    flag = tmp_path / "redis-rotation.flag"
    flag.write_text("operator hold\n", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    calls = []

    async def fake_shell(*args, **kwargs):
        calls.append(args)
        return _proc()

    monkeypatch.setattr(
        "guardian_hc.healers.ssl_healer.asyncio.create_subprocess_shell",
        fake_shell,
    )
    result = asyncio.run(SslHealer().heal("example.test"))
    assert calls == []
    assert result["healed"] is False
    assert result.get("maintenance_blocked") is True


def test_certbot_runs_when_gate_off(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "GUARDIAN_MAINTENANCE_FLAG",
        str(tmp_path / "redis-rotation.flag"),
    )
    calls = []

    async def fake_shell(*args, **kwargs):
        calls.append(args)
        return _proc()

    monkeypatch.setattr(
        "guardian_hc.healers.ssl_healer.asyncio.create_subprocess_shell",
        fake_shell,
    )
    result = asyncio.run(SslHealer().heal("example.test"))
    assert result["healed"] is True
    assert len(calls) == 1
    assert "certbot renew" in calls[0][0]
