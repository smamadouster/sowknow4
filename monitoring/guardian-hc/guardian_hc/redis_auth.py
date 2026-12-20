"""Secret-free Redis CLI invocation for Guardian.

Redis 7.4.9 accepts authentication only via the REDISCLI_AUTH environment
variable (there is no REDISCLI_AUTH_FILE). Guardian runs a short shell
wrapper inside the Redis container that reads the root-owned mounted
secret file and exports REDISCLI_AUTH for redis-cli. The secret never
appears in a docker-exec argv, Guardian config, Compose, or Git.
"""

from __future__ import annotations

REDIS_CONTAINER = "sowknow-redis"
REDIS_SECRET_PATH = "/run/secrets/redis_password"


def redis_cli_argv(*args: str, container: str = REDIS_CONTAINER) -> list[str]:
    """Return a docker-exec argv that authenticates redis-cli from the secret file."""
    script = (
        f'REDISCLI_AUTH="$(cat {REDIS_SECRET_PATH})" '
        'redis-cli --no-auth-warning "$@"'
    )
    return ["docker", "exec", container, "sh", "-c", script, "redis-cli", *args]
