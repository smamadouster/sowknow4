"""The single decision point for container restarts.

ContainerHealer asks this gate before every restart, whichever path called it
(core patrol, plugins, runbooks, memory routing, /gheal). The maintenance flag
is separate and is checked first, in ContainerHealer.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from guardian_hc.checks.containers import ContainerChecker

# States in which a container has really stopped and a restart can help.
# paused / restarting / removing are deliberate or already handled by Docker.
DOWN_STATES = ("exited", "dead", "created")

# After any restart request, no path may restart the same container again for
# this long. Covers one full standard patrol (10m), so every path that saw the
# same outage has been through it.
RESTART_MIN_INTERVAL = 600


def read_load() -> float:
    """Highest of the 1- and 5-minute host load averages."""
    with open("/proc/loadavg") as f:
        load1, load5 = f.read().split()[:2]
    return max(float(load1), float(load5))


def blocked(code: str, message: str) -> dict:
    """Heal payload for a restart that was refused (no request was sent)."""
    return {"healed": False, "blocked": code, "error": message}


class RestartGate:
    def __init__(self, guardian):
        self._guardian = guardian

    async def may_prune_containers(self) -> bool:
        """False while any configured service is not running, or unknown.

        Pruning deletes stopped containers, and a deleted one cannot be
        restarted, for example once its cooldown is over.
        """
        return await ContainerChecker().all_running(
            [svc.container for svc in self._guardian.config.services]
        )

    def policy(self, container: str) -> dict | None:
        """Refusal based on configuration alone, or None when restarts are allowed."""
        svc = self._guardian._find_svc_for_container(container)
        if svc is None:
            return blocked(
                "not_configured", f"{container} is not in the configured services"
            )
        if not svc.auto_heal.get("restart", False):
            return blocked(
                "disabled_by_config", f"auto_heal.restart=false for {container}"
            )
        return None

    def reserve(
        self, container: str, state: str, only_if_down: bool = False
    ) -> dict | None:
        """Claim the right to restart now; returns a refusal, or None if claimed.

        Synchronous on purpose: patrols overlap as asyncio tasks, and with no
        await between the check and the claim two of them cannot both pass.
        """
        refusal = self.policy(container)
        if refusal:
            return refusal
        if state == "running":
            if only_if_down:
                return blocked("already_running", f"{container} is running again")
            overload = self._overload()
            if overload:
                return blocked("host_overloaded", f"{container} is running; {overload}")
        elif state not in DOWN_STATES:
            return blocked("state_not_restartable", f"{container} is {state}")

        tracker = self._guardian._get_tracker(container)
        can, message = tracker.can_restart()
        if not can:
            return blocked("suppressed", message)
        now = datetime.now(timezone.utc)
        elapsed = (now - tracker.last_restart).total_seconds()
        # A restart time far in the future means the clock was set back: it counts
        # as expired. A small step back (time sync) must not skip the cooldown.
        if -RESTART_MIN_INTERVAL <= elapsed < RESTART_MIN_INTERVAL:
            return blocked(
                "cooldown",
                f"{container} was restarted {int(elapsed)}s ago "
                f"(shared cooldown {RESTART_MIN_INTERVAL}s)",
            )
        tracker.last_restart = now
        self._guardian._save_tracker_state()
        return None

    def release(self, container: str) -> None:
        """Give back a claim that led to no restart request."""
        # reserve() only succeeds once the previous cooldown is over, so there
        # is no older timestamp worth restoring.
        self._guardian._get_tracker(container).last_restart = datetime.min.replace(
            tzinfo=timezone.utc
        )
        self._guardian._save_tracker_state()

    def _overload(self) -> str:
        limit = float(
            self._guardian.config.vps_load.get("restart_load_limit")
            or os.cpu_count()
            or 8
        )
        try:
            load = read_load()
        except Exception as e:
            return f"host load unknown ({type(e).__name__})"
        return f"host load {load:.1f} is above {limit:.1f}" if load > limit else ""
