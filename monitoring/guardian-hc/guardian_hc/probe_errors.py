"""Tell "the probe could not run" apart from "the service is down"."""

import re
import socket

_URL_CREDENTIALS = re.compile(r"://[^/\s@]+@")
_SECRET_VALUE = re.compile(r"(?i)\b(password|passwd|token|secret|api_?key)(\s*[=:]\s*)\S+")

_DOCKER_EXEC_ERRORS = (
    "error response from daemon",
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",  # wording of current docker CLIs
    "error during connect",
    "no such container",
    "oci runtime exec failed",
    "permission denied while trying to connect",
    "context deadline exceeded",
)


def describe_exc(exc: BaseException) -> str:
    """Exception type plus a short, secret-free message.

    The type matters: str() of an httpx timeout is empty, which is how audit
    rows ended up saying "status=error" and nothing else.
    """
    text = _URL_CREDENTIALS.sub("://***@", str(exc))
    text = _SECRET_VALUE.sub(r"\1\2***", text)[:200]
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def is_name_resolution_error(exc: BaseException | None) -> bool:
    """True when Guardian's own DNS lookup failed: says nothing about the target."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, socket.gaierror):
            return True
        text = str(exc).lower()
        if "name resolution" in text or "name or service not known" in text:
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def docker_exec_failed(proc) -> bool:
    """True when `docker exec` itself failed, so the inner command never ran."""
    if proc.returncode == 0:
        return False
    stderr = str(getattr(proc, "stderr", "") or "").lower()
    return any(marker in stderr for marker in _DOCKER_EXEC_ERRORS)
