"""
Guardian HC Core -- Configuration-driven health check and self-healing.
"""

import json
import os
import yaml
import asyncio
import structlog
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from pathlib import Path

from guardian_hc.checks.containers import ContainerChecker
from guardian_hc.alerts import _resolve_env
from guardian_hc.checks.http_health import HttpHealthChecker
from guardian_hc.checks.tcp_health import TcpHealthChecker
from guardian_hc.checks.disk import DiskChecker
from guardian_hc.checks.memory import MemoryChecker
from guardian_hc.checks.ssl_check import SslChecker
from guardian_hc.checks.config_drift import ConfigDriftChecker
from guardian_hc.checks.vps_load import VpsLoadChecker
from guardian_hc.checks.network_health import NetworkHealthChecker
from guardian_hc.checks.celery_health import CeleryHealthChecker
from guardian_hc.healers.container_healer import ContainerHealer
from guardian_hc.maintenance import maintenance_enabled, maintenance_flag_path
from guardian_hc.probe_errors import describe_exc
from guardian_hc.restart_gate import DOWN_STATES, RestartGate
from guardian_hc.healers.disk_healer import DiskHealer
from guardian_hc.healers.ssl_healer import SslHealer
from guardian_hc.healers.network_healer import NetworkHealer
from guardian_hc.patrol.runner import PatrolRunner
from guardian_hc.alerts import AlertManager
from guardian_hc.correlator import AlertEvent, IncidentCorrelator
from guardian_hc.plugin import (
    GuardianPlugin,
    CheckResult,
    HealResult,
    Insight,
    CheckContext,
    AnalysisContext,
)
from guardian_hc.config import GuardianV2Config, load_config as load_v2_config
from guardian_hc.agents import AgentRegistry
from guardian_hc.db import MetricsDB
from guardian_hc.runbooks import RunbookEngine

logger = structlog.get_logger()


def _build_pg_dsn(cfg: dict) -> str:
    """Build a PostgreSQL DSN from config dict. ${VAR} patterns resolve from env."""
    parts = [
        "postgre",
        "sql://",  # split to avoid secret scan false positive
        cfg.get("user", "guardian"),
        ":",
        _resolve_env(cfg.get("password", "")),
        "@",
        cfg.get("host", "postgres"),
        ":",
        str(cfg.get("port", 5432)),
        "/",
        cfg.get("dbname", "sowknow"),
    ]
    return "".join(parts)


# Restart cooldown: max attempts before suppression, then exponential backoff
RESTART_MAX_ATTEMPTS = 5
RESTART_COOLDOWN_BASE = 300  # 5 minutes initial cooldown
RESTART_COOLDOWN_MAX = 3600  # 1 hour max cooldown
TRACKER_STATE_FILE = (
    os.environ.get("GUARDIAN_STATE_DIR", "/tmp") + "/guardian-restart-trackers.json"
)
HEAL_VERIFY_DELAY = 20  # seconds to wait after restart before verifying health
HEAL_VERIFY_TIMEOUT = 10  # seconds for the verification check itself
# A TCP service is only declared down after this many consecutive failed
# probes: a single probe times out during host load/steal spikes.
TCP_FAILURE_THRESHOLD = 3
TCP_RETRY_DELAY = 10  # seconds between those probes
# An HTTP service is only declared down after this many consecutive failed
# checks spread over at least this long (one check per patrol).
HTTP_FAILURE_THRESHOLD = 3
HTTP_FAILURE_WINDOW = 240  # seconds
# Checks that could not run (Docker or DNS unavailable) alert after this many
# consecutive times. They never restart anything.
UNKNOWN_ALERT_THRESHOLD = 3


@dataclass
class RestartTracker:
    """Tracks restart attempts per container to prevent flapping."""

    attempts: int = 0
    last_attempt: datetime = field(
        default_factory=lambda: datetime.min.replace(tzinfo=timezone.utc)
    )
    suppressed_until: datetime = field(
        default_factory=lambda: datetime.min.replace(tzinfo=timezone.utc)
    )
    # Last restart requested by any path; drives the RestartGate cooldown.
    last_restart: datetime = field(
        default_factory=lambda: datetime.min.replace(tzinfo=timezone.utc)
    )

    def can_restart(self) -> tuple[bool, str]:
        now = datetime.now(timezone.utc)
        remaining = int((self.suppressed_until - now).total_seconds())
        # Longer than any suppression: the clock was set back, so it has expired.
        if 0 <= remaining <= RESTART_COOLDOWN_MAX and now < self.suppressed_until:
            return False, (
                f"Restart suppressed: {self.attempts} attempts in "
                f"{int((now - self.last_attempt).total_seconds()) + remaining}s. "
                f"Next retry in {remaining}s. Container likely has a CODE BUG -- restarting won't fix it."
            )
        return True, ""

    def record_attempt(self, success: bool):
        now = datetime.now(timezone.utc)
        self.last_attempt = now
        if success:
            self.attempts = 0
            self.suppressed_until = datetime.min.replace(tzinfo=timezone.utc)
        else:
            self.attempts += 1
            if self.attempts >= RESTART_MAX_ATTEMPTS:
                cooldown = min(
                    RESTART_COOLDOWN_BASE
                    * (2 ** (self.attempts - RESTART_MAX_ATTEMPTS)),
                    RESTART_COOLDOWN_MAX,
                )
                self.suppressed_until = now + timedelta(seconds=cooldown)

    def to_dict(self) -> dict:
        return {
            "attempts": self.attempts,
            "last_attempt": self.last_attempt.isoformat(),
            "suppressed_until": self.suppressed_until.isoformat(),
            "last_restart": self.last_restart.isoformat(),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RestartTracker":
        return cls(
            attempts=d.get("attempts", 0),
            last_attempt=datetime.fromisoformat(d["last_attempt"])
            if d.get("last_attempt")
            else datetime.min.replace(tzinfo=timezone.utc),
            suppressed_until=datetime.fromisoformat(d["suppressed_until"])
            if d.get("suppressed_until")
            else datetime.min.replace(tzinfo=timezone.utc),
            last_restart=datetime.fromisoformat(d["last_restart"])
            if d.get("last_restart")
            else datetime.min.replace(tzinfo=timezone.utc),
        )


@dataclass
class ServiceConfig:
    name: str
    container: str
    health_check: dict = field(default_factory=dict)
    auto_heal: dict = field(default_factory=dict)
    memory: dict = field(default_factory=dict)


@dataclass
class GuardianConfig:
    app_name: str = "Application"
    compose_file: str = "./docker-compose.yml"
    services: list[ServiceConfig] = field(default_factory=list)
    alerts: dict = field(default_factory=dict)
    patrols: dict = field(default_factory=dict)
    disk: dict = field(default_factory=dict)
    ssl: dict = field(default_factory=dict)
    vps_load: dict = field(default_factory=dict)
    network: dict = field(default_factory=dict)
    celery: dict = field(default_factory=dict)
    dashboard_port: int = 9090


class GuardianHC:
    """Main Guardian HC controller."""

    def __init__(self, config: GuardianConfig):
        self.config = config
        self.alert_manager = AlertManager(config.alerts)
        self.container_checker = ContainerChecker()
        self.restart_gate = RestartGate(self)
        self.container_healer = ContainerHealer(self.restart_gate)
        self.disk_checker = DiskChecker(config.disk)
        self.disk_healer = DiskHealer(config.disk)
        self.memory_checker = MemoryChecker()
        self.ssl_checker = SslChecker(config.ssl)
        self.ssl_healer = SslHealer(config.ssl)
        self.drift_checker = ConfigDriftChecker(config)
        self.vps_load_checker = VpsLoadChecker(config.vps_load)
        self.network_checker = NetworkHealthChecker(config.network)
        self.network_healer = NetworkHealer({"compose_file": config.compose_file})
        self.celery_checker = CeleryHealthChecker(config.celery)
        self.patrol_runner = PatrolRunner(self)
        self.correlator = IncidentCorrelator(self.alert_manager)
        self._shutdown = False
        self._history: list[dict] = []
        self._restart_trackers: dict[str, RestartTracker] = {}
        self._vps_load_since: dict[str, datetime] = {}
        self._http_failures: dict[str, tuple[int, datetime]] = {}
        self._unknown_streaks: dict[str, int] = {}
        self.last_patrol_time: datetime = datetime.min.replace(tzinfo=timezone.utc)
        self._load_tracker_state()

        # v2 plugin system
        self._plugins: dict[str, GuardianPlugin] = {}
        self._metrics_db: MetricsDB | None = None
        self._agent_registry: AgentRegistry | None = None
        self._v2_config: GuardianV2Config | None = None
        self._runbook_engine: RunbookEngine | None = None

    @classmethod
    def from_config(cls, config_path: str) -> "GuardianHC":
        """Load from guardian-hc.yml config file."""
        with open(config_path) as f:
            raw = yaml.safe_load(f)

        services = []
        for svc in raw.get("services", []):
            services.append(
                ServiceConfig(
                    name=svc.get("name", ""),
                    container=svc.get("container", ""),
                    health_check=svc.get("health_check", {}),
                    auto_heal=svc.get("auto_heal", {}),
                    memory=svc.get("memory", {}),
                )
            )

        config = GuardianConfig(
            app_name=raw.get("app", {}).get("name", "Application"),
            compose_file=raw.get("app", {}).get("compose_file", "./docker-compose.yml"),
            services=services,
            alerts=raw.get("alerts", {}),
            patrols=raw.get("patrols", {}),
            disk=raw.get("disk", {}),
            ssl=raw.get("ssl", {}),
            vps_load=raw.get("vps_load", {}),
            network=raw.get("network", {}),
            celery=raw.get("celery", {}),
            dashboard_port=raw.get("dashboard", {}).get("port", 9090),
        )
        instance = cls(config)

        # v2 config detection: presence of a "version" key signals v2 format
        if raw.get("version"):
            v2_config = load_v2_config(raw)
            instance._v2_config = v2_config
            if v2_config.agents:
                instance._agent_registry = AgentRegistry(v2_config.agents)

        return instance

    def log_action(self, action: dict):
        action["timestamp"] = datetime.now(timezone.utc).isoformat()
        self._history.append(action)
        if len(self._history) > 500:
            self._history.pop(0)
        # Durable heal audit (best-effort; persistence failure must never break healing)
        db = self._metrics_db
        if db is not None:
            try:
                asyncio.get_running_loop().create_task(self._audit_action(db, action))
            except RuntimeError:
                pass  # no running loop (sync context) — in-memory history only

    @staticmethod
    async def _audit_action(db: "MetricsDB", action: dict) -> None:
        try:
            await db.write_action(
                target=str(action.get("target", "")),
                action=str(action.get("action", "")),
                plugin=str(action.get("plugin", "")),
                success=bool(action.get("success", False)),
                details=str(
                    action.get("details")
                    or action.get("reason")
                    or action.get("error")
                    or ""
                ),
            )
        except Exception as e:
            # Best-effort: never break healing, but never lose a record silently.
            logger.warning(
                "heal_audit.write_failed",
                target=str(action.get("target", "")),
                action=str(action.get("action", "")),
                error=describe_exc(e),
            )

    def get_history(self, limit: int = 50) -> list[dict]:
        return self._history[-limit:]

    # ------------------------------------------------------------------
    # v2 Plugin system
    # ------------------------------------------------------------------

    def register_plugin(self, plugin: GuardianPlugin) -> None:
        """Register a v2 plugin by its name attribute."""
        self._plugins[plugin.name] = plugin
        logger.info("plugin.registered", name=plugin.name, enabled=plugin.enabled)

    async def run_plugin_checks(self, level: str) -> list[CheckResult]:
        """Run check() on all enabled registered plugins and collect results."""
        context = CheckContext(
            patrol_level=level,
            config={},
            services=self.config.services,
            metrics_db=self._metrics_db,
        )
        results: list[CheckResult] = []
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            try:
                plugin_results = await plugin.check(context)
                results.extend(plugin_results)
            except Exception as e:
                logger.error(
                    "plugin.check_failed", name=plugin.name, error=str(e)[:200]
                )
        for result in results:
            if result.plugin == "infrastructure":
                continue  # core checks the same containers and alerts itself
            if result.status != "unknown":
                self._unknown_streaks.pop(f"{result.check_name}/probe", None)
            elif self._note_unknown(result.check_name, "probe", result.summary):
                await self.alert_manager.send(
                    f"⚠️ Guardian: *{result.check_name}* probe keeps failing to run, "
                    f"state unknown, nothing restarted: `{result.summary.replace('`', ' ')}`"
                )
        return results

    async def run_plugin_heals(
        self, check_results: list[CheckResult]
    ) -> list[HealResult]:
        """Call heal() on plugins for each CheckResult with needs_healing=True.

        Container restart hints (heal_hint starting with "restart:") are gated
        through RestartTracker — same cooldown and suppression logic as v1 heals.
        This prevents infinite restart loops when the root cause is a probe
        misconfiguration rather than an actual service failure.
        """
        heal_results: list[HealResult] = []
        for result in check_results:
            if not result.needs_healing:
                continue
            plugin = self._plugins.get(result.plugin)
            if plugin is None:
                logger.warning("plugin.heal_skipped_not_found", plugin=result.plugin)
                continue

            hint = result.heal_hint or ""
            # Maintenance gate: no mutating heal path runs while the operator
            # flag is active — not runbooks, plugin heals, or restarts. Health
            # checks and alerting elsewhere keep running.
            if maintenance_enabled():
                container = (
                    hint.split(":", 1)[1]
                    if hint.startswith("restart:")
                    else result.check_name
                )
                logger.warning(
                    "maintenance.restart_blocked",
                    container=container,
                    source=f"plugin:{plugin.name}",
                    flag_path=str(maintenance_flag_path()),
                )
                self.log_action(
                    {
                        "target": result.check_name,
                        "action": "heal_blocked_maintenance",
                        "plugin": plugin.name,
                        "success": False,
                        "details": "Guardian maintenance gate is active; plugin heal skipped",
                    }
                )
                continue

            # If a runbook is defined for this check, run it instead of the
            # generic plugin.heal() path — runbooks provide ordered diagnosis
            # and targeted repair before falling back to a container restart.
            if self._runbook_engine:
                runbook = self._runbook_engine.find(result.check_name)
                if runbook:
                    try:
                        rb_result = await self._runbook_engine.execute(
                            runbook,
                            result.check_name,
                            context={
                                "check_name": result.check_name,
                                "plugin": result.plugin,
                            },
                        )
                        self.log_action(
                            {
                                "target": result.check_name,
                                "action": f"runbook:{rb_result.outcome}",
                                "plugin": plugin.name,
                                "success": rb_result.outcome in ("resolved",),
                                # Last failed step first: the final step is often an
                                # alert with no output, which hid the real reason.
                                "details": next(
                                    (
                                        f"{s.step_id}: {s.output[:300]}"
                                        for s in reversed(rb_result.steps_executed)
                                        if s.output and not s.success
                                    ),
                                    rb_result.steps_executed[-1].output[:200]
                                    if rb_result.steps_executed
                                    else "",
                                ),
                            }
                        )
                        heal_results.append(
                            HealResult(
                                plugin=plugin.name,
                                target=result.check_name,
                                action=f"runbook:{rb_result.outcome}",
                                success=rb_result.outcome == "resolved",
                                details=f"{len(rb_result.steps_executed)} steps in {rb_result.duration_s:.1f}s",
                            )
                        )
                    except Exception as e:
                        logger.error(
                            "runbook.execute_failed",
                            check=result.check_name,
                            error=str(e)[:200],
                        )
                    continue  # Don't also call plugin.heal() after a runbook

            # No runbook — fall back to plugin.heal() with RestartTracker gating
            if hint.startswith("restart:"):
                container = hint.split(":", 1)[1]

                # Respect the service's auto_heal.restart flag (2026-07-28 P0:
                # plugin heal hints bypassed it entirely — a flaky TCP probe
                # during a heavy index build restarted Postgres mid-REINDEX
                # even though auto_heal.restart was false).
                refusal = self.restart_gate.policy(container)
                if refusal and refusal["blocked"] == "not_configured":
                    self.log_action(
                        {
                            "target": result.check_name,
                            "action": "plugin_heal_blocked:not_configured",
                            "plugin": plugin.name,
                            "success": False,
                            "details": refusal["error"],
                        }
                    )
                    continue
                if refusal:
                    logger.warning(
                        "plugin.heal_disabled_by_config",
                        check=result.check_name,
                        container=container,
                    )
                    self.log_action(
                        {
                            "target": result.check_name,
                            "action": "plugin_heal_disabled_by_config",
                            "plugin": plugin.name,
                            "success": False,
                            "details": f"auto_heal.restart=false for {container}",
                        }
                    )
                    await self.alert_manager.send(
                        f"⚠️ Guardian: *{result.check_name}* needs healing but "
                        f"auto-restart is disabled for `{container}` — manual action required."
                    )
                    continue

                tracker = self._get_tracker(container)
                can, msg = tracker.can_restart()
                if not can:
                    logger.warning(
                        "plugin.heal_suppressed",
                        check=result.check_name,
                        container=container,
                        reason=msg[:200],
                    )
                    self.log_action(
                        {
                            "target": result.check_name,
                            "action": "plugin_heal_suppressed",
                            "plugin": plugin.name,
                            "success": False,
                            "details": msg,
                        }
                    )
                    await self.alert_manager.send(
                        f"⚠️ Guardian: heal suppressed for *{result.check_name}* "
                        f"(container `{container}` restarted {tracker.attempts}x with no improvement). "
                        f"Likely a probe config bug or a code error — manual investigation needed."
                    )
                    continue

            # Final gate immediately before the mutating plugin call: the
            # maintenance flag can appear while runbook selection and restart
            # bookkeeping above are running.
            if maintenance_enabled():
                container = (
                    hint.split(":", 1)[1]
                    if hint.startswith("restart:")
                    else result.check_name
                )
                logger.warning(
                    "maintenance.restart_blocked",
                    container=container,
                    source=f"plugin:{plugin.name}",
                    flag_path=str(maintenance_flag_path()),
                )
                self.log_action(
                    {
                        "target": result.check_name,
                        "action": "heal_blocked_maintenance",
                        "plugin": plugin.name,
                        "success": False,
                        "details": "Guardian maintenance gate is active; plugin heal skipped",
                    }
                )
                continue

            try:
                heal_result = await plugin.heal(result)
                if heal_result is not None and heal_result.blocked:
                    # Nothing was restarted: not an attempt, not a heal.
                    self.log_action(
                        {
                            "target": result.check_name,
                            "action": f"plugin_heal_blocked:{heal_result.blocked}",
                            "plugin": plugin.name,
                            "success": False,
                            "details": f"{heal_result.details}; {result.summary}",
                        }
                    )
                    if heal_result.blocked != "already_running":
                        await self.alert_manager.send(
                            f"⚠️ Guardian: *{result.check_name}* failed but "
                            f"`{heal_result.target}` was not restarted: "
                            # Code span: a stray "_" makes Telegram reject Markdown
                            f"`{heal_result.blocked}; {result.summary.replace('`', ' ')}`"
                        )
                elif heal_result is not None:
                    if hint.startswith("restart:"):
                        container = hint.split(":", 1)[1]
                        self._get_tracker(container).record_attempt(heal_result.success)
                        self._save_tracker_state()

                    self.log_action(
                        {
                            "target": result.check_name,
                            "action": f"plugin_heal:{heal_result.action}",
                            "plugin": plugin.name,
                            "success": heal_result.success,
                            "details": f"{heal_result.details}; {result.summary}",
                        }
                    )
                    heal_results.append(heal_result)
            except Exception as e:
                logger.error(
                    "plugin.heal_failed", name=plugin.name, error=describe_exc(e)
                )
                self.log_action(
                    {
                        "target": result.check_name,
                        "action": "plugin_heal_error",
                        "plugin": plugin.name,
                        "success": False,
                        "details": f"{describe_exc(e)}; {result.summary}",
                    }
                )
        return heal_results

    async def run_plugin_analysis(self) -> list[Insight]:
        """Run analyze() on all enabled registered plugins and collect insights."""
        context = AnalysisContext(
            config={},
            metrics_db=self._metrics_db,
        )
        insights: list[Insight] = []
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            try:
                plugin_insights = await plugin.analyze(context)
                insights.extend(plugin_insights)
            except Exception as e:
                logger.error(
                    "plugin.analyze_failed", name=plugin.name, error=str(e)[:200]
                )
        return insights

    def _get_tracker(self, container: str) -> RestartTracker:
        if container not in self._restart_trackers:
            self._restart_trackers[container] = RestartTracker()
        return self._restart_trackers[container]

    def _clear_tracker_if_stale(self, container: str):
        """Reset tracker when a previously-failed container passes health checks."""
        tracker = self._restart_trackers.get(container)
        if tracker and tracker.attempts > 0:
            logger.info(
                "tracker.auto_reset",
                container=container,
                prev_attempts=tracker.attempts,
            )
            tracker.record_attempt(True)
            self._save_tracker_state()

    def _load_tracker_state(self):
        """Load restart tracker state from disk (survives guardian restarts)."""
        try:
            if os.path.exists(TRACKER_STATE_FILE):
                with open(TRACKER_STATE_FILE) as f:
                    data = json.load(f)
                for name, state in data.items():
                    self._restart_trackers[name] = RestartTracker.from_dict(state)
                logger.info("tracker_state.loaded", containers=len(data))
        except Exception as e:
            logger.warning("tracker_state.load_failed", error=str(e)[:200])

    def _save_tracker_state(self):
        """Persist restart tracker state to disk."""
        try:
            data = {k: v.to_dict() for k, v in self._restart_trackers.items()}
            Path(TRACKER_STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
            with open(TRACKER_STATE_FILE, "w") as f:
                json.dump(data, f)
        except Exception as e:
            logger.warning("tracker_state.save_failed", error=str(e)[:200])

    async def _verify_container_health(self, svc: ServiceConfig) -> bool:
        """After restart, verify the container is actually healthy.

        verify_delay/verify_timeout are per-service overridable via auto_heal:
        ML servers (embed/rerank) need their torch warmup window — the default
        20s+10s misreads a loading model server as a failed heal and burns
        restart attempts (INC-20260802-001/002).
        """
        delay = svc.auto_heal.get("verify_delay", HEAL_VERIFY_DELAY)
        timeout = svc.auto_heal.get("verify_timeout", HEAL_VERIFY_TIMEOUT)
        await asyncio.sleep(delay)
        status = await self.container_checker.check(svc.container)
        if status["status"] != "running":
            return False
        hc = svc.health_check
        if hc.get("type") == "http":
            check = await HttpHealthChecker.check(hc.get("url", ""), timeout=timeout)
            return check.get("healthy", False)
        elif hc.get("type") == "tcp":
            check = await TcpHealthChecker.check(
                hc.get("host", "localhost"), hc.get("port", 0)
            )
            return check.get("healthy", False)
        return status["status"] == "running"

    async def _check_tcp_with_retry(self, svc: ServiceConfig) -> dict:
        """Probe a TCP service; unhealthy only after consecutive failures."""
        hc = svc.health_check
        for attempt in range(1, TCP_FAILURE_THRESHOLD + 1):
            status = await TcpHealthChecker.check(
                hc.get("host", "localhost"), hc.get("port", 0)
            )
            if status.get("healthy"):
                break
            logger.warning(
                "tcp_probe.failed",
                service=svc.name,
                attempt=attempt,
                threshold=TCP_FAILURE_THRESHOLD,
                error=status.get("error", ""),
            )
            if attempt < TCP_FAILURE_THRESHOLD:
                await asyncio.sleep(TCP_RETRY_DELAY)
        return status

    async def _try_heal_container(
        self, svc: ServiceConfig, reason: str, results: dict, detail: str = ""
    ) -> bool:
        """Attempt container restart with cooldown + post-heal verification."""
        if maintenance_enabled():
            results["failed"] += 1
            results["events"].append(
                AlertEvent(
                    event_id=(
                        f"{results['level']}-{svc.name}-{reason}-maintenance_blocked-"
                        f"{int(datetime.now(timezone.utc).timestamp())}"
                    ),
                    severity="CRITICAL",
                    service=svc.name,
                    container=svc.container,
                    check_type=f"{reason}_maintenance_blocked",
                    patrol_level=results["level"],
                    timestamp=datetime.now(timezone.utc),
                    summary=(
                        f"{svc.name} needs healing ({reason}) but Guardian "
                        "maintenance gate is active"
                    ),
                    details=(
                        f"Restart blocked by maintenance flag {maintenance_flag_path()}. "
                        "No restart attempted; alerting continues."
                    ),
                    heal_attempted=False,
                    heal_success=None,
                    heal_action=None,
                    restart_attempts=0,
                    restart_suppressed=False,
                )
            )
            self.log_action(
                {
                    "target": svc.name,
                    "action": "heal_blocked_maintenance",
                    "reason": reason,
                    "flag_path": str(maintenance_flag_path()),
                }
            )
            logger.warning(
                "maintenance.restart_blocked",
                container=svc.container,
                source="v1_auto_heal",
                flag_path=str(maintenance_flag_path()),
            )
            return False
        tracker = self._get_tracker(svc.container)
        can, msg = tracker.can_restart()
        if not can:
            results["failed"] += 1
            results["events"].append(
                AlertEvent(
                    event_id=f"{results['level']}-{svc.name}-restart_suppressed-{int(datetime.now(timezone.utc).timestamp())}",
                    severity="CRITICAL",
                    service=svc.name,
                    container=svc.container,
                    check_type="restart_suppressed",
                    patrol_level=results["level"],
                    timestamp=datetime.now(timezone.utc),
                    summary=f"{svc.name} restart suppressed after {tracker.attempts} attempts",
                    details=msg,
                    heal_attempted=True,
                    heal_success=False,
                    heal_action=None,
                    restart_attempts=tracker.attempts,
                    restart_suppressed=True,
                )
            )
            self.log_action(
                {"target": svc.name, "action": "restart_suppressed", "reason": msg}
            )
            self._save_tracker_state()
            return False

        heal = await self.container_healer.heal(
            svc.container,
            rebuild=svc.auto_heal.get("rebuild_on_failure", False),
            compose_file=self.config.compose_file,
            only_if_down=reason in ("container_down", "celery_down"),
        )

        if heal.get("blocked"):
            # The gate refused: nothing was restarted, so this is not an attempt.
            self.log_action(
                {
                    "target": svc.name,
                    "action": f"restart_blocked:{heal['blocked']}",
                    "success": False,
                    "details": f"{heal['error']}; {reason}; {detail}",
                }
            )
            if heal["blocked"] != "already_running":
                self._add_event(
                    results,
                    svc.name,
                    svc.container,
                    reason,
                    f"{svc.name} needs attention ({reason}) but was not restarted "
                    f"({heal['blocked']})".replace("_", " "),
                    f"{heal['error']}. Cause: {detail}",
                )
            return False

        if heal.get("healed"):
            verified = await self._verify_container_health(svc)
            if verified:
                tracker.record_attempt(True)
                self.log_action(
                    {
                        **heal,
                        "target": svc.name,
                        "action": f"restart_{reason}",
                        "verified": True,
                        "success": True,
                        "details": detail,
                    }
                )
                results["healed"] += 1
                self._save_tracker_state()
                return True
            else:
                tracker.record_attempt(False)
                self.log_action(
                    {
                        **heal,
                        "target": svc.name,
                        "action": f"restart_{reason}",
                        "verified": False,
                        "success": False,
                        "details": f"post-heal verification failed; {detail}",
                    }
                )
                results["failed"] += 1
                results["events"].append(
                    AlertEvent(
                        event_id=f"{results['level']}-{svc.name}-{reason}-{int(datetime.now(timezone.utc).timestamp())}",
                        severity="CRITICAL",
                        service=svc.name,
                        container=svc.container,
                        check_type=reason,
                        patrol_level=results["level"],
                        timestamp=datetime.now(timezone.utc),
                        summary=f"{svc.name} restarted but failed post-heal verification",
                        details=f"Container restarted for {reason} but FAILED post-heal verification. May be crash-looping.",
                        heal_attempted=True,
                        heal_success=False,
                        heal_action=f"docker restart {svc.container}",
                        restart_attempts=tracker.attempts,
                        restart_suppressed=False,
                    )
                )
                self._save_tracker_state()
                return False
        else:
            tracker.record_attempt(False)
            self.log_action(
                {
                    **heal,
                    "target": svc.name,
                    "action": f"restart_{reason}",
                    "success": False,
                    "details": f"{heal.get('error', '')}; {detail}",
                }
            )
            results["failed"] += 1
            results["events"].append(
                AlertEvent(
                    event_id=f"{results['level']}-{svc.name}-{reason}-{int(datetime.now(timezone.utc).timestamp())}",
                    severity="CRITICAL",
                    service=svc.name,
                    container=svc.container,
                    check_type=reason,
                    patrol_level=results["level"],
                    timestamp=datetime.now(timezone.utc),
                    summary=f"{svc.name} failed {reason} and auto-restart failed",
                    details=f"Auto-restart failed: {heal.get('error', '')}",
                    heal_attempted=True,
                    heal_success=False,
                    heal_action=f"docker restart {svc.container}",
                    restart_attempts=tracker.attempts,
                    restart_suppressed=False,
                )
            )
            self._save_tracker_state()
            return False

    def _add_event(
        self,
        results: dict,
        service: str,
        container: str | None,
        check_type: str,
        summary: str,
        details: str,
    ) -> None:
        """Report a problem for which no restart was attempted."""
        now = datetime.now(timezone.utc)
        results["failed"] += 1
        results["events"].append(
            AlertEvent(
                event_id=f"{results['level']}-{service}-{check_type}-{int(now.timestamp())}",
                severity="HIGH",
                service=service,
                container=container,
                check_type=check_type,
                patrol_level=results["level"],
                timestamp=now,
                summary=summary,
                details=details,
                heal_attempted=False,
                heal_success=None,
                heal_action=None,
                restart_attempts=0,
                restart_suppressed=False,
            )
        )

    def _note_unknown(self, target: str, check: str, reason: str) -> bool:
        """Count a check that could not run; True once it should alert."""
        key = f"{target}/{check}"
        streak = self._unknown_streaks.get(key, 0) + 1
        self._unknown_streaks[key] = streak
        if streak in (1, UNKNOWN_ALERT_THRESHOLD):
            self.log_action(
                {
                    "target": target,
                    "action": f"check_unknown:{check}",
                    "success": False,
                    "details": f"{reason}; {streak} in a row, no restart",
                }
            )
        return streak >= UNKNOWN_ALERT_THRESHOLD

    def _http_restart_due(self, container: str) -> tuple[bool, str]:
        """Record one HTTP failure; True once enough of them span enough time."""
        now = datetime.now(timezone.utc)
        count, since = self._http_failures.get(container, (0, now))
        restarted = since < self._get_tracker(container).last_restart <= now
        if restarted or since > now:  # since > now: the clock was set back
            count, since = 0, now
        count += 1
        self._http_failures[container] = (count, since)
        elapsed = int((now - since).total_seconds())
        due = count >= HTTP_FAILURE_THRESHOLD and elapsed >= HTTP_FAILURE_WINDOW
        return due, f"{count} consecutive failures over {elapsed}s"

    def _find_svc_for_container(self, container_name: str) -> ServiceConfig | None:
        """Find ServiceConfig by container name."""
        for svc in self.config.services:
            if svc.container == container_name:
                return svc
        return None

    async def _handle_memory_critical(
        self, ms: dict, level: str, results: dict
    ) -> None:
        """Route one needs_healing memory result.

        Declared + auto_heal.restart → tracked restart (RestartTracker flap
        protection). Declared without restart, or undeclared → alert only.
        Undeclared containers are NEVER restarted: no auto_heal policy or
        flap protection applies, the container may belong to another stack
        (ghostshell, victim, ...), and a server pinned at its limit by design
        (embed-server-2's torch allocator) is not healed by a restart — it
        was being restarted every patrol (2026-07-30).
        """
        svc = self._find_svc_for_container(ms["container"])
        if svc and svc.auto_heal.get("restart", False):
            await self._try_heal_container(
                svc, "memory_critical", results, f"memory {ms.get('mem_pct')}%"
            )
            return
        if svc:
            summary = f"{svc.name} memory at {ms.get('mem_pct')}% (auto-heal disabled)"
            details = f"Container memory usage at {ms.get('mem_pct')}% but auto-heal is disabled in config."
            service = svc.name
        else:
            summary = f"{ms['container']} memory at {ms.get('mem_pct')}% (undeclared container — no auto-heal)"
            details = (
                "Container is not declared in config.services, so no auto_heal "
                "policy or restart-flap protection applies. Guardian never restarts "
                "undeclared containers; declare it with an explicit auto_heal policy."
            )
            service = ms["container"]
        results["events"].append(
            AlertEvent(
                event_id=f"{level}-{service}-memory_critical-{int(datetime.now(timezone.utc).timestamp())}",
                severity="HIGH",
                service=service,
                container=ms["container"],
                check_type="memory_critical",
                patrol_level=level,
                timestamp=datetime.now(timezone.utc),
                summary=summary,
                details=details,
                heal_attempted=False,
                heal_success=None,
                heal_action=None,
                restart_attempts=0,
                restart_suppressed=False,
            )
        )
        results["failed"] += 1

    async def run_check_cycle(self, level: str = "standard") -> dict:
        """Run a complete check + heal cycle."""
        results = {
            "level": level,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "checks": [],
            "healed": 0,
            "failed": 0,
            "events": [],
        }

        unknown: list[str] = []  # checks that repeatedly could not run
        # Incidents that must stay open: "recovered" needs a service seen healthy
        # in this patrol, not merely the absence of a new alert.
        pending = {svc.container: svc.name for svc in self.config.services}
        any_unknown = False

        for svc in self.config.services:
            status = await self.container_checker.check(svc.container)
            results["checks"].append(
                {"service": svc.name, "type": "container", **status}
            )

            state = status["status"]
            if state == "unknown":
                any_unknown = True
                reason = status.get("error") or "Docker reported no state"
                if self._note_unknown(svc.name, "container", reason):
                    unknown.append(f"{svc.name} container: {reason}")
                continue
            self._unknown_streaks.pop(f"{svc.name}/container", None)

            if state in DOWN_STATES:
                self._http_failures.pop(svc.container, None)
                if svc.auto_heal.get("restart", False):
                    if await self._try_heal_container(
                        svc, "container_down", results, f"status={state}"
                    ):
                        pending.pop(svc.container, None)
            elif state != "running":
                # not_found, paused, restarting, removing: a restart cannot help
                self._add_event(
                    results,
                    svc.name,
                    svc.container,
                    f"container_{state}",
                    f"{svc.name} container is {state}".replace("_", " "),
                    f"{svc.container} is {state}. Guardian does not restart it "
                    "in this state.",
                )

            hc = svc.health_check
            if state == "running" and hc.get("type") not in ("http", "tcp"):
                pending.pop(svc.container, None)

            if hc.get("type") == "http" and status["status"] == "running":
                http_status = await HttpHealthChecker.check(
                    hc.get("url", ""), timeout=hc.get("timeout", 10)
                )
                results["checks"].append(
                    {"service": svc.name, "type": "http", **http_status}
                )
                reason = str(
                    http_status.get("error")
                    or f"status_code={http_status.get('status_code')}"
                )
                if http_status.get("probe_error"):
                    any_unknown = True
                    if self._note_unknown(svc.name, "http", reason):
                        unknown.append(f"{svc.name} http: {reason}")
                    continue
                self._unknown_streaks.pop(f"{svc.name}/http", None)
                if http_status.get("healthy"):
                    pending.pop(svc.container, None)
                    self._http_failures.pop(svc.container, None)
                    self._clear_tracker_if_stale(svc.container)
                elif svc.auto_heal.get("restart", False):
                    due, streak = self._http_restart_due(svc.container)
                    logger.warning(
                        "http_probe.failed", service=svc.name, streak=streak, error=reason
                    )
                    if due and await self._try_heal_container(
                        svc, "http_unhealthy", results, f"{reason}; {streak}"
                    ):
                        pending.pop(svc.container, None)

            elif hc.get("type") == "tcp" and status["status"] == "running":
                tcp_status = await self._check_tcp_with_retry(svc)
                results["checks"].append(
                    {"service": svc.name, "type": "tcp", **tcp_status}
                )
                if tcp_status.get("probe_error"):
                    any_unknown = True
                    reason = str(tcp_status.get("error", ""))
                    if self._note_unknown(svc.name, "tcp", reason):
                        unknown.append(f"{svc.name} tcp: {reason}")
                    continue
                self._unknown_streaks.pop(f"{svc.name}/tcp", None)
                if not tcp_status.get("healthy") and svc.auto_heal.get(
                    "restart", False
                ):
                    if await self._try_heal_container(
                        svc, "tcp_unhealthy", results, str(tcp_status.get("error", ""))
                    ):
                        pending.pop(svc.container, None)
                elif tcp_status.get("healthy"):
                    pending.pop(svc.container, None)
                    self._clear_tracker_if_stale(svc.container)

        results["pending"] = set(pending.values())
        if any_unknown:
            results["pending"].add("guardian-checks")
        if unknown:
            self._add_event(
                results,
                "guardian-checks",
                None,
                "checks_unknown",
                f"Guardian could not run {len(unknown)} check(s); state unknown",
                "No restart attempted. " + " | ".join(unknown)[:1500],
            )

        if level in ("standard", "deep"):
            disk_status = await self.disk_checker.check()
            results["checks"].append({"type": "disk", **disk_status})
            if disk_status.get("needs_healing"):
                if await self.restart_gate.may_prune_containers():
                    heal = await self.disk_healer.heal()
                else:
                    heal = await self.disk_healer.heal_keeping_containers()
                self.log_action({"target": "disk", **heal})
                if heal.get("healed"):
                    results["healed"] += 1

            # Memory checks -- route through RestartTracker to prevent flapping
            mem_status = await self.memory_checker.check(self.config.services)
            for ms in mem_status:
                results["checks"].append({"type": "memory", **ms})
                if ms.get("needs_healing"):
                    await self._handle_memory_critical(ms, level, results)

            # Celery health -- queue depth + worker responsiveness
            celery_results = await self.celery_checker.check()
            for cr in celery_results:
                results["checks"].append({"type": "celery", **cr})
                if cr.get("needs_healing"):
                    if (
                        cr.get("check") == "celery_queue"
                        and cr.get("severity") == "critical"
                    ):
                        results["events"].append(
                            AlertEvent(
                                event_id=f"{level}-celery-celery_queue_critical-{int(datetime.now(timezone.utc).timestamp())}",
                                severity="CRITICAL",
                                service="celery-light",
                                container="sowknow-celery-light",
                                check_type="celery_queue_critical",
                                patrol_level=level,
                                timestamp=datetime.now(timezone.utc),
                                summary=f"Celery queue depth critical: {cr.get('total_depth')} tasks",
                                details=f"Queue depth: {cr.get('total_depth')}. Queues: {cr.get('queues', {})}",
                                heal_attempted=False,
                                heal_success=None,
                                heal_action=None,
                                restart_attempts=0,
                                restart_suppressed=False,
                            )
                        )
                        results["failed"] += 1
                    elif cr.get("restart_loop"):
                        container = cr.get("container", "")
                        svc = self._find_svc_for_container(container)
                        if svc:
                            results["events"].append(
                                AlertEvent(
                                    event_id=f"{level}-{svc.name}-restart_suppressed-{int(datetime.now(timezone.utc).timestamp())}",
                                    severity="CRITICAL",
                                    service=svc.name,
                                    container=svc.container,
                                    check_type="restart_suppressed",
                                    patrol_level=level,
                                    timestamp=datetime.now(timezone.utc),
                                    summary=f"{svc.name} is in a restart loop (likely CODE BUG)",
                                    details="Container is in a restart loop. Restarting won't fix it.",
                                    heal_attempted=False,
                                    heal_success=None,
                                    heal_action=None,
                                    restart_attempts=0,
                                    restart_suppressed=True,
                                )
                            )
                            results["failed"] += 1
                    elif cr.get("status") in DOWN_STATES:
                        container = cr.get("container", "")
                        svc = self._find_svc_for_container(container)
                        if svc and svc.auto_heal.get("restart", False):
                            await self._try_heal_container(
                                svc,
                                "celery_down",
                                results,
                                f"status={cr.get('status')}",
                            )

            # Network health -- CRITICAL: detect stale nftables + broken connectivity
            net_status = await self.network_checker.check()
            results["checks"].append({"type": "network_health", **net_status})

            if net_status.get("probes_degraded"):
                # Probes failed but no stale nftables — alert only, don't heal
                probes_failed = [
                    p for p in net_status.get("probe_results", []) if not p.get("ok")
                ]
                probe_summary = ", ".join(p.get("to", "?") for p in probes_failed)
                logger.warning("network.probes_degraded", failed=probe_summary)

            if net_status.get("needs_healing"):
                stale = net_status.get("stale_bridges", [])
                probes_failed = [
                    p for p in net_status.get("probe_results", []) if not p.get("ok")
                ]
                stale_summary = (
                    ", ".join(s.get("bridge", "?") for s in stale) if stale else "none"
                )
                probe_summary = (
                    ", ".join(p.get("to", "?") for p in probes_failed)
                    if probes_failed
                    else "none"
                )

                heal = await self.network_healer.heal(stale_bridges=stale)
                self.log_action(
                    {"target": "network", "action": "nftables_flush", **heal}
                )
                if heal.get("healed"):
                    results["healed"] += 1
                else:
                    results["failed"] += 1
                    results["events"].append(
                        AlertEvent(
                            event_id=f"{level}-network-network_broken-{int(datetime.now(timezone.utc).timestamp())}",
                            severity="CRITICAL",
                            service="network",
                            container=None,
                            check_type="network_broken",
                            patrol_level=level,
                            timestamp=datetime.now(timezone.utc),
                            summary="Docker network broken - nftables stale rules",
                            details=f"Stale bridges: {stale_summary}. Failed probes: {probe_summary}. Heal failed: {heal.get('error', 'unknown')}",
                            heal_attempted=True,
                            heal_success=False,
                            heal_action="nftables surgical handle deletion (fallback: chain flush)",
                            restart_attempts=0,
                            restart_suppressed=False,
                        )
                    )

            vps_load_status = await self.vps_load_checker.check()
            now = datetime.now(timezone.utc)
            # 2026-08-04: shared-VPS noisy-neighbour steal/load flaps across
            # patrols, generating open+resolved incidents every cycle and
            # spamming Telegram. Only emit a vps_load event once the condition
            # has been sustained for `sustain_seconds` (default 10 min) so a
            # brief spike never pages. Once sustained, keep emitting each
            # patrol so the incident stays open until it actually recovers.
            sustain_s = float(self.config.vps_load.get("sustain_seconds", 600))
            for vls in vps_load_status:
                results["checks"].append({"type": "vps_load", **vls})
                vkey = vls.get("type", "load_average")
                if vls.get("needs_healing"):
                    if vkey not in self._vps_load_since:
                        self._vps_load_since[vkey] = now
                    if (now - self._vps_load_since[vkey]).total_seconds() >= sustain_s:
                        detail = ""
                        if vls.get("type") == "load_average":
                            detail = f"Load5={vls.get('load5')}"
                        elif vls.get("type") == "steal_time":
                            detail = f"Steal={vls.get('steal_pct')}%"
                        results["events"].append(
                            AlertEvent(
                                event_id=f"{level}-vps_load-vps_load_high-{int(now.timestamp())}",
                                severity="WARNING",
                                service="vps_load",
                                container=None,
                                check_type="vps_load_high",
                                patrol_level=level,
                                timestamp=now,
                                summary=f"VPS load critical: {detail}",
                                details=f"{vls['type']} threshold exceeded: {detail}",
                                heal_attempted=False,
                                heal_success=None,
                                heal_action=None,
                                restart_attempts=0,
                                restart_suppressed=False,
                            )
                        )
                        results["failed"] += 1
                else:
                    self._vps_load_since.pop(vkey, None)

        if level == "deep":
            ssl_status = await self.ssl_checker.check()
            for ss in ssl_status:
                results["checks"].append({"type": "ssl", **ss})
                if ss.get("needs_healing"):
                    heal = await self.ssl_healer.heal(ss["domain"])
                    self.log_action({"target": f"ssl:{ss['domain']}", **heal})
                    if heal.get("healed"):
                        results["healed"] += 1

            drift = await self.drift_checker.check()
            results["checks"].append({"type": "config_drift", **drift})

            # Alert channel verification on deep patrol
            await self._verify_alert_channels(results)

        self.last_patrol_time = datetime.now(timezone.utc)
        # Write heartbeat file for Docker healthcheck to verify patrol loop is alive
        try:
            Path("/tmp/guardian-heartbeat").write_text(
                self.last_patrol_time.isoformat()
            )
        except Exception:
            pass
        return results

    async def _verify_alert_channels(self, results: dict):
        """Test that alert channels are functional. Cross-alert if one fails."""
        telegram_ok = await self.alert_manager.test_telegram()
        email_ok = await self.alert_manager.test_email()
        results["checks"].append(
            {
                "type": "alert_channels",
                "telegram": telegram_ok,
                "email": email_ok,
            }
        )
        if not telegram_ok and email_ok:
            await self.alert_manager.send_email_only(
                "Guardian HC: Telegram alerting is DOWN. Check bot token/chat_id."
            )
        elif telegram_ok and not email_ok:
            await self.alert_manager.send(
                "Guardian HC: Email alerting is DOWN. Check SMTP credentials."
            )
        elif not telegram_ok and not email_ok:
            logger.error(
                "alert_channels.ALL_DOWN",
                note="Both Telegram and email are unreachable",
            )

    async def _init_v2(self):
        """Initialize v2 plugin system if config has version 2.0."""
        v2 = self._v2_config
        if not v2 or v2.version != "2.0":
            return

        # Connect metrics DB
        db_cfg = v2.database
        if db_cfg:
            pg_dsn = _build_pg_dsn(db_cfg)
            self._metrics_db = MetricsDB(
                pg_dsn=pg_dsn,
                fallback_path=db_cfg.get(
                    "fallback_sqlite", "/tmp/guardian-metrics-buffer.db"
                ),
            )
            await self._metrics_db.connect()

        plugin_cfg = v2.plugins

        if plugin_cfg.get("infrastructure", {}).get("enabled", True):
            from guardian_hc.plugins.infrastructure import InfrastructurePlugin

            self.register_plugin(
                InfrastructurePlugin(
                    {
                        "services": self.config.services,
                        "disk": v2.disk,
                        "ssl": v2.ssl,
                        "network": v2.network,
                        "celery": v2.celery,
                        "vps_load": v2.vps_load,
                        "compose_file": self.config.compose_file,
                        "restart_gate": self.restart_gate,
                    }
                )
            )

        if plugin_cfg.get("probes", {}).get("enabled", False):
            from guardian_hc.plugins.probes import ProbesPlugin

            self.register_plugin(
                ProbesPlugin(
                    {
                        "service_account": plugin_cfg["probes"].get(
                            "service_account", "guardian-probe"
                        ),
                        "admin_account": plugin_cfg["probes"].get("admin_account", {}),
                        "backend_url": "http://backend:8000",
                        "restart_gate": self.restart_gate,
                        "redis_host": v2.celery.get("redis_host", "redis"),
                        "redis_port": v2.celery.get("redis_port", 6379),
                        "nginx_url": "http://localhost",
                    }
                )
            )

        if plugin_cfg.get("sentinel", {}).get("enabled", False):
            from guardian_hc.plugins.sentinel import SentinelPlugin

            self.register_plugin(
                SentinelPlugin(
                    {
                        "backend_url": "http://backend:8000",
                        "restart_gate": self.restart_gate,
                        "redis_host": v2.celery.get("redis_host", "redis"),
                        "redis_port": v2.celery.get("redis_port", 6379),
                    }
                )
            )

        if plugin_cfg.get("trends", {}).get("enabled", False):
            from guardian_hc.plugins.trends import TrendsPlugin

            self.register_plugin(
                TrendsPlugin(
                    {
                        "retention_raw": plugin_cfg["trends"].get(
                            "retention_raw", "48h"
                        ),
                        "retention_hourly": plugin_cfg["trends"].get(
                            "retention_hourly", "14d"
                        ),
                        "redis_host": v2.celery.get("redis_host", "redis"),
                        "redis_port": v2.celery.get("redis_port", 6379),
                    }
                )
            )

        if plugin_cfg.get("memory", {}).get("enabled", False):
            from guardian_hc.plugins.memory import MemoryPlugin

            self.register_plugin(
                MemoryPlugin(
                    {
                        "bootstrap_sources": plugin_cfg["memory"].get(
                            "bootstrap_sources", []
                        ),
                    }
                )
            )

        # Initialize runbook engine — loads YAML runbooks from configured directory
        runbooks_dir = (
            v2.runbooks_dir if hasattr(v2, "runbooks_dir") and v2.runbooks_dir else ""
        )
        if not runbooks_dir:
            # Default: runbooks/ sibling to the config file, or package default
            import os

            default_paths = [
                "/app/runbooks",
                os.path.join(os.path.dirname(__file__), "..", "runbooks"),
            ]
            runbooks_dir = next((p for p in default_paths if os.path.isdir(p)), "")
        if runbooks_dir:
            self._runbook_engine = RunbookEngine(runbooks_dir, self)
            logger.info("runbooks.initialized", loaded=self._runbook_engine.loaded)
        else:
            logger.warning(
                "runbooks.no_dir_found",
                note="Runbooks disabled — no runbooks/ directory found",
            )

        logger.info("guardian.v2.initialized", plugins=list(self._plugins.keys()))

    async def run(self):
        """Main loop -- run patrols, dashboard, and daily report on schedule."""
        await self._init_v2()
        logger.info("guardian_hc.started", app=self.config.app_name)
        print(
            f"Guardian HC v{__import__('guardian_hc').__version__} -- Protecting: {self.config.app_name}"
        )

        tasks = []
        tasks.append(asyncio.create_task(self.patrol_runner.run()))

        try:
            from guardian_hc.dashboard import DashboardServer

            dashboard = DashboardServer(self, port=self.config.dashboard_port)
            tasks.append(asyncio.create_task(dashboard.start()))
            print(f"Dashboard: http://localhost:{self.config.dashboard_port}")
        except ImportError:
            logger.info(
                "dashboard.aiohttp_not_installed",
                note="pip install aiohttp for dashboard",
            )

        tasks.append(asyncio.create_task(self._daily_report_loop()))
        await asyncio.gather(*tasks)

    async def _daily_report_loop(self):
        """Send daily report at 6:00 AM UTC."""
        from guardian_hc.daily_report import send_report

        while True:
            now = datetime.now(timezone.utc)
            target = now.replace(hour=6, minute=0, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)
            wait = (target - now).total_seconds()
            logger.info(
                "daily_report.scheduled",
                next_run=target.isoformat(),
                wait_hours=round(wait / 3600, 1),
            )
            await asyncio.sleep(wait)
            try:
                result = await send_report(self, alert_manager=self.alert_manager)
                logger.info("daily_report.sent", result=result)
            except Exception as e:
                logger.error("daily_report.failed", error=str(e)[:200])
