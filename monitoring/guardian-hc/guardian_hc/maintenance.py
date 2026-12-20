"""Global maintenance gate for Guardian self-healing.

While the operator-owned flag file exists, every Guardian mutating heal path
is blocked: v1 auto-heal, v2 plugin/runbook execution, network/nftables
mutation, and /gheal. Health checks and alerting keep running. The flag is
a host file bind-mounted read-only into the container, so it survives
Guardian restarts and cannot be cleared from inside the guest. Absence of
the flag means normal healing.

Fail-closed semantics (2026-12-20):

* The flag file exists as a readable regular file -> gate active (True).
* The flag file is absent, but its parent directory (the bind-mounted flag
  directory) exists and is traversable -> gate inactive (False). This is the
  normal operator-off state.
* The flag path's parent directory/mount is missing, not a directory, or is
  unreadable/unsearchable, or the flag entry cannot be inspected/opened for
  any reason other than "not found" -> gate active (True) and an explicit
  ``maintenance.gate_fail_closed`` error is logged. Guardian must never fail
  open: if it cannot see its operator-owned gate mount, it must not mutate
  containers or network state.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import structlog

logger = structlog.get_logger()

DEFAULT_FLAG_PATH = "/var/lib/guardian/maintenance/redis-rotation.flag"
FLAG_ENV = "GUARDIAN_MAINTENANCE_FLAG"


def maintenance_flag_path() -> Path:
    return Path(os.environ.get(FLAG_ENV, DEFAULT_FLAG_PATH))


def maintenance_enabled() -> bool:
    """Return True while the operator-owned maintenance flag is present.

    Fails closed (returns True and logs an error) when the flag mount/path is
    missing, not a directory, unreadable, or otherwise uninspectable. A simply
    absent flag file inside an existing, accessible mount directory is the
    normal "maintenance off" state and returns False.
    """
    path = maintenance_flag_path()
    try:
        parent = path.parent
        try:
            parent_stat = parent.stat()
        except OSError as exc:
            logger.error(
                "maintenance.gate_fail_closed",
                reason="flag_mount_missing_or_unreadable",
                flag_path=str(path),
                error=type(exc).__name__,
            )
            return True
        if not stat.S_ISDIR(parent_stat.st_mode):
            logger.error(
                "maintenance.gate_fail_closed",
                reason="flag_mount_not_directory",
                flag_path=str(path),
            )
            return True

        try:
            flag_stat = path.lstat()
        except FileNotFoundError:
            # Mounted directory is present and the flag is absent: normal
            # "maintenance off" state.
            return False
        except OSError as exc:
            logger.error(
                "maintenance.gate_fail_closed",
                reason="flag_unreadable",
                flag_path=str(path),
                error=type(exc).__name__,
            )
            return True

        if not stat.S_ISREG(flag_stat.st_mode):
            logger.error(
                "maintenance.gate_fail_closed",
                reason="flag_not_regular_file",
                flag_path=str(path),
            )
            return True

        try:
            with path.open("rb"):
                pass
        except OSError as exc:
            logger.error(
                "maintenance.gate_fail_closed",
                reason="flag_unreadable",
                flag_path=str(path),
                error=type(exc).__name__,
            )
            return True

        return True
    except Exception as exc:  # never fail open on unexpected errors
        logger.error(
            "maintenance.gate_fail_closed",
            reason="unexpected_error",
            flag_path=str(path),
            error=type(exc).__name__,
        )
        return True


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
