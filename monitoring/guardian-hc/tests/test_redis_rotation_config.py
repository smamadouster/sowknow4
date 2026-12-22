"""Static checks for the Phase 1 Redis wrapper/config/auth surface."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from guardian_hc.redis_auth import redis_cli_argv

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.production.yml"
WRAPPER = REPO_ROOT / "docker" / "redis" / "redis-entrypoint.sh"


def _compose() -> dict:
    with COMPOSE.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def test_redis_service_uses_host_secrets_wrapper_and_no_secret_argv():
    redis = _compose()["services"]["redis"]
    assert redis["entrypoint"] == ["/usr/local/bin/redis-entrypoint.sh"]
    assert not redis.get("command")
    volumes = redis.get("volumes", [])
    assert "/run/secrets/redis.conf:/run/secrets/redis.conf:ro" in volumes
    assert "/run/secrets/redis_password:/run/secrets/redis_password:ro" in volumes
    assert all("./secrets/redis" not in v for v in volumes)
    assert any(v.endswith("redis-entrypoint.sh:/usr/local/bin/redis-entrypoint.sh:ro")
               for v in volumes)
    assert any("/run/sowknow-redis" in t and "uid=999" in t and "gid=1000" in t
               for t in redis.get("tmpfs", []))

    healthcheck = " ".join(redis["healthcheck"]["test"])
    assert "REDISCLI_AUTH=" in healthcheck
    assert "/run/secrets/redis_password" in healthcheck
    assert "--no-auth-warning" in healthcheck
    assert re.search(r"(?<!\S)-a(?!\S)", healthcheck) is None
    assert "--requirepass" not in healthcheck


def test_compose_no_longer_defines_repo_redis_secret():
    compose = _compose()
    assert "redis_password" not in compose.get("secrets", {})
    assert compose["services"]["telegram-bot"]["env_file"] == [".env", ".secrets"]


def test_wrapper_is_executable_root_drop_and_secret_free_argv():
    assert WRAPPER.is_file()
    assert WRAPPER.stat().st_mode & 0o111
    text = WRAPPER.read_text(encoding="utf-8")
    assert "setpriv" in text
    assert 'REDIS_UID=999' in text
    assert 'REDIS_GID=1000' in text
    assert "chmod 0600" in text
    assert "stat -c '%u %a'" in text
    assert "--requirepass" not in text
    assert re.search(r"redis-cli\s+[^\n]*\s-a\s", text) is None
    exec_lines = [line for line in text.splitlines() if line.lstrip().startswith("exec ")]
    assert exec_lines, "wrapper must exec redis-server"
    assert all("SECRET" not in line for line in exec_lines)


def test_wrapper_rejects_empty_or_missing_requirepass_config():
    text = WRAPPER.read_text(encoding="utf-8")
    assert '[ -s "$SECRET_CONFIG" ]' in text
    assert "grep -Eiq" in text
    assert "requirepass[[:space:]]*$" in text
    assert "requirepass[[:space:]]+[^[:space:]]" in text
    assert "empty requirepass directive" in text
    assert "missing non-empty requirepass directive" in text
    # The validation must run before the config is copied or redis starts.
    validation = text.index("missing non-empty requirepass directive")
    copy_config = text.index('cp "$SECRET_CONFIG"')
    exec_redis = text.index("exec setpriv")
    assert validation < copy_config < exec_redis


def test_guardian_redis_auth_helper_has_no_password_argv():
    argv = redis_cli_argv("PING")
    joined = " ".join(argv)
    assert "REDISCLI_AUTH=" in joined
    assert "/run/secrets/redis_password" in joined
    assert "--no-auth-warning" in joined
    assert re.search(r"(?<!\S)-a(?!\S)", joined) is None
    assert "--requirepass" not in joined


def test_guardian_code_has_no_redis_cli_password_argv():
    root = REPO_ROOT / "monitoring" / "guardian-hc"
    for path in root.rglob("*.py"):
        if "tests" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        assert re.search(r"redis-cli[^\n]*\s-a\s", text) is None, str(path)
