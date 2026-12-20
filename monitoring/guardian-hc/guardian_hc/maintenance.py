"""Global maintenance gate for Guardian self-healing.

While the operator-owned flag file exists, every Guardian container-restart
path is blocked: v1 auto-heal, v2 plugin/runbook restarts, and /gheal.
Health checks, runbook diagnostics, and alerting keep running. The flag is
a host file bind-mounted read-only into the container, so it survives
Guardian restarts and cannot be cleared from inside the guest. Absence of
the flag means normal healing.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_FLAG_PATH = "/var/lib/guardian/maintenance/redis-rotation.flag"
FLAG_ENV = "GUARDIAN_MAINTENANCE_FLAG"


def maintenance_flag_path() -> Path:
    return Path(os.environ.get(FLAG_ENV, DEFAULT_FLAG_PATH))


def maintenance_enabled() -> bool:
    """Return True while the operator-owned maintenance flag is present."""
    return maintenance_flag_path().is_file()


def blocked_payload(container: str, source: str) -> dict:
    """Return a standard result for a restart blocked by the maintenance gate."""
    return {
        "healed": False,
        "action": "blocked_maintenance",
        "error": "Guardian maintenance gate is active; restart blocked",
        "maintenance_blocked": True,
        "container": container,
        "source": source,
    }


def record_block(logger, container: str, source: str) -> None:
    """Emit one structured audit line for a blocked restart attempt."""
    logger.warning(
        "maintenance.restart_blocked",
        container=container,
        source=source,
        flag_path=str(maintenance_flag_path()),
    )
