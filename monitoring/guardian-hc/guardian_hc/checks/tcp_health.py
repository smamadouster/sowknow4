import asyncio

from guardian_hc.probe_errors import describe_exc, is_name_resolution_error


class TcpHealthChecker:
    @staticmethod
    async def check(host: str, port: int, timeout: int = 5) -> dict:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
            writer.close()
            await writer.wait_closed()
            return {"healthy": True, "host": host, "port": port}
        except Exception as e:
            return {"healthy": False, "host": host, "port": port, "error": describe_exc(e),
                    "probe_error": is_name_resolution_error(e)}
