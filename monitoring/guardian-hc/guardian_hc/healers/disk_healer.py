import asyncio
import json

import httpx
import structlog

from guardian_hc.maintenance import maintenance_enabled, maintenance_flag_path

logger = structlog.get_logger()


class DiskHealer:
    def __init__(self, config=None):
        self.config = config or {}

    async def heal(self) -> dict:
        return await self._heal(prune_containers=True)

    async def heal_keeping_containers(self) -> dict:
        """Same cleanup, but stopped containers are left alone."""
        return await self._heal(prune_containers=False)

    async def _heal(self, prune_containers: bool) -> dict:
        # The maintenance pause must cover disk work too: Docker prune,
        # build-cache prune, and log deletion are all mutations.
        if maintenance_enabled():
            logger.warning(
                "maintenance.restart_blocked",
                container="host-disk",
                source="disk_healer",
                flag_path=str(maintenance_flag_path()),
            )
            return {
                "healed": False,
                "action": "blocked_maintenance",
                "error": "Guardian maintenance gate is active; disk heal blocked",
                "maintenance_blocked": True,
                "actions": [],
            }

        cleaned = []
        try:
            if self.config.get("auto_clean", {}).get("docker_prune", True):
                transport = httpx.AsyncHTTPTransport(uds="/var/run/docker.sock")
                async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=30) as client:
                    if prune_containers:
                        # Never compose containers: a service can stop between
                        # the caller's check and this request.
                        await client.post("/containers/prune", params={
                            "filters": json.dumps({"label!": ["com.docker.compose.project"]})})
                    await client.post("/images/prune", params={"filters": json.dumps({"dangling": ["true"]})})
                cleaned.append("Docker pruned" if prune_containers else
                               "Docker images pruned (containers kept: a service is not running)")

            if self.config.get("auto_clean", {}).get("build_cache_prune", True):
                # 2026-08-03: container/image prune could never get the host
                # below the 70% warn threshold — the real hog was ~100GB of
                # Docker build cache, which only /build/prune reclaims.
                # Longer timeout: pruning tens of GB takes a while.
                transport = httpx.AsyncHTTPTransport(uds="/var/run/docker.sock")
                async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=300) as client:
                    await client.post("/build/prune")
                cleaned.append("Build cache pruned")

            max_size = self.config.get("auto_clean", {}).get("log_max_size", "50M")
            await (await asyncio.create_subprocess_shell(
                f"find /var/log -name '*.log' -size +{max_size} -delete", stdout=asyncio.subprocess.PIPE
            )).communicate()
            cleaned.append("Large logs removed")

            return {"healed": True, "actions": cleaned}
        except Exception as e:
            return {"healed": False, "error": str(e)[:200], "partial": cleaned}
