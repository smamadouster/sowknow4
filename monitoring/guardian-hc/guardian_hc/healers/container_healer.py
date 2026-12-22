import asyncio
from collections.abc import Awaitable, Callable

import httpx
import structlog

from guardian_hc.maintenance import blocked_payload, maintenance_enabled, record_block
from guardian_hc.probe_errors import describe_exc
from guardian_hc.restart_gate import RestartGate, blocked

logger = structlog.get_logger()


class ContainerHealer:
    """The only place in Guardian that restarts a container.

    Every restart passes the RestartGate. A healer built without one refuses.
    Refusals carry a "blocked" code: no restart was requested, so callers must
    not count them as attempts.

    before_restart is for destructive preparation, such as purging a queue. It
    runs only once the gate has granted the restart, and nothing can refuse the
    restart after it. It returns an error text, or "" on success; on an error
    the restart is not requested.
    """

    def __init__(self, gate: RestartGate | None = None):
        self._gate = gate

    async def heal(
        self,
        container_name: str,
        rebuild: bool = False,
        compose_file: str = "",
        only_if_down: bool = False,
        before_restart: Callable[[], Awaitable[str]] | None = None,
    ) -> dict:
        if maintenance_enabled():
            record_block(logger, container_name, "container_healer")
            return blocked_payload(container_name, "container_healer")
        result = await self._heal(
            container_name, rebuild, compose_file, only_if_down, before_restart
        )
        if result.get("blocked"):
            logger.warning(
                "restart.blocked",
                container=container_name,
                code=result["blocked"],
                reason=result["error"],
            )
        return result

    async def _heal(
        self,
        container_name: str,
        rebuild: bool,
        compose_file: str,
        only_if_down: bool,
        before_restart: Callable[[], Awaitable[str]] | None,
    ) -> dict:
        if self._gate is None:
            return blocked("no_gate", "healer has no restart gate")
        refusal = self._gate.policy(container_name)
        if refusal:
            return refusal
        try:
            transport = httpx.AsyncHTTPTransport(uds="/var/run/docker.sock")
            async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=30) as client:
                try:
                    resp = await client.get("/containers/json?all=true")
                    resp.raise_for_status()
                    containers = resp.json()
                except Exception as e:
                    return blocked("docker_unavailable", f"cannot list containers: {describe_exc(e)}")
                # Exact name match (Docker names carry a leading '/').
                # Previously a SUBSTRING match: healing "postgres" could
                # restart other-project-postgres, and
                # "embed-server" matched two different containers
                # (2026-07-28 P0 incident).
                container = next(
                    (c for c in containers
                     if any(n.lstrip("/") == container_name for n in c.get("Names", []))),
                    None,
                )
                if container is None:
                    return blocked("not_found", "Container not found")
                if before_restart and maintenance_enabled():
                    # The flag can appear while Docker is answering.
                    record_block(logger, container_name, "container_healer")
                    return blocked_payload(container_name, "container_healer")
                refusal = self._gate.reserve(
                    container_name, container.get("State", "unknown"), only_if_down
                )
                if refusal:
                    return refusal
                if before_restart:
                    try:
                        error = await before_restart()
                    except Exception as e:
                        error = describe_exc(e)
                    if error:
                        self._gate.release(container_name)
                        return blocked("preparation_failed", error)
                r = await client.post(f"/containers/{container['Id']}/restart", params={"t": 10})
                if r.status_code in (200, 204):
                    return {"healed": True, "action": "restarted"}
                if rebuild and compose_file:
                    proc = await asyncio.create_subprocess_shell(
                        f"cd $(dirname {compose_file}) && docker compose build --no-cache {container_name} && docker compose up -d {container_name}",
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(proc.communicate(), timeout=300)
                    return {"healed": proc.returncode == 0, "action": "rebuilt"}
                return {"healed": False, "error": f"Docker restart returned HTTP {r.status_code}"}
        except Exception as e:
            return {"healed": False, "error": describe_exc(e)}
