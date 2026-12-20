#!/usr/bin/env python3
"""Hash-only verification of Redis credentials in .env and .secrets.

SOWKNOW4 Phase 2 runbook helper. Reads two dotenv-style files (default
.env and .secrets), applies them in Compose env_file order so .secrets
overrides .env (telegram-bot uses both), and reports
MATCH_LIVE / UPDATED / MISSING for the relevant Redis credential(s):

* REDIS_PASSWORD
* the password embedded in REDIS_URL (if the URL has one)

It also reports the effective telegram-bot credential after the .secrets
override. telegram-bot builds its URL via app.core.redis_url.safe_redis_url,
which reads REDIS_PASSWORD from the process environment.

Only 8-character SHA-256 prefixes are printed. Raw values, value lengths,
and full digests are never emitted. Always supply the live reference via
--live-secret (default /run/secrets/redis_password).

Status semantics:
  MATCH_LIVE  present in the file and the SHA-256 prefix equals the live
              Redis password's prefix
  UPDATED     present in the file but differs from the live Redis password
              (file updated ahead of live, or stale; investigate)
  MISSING     key absent/empty, or no password component in REDIS_URL

Fail-closed rules: REDIS_PASSWORD must be present and MATCH_LIVE in both
.env and .secrets. REDIS_URL must be present and MATCH_LIVE in .env (the
seven services using REDIS_URL read that file); if present in .secrets it
must also MATCH_LIVE. The effective REDIS_URL and effective telegram-bot
REDIS_PASSWORD must MATCH_LIVE.

Exit codes: 0 = every required candidate is present and matches live;
1 = mismatch/missing credential/file; 2 = live reference unavailable.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

REDIS_KEYS = ("REDIS_PASSWORD", "REDIS_URL")
BOT_CREDENTIAL_KEY = "REDIS_PASSWORD"  # safe_redis_url reads this env var


def sha8(value: str) -> str:
    """Return only an 8-character SHA-256 prefix (never the full digest)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return value


def read_env_file(path: Path) -> tuple[dict[str, str], bool]:
    """Parse a dotenv-style file. Returns (values, exists)."""
    if not path.is_file():
        return {}, False
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}, False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        raw_value = value.strip()
        if raw_value and raw_value[0] not in "\"'":
            # Compose treats an unquoted " #..." suffix as an inline comment.
            comment_at = raw_value.find(" #")
            if comment_at != -1:
                raw_value = raw_value[:comment_at].rstrip()
        values[key] = _unquote(raw_value)
    return values, True


def redis_url_password(value: str) -> str | None:
    """Extract and percent-decode the password component of a Redis URL."""
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if not parsed.password:
        return None
    return unquote(parsed.password)


def candidate_values(env: dict[str, str]) -> dict[str, str | None]:
    """Return hashed candidates for the relevant Redis credentials."""
    candidates: dict[str, str | None] = {}
    password = env.get("REDIS_PASSWORD", "")
    candidates["REDIS_PASSWORD"] = sha8(password) if password else None
    url = env.get("REDIS_URL", "")
    url_password = redis_url_password(url) if url else None
    candidates["REDIS_URL"] = sha8(url_password) if url_password else None
    return candidates


def status_for(candidate_hash: str | None, live_hash: str) -> str:
    if not candidate_hash:
        return "MISSING"
    return "MATCH_LIVE" if candidate_hash == live_hash else "UPDATED"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-file", default=".env", help="path to .env")
    parser.add_argument("--secrets-file", default=".secrets", help="path to .secrets")
    parser.add_argument(
        "--live-secret",
        default="/run/secrets/redis_password",
        help="root-only live Redis password file (default /run/secrets/redis_password)",
    )
    parser.add_argument(
        "--require-in-both",
        action="store_true",
        help="deprecated compatibility flag; both files always require REDIS_PASSWORD",
    )
    args = parser.parse_args(argv)

    env_path = Path(args.env_file)
    secrets_path = Path(args.secrets_file)
    live_path = Path(args.live_secret)

    env_values, env_exists = read_env_file(env_path)
    secrets_values, secrets_exists = read_env_file(secrets_path)

    live_password = ""
    if live_path.is_file():
        try:
            live_password = live_path.read_text(encoding="utf-8").strip()
        except OSError:
            live_password = ""
    if not live_password:
        print(f"live_secret={live_path} MISSING")
        return 2
    live_hash = sha8(live_password)
    print(f"live_secret={live_path} sha256:{live_hash}")

    ok = True
    if not env_exists:
        print(f"file={env_path} MISSING (file not found)")
        ok = False
    if not secrets_exists:
        print(f"file={secrets_path} MISSING (file not found)")
        ok = False

    for label, path, values, exists in (
        ("env", env_path, env_values, env_exists),
        ("secrets", secrets_path, secrets_values, secrets_exists),
    ):
        if not exists:
            continue
        candidates = candidate_values(values)
        print(f"file={path}")
        for key in REDIS_KEYS:
            candidate_hash = candidates[key]
            status = status_for(candidate_hash, live_hash)
            prefix = f" sha256:{candidate_hash}" if candidate_hash else ""
            print(f"  {key:<15} {status}{prefix}")
            if status != "MATCH_LIVE":
                # REDIS_PASSWORD is required in both files. REDIS_URL is
                # required in .env (the 7 services read that file); it is
                # optional in .secrets, but a present stale row still fails.
                if (
                    key == BOT_CREDENTIAL_KEY
                    or label == "env"
                    or status == "UPDATED"
                ):
                    ok = False

    # Effective values for telegram-bot: .secrets overrides .env for duplicate
    # keys, matching Compose env_file ordering (env_file: .env, .secrets).
    effective = dict(env_values)
    effective.update(secrets_values)
    effective_candidates = candidate_values(effective)
    effective_source = (
        secrets_path
        if BOT_CREDENTIAL_KEY in secrets_values
        else env_path
        if BOT_CREDENTIAL_KEY in env_values
        else None
    )
    effective_hash = effective_candidates[BOT_CREDENTIAL_KEY]
    effective_status = status_for(effective_hash, live_hash)
    prefix = f" sha256:{effective_hash}" if effective_hash else ""
    source = f" source={effective_source}" if effective_source else ""
    print(
        f"effective[telegram-bot] {BOT_CREDENTIAL_KEY} "
        f"{effective_status}{prefix}{source}"
    )
    if effective_status != "MATCH_LIVE":
        ok = False

    effective_url_hash = effective_candidates["REDIS_URL"]
    url_status = status_for(effective_url_hash, live_hash)
    url_prefix = f" sha256:{effective_url_hash}" if effective_url_hash else ""
    print(f"effective[env] REDIS_URL {url_status}{url_prefix}")
    if url_status != "MATCH_LIVE":
        ok = False

    print("RESULT=OK" if ok else "RESULT=FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
