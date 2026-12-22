"""Shared test defaults for Guardian HC.

The production maintenance gate is fail-closed when its flag mount is absent.
Unit tests run on a host without that mount, so point the gate at an existing
temporary directory with no flag file. That reproduces the normal gate-off
state. Tests that exercise fail-closed behavior override
GUARDIAN_MAINTENANCE_FLAG explicitly.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _default_maintenance_gate_off(tmp_path_factory, monkeypatch):
    mount = tmp_path_factory.mktemp("guardian-maintenance")
    monkeypatch.setenv(
        "GUARDIAN_MAINTENANCE_FLAG",
        str(mount / "redis-rotation.flag"),
    )
