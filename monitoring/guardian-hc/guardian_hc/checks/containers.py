import httpx

from guardian_hc.probe_errors import describe_exc


class ContainerChecker:
    async def all_running(self, container_names: list[str]) -> bool:
        """True only if Docker confirms that every one of them is running."""
        try:
            transport = httpx.AsyncHTTPTransport(uds="/var/run/docker.sock")
            async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=5) as client:
                resp = await client.get("/containers/json?all=true")
                resp.raise_for_status()
                running = {n.lstrip("/") for c in resp.json() if c.get("State") == "running"
                           for n in c.get("Names", [])}
            return running.issuperset(container_names)
        except Exception:
            return False

    async def check(self, container_name: str) -> dict:
        """Docker's state for exactly this container, "not_found", or "unknown".

        "unknown" means Docker could not be asked. It is not a down container.
        """
        try:
            transport = httpx.AsyncHTTPTransport(uds="/var/run/docker.sock")
            async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=5) as client:
                resp = await client.get("/containers/json?all=true")
                resp.raise_for_status()
                for c in resp.json():
                    if any(n.lstrip("/") == container_name for n in c.get("Names", [])):
                        return {"status": c.get("State", "unknown"), "container": container_name, "id": c["Id"][:12]}
            return {"status": "not_found", "container": container_name}
        except Exception as e:
            return {"status": "unknown", "container": container_name, "error": describe_exc(e)}
