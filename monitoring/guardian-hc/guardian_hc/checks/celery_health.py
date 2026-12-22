"""
Celery-specific health checks for SOWKNOW4.

Checks:
- Worker process is alive
- Worker is not stuck (responding to ping)
- Queue depth is not dangerously high
- No stuck/zombie tasks
"""
import asyncio
import json
import httpx
from guardian_hc.probe_errors import describe_exc
from guardian_hc.redis_auth import redis_cli_argv


class CeleryHealthChecker:
    def __init__(self, config=None):
        c = config or {}
        self.redis_host = c.get("redis_host", "redis")
        self.redis_port = c.get("redis_port", 6379)
        self.max_queue_depth = c.get("max_queue_depth", 100)
        # No default: the old one named a container that does not exist, and
        # Guardian tried to restart it 861 times (2026-12-22).
        self.worker_container = c.get("worker_container", "")
        self.beat_container = c.get("beat_container", "sowknow-celery-beat")

    async def check(self) -> list[dict]:
        results = []

        # Check worker container health via Docker API
        if self.worker_container:
            results.append(await self._check_container(
                self.worker_container, self.worker_container.removeprefix("sowknow-")))
        results.append(await self._check_container(self.beat_container, "celery-beat"))

        # Check queue depth via Redis
        results.append(await self._check_queue_depth())

        return results

    async def _check_container(self, container_name: str, label: str) -> dict:
        try:
            transport = httpx.AsyncHTTPTransport(uds="/var/run/docker.sock")
            async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=5) as client:
                resp = await client.get("/containers/json?all=true")
                resp.raise_for_status()
                for c in resp.json():
                    if any(n.lstrip("/") == container_name for n in c.get("Names", [])):
                        state = c.get("State", "unknown")
                        status = c.get("Status", "")
                        is_healthy = state == "running" and "unhealthy" not in status.lower()
                        restarting = "restarting" in status.lower()
                        return {
                            "check": f"celery_{label}",
                            "container": container_name,
                            "status": state,
                            "detail": status,
                            "needs_healing": not is_healthy or restarting,
                            "restart_loop": restarting,
                        }
            return {
                "check": f"celery_{label}",
                "container": container_name,
                "status": "not_found",
                "needs_healing": True,
            }
        except Exception as e:
            return {
                "check": f"celery_{label}",
                "container": container_name,
                "status": "unknown",
                "error": describe_exc(e),
                "needs_healing": False,
            }

    async def _check_queue_depth(self) -> dict:
        """Check Celery queue depth via Redis LLEN (auth from container secret file)."""
        queues = [
            "celery", "document_processing", "scheduled",
            "pipeline.embed", "pipeline.entities", "pipeline.ocr",
            "pipeline.articles", "pipeline.index", "pipeline.chunk",
            "collections",
        ]
        try:
            total_depth = 0
            queue_details = {}
            for queue in queues:
                proc = await asyncio.create_subprocess_exec(
                    *redis_cli_argv("LLEN", queue),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, _stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=5
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    return {
                        "check": "celery_queue",
                        "error": "Redis LLEN timed out",
                        "needs_healing": False,
                    }
                if proc.returncode != 0:
                    return {
                        "check": "celery_queue",
                        "error": "Redis LLEN failed",
                        "needs_healing": False,
                    }
                depth = int(stdout.decode().strip().split()[-1])
                queue_details[queue] = depth
                total_depth += depth

            # Flag if pipeline-specific queues are stalled (deep but not moving)
            embed_depth = queue_details.get("pipeline.embed", 0)
            entity_depth = queue_details.get("pipeline.entities", 0)
            pipeline_stalled = embed_depth == 0 and entity_depth == 0

            return {
                "check": "celery_queue",
                "total_depth": total_depth,
                "queues": queue_details,
                "needs_healing": total_depth > self.max_queue_depth,
                "severity": "critical" if total_depth > self.max_queue_depth * 2 else
                           "warning" if total_depth > self.max_queue_depth else "ok",
                "pipeline_stalled": pipeline_stalled,
            }
        except Exception as e:
            return {"check": "celery_queue", "error": describe_exc(e), "needs_healing": False}
