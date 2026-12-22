"""Heals must act on real failures, on the right container, and say why.

2026-12-22: Guardian restarted sowknow-redis on a single failed TCP probe,
wrote the restart to guardian_heal_audit as success=f with no reason, and
retried a nonexistent sowknow-celery-worker around the clock because _init_v2
never handed the plugin its `celery` / `vps_load` config sections.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian_hc import core
from guardian_hc.core import GuardianConfig, GuardianHC, ServiceConfig

UP = {"healthy": True}
DOWN = {"healthy": False, "error": "connect timed out"}


def _results():
    return {"level": "critical", "checks": [], "healed": 0, "failed": 0, "events": []}


@pytest.fixture
def guardian(monkeypatch) -> GuardianHC:
    g = GuardianHC(GuardianConfig(
        app_name="TestApp",
        services=[ServiceConfig(
            name="redis", container="sowknow-redis",
            health_check={"type": "tcp", "host": "redis", "port": 6379},
            auto_heal={"restart": True},
        )],
        alerts={},
    ))
    g._restart_trackers.clear()
    g._save_tracker_state = MagicMock()
    g.container_checker.check = AsyncMock(return_value={"status": "running"})
    g.container_healer.heal = AsyncMock(
        return_value={"healed": True, "action": "restarted"})
    monkeypatch.setattr(core, "maintenance_enabled", lambda: False)
    monkeypatch.setattr(core.asyncio, "sleep", AsyncMock())
    return g


def _probe(monkeypatch, *outcomes):
    probe = AsyncMock(side_effect=list(outcomes))
    monkeypatch.setattr(core.TcpHealthChecker, "check", probe)
    return probe


@pytest.mark.parametrize("outcomes", [(DOWN, UP), (DOWN, DOWN, UP)])
async def test_transient_tcp_failure_does_not_restart(guardian, monkeypatch, outcomes):
    probe = _probe(monkeypatch, *outcomes)
    results = await guardian.run_check_cycle("critical")
    guardian.container_healer.heal.assert_not_awaited()
    assert probe.await_count == len(outcomes)
    assert results["failed"] == 0


async def test_three_tcp_failures_restart_once_with_reason(guardian, monkeypatch):
    # Three failed probes, then the post-restart verification succeeds.
    _probe(monkeypatch, DOWN, DOWN, DOWN, UP)
    results = await guardian.run_check_cycle("critical")
    guardian.container_healer.heal.assert_awaited_once()
    assert results["healed"] == 1
    entry = guardian.get_history()[-1]
    assert entry["target"] == "redis"
    assert entry["action"] == "restart_tcp_unhealthy"
    assert entry["success"] is True
    assert "connect timed out" in entry["details"]


async def test_healthy_tcp_probes_once(guardian, monkeypatch):
    probe = _probe(monkeypatch, UP)
    await guardian.run_check_cycle("critical")
    assert probe.await_count == 1


@pytest.mark.parametrize("heal", [
    {"healed": True, "action": "restarted"},
    {"healed": False, "error": "Container not found"},
])
async def test_unsuccessful_heal_keeps_reason_and_is_not_success(guardian, heal):
    guardian.container_healer.heal = AsyncMock(return_value=heal)
    guardian._verify_container_health = AsyncMock(return_value=False)
    assert await guardian._try_heal_container(
        guardian.config.services[0], "memory_critical", _results()) is False
    entry = guardian.get_history()[-1]
    assert entry["action"] == "restart_memory_critical"
    assert entry["success"] is False


async def test_infrastructure_plugin_receives_celery_and_vps_config(tmp_path):
    cfg = tmp_path / "guardian.yml"
    cfg.write_text(
        'version: "2.0"\n'
        "app: {name: TestApp}\n"
        "plugins: {infrastructure: {enabled: true}}\n"
        "celery: {worker_container: sowknow-celery-light, max_queue_depth: 200}\n"
        "vps_load: {load_threshold: 9.0, steal_threshold: 30.0}\n"
    )
    g = GuardianHC.from_config(str(cfg))
    await g._init_v2()
    plugin = g._plugins["infrastructure"]
    assert plugin._celery_checker.worker_container == "sowknow-celery-light"
    assert plugin._celery_checker.max_queue_depth == 200
    assert plugin._vps_checker.load_threshold == 9.0
    assert plugin._vps_checker.steal_threshold == 30.0
