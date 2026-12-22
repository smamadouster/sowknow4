import httpx

from guardian_hc.probe_errors import describe_exc, is_name_resolution_error


class HttpHealthChecker:
    @staticmethod
    async def check(url: str, timeout: int = 10) -> dict:
        if not url:
            return {"healthy": False, "error": "No URL"}
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url)
                healthy = resp.status_code < 400  # 2xx and 3xx (redirects) are healthy
                return {"healthy": healthy, "status_code": resp.status_code, "url": url}
        except Exception as e:
            # probe_error: Guardian could not even look the host up, so this says
            # nothing about the service.
            return {"healthy": False, "url": url, "error": describe_exc(e),
                    "probe_error": is_name_resolution_error(e)}
