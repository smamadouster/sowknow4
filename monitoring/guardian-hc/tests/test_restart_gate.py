"""Guardian must not restart healthy containers, whichever path asks.

2026-12-22: under host load 20-34 Guardian restarted healthy containers because
a failed Docker API call or one failed HTTP check counted as "container down",
and several paths ignored auto_heal.restart=false.

These tests run the real production config, plugins and runbooks against a fake
Docker API and count the restart requests that reach it.
"""

import asyncio
import json
import re
import socket
from datetime import datetime as real_datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from guardian_hc import core
from guardian_hc.checks.celery_health import CeleryHealthChecker
from guardian_hc.checks.containers import ContainerChecker
from guardian_hc.checks.http_health import HttpHealthChecker
from guardian_hc.core import GuardianHC
from guardian_hc.healers.container_healer import ContainerHealer
from guardian_hc.plugin import CheckResult, Severity

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "guardian-hc.sowknow4.yml"
SERVICES = {s["container"]: s for s in yaml.safe_load(CONFIG.read_text())["services"]}
RESTARTABLE = sorted(c for c, s in SERVICES.items() if s["auto_heal"]["restart"])
NEVER = sorted(c for c, s in SERVICES.items() if not s["auto_heal"]["restart"])
UP = {"healthy": True, "status_code": 200}
HTTP_DOWN = {"healthy": False, "error": "ConnectError: All connection attempts failed"}

_sleep = asyncio.sleep
REAL_HTTP_CHECK = HttpHealthChecker.check  # the guardian fixture stubs it


class FakeDocker:
    """Docker Engine API: a name -> state map, plus the restarts requested."""

    def __init__(self):
        self.states = {name: "running" for name in SERVICES}
        self.status_text = {}
        self.restarts = []
        self.error = None
        self.restart_code = 204

    async def handle(self, request):
        await _sleep(0)  # yield, so overlapping callers really interleave
        if self.error:
            raise self.error
        path = request.url.path
        if path.endswith("/restart"):
            name = path.split("/")[2].removeprefix("id-")
            self.restarts.append(name)
            if self.restart_code == 204:
                self.states[name] = "running"
            return httpx.Response(self.restart_code)
        if path == "/containers/json":
            return httpx.Response(200, json=[
                {"Id": f"id-{n}", "Names": [f"/{n}"], "State": s,
                 "Status": self.status_text.get(n, s)}
                for n, s in self.states.items()])
        return httpx.Response(200, json={"RestartCount": 0, "memory_stats": {}})


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(fake.handle))
    return fake


@pytest.fixture
def load(monkeypatch):
    """Host load seen by the gate; idle unless a test raises it."""
    value = {"load": 1.0}
    try:
        from guardian_hc import restart_gate
    except ImportError:
        return value  # code before the gate existed: nothing read the load
    monkeypatch.setattr(restart_gate, "read_load", lambda: value["load"])
    return value


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=real_datetime.now(timezone.utc))

    class Clock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now

    monkeypatch.setattr(core, "datetime", Clock)
    try:
        from guardian_hc import restart_gate
        monkeypatch.setattr(restart_gate, "datetime", Clock)
    except ImportError:
        pass
    state.advance = lambda s: setattr(state, "now", state.now + timedelta(seconds=s))
    return state


@pytest.fixture
async def guardian(docker, load, clock, monkeypatch, tmp_path):
    monkeypatch.setattr(core, "TRACKER_STATE_FILE", str(tmp_path / "trackers.json"))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(core.HttpHealthChecker, "check", AsyncMock(return_value=UP))
    monkeypatch.setattr(core.TcpHealthChecker, "check", AsyncMock(return_value=UP))
    g = GuardianHC.from_config(str(CONFIG))
    g._v2_config.database = {}
    g._v2_config.runbooks_dir = str(ROOT / "runbooks")
    await g._init_v2()
    g.alert_manager.send = AsyncMock()
    return g


def _fail(plugin, check, hint):
    return CheckResult(plugin=plugin, module="m", check_name=check, status="fail",
                       severity=Severity.HIGH, summary=f"{check} failed",
                       needs_healing=True, heal_hint=hint)


def _results():
    return {"level": "critical", "checks": [], "healed": 0, "failed": 0, "events": []}


def _http(monkeypatch, result):
    monkeypatch.setattr(core.HttpHealthChecker, "check", AsyncMock(return_value=result))


def _http_only(monkeypatch, name, result):
    async def check(url, timeout=10):
        return result if f"//{name}:" in url else UP
    monkeypatch.setattr(core.HttpHealthChecker, "check", check)


# --- every path that can ask for a restart -----------------------------------

async def _via_core(g, container):
    await g._try_heal_container(g._find_svc_for_container(container), "tcp_unhealthy", _results())


async def _via_infrastructure(g, container):
    await g.run_plugin_heals([_fail("infrastructure", "container_x", f"restart:{container}")])


async def _via_probes(g, container):
    await g.run_plugin_heals([_fail("probes", "some_probe", f"restart:{container}")])


async def _via_memory(g, container):
    await g._handle_memory_critical({"container": container, "mem_pct": 99.0}, "critical", _results())


async def _via_plugin_memory(g, container):
    await g.run_plugin_heals([_fail("infrastructure", f"memory_{container}", f"restart:{container}")])


async def _via_runbook(g, container):
    await g._runbook_engine.execute(
        {"name": "t", "steps": [{"id": "r", "action": "restart_container", "container": container}]}, "t")


async def _via_telegram(g, container):
    from guardian_hc.telegram_commands import TelegramCommandHandler
    handler = TelegramCommandHandler.__new__(TelegramCommandHandler)
    handler._guardian = g
    await handler._cmd_heal([g._find_svc_for_container(container).name])


PATHS = [_via_core, _via_infrastructure, _via_probes, _via_memory,
         _via_plugin_memory, _via_runbook, _via_telegram]


def _ids(fn):
    return fn.__name__.removeprefix("_via_")


# --- G1: a failed probe is not a down container ------------------------------

@pytest.mark.parametrize("error", [
    httpx.ReadTimeout(""), httpx.ConnectError("connection refused")])
async def test_docker_api_failure_restarts_nothing(guardian, docker, error):
    docker.error = error
    results = await guardian.run_check_cycle("critical")
    checks = await guardian.run_plugin_checks("critical")
    await guardian.run_plugin_heals(checks)
    docker.error = None  # the API recovers: a queued heal would now go through
    await guardian.run_plugin_heals(checks)
    assert docker.restarts == []
    assert {c["status"] for c in results["checks"]} == {"unknown"}
    containers = [c for c in checks if c.check_name.startswith("container_")]
    assert {c.status for c in containers} == {"unknown"}
    assert not any(c.needs_healing for c in containers)


async def test_one_failed_docker_call_does_not_heal(guardian, docker):
    """E1: the check fails, then Docker answers again when the heal runs."""
    guardian.container_checker.check = AsyncMock(
        return_value={"status": "error", "error": ""})
    try:
        from guardian_hc import restart_gate  # noqa: F401
        guardian.container_checker.check.return_value["status"] = "unknown"
    except ImportError:
        pass  # old code reported "error" for the same event
    await guardian.run_check_cycle("critical")
    assert docker.restarts == []


async def test_repeated_docker_failure_alerts_once_per_patrol(guardian, docker):
    docker.error = httpx.ReadTimeout("")
    events = [(await guardian.run_check_cycle("critical"))["events"] for _ in range(3)]
    assert [len(e) for e in events] == [0, 0, 1]
    assert events[2][0].check_type == "checks_unknown"
    assert "ReadTimeout" in events[2][0].details
    docker.error = None
    assert (await guardian.run_check_cycle("critical"))["events"] == []
    docker.error = httpx.ReadTimeout("")
    assert (await guardian.run_check_cycle("critical"))["events"] == []


async def test_http_dns_failure_is_unknown_not_unhealthy(guardian, docker, clock, monkeypatch):
    async def no_dns(self, *a, **k):
        raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution") \
            from socket.gaierror(-3, "Temporary failure in name resolution")

    with monkeypatch.context() as patched:
        patched.setattr(httpx.AsyncClient, "get", no_dns)
        result = await REAL_HTTP_CHECK("http://embed-server:8000/health")
    assert result.get("probe_error") is True

    guardian.container_checker.check = AsyncMock(return_value={"status": "running"})
    _http(monkeypatch, result)
    for _ in range(6):
        results = await guardian.run_check_cycle("critical")
        clock.advance(300)
    assert docker.restarts == []
    assert [e.check_type for e in results["events"]] == ["checks_unknown"]


@pytest.mark.parametrize("probe,failure", [
    ("_check_redis_deep", "timeout"), ("_check_redis_deep", "daemon"),
    ("_check_celery_completion", "timeout"), ("_check_celery_completion", "daemon")])
async def test_probe_that_cannot_run_does_not_heal(guardian, monkeypatch, probe, failure):
    _docker_exec(monkeypatch, failure)
    result = await getattr(guardian._plugins["probes"], probe)(None)
    assert result.needs_healing is False
    assert result.status == "unknown"


async def test_probe_that_repeatedly_cannot_run_alerts(guardian, monkeypatch):
    _docker_exec(monkeypatch, "timeout")
    sent = []
    for _ in range(3):
        guardian.alert_manager.send.reset_mock()
        await guardian.run_plugin_checks("critical")
        sent.append([c.args[0] for c in guardian.alert_manager.send.await_args_list])
    assert sent[0] == sent[1] == []
    assert any("redis_deep" in m and "TimeoutExpired" in m for m in sent[2])


def _docker_exec(monkeypatch, failure):
    import subprocess

    def run(cmd, **kwargs):
        if failure == "no_cli":
            raise FileNotFoundError("docker")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 10)
        return SimpleNamespace(returncode=1, stdout="",
                               stderr="Error response from daemon: context deadline exceeded")
    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("failure", ["timeout", "daemon", "no_cli"])
@pytest.mark.parametrize("check", ["redis_deep", "celery_completion"])
async def test_runbook_does_not_restart_when_diagnosis_cannot_run(
        guardian, docker, monkeypatch, check, failure):
    # celery_completion only reaches its restart once the import probe passes
    import subprocess
    _docker_exec(monkeypatch, failure)
    broken = subprocess.run

    def run(cmd, **kwargs):
        if check == "celery_completion" and "import guardian_ping" in cmd[-1] and "apply_async" not in cmd[-1]:
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return broken(cmd, **kwargs)
    monkeypatch.setattr(subprocess, "run", run)
    await guardian.run_plugin_heals([_fail("probes", check, None)])
    assert docker.restarts == []


async def test_unreadable_queue_is_not_queue_growth(guardian, monkeypatch):
    import subprocess
    outputs = iter(["", *["50"] * 6, *["100"] * 6])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=next(outputs, "0"), stderr=""))
    sentinel = guardian._plugins["sentinel"]
    assert await sentinel._check_queue_drain(None) == []
    assert sentinel._queue_history == []


# --- G2: HTTP health ---------------------------------------------------------

async def test_http_restart_needs_three_failures_over_four_minutes(guardian, docker, clock, monkeypatch):
    _http_only(monkeypatch, "embed-server", HTTP_DOWN)
    seen = []
    for _ in range(3):
        await guardian.run_check_cycle("critical")
        seen.append(list(docker.restarts))
        clock.advance(125)
    assert seen == [[], [], ["sowknow-embed-server"]]


async def test_three_quick_http_failures_are_not_enough(guardian, docker, clock, monkeypatch):
    _http_only(monkeypatch, "embed-server", HTTP_DOWN)
    for _ in range(5):  # overlapping patrols can check seconds apart
        await guardian.run_check_cycle("critical")
        clock.advance(10)
    assert docker.restarts == []


async def test_http_success_resets_the_count(guardian, docker, clock, monkeypatch):
    for outcome in (HTTP_DOWN, HTTP_DOWN, UP, HTTP_DOWN, HTTP_DOWN):
        _http_only(monkeypatch, "embed-server", outcome)
        await guardian.run_check_cycle("critical")
        clock.advance(200)
    assert docker.restarts == []


async def test_http_failure_on_overloaded_host_only_alerts(guardian, docker, clock, load, monkeypatch):
    load["load"] = 25.0
    _http_only(monkeypatch, "embed-server", HTTP_DOWN)
    for _ in range(4):
        results = await guardian.run_check_cycle("critical")
        clock.advance(125)
    assert docker.restarts == []
    assert [(e.service, e.check_type) for e in results["events"]] == [("embed-server", "http_unhealthy")]
    assert "25.0" in results["events"][0].details


@pytest.mark.parametrize("path", PATHS, ids=_ids)
async def test_no_path_restarts_a_running_container_under_overload(guardian, docker, load, path):
    load["load"] = 25.0
    await path(guardian, "sowknow-redis")
    assert docker.restarts == []
    # a refusal is not an attempt: it must not push the container to suppression
    assert guardian._get_tracker("sowknow-redis").attempts == 0


@pytest.mark.parametrize("container", RESTARTABLE)
@pytest.mark.parametrize("state", ["exited", "dead"])
async def test_exited_container_restarts_on_first_patrol_even_under_overload(
        guardian, docker, load, container, state):
    load["load"] = 30.0
    docker.states[container] = state
    results = await guardian.run_check_cycle("critical")
    assert docker.restarts == [container]
    assert results["healed"] == 1


@pytest.mark.parametrize("state", ["paused", "restarting", "removing"])
async def test_other_states_alert_and_are_not_restarted(guardian, docker, state):
    docker.states["sowknow-redis"] = state
    results = await guardian.run_check_cycle("critical")
    await guardian.run_plugin_heals(await guardian.run_plugin_checks("critical"))
    assert docker.restarts == []
    assert [e.check_type for e in results["events"]] == [f"container_{state}"]


async def test_container_that_came_back_is_not_restarted(guardian, docker):
    await guardian._try_heal_container(
        guardian._find_svc_for_container("sowknow-celery-beat"), "container_down", _results())
    await _via_infrastructure(guardian, "sowknow-celery-beat")
    assert docker.restarts == []


async def test_unreadable_load_does_not_restart_a_running_container(guardian, docker, monkeypatch):
    from guardian_hc import restart_gate

    def unreadable():
        raise OSError("no /proc/loadavg")
    monkeypatch.setattr(restart_gate, "read_load", unreadable)
    await _via_core(guardian, "sowknow-redis")
    assert docker.restarts == []


# --- G3: auto_heal.restart=false on every path -------------------------------

@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("container", NEVER)
@pytest.mark.parametrize("path", PATHS, ids=_ids)
async def test_never_restart_is_honoured_by_every_path(guardian, docker, path, container, state):
    docker.states[container] = state
    await path(guardian, container)
    assert docker.restarts == []


@pytest.mark.parametrize("plugin,check,hint", [
    ("sentinel", "stale_data", "restart_backend"),
    ("sentinel", "frontend_api_bridge", "restart_backend"),
    ("probes", "jwt", "restart_backend"),
    ("probes", "jwt", "restart:sowknow-backend")])
async def test_plugins_never_restart_backend_but_alert(guardian, docker, plugin, check, hint):
    await guardian.run_plugin_heals([_fail(plugin, check, hint)])
    assert docker.restarts == []
    guardian.alert_manager.send.assert_awaited_once()


@pytest.mark.parametrize("plugin,hint,containers", [
    ("sentinel", "restart_celery_workers", ["sowknow-celery-light", "sowknow-celery-heavy"]),
    ("probes", "embed_cascade", ["sowknow-embed-server"])])
async def test_fixed_target_heals_follow_config(guardian, docker, monkeypatch, plugin, hint, containers):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="OK", stderr=""))
    result = _fail(plugin, "no_runbook_check", hint)
    await guardian.run_plugin_heals([result])
    assert docker.restarts == containers
    docker.restarts.clear()
    guardian._restart_trackers.clear()
    for c in containers:
        guardian._find_svc_for_container(c).auto_heal["restart"] = False
    await guardian.run_plugin_heals([result])
    assert docker.restarts == []


async def test_healer_without_a_gate_refuses(docker, load):
    assert (await ContainerHealer().heal("sowknow-redis"))["healed"] is False
    assert docker.restarts == []


def test_only_container_healer_restarts_containers():
    """No restart command or API call may appear outside the gated healer."""
    pattern = re.compile(r"""/restart["'?]|["']restart["'],\s*["'](docker|sowknow)|docker["',\s]+restart["',\s]+["']?sowknow""")
    offenders = []
    for path in [*ROOT.glob("guardian_hc/**/*.py"), *ROOT.glob("runbooks/*.yml")]:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if pattern.search(line) and "Manual" not in line:
                offenders.append(f"{path.relative_to(ROOT)}:{number}")
    assert [o.split(":")[0] for o in offenders] == ["guardian_hc/healers/container_healer.py"]


async def test_network_healer_never_restarts_the_docker_daemon(monkeypatch):
    from guardian_hc.healers import network_healer
    calls = []

    async def host_exec(*cmd, **kwargs):
        calls.append(cmd)
        return 0, "", ""  # deletion and flush work, the probe keeps failing
    monkeypatch.setattr(network_healer, "_host_exec", host_exec)
    await network_healer.NetworkHealer().heal([{"bridge": "br-x", "handles": [1]}])
    assert any("flush" in c for c in calls)
    assert not any("systemctl" in c for c in calls)


# --- G4: one shared cooldown -------------------------------------------------

@pytest.mark.parametrize("second", PATHS, ids=_ids)
@pytest.mark.parametrize("first", PATHS, ids=_ids)
async def test_no_second_path_restarts_within_the_cooldown(guardian, docker, clock, first, second):
    docker.states["sowknow-redis"] = "exited"  # lets container_* results restart
    await first(guardian, "sowknow-redis")
    assert docker.restarts == ["sowknow-redis"]
    clock.advance(300)
    docker.states["sowknow-redis"] = "exited"
    await second(guardian, "sowknow-redis")
    assert docker.restarts == ["sowknow-redis"]
    clock.advance(301)
    await second(guardian, "sowknow-redis")
    assert docker.restarts == ["sowknow-redis"] * 2


async def test_overlapping_patrols_restart_once(guardian, docker):
    docker.states["sowknow-celery-heavy"] = "exited"
    await asyncio.gather(*(guardian.run_check_cycle("critical") for _ in range(3)))
    assert docker.restarts == ["sowknow-celery-heavy"]


async def test_cooldown_survives_a_guardian_restart(guardian, docker):
    await _via_core(guardian, "sowknow-redis")
    successor = GuardianHC.from_config(str(CONFIG))
    successor.alert_manager.send = AsyncMock()
    await _via_core(successor, "sowknow-redis")
    assert docker.restarts == ["sowknow-redis"]


async def test_cooldown_is_per_container(guardian, docker):
    await _via_core(guardian, "sowknow-redis")
    await _via_core(guardian, "sowknow-frontend")
    assert docker.restarts == ["sowknow-redis", "sowknow-frontend"]


# --- destructive preparation only happens inside a granted restart ------------

def _refuse(name, guardian, docker, load, clock, monkeypatch):
    tracker = guardian._get_tracker("sowknow-embed-server")
    if name == "overload":
        load["load"] = 25.0
    elif name == "policy":
        guardian._find_svc_for_container("sowknow-embed-server").auto_heal["restart"] = False
    elif name == "cooldown":
        tracker.last_restart = clock.now
    elif name == "attempts":
        for _ in range(core.RESTART_MAX_ATTEMPTS):
            tracker.record_attempt(False)
    elif name == "paused":
        docker.states["sowknow-embed-server"] = "paused"
    elif name == "missing":
        del docker.states["sowknow-embed-server"]
    elif name == "docker_down":
        docker.error = httpx.ReadTimeout("")


def _exec_log(monkeypatch, docker, purge_code=0):
    """Fake `docker exec`; returns the ordered list of purges and restarts."""
    import subprocess

    def run(cmd, **kwargs):
        text = " ".join(cmd)
        if "LTRIM" in text:
            docker.restarts.append("purge")
            return SimpleNamespace(returncode=purge_code, stdout="OK", stderr="purge error")
        if "STILL_UNHEALTHY" in text:
            return SimpleNamespace(returncode=0, stdout="HEALTHY", stderr="")
        if "UNHEALTHY" in text:
            return SimpleNamespace(returncode=0, stdout="UNHEALTHY", stderr="")
        return SimpleNamespace(returncode=0, stdout="300", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    return docker.restarts


CASCADE = [("embed_server_cascade", "runbook"), ("embed_server_deep", "runbook"),
           ("embed_server_cascade", "plugin")]


async def _cascade(guardian, check, via):
    if via == "plugin":
        guardian._runbook_engine = None
    await guardian.run_plugin_heals([_fail("probes", check, "embed_cascade")])


@pytest.mark.parametrize("refusal", [
    "overload", "policy", "cooldown", "attempts", "paused", "missing", "docker_down"])
@pytest.mark.parametrize("check,via", CASCADE)
async def test_refused_restart_purges_nothing_and_alerts_the_reason(
        guardian, docker, load, clock, monkeypatch, check, via, refusal):
    log = _exec_log(monkeypatch, docker)
    _refuse(refusal, guardian, docker, load, clock, monkeypatch)
    await _cascade(guardian, check, via)
    assert log == []
    guardian.alert_manager.send.assert_awaited_once()
    expected = {"overload": "host_overloaded", "policy": "disabled_by_config",
                "cooldown": "cooldown", "attempts": "suppressed",
                "paused": "state_not_restartable", "missing": "not_found",
                "docker_down": "docker_unavailable"}[refusal]
    assert expected in guardian.alert_manager.send.await_args.args[0]


@pytest.mark.parametrize("check,via", CASCADE)
async def test_allowed_restart_purges_then_restarts(guardian, docker, monkeypatch, check, via):
    log = _exec_log(monkeypatch, docker)
    await _cascade(guardian, check, via)
    assert log == ["purge", "sowknow-embed-server"]


@pytest.mark.parametrize("check,via", CASCADE)
async def test_failed_purge_cancels_the_restart_without_cooldown(
        guardian, docker, monkeypatch, check, via):
    log = _exec_log(monkeypatch, docker, purge_code=1)
    await _cascade(guardian, check, via)
    assert log == ["purge"]
    guardian.alert_manager.send.assert_awaited_once()
    assert guardian._get_tracker("sowknow-embed-server").attempts == 0
    await _via_core(guardian, "sowknow-embed-server")
    assert log == ["purge", "sowknow-embed-server"]


@pytest.mark.parametrize("check,via", CASCADE)
async def test_overlapping_cascades_purge_once(guardian, docker, monkeypatch, check, via):
    log = _exec_log(monkeypatch, docker)
    await asyncio.gather(*(_cascade(guardian, check, via) for _ in range(3)))
    assert log == ["purge", "sowknow-embed-server"]


@pytest.mark.parametrize("check,via", CASCADE)
async def test_maintenance_flag_set_during_the_heal_purges_nothing(
        guardian, docker, monkeypatch, tmp_path, check, via):
    flag = tmp_path / "hold.flag"
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    log = _exec_log(monkeypatch, docker)
    answer = docker.handle

    async def handle(request):
        flag.write_text("x")  # appears while Docker is answering
        return await answer(request)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(handle))
    await _cascade(guardian, check, via)
    assert log == []


def test_no_runbook_is_destructive_before_a_gated_restart():
    destructive = re.compile(
        r"LTRIM|FLUSH|\bDEL\b|\bUPDATE\b|\bDELETE\b|TRUNCATE|prune|\bkill\b|\brm\b")
    offenders = []
    for path in ROOT.glob("runbooks/*.yml"):
        steps = {s["id"]: s for s in yaml.safe_load(path.read_text())["steps"]}
        order = list(steps)

        def reachable(step_id, seen):
            step = steps[step_id]
            for key in ("on_success", "on_failure"):
                target = step.get(key)
                if target == "next":
                    target = order[order.index(step_id) + 1]
                if target and target not in seen:
                    seen.add(target)
                    reachable(target, seen)
            return seen

        for step_id, step in steps.items():
            if step["action"] == "exec" and destructive.search(str(step.get("command"))):
                offenders += [f"{path.name}:{step_id} -> {later}"
                              for later in reachable(step_id, set())
                              if steps[later]["action"] == "restart_container"]
    assert offenders == []


# --- G5 / G6: only configured, existing, exactly named containers -------------

@pytest.mark.parametrize("path", [_via_infrastructure, _via_probes, _via_memory,
                                  _via_plugin_memory, _via_runbook], ids=_ids)
@pytest.mark.parametrize("container", ["other-project-postgres", "sowknow-prometheus"])
async def test_unconfigured_container_is_never_restarted(guardian, docker, path, container):
    docker.states[container] = "running"
    await path(guardian, container)
    assert docker.restarts == []


async def test_missing_container_alerts_without_heal_attempts(guardian, docker):
    del docker.states["sowknow-celery-light"]
    results = await guardian.run_check_cycle("standard")
    await guardian.run_plugin_heals(
        [c for c in await guardian.run_plugin_checks("critical")
         if c.check_name.startswith("container_")])
    assert docker.restarts == []
    assert "container_not_found" in [e.check_type for e in results["events"]]
    assert not any(e.heal_attempted for e in results["events"])
    assert guardian._get_tracker("sowknow-celery-light").attempts == 0


async def test_celery_checker_has_no_phantom_worker(docker, monkeypatch):
    checker = CeleryHealthChecker({})
    checker._check_queue_depth = AsyncMock(return_value={})
    assert not any(r.get("status") == "not_found" for r in await checker.check())


@pytest.mark.parametrize("check", [
    lambda name: ContainerChecker().check(name),
    lambda name: CeleryHealthChecker({})._check_container(name, "x")])
async def test_names_match_exactly(docker, check):
    docker.states = {"sowknow-embed-server-2": "running", "sowknow-embed-server": "exited"}
    assert (await check("sowknow-embed-server"))["status"] == "exited"
    del docker.states["sowknow-embed-server"]
    assert (await check("sowknow-embed-server"))["status"] == "not_found"


# --- G7: audit rows keep the real reason -------------------------------------

async def _audit(guardian):
    db = SimpleNamespace(write_action=AsyncMock())
    for action in guardian.get_history():
        await guardian._audit_action(db, action)
    return [c.kwargs for c in db.write_action.await_args_list]


async def test_audit_keeps_exception_type_of_an_empty_timeout(guardian, docker):
    docker.error = httpx.ReadTimeout("")
    await guardian.run_check_cycle("critical")
    rows = await _audit(guardian)
    assert rows and all("ReadTimeout" in r["details"] for r in rows)


async def test_audit_says_why_a_plugin_restarted_or_not(guardian, docker, load):
    await _via_probes(guardian, "sowknow-redis")
    await _via_probes(guardian, "sowknow-redis")
    restarted, refused = await _audit(guardian)
    assert restarted["success"] and "some_probe failed" in restarted["details"]
    assert refused["action"] == "plugin_heal_blocked:cooldown"
    assert "some_probe failed" in refused["details"]


async def test_audit_of_failed_restart_has_http_code(guardian, docker):
    docker.states["sowknow-redis"] = "exited"
    docker.restart_code = 500
    await guardian.run_check_cycle("critical")
    assert "HTTP 500" in (await _audit(guardian))[-1]["details"]


async def test_suppressed_audit_row_is_not_empty(guardian, docker):
    tracker = guardian._get_tracker("sowknow-redis")
    for _ in range(core.RESTART_MAX_ATTEMPTS):
        tracker.record_attempt(False)
    await _via_core(guardian, "sowknow-redis")
    assert "suppressed" in (await _audit(guardian))[-1]["details"]


@pytest.mark.parametrize("stderr,expected", [
    ("failed to connect to the docker API at unix:///var/run/docker.sock; check if ...", True),
    ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock.", True),
    ("Error response from daemon: container abc is not running", True),
    ("Could not connect to Redis at 127.0.0.1:6379: Connection refused", False)])
def test_docker_exec_failure_is_told_apart_from_a_service_failure(stderr, expected):
    from guardian_hc.probe_errors import docker_exec_failed
    assert docker_exec_failed(SimpleNamespace(returncode=1, stderr=stderr)) is expected


def test_exception_text_hides_secrets():
    from guardian_hc.probe_errors import describe_exc
    text = describe_exc(ValueError("redis://user:hunter2@redis password=hunter3 token: hunter4"))
    assert text.startswith("ValueError: ")
    assert "hunter" not in text


# --- G8: the maintenance flag still stops every path -------------------------

@pytest.mark.parametrize("path", PATHS, ids=_ids)
async def test_maintenance_flag_stops_every_path(guardian, docker, monkeypatch, tmp_path, path):
    flag = tmp_path / "hold.flag"
    flag.write_text("x")
    monkeypatch.setenv("GUARDIAN_MAINTENANCE_FLAG", str(flag))
    docker.states["sowknow-redis"] = "exited"
    await path(guardian, "sowknow-redis")
    assert docker.restarts == []


# --- production config -------------------------------------------------------

def test_production_restart_policy():
    """Changing who may be restarted must be a deliberate, reviewed edit."""
    assert NEVER == ["sowknow-backend", "sowknow-embed-server-2", "sowknow-postgres"]
    assert RESTARTABLE == [
        "sowknow-celery-articles", "sowknow-celery-beat", "sowknow-celery-collections",
        "sowknow-celery-entities", "sowknow-celery-heavy", "sowknow-celery-light",
        "sowknow-embed-server", "sowknow-frontend", "sowknow-redis",
        "sowknow-rerank-server", "sowknow-telegram-bot"]


# --- disk cleanup must not delete a configured service's container ------------

def _full_disk(guardian, monkeypatch):
    """Real DiskHealer, no log deletion; both callers see a full disk."""
    status = {"usage_pct": 90, "severity": "critical", "needs_healing": True}
    process = SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")))
    monkeypatch.setattr(asyncio, "create_subprocess_shell", AsyncMock(return_value=process))
    guardian.disk_checker.check = AsyncMock(return_value=status)


async def _clean_via_core(guardian):
    guardian.memory_checker.check = AsyncMock(return_value=[])
    guardian.celery_checker.check = AsyncMock(return_value=[])
    await guardian.run_check_cycle("standard")


async def _clean_via_plugin(guardian):
    await guardian.run_plugin_heals([_fail("infrastructure", "disk_usage", "disk_cleanup")])


@pytest.mark.parametrize("clean", [_clean_via_core, _clean_via_plugin])
@pytest.mark.parametrize("state,pruned", [
    ("running", True), ("exited", False), ("dead", False), ("created", False),
    ("restarting", False), ("missing", False), ("docker_down", False)])
async def test_containers_are_pruned_only_while_every_service_runs(
        guardian, docker, monkeypatch, clean, state, pruned):
    _full_disk(guardian, monkeypatch)
    docker.states["sowknow-postgres"] = state  # a never-restart service counts too
    if state == "missing":
        del docker.states["sowknow-postgres"]
    listing = docker.handle

    async def handle(request):
        docker.posts.append(request.url.path)
        if request.url.path == "/containers/prune":
            # closes the gap between the check and the prune
            assert "com.docker.compose.project" in json.loads(request.url.params["filters"])["label!"]
        if state == "docker_down" and request.url.path == "/containers/json":
            raise httpx.ReadTimeout("")
        return await listing(request)
    docker.posts = []
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(handle))
    await clean(guardian)
    assert ("/containers/prune" in docker.posts) is pruned
    assert "/images/prune" in docker.posts and "/build/prune" in docker.posts


# --- "recovered" needs a positive observation ---------------------------------

@pytest.fixture
def incidents(guardian, monkeypatch, tmp_path):
    from guardian_hc import correlator
    monkeypatch.setattr(correlator, "STATE_FILE", str(tmp_path / "incidents.json"))
    monkeypatch.setattr(correlator, "JSONL_FILE", str(tmp_path / "incidents.jsonl"))
    guardian.correlator.alert_manager = guardian.alert_manager

    async def patrol(level="critical"):
        """One core round; returns the alerts it sent."""
        guardian.alert_manager.send.reset_mock()
        await guardian.correlator.process(await guardian.run_check_cycle(level))
        return [c.args[0] for c in guardian.alert_manager.send.await_args_list]
    return patrol


def _resolved(messages):
    return [m for m in messages if "RESOLVED" in m]


async def test_unknown_state_keeps_an_incident_open_until_seen_healthy(guardian, docker, clock, incidents):
    docker.restart_code = 500
    docker.states["sowknow-celery-beat"] = "exited"
    assert "INCIDENT OPEN" in (await incidents())[0]
    docker.error = httpx.ReadTimeout("")
    for _ in range(4):
        clock.advance(120)
        assert not _resolved(await incidents())
        assert "celery-beat" in guardian.correlator.active_incidents
    docker.error = None
    docker.states["sowknow-celery-beat"] = "running"
    assert len(_resolved(await incidents())) == 2  # celery-beat and the failing checks
    assert guardian.correlator.active_incidents == {}


async def test_http_incident_survives_a_useless_restart(guardian, docker, clock, monkeypatch, incidents):
    _http_only(monkeypatch, "rerank-server", HTTP_DOWN)
    for _ in range(12):
        assert not _resolved(await incidents())
        clock.advance(120)
    assert "sowknow-rerank-server" in docker.restarts
    _http(monkeypatch, UP)
    assert len(_resolved(await incidents())) == 1


async def test_dns_failure_keeps_an_http_incident_open(guardian, docker, clock, monkeypatch, incidents):
    _http_only(monkeypatch, "rerank-server", HTTP_DOWN)
    docker.restart_code = 500
    for _ in range(4):
        await incidents()
        clock.advance(120)
    assert "rerank-server" in guardian.correlator.active_incidents
    _http_only(monkeypatch, "rerank-server", {**HTTP_DOWN, "probe_error": True})
    assert not _resolved(await incidents())


async def test_successful_restart_resolves_in_the_same_patrol(guardian, docker, clock, incidents):
    docker.restart_code = 500
    docker.states["sowknow-celery-beat"] = "exited"
    await incidents()
    clock.advance(601)
    docker.restart_code = 204
    assert len(_resolved(await incidents())) == 1


async def test_dependent_that_is_unknown_is_not_reported_back_online(guardian, docker, clock, monkeypatch, incidents):
    docker.restart_code = 500
    docker.states.update({"sowknow-redis": "exited", "sowknow-celery-light": "exited"})
    await incidents()
    assert "redis" in guardian.correlator.active_incidents
    docker.states["sowknow-redis"] = "running"
    check = guardian.container_checker.check

    async def light_unknown(name):
        return {"status": "unknown", "error": "ReadTimeout"} if name == "sowknow-celery-light" else await check(name)
    guardian.container_checker.check = light_unknown
    assert not _resolved(await incidents())


async def test_critical_patrol_does_not_resolve_a_memory_incident(guardian, load, incidents):
    """Critical patrols do not read memory, so they cannot see it recover."""
    load["load"] = 25.0
    guardian.celery_checker.check = AsyncMock(return_value=[])
    guardian.disk_checker.check = AsyncMock(return_value={})
    guardian.network_checker.check = AsyncMock(return_value={})
    guardian.vps_load_checker.check = AsyncMock(return_value=[])
    guardian.memory_checker.check = AsyncMock(return_value=[
        {"container": "sowknow-redis", "mem_pct": 95.0, "needs_healing": True}])
    await incidents("standard")
    assert not _resolved(await incidents("critical"))
    guardian.memory_checker.check = AsyncMock(return_value=[])
    assert len(_resolved(await incidents("standard"))) == 1


# --- a clock that is set back -------------------------------------------------

async def test_clock_set_back_a_day_does_not_block_an_exited_container(guardian, docker, clock):
    await _via_core(guardian, "sowknow-redis")
    clock.advance(-86400)
    docker.states["sowknow-redis"] = "exited"
    await guardian.run_check_cycle("critical")
    assert docker.restarts == ["sowknow-redis"] * 2


async def test_small_clock_correction_does_not_skip_the_cooldown(guardian, docker, clock):
    await _via_core(guardian, "sowknow-redis")
    clock.advance(-2)
    await _via_probes(guardian, "sowknow-redis")
    assert docker.restarts == ["sowknow-redis"]
    clock.advance(603)
    await _via_probes(guardian, "sowknow-redis")
    assert docker.restarts == ["sowknow-redis"] * 2


async def test_clock_set_back_does_not_extend_suppression(guardian, docker, clock):
    tracker = guardian._get_tracker("sowknow-redis")
    for _ in range(core.RESTART_MAX_ATTEMPTS + 10):
        tracker.record_attempt(False)
    assert tracker.can_restart()[0] is False  # the longest real suppression holds
    clock.advance(-86400)
    assert tracker.can_restart()[0] is True


async def test_clock_set_back_does_not_block_http_restarts(guardian, docker, clock, monkeypatch):
    await _via_core(guardian, "sowknow-embed-server")
    _http_only(monkeypatch, "embed-server", HTTP_DOWN)
    await guardian.run_check_cycle("critical")
    clock.advance(-86400)
    for _ in range(4):
        await guardian.run_check_cycle("critical")
        clock.advance(120)
    assert docker.restarts == ["sowknow-embed-server"] * 2


# --- runbooks older than the image --------------------------------------------

OLD_CASCADE = """
name: embed_cascade
triggers: [{check_name: embed_server_cascade}]
steps:
  - {id: check, action: exec, container: sowknow-redis, command: LLEN, on_success: purge, on_failure: escalate}
  - {id: purge, action: exec, container: sowknow-redis, command: LTRIM pipeline.embed 1 0,
     on_success: restart, on_failure: escalate}
  - {id: restart, action: restart_container, container: sowknow-embed-server,
     on_success: resolved, on_failure: escalate}
  - {id: resolved, action: resolved, terminal: true}
  - {id: escalate, action: alert, message: failed, terminal: true}
"""


@pytest.mark.parametrize("current_load,expected", [
    (25.0, []), (1.0, ["purge", "sowknow-embed-server"])])
async def test_old_runbook_purges_only_inside_a_granted_restart(
        guardian, docker, load, monkeypatch, tmp_path, current_load, expected):
    from guardian_hc.runbooks import RunbookEngine
    (tmp_path / "embed_cascade.yml").write_text(OLD_CASCADE)
    guardian._runbook_engine = RunbookEngine(str(tmp_path), guardian)
    log = _exec_log(monkeypatch, docker)
    load["load"] = current_load
    await _cascade(guardian, "embed_server_cascade", "runbook")
    assert log == expected
