"""Maintenance gate: fail-closed semantics and pre-mutation checks.

Synchronous tests use asyncio.run so they run with stdlib + pytest only.
Flag paths point at temp directories, never at production mounts.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from guardian_hc.core import GuardianHC
from guardian_hc.healers.network_healer import NetworkHealer
from guardian_hc.maintenance import maintenance_enabled
from guardian_hc.plugin import CheckResult, HealResult, Severity


def _flag(tmp_path: Path) -> Path:
    return tmp_path / "redis-rotation.flag"


def test_flag_file_present_means_maintenance_active(tmp_path, monkeypatch):
    flag = _flag(tmp_path)
    flag.write_text("operator hold\n", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    assert maintenance_enabled() is True


def test_absent_flag_in_present_mount_directory_is_normal_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(_flag(tmp_path)))
    assert maintenance_enabled() is False


def test_missing_flag_mount_fails_closed(tmp_path, monkeypatch):
    flag = tmp_path / "missing-mount" / "redis-rotation.flag"
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    assert maintenance_enabled() is True


def test_non_directory_flag_parent_fails_closed(tmp_path, monkeypatch):
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("x", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(parent_file / "redis-rotation.flag"))
    assert maintenance_enabled() is True


def test_symlink_flag_entry_fails_closed(tmp_path, monkeypatch):
    target = tmp_path / "flag-target"
    target.write_text("operator hold\n", encoding="utf-8")
    flag = _flag(tmp_path)
    flag.symlink_to(target)
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    assert maintenance_enabled() is True


def test_unreadable_flag_entry_fails_closed(tmp_path, monkeypatch):
    flag = _flag(tmp_path)
    flag.write_text("operator hold\n", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    real_open = Path.open

    def deny_flag_open(self, *args, **kwargs):
        if self == flag:
            raise PermissionError("denied for test")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_flag_open)
    assert maintenance_enabled() is True


def test_network_healer_aborts_before_any_nft_mutation_when_gated(tmp_path, monkeypatch):
    flag = _flag(tmp_path)
    flag.write_text("operator hold\n", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    calls = []

    async def fake_host_exec(*args, **kwargs):
        calls.append(args)
        return 0, "ok", ""

    monkeypatch.setattr(
        "guardian_hc.healers.network_healer._host_exec", fake_host_exec
    )
    result = asyncio.run(
        NetworkHealer().heal(
            stale_bridges=[{"bridge": "br-test", "handles": [7], "rule_count": 1}]
        )
    )
    assert calls == []
    assert result["healed"] is False
    assert result.get("maintenance_blocked") is True


class _FakePlugin:
    name = "fake"

    def __init__(self):
        self.calls = 0

    async def heal(self, result):
        self.calls += 1
        return HealResult(
            plugin=self.name, target=result.check_name, action="fake_heal", success=True
        )


class _FakeRunbookEngine:
    def __init__(self):
        self.execute_calls = 0

    def find(self, check_name):
        return object()

    async def execute(self, *args, **kwargs):
        self.execute_calls += 1
        raise AssertionError("runbook must not execute under maintenance")


def _guardian_with_fake_plugin(
    plugin: _FakePlugin, runbook_engine=None
) -> GuardianHC:
    guardian = GuardianHC.__new__(GuardianHC)
    guardian._plugins = {"fake": plugin}
    guardian._runbook_engine = runbook_engine
    guardian._history = []
    guardian._metrics_db = None
    guardian._restart_trackers = {}
    return guardian


def _check_result() -> CheckResult:
    return CheckResult(
        plugin="fake",
        module="test",
        check_name="redis_probe",
        status="fail",
        severity=Severity.CRITICAL,
        summary="redis probe failed",
        needs_healing=True,
        heal_hint=None,
    )


def test_core_plugin_heal_aborts_before_plugin_heal_when_gated(tmp_path, monkeypatch):
    flag = _flag(tmp_path)
    flag.write_text("operator hold\n", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    plugin = _FakePlugin()
    guardian = _guardian_with_fake_plugin(plugin)

    results = asyncio.run(guardian.run_plugin_heals([_check_result()]))

    assert plugin.calls == 0
    assert results == []
    assert any(a.get("action") == "heal_blocked_maintenance" for a in guardian._history)


def test_core_inner_gate_blocks_immediately_before_plugin_heal(
    tmp_path, monkeypatch
):
    """Outer gate passes, then the flag appears before plugin.heal()."""
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(_flag(tmp_path)))
    checks = iter([False, True])
    monkeypatch.setattr(
        "guardian_hc.core.maintenance_enabled",
        lambda: next(checks),
    )
    plugin = _FakePlugin()
    guardian = _guardian_with_fake_plugin(plugin)

    results = asyncio.run(guardian.run_plugin_heals([_check_result()]))

    assert plugin.calls == 0
    assert results == []
    assert any(a.get("action") == "heal_blocked_maintenance" for a in guardian._history)


def test_core_runbook_does_not_execute_when_gated(tmp_path, monkeypatch):
    flag = _flag(tmp_path)
    flag.write_text("operator hold\n", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    plugin = _FakePlugin()
    runbooks = _FakeRunbookEngine()
    guardian = _guardian_with_fake_plugin(plugin, runbooks)

    results = asyncio.run(guardian.run_plugin_heals([_check_result()]))

    assert runbooks.execute_calls == 0
    assert plugin.calls == 0
    assert results == []


def test_core_plugin_heal_runs_normally_when_gate_off(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(_flag(tmp_path)))
    plugin = _FakePlugin()
    guardian = _guardian_with_fake_plugin(plugin)

    results = asyncio.run(guardian.run_plugin_heals([_check_result()]))

    assert plugin.calls == 1
    assert len(results) == 1
    assert results[0].action == "fake_heal"
