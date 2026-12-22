"""Sentinel plugin — silent failure detection (Watcher agent)."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone, timedelta

import httpx
import structlog

from guardian_hc.plugin import (
    GuardianPlugin,
    CheckResult,
    HealResult,
    CheckContext,
    Severity,
)
from guardian_hc.healers.container_healer import ContainerHealer
from guardian_hc.redis_auth import redis_cli_argv

logger = structlog.get_logger()


class SentinelPlugin(GuardianPlugin):
    """Detects services that are 'green but broken' — running but not working."""

    name = "sentinel"
    enabled = True

    STALENESS_THRESHOLD_MINUTES = 5
    QUEUE_GROWTH_CHECKS_THRESHOLD = 3

    def __init__(self, config: dict):
        self._backend_url = config.get("backend_url", "http://backend:8000")
        self._redis_host = config.get("redis_host", "redis")
        self._redis_port = config.get("redis_port", 6379)
        self._queue_history: list[int] = []
        self._restart_gate = config.get("restart_gate")

    async def check(self, context: CheckContext) -> list[CheckResult]:
        results: list[CheckResult] = []
        checks = [
            self._check_stale_data,
            self._check_queue_drain,
            self._check_frontend_api_bridge,
            self._check_memory_backlog,
        ]
        for check_fn in checks:
            try:
                check_results = await check_fn(context)
                results.extend(check_results)
            except Exception as e:
                logger.error(
                    "sentinel.check.error", check=check_fn.__name__, error=str(e)[:200]
                )
        return results

    async def heal(self, result: CheckResult) -> HealResult | None:
        hint = result.heal_hint or ""
        if hint == "restart_backend":
            healer = ContainerHealer(self._restart_gate)
            h = await healer.heal("sowknow-backend")
            return HealResult(
                plugin=self.name,
                target="sowknow-backend",
                action="restarted",
                success=h.get("healed", False),
                details=h.get("action", h.get("error", "")),
                blocked=h.get("blocked", ""),
            )
        if hint == "restart_celery_workers":
            healer = ContainerHealer(self._restart_gate)
            outcomes = {}
            for container in ["sowknow-celery-light", "sowknow-celery-heavy"]:
                outcomes[container] = await healer.heal(container)
            codes = [h.get("blocked", "") for h in outcomes.values()]
            return HealResult(
                plugin=self.name,
                target="celery-workers",
                action="restarted",
                success=all(h.get("healed") for h in outcomes.values()),
                details="; ".join(
                    f"{name}: {h.get('action') or h.get('error', '')}"
                    for name, h in outcomes.items()
                ),
                # "blocked" means nothing at all was restarted
                blocked=codes[0] if all(codes) else "",
            )
        return None

    async def _check_stale_data(self, ctx: CheckContext) -> list[CheckResult]:
        """Detect backend returning 200 but with stale data — only when work waits.

        Staleness with an EMPTY pipeline is benign user inactivity (2026-07-24:
        last_write 2026-07-02 with zero pending documents restarted the backend
        every ~2.5min for three weeks — a restart cannot create user activity).
        Only fail when documents are actually waiting on the pipeline."""
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(f"{self._backend_url}/api/v1/health/deep")
                if resp.status_code != 200:
                    return []

                data = resp.json()
                last_write = data.get("last_write")
                if not last_write:
                    return []

                last_dt = datetime.fromisoformat(last_write)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)

                age_minutes = (
                    datetime.now(timezone.utc) - last_dt
                ).total_seconds() / 60

                if age_minutes <= self.STALENESS_THRESHOLD_MINUTES:
                    return []

                backlog = self._pending_documents()
                if backlog == 0:
                    return []  # idle installation, not a stuck pipeline
                return [
                    CheckResult(
                        plugin=self.name,
                        module="Storage Layer",
                        check_name="stale_data",
                        status="fail",
                        severity=Severity.HIGH,
                        summary=f"Last DB write was {age_minutes:.0f}min ago with {backlog} document(s) pending (threshold: {self.STALENESS_THRESHOLD_MINUTES}min)",
                        details={
                            "last_write": last_write,
                            "age_minutes": age_minutes,
                            "pending_documents": backlog,
                        },
                        needs_healing=True,
                        heal_hint="restart_backend",
                    )
                ]
        except Exception as e:
            logger.warning("sentinel.stale_data.error", error=str(e)[:200])
            return []

    def _pending_documents(self) -> int:
        """Documents waiting on the pipeline; -1 when unknown (fail open to the
        restart — an unverifiable backlog keeps the legacy behaviour)."""
        try:
            proc = subprocess.run(
                [
                    "docker",
                    "exec",
                    "sowknow-postgres",
                    "psql",
                    "-U",
                    "sowknow",
                    "-d",
                    "sowknow",
                    "-t",
                    "-A",
                    "-c",
                    "SELECT count(*) FROM documents WHERE status IN "
                    "('pending','uploading','processing')",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                return -1
            return int(proc.stdout.strip().split()[-1])
        except Exception as e:
            logger.warning("sentinel.pending_documents.error", error=str(e)[:200])
            return -1

    MEMORY_PENDING_REVIEW_THRESHOLD = 50  # atoms awaiting review before alerting

    async def _check_memory_backlog(self, ctx: CheckContext) -> list[CheckResult]:
        """Alert when agent-memory atoms pile up un-reviewed.

        Pending atoms are normal (review is human/agent-gated), but a growing
        un-reviewed backlog means the review step is being skipped and the
        memory pipeline's value is latent. Advisory (HEAL) only — never
        auto-heals. Returns [] when the memory table is absent or unknown.
        """
        try:
            proc = subprocess.run(
                [
                    "docker",
                    "exec",
                    "sowknow-postgres",
                    "psql",
                    "-U",
                    "sowknow",
                    "-d",
                    "sowknow",
                    "-t",
                    "-A",
                    "-c",
                    "SELECT count(*) FROM sowknow.memory_atoms WHERE status = 'pending'",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                return []
            pending = int(proc.stdout.strip().split()[-1])
            if pending < self.MEMORY_PENDING_REVIEW_THRESHOLD:
                return []
            return [
                CheckResult(
                    plugin=self.name,
                    module="Agent Memory",
                    check_name="memory_backlog",
                    status="warn",
                    severity=Severity.WARNING,
                    summary=f"{pending} memory atoms awaiting review (threshold: {self.MEMORY_PENDING_REVIEW_THRESHOLD})",
                    details={
                        "pending_atoms": pending,
                        "threshold": self.MEMORY_PENDING_REVIEW_THRESHOLD,
                    },
                    needs_healing=False,
                )
            ]
        except Exception as e:
            logger.warning("sentinel.memory_backlog.error", error=str(e)[:200])
            return []

    async def _check_queue_drain(self, ctx: CheckContext) -> list[CheckResult]:
        """Detect queues growing but not draining."""
        try:
            cmd = redis_cli_argv()

            total = 0
            # Real pipeline queues from celery_app.py task_routes — the previous
            # list (celery, document_processing, heavy_processing,
            # collection_processing) watched two queues that don't exist and
            # none of the actual stage queues.
            for queue in [
                "pipeline.ocr",
                "pipeline.chunk",
                "pipeline.embed",
                "pipeline.index",
                "pipeline.articles",
                "pipeline.entities",
            ]:
                proc = subprocess.run(
                    cmd + ["LLEN", queue],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                try:
                    total += int(proc.stdout.strip().split()[-1])
                except (ValueError, IndexError):
                    # A partial total would look like growth on the next
                    # reading and restart healthy workers: drop the sample.
                    logger.warning("sentinel.queue_drain.unreadable", queue=queue)
                    return []

            self._queue_history.append(total)
            if len(self._queue_history) > 6:
                self._queue_history.pop(0)

            if len(self._queue_history) >= self.QUEUE_GROWTH_CHECKS_THRESHOLD:
                recent = self._queue_history[-self.QUEUE_GROWTH_CHECKS_THRESHOLD :]
                monotonic_growth = all(
                    recent[i] < recent[i + 1] for i in range(len(recent) - 1)
                )
                if monotonic_growth and recent[-1] > 10:
                    return [
                        CheckResult(
                            plugin=self.name,
                            module="Document Pipeline",
                            check_name="queue_not_draining",
                            status="fail",
                            severity=Severity.HIGH,
                            summary=f"Queue depth growing: {recent[0]} -> {recent[-1]} over {len(recent)} checks",
                            details={"history": recent, "current": total},
                            needs_healing=True,
                            heal_hint="restart_celery_workers",
                        )
                    ]

            return []
        except Exception as e:
            logger.warning("sentinel.queue_drain.error", error=str(e)[:200])
            return []

    async def _check_frontend_api_bridge(self, ctx: CheckContext) -> list[CheckResult]:
        """Detect frontend up but API calls returning 502/503."""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                try:
                    fe_resp = await client.get("http://frontend:3000/")
                    frontend_up = fe_resp.status_code == 200
                except Exception:
                    frontend_up = False

                if not frontend_up:
                    return []

                try:
                    api_resp = await client.get(f"{self._backend_url}/api/v1/health")
                    if api_resp.status_code in (502, 503):
                        return [
                            CheckResult(
                                plugin=self.name,
                                module="Infrastructure",
                                check_name="frontend_api_bridge",
                                status="fail",
                                severity=Severity.HIGH,
                                summary=f"Frontend up but API returning {api_resp.status_code}",
                                needs_healing=True,
                                heal_hint="restart_backend",
                            )
                        ]
                except Exception:
                    pass

            return []
        except Exception as e:
            logger.warning("sentinel.frontend_bridge.error", error=str(e)[:200])
            return []
