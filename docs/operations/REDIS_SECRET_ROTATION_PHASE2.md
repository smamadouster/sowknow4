# SOWKNOW4 Redis secret rotation — Phase 2 runbook (corrected)

Phase 1 (branch `r1/redis-secret-rotation-phase1`, base `c36ae3db`) is
code/config/tests only. This runbook is documentation for the operator-run
Phase 2; it is not executed by Phase 1.

## Non-negotiable rules

- The old Redis credential is exposed in public history (SHA-256 prefix
  `7c776372`). Never restore it, never put it back into `.env`/`.secrets`,
  `redis.conf`, a wrapper, an image, or a rollback path.
- Never put a Redis password in an argv: no `redis-server --requirepass`, no
  `redis-cli -a`, no `REDISCLI_AUTH` in a host command line. Use
  `REDISCLI_AUTH="$(cat /run/secrets/redis_password)" ...` or stdin/file input.
- Never print a secret value, its length, or a full digest. Verification is
  hash-only with 8-character SHA-256 prefixes.
- Do not touch kodam containers. Do not use demo-probe-pg/Ghostshell. Do not
  delete or rotate the Docker-events log. Do not rewrite published history.

## Facts that drive the order (verified in Phase 1)

- Production HEAD `c36ae3db` and origin/master tip `316504c0` still expose the
  old fallback in public history; this branch removes it without a rewrite.
- The old production Guardian (base `c36ae3db`) has **no maintenance gate**
  (`maintenance.py` does not exist at that commit). It can restart Redis
  during rotation. It must be stopped before any Redis mutation, or replaced
  by a confirmed gated Guardian.
- The new gated Guardian mounts `/var/lib/guardian-maintenance` read-only at
  `/var/lib/guardian/maintenance` and fails closed (gate active, error logged)
  if that mount is missing/unreadable. A present mount directory with the
  flag file absent is the normal gate-off state.
- Before Phase 2, host `/run/secrets` and `/var/lib/guardian-maintenance` do
  not exist. The operator's preliminary `.env` check already returned
  `MATCH_LIVE`; do not repeat it before Phase 2.
- `telegram-bot` has `env_file: [.env, .secrets]`; `.secrets` overrides `.env`
  for duplicate keys. The bot reads `REDIS_PASSWORD` via
  `app.core.redis_url.safe_redis_url` (it ignores `REDIS_URL`). Other services
  use Compose interpolation `${REDIS_PASSWORD}` from `.env`. Both files must
  therefore carry the new value.

### Maintenance-gate semantics (fail closed)

- Readable regular flag file present -> gate active (`True`).
- Flag mount directory present, flag file simply absent -> normal gate-off
  (`False`).
- Flag mount directory/path missing, not a directory, or unreadable, or the
  flag entry is not a regular readable file, or any unexpected error ->
  gate active (`True`) and event `maintenance.gate_fail_closed` is logged.
- Health checks and alerting keep running; all mutating heal paths (v1
  auto-heal, v2 plugin/runbook execution, network/nftables heals, container
  and memory restarts, `/gheal`) are blocked while the gate is active.

## Host staging (do not print values)

Run as root while the old Redis container (`sowknow-redis`) is still running.
The root-only helper below:

- reads the running container's Redis argv with `docker inspect` and drops
  `--requirepass` (the old credential is used only in memory/stdin for
  `CONFIG GET` and is never printed or put in host argv);
- reads the live value of every remaining Redis directive with
  `REDISCLI_AUTH` read from stdin, so the password is not in argv;
- renders `/run/secrets/redis.conf` from those preserved settings plus the
  newly staged `/run/secrets/redis_password` (96 lowercase hex, generated
  once and reused, and rejected if it is the exposed legacy `7c776372`
  credential);
- verifies, before any Redis recreation, that every staged non-secret
  directive still equals the running server's value and that `requirepass`
  equals `/run/secrets/redis_password`.

`--stage` writes both files; `--verify` performs only the pre-recreation
settings/password consistency check. The helper never prints a password or
the old credential.

```sh
# 1. Gate ON directory/file BEFORE any new gated Guardian starts.
install -d -o root -g root -m 0755 /var/lib/guardian-maintenance
install -o root -g root -m 0644 /dev/null \
  /var/lib/guardian-maintenance/redis-rotation.flag

# 2. Host secrets directory and root-only staging helper (no secrets in it).
install -d -o root -g root -m 0755 /run/secrets
install -m 0700 -o root -g root /dev/null /root/stage-redis-secret.py
cat > /root/stage-redis-secret.py <<'PY'
#!/usr/bin/env python3
"""Stage and verify the host Redis secret/config without printing values."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

CONTAINER = "sowknow-redis"
SECRETS_DIR = Path("/run/secrets")
PASSWORD_FILE = SECRETS_DIR / "redis_password"
CONFIG_FILE = SECRETS_DIR / "redis.conf"
LEGACY_PREFIX = "7c776372"
ALLOWED_DIRECTIVES = {
    "appendonly",
    "appendfilename",
    "appendfsync",
    "auto-aof-rewrite-percentage",
    "auto-aof-rewrite-min-size",
    "aof-use-rdb-preamble",
    "save",
    "dir",
    "dbfilename",
    "maxmemory",
    "maxmemory-policy",
    "maxmemory-samples",
    "timeout",
    "tcp-keepalive",
    "databases",
    "no-appendfsync-on-rewrite",
}


def fail(message: str) -> None:
    raise SystemExit("redis-staging: " + message)


def inspect_state() -> dict:
    proc = subprocess.run(
        ["docker", "inspect", CONTAINER],
        text=True,
        capture_output=True,
        timeout=20,
    )
    if proc.returncode != 0:
        fail("cannot inspect running Redis container")
    try:
        return json.loads(proc.stdout)[0]
    except (ValueError, IndexError):
        fail("invalid docker inspect output")


def parse_current(state: dict) -> tuple[dict[str, str], str]:
    cmd = state.get("Config", {}).get("Cmd") or []
    directives: dict[str, str] = {}
    old_password = ""
    i = 0
    while i < len(cmd):
        token = cmd[i]
        if not token.startswith("--"):
            i += 1
            continue
        if "=" in token:
            key, value = token[2:].split("=", 1)
            i += 1
        else:
            key = token[2:]
            if i + 1 >= len(cmd):
                fail("cannot parse current Redis argv")
            value = cmd[i + 1]
            i += 2
        key = key.lower()
        if key == "requirepass":
            old_password = value
            continue
        if key not in ALLOWED_DIRECTIVES:
            fail("unsupported current Redis option: " + key)
        directives[key] = value
    if not old_password:
        for entry in state.get("Config", {}).get("Env") or []:
            if entry.startswith("REDIS_PASSWORD="):
                old_password = entry.split("=", 1)[1]
                break
    if not old_password:
        fail("cannot locate current Redis credential")
    return directives, old_password


def live_config(old_password: str, keys: set[str]) -> dict[str, str]:
    if not keys:
        return {}
    script = (
        'IFS= read -r P; export REDISCLI_AUTH="$P"; '
        'exec redis-cli --no-auth-warning --raw CONFIG GET "$@"'
    )
    proc = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "sh", "-c", script, "sh", *sorted(keys)],
        input=old_password + "\n",
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        fail("CONFIG GET failed against the running Redis")
    lines = proc.stdout.splitlines()
    if len(lines) != 2 * len(keys):
        fail("unexpected CONFIG GET output")
    live: dict[str, str] = {}
    for i in range(0, len(lines), 2):
        live[lines[i]] = lines[i + 1]
    return live


def render_conf(live: dict[str, str], new_password: str) -> str:
    lines: list[str] = []
    for key in sorted(live):
        value = live[key]
        if key == "save":
            if value.strip():
                parts = value.split()
                if len(parts) % 2:
                    fail("unexpected save value")
                for i in range(0, len(parts), 2):
                    lines.append(f"save {parts[i]} {parts[i + 1]}")
            else:
                lines.append('save ""')
            continue
        if not value:
            fail("empty value for current Redis setting: " + key)
        lines.append(f"{key} {value}")
    lines.append("requirepass " + new_password)
    return "\n".join(lines) + "\n"


def parse_conf(text: str) -> tuple[dict[str, str], list[str]]:
    directives: dict[str, str] = {}
    requirepass: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            fail("malformed staged Redis config line")
        key, value = parts[0].lower(), parts[1].strip()
        if key == "requirepass":
            requirepass.append(value)
            continue
        if key not in ALLOWED_DIRECTIVES:
            fail("unexpected directive in staged Redis config: " + key)
        if key == "save":
            if value == '""':
                directives["save"] = ""
            else:
                directives["save"] = (
                    directives.get("save", "") + " " + value
                ).strip()
            continue
        directives[key] = value
    return directives, requirepass


def read_password(create: bool) -> str:
    if PASSWORD_FILE.is_symlink():
        fail("redis_password must not be a symlink")
    if PASSWORD_FILE.exists():
        if not PASSWORD_FILE.is_file():
            fail("redis_password is not a regular file")
        value = PASSWORD_FILE.read_text(encoding="utf-8").strip()
    else:
        value = ""
    if not value and create:
        value = secrets.token_hex(48)
    if not value:
        fail("redis_password is missing or empty")
    if not re.fullmatch(r"[0-9a-f]{96}", value):
        fail("redis_password must be 96 lowercase hex characters")
    if hashlib.sha256(value.encode("utf-8")).hexdigest().startswith(LEGACY_PREFIX):
        fail("refusing the exposed legacy Redis credential")
    return value


def atomic_write(path: Path, text: str) -> None:
    if path.is_symlink():
        fail(path.name + " must not be a symlink")
    if path.exists() and not path.is_file():
        fail(path.name + " is not a regular file")
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chown(tmp, 0, 0)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def check_root_0600(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        fail(path.name + " must be a regular file")
    st = path.stat()
    if st.st_uid != 0 or st.st_gid != 0 or (st.st_mode & 0o777) != 0o600:
        fail(path.name + " must be root:root 0600")


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "--stage"
    if mode not in ("--stage", "--verify"):
        fail("usage: stage-redis-secret.py [--stage|--verify]")

    if SECRETS_DIR.is_symlink():
        fail("/run/secrets must not be a symlink")
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    if not SECRETS_DIR.is_dir():
        fail("/run/secrets must be a directory")
    os.chown(SECRETS_DIR, 0, 0)
    os.chmod(SECRETS_DIR, 0o755)

    state = inspect_state()
    directives, old_password = parse_current(state)
    live = live_config(old_password, set(directives))
    if set(live) != set(directives):
        fail("CONFIG GET did not return every current Redis setting")

    if mode == "--stage":
        password = read_password(create=True)
        atomic_write(PASSWORD_FILE, password + "\n")
        atomic_write(CONFIG_FILE, render_conf(live, password))
    check_root_0600(PASSWORD_FILE)
    check_root_0600(CONFIG_FILE)
    password = read_password(create=False)
    staged, requirepass = parse_conf(CONFIG_FILE.read_text(encoding="utf-8"))
    if len(requirepass) != 1 or not requirepass[0]:
        fail("redis.conf must contain exactly one non-empty requirepass")
    if requirepass[0] != password:
        fail("redis_password and redis.conf requirepass do not match")
    if staged != live:
        fail("staged Redis settings do not match the running server")
    print(f"settings_preserved={len(live)} password_file_consistent=yes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
PY

# 3. Stage password + config atomically and verify settings preservation
#    against the still-running old Redis (old credential stays in memory/stdin).
python3 /root/stage-redis-secret.py --stage
```

The redis entrypoint wrapper validates both files are root-owned regular files
mode 0600, copies `redis.conf` into the private tmpfs `/run/sowknow-redis`
(mode 0600, redis uid 999 / gid 1000), and drops privileges with `setpriv`.
No secret enters the server argv or environment.

### Persist the credential across reboots (mandatory)

`/run` is a tmpfs, so both staged files disappear at reboot and the Redis
entrypoint then refuses to start. A root-only copy in `/etc/sowknow/secrets` is
restored to `/run/secrets` by systemd-tmpfiles, which runs before
`docker.service`. The rule never overwrites an existing live file.

Install the rule once, from the repository root:

```sh
install -o root -g root -m 0644 docker/redis/sowknow-redis-secrets.tmpfiles.conf \
  /etc/tmpfiles.d/sowknow-redis-secrets.conf
```

Refresh the copy after **every** rotation, as soon as step 4 has proved the new
credential. A stale copy would bring the previous credential back at the next
reboot and lock out every client:

```sh
install -d -o root -g root -m 0700 /etc/sowknow /etc/sowknow/secrets
for f in redis_password redis.conf; do
  install -o root -g root -m 0600 "/run/secrets/$f" "/etc/sowknow/secrets/$f"
  cmp "/run/secrets/$f" "/etc/sowknow/secrets/$f" && echo "$f persisted"
done
```

## Corrected nine-step sequence

1. **Deploy approved Phase 1 commit + stage `/run/secrets` and the host flag
   directory.** Stage the gate and host files as above first. Deploy the
   approved compose/wrapper/Guardian commit to production without recreating
   services yet. Keep the dirty `scripts/backup.sh` and
   `scripts/backup-full.sh` untouched.
2. **Build the new patched Guardian image** from the approved commit
   (`docker compose ... build guardian-hc`). Do not start the old image with
   the rotation in progress.
3. **Stop the old Guardian (or start a confirmed gated Guardian) with the gate
   ON.** The old image has no gate, so stopping it before any Redis mutation is
   mandatory. If starting the new Guardian now, confirm it is the new image
   and that the flag file is visible through the read-only mount. If that
   confirmation is not available, keep Guardian stopped through step 7.
4. **Verify settings, then recreate Redis** with the host secret/config and
   wrapper. Immediately before recreating, run
   `python3 /root/stage-redis-secret.py --verify`; it must print
   `settings_preserved=<n> password_file_consistent=yes` and exit 0 (a
   non-zero exit is a stop condition because a live setting or the staged
   password/config pair drifted). Then
   `docker compose ... up -d --force-recreate redis`. Prove, without
   printing values:
   - new credential accepted:
     `docker exec sowknow-redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_password)" redis-cli --no-auth-warning ping'` → `PONG`;
   - unauthenticated rejected:
     `docker exec sowknow-redis redis-cli --no-auth-warning ping` → `NOAUTH`;
   - old `7c776372` rejected: stash the old value in a root-only 0600 temp file
     before updating `.env` (read it from the pre-rotation config/env without
     printing), then
     `docker exec -i sowknow-redis sh -c 'IFS= read -r P; REDISCLI_AUTH="$P" redis-cli --no-auth-warning ping' < /root/.old_redis_password`
     → `WRONGPASS`; delete the temp file afterwards.
5. **Update `.env` and `.secrets` and verify together** with the hash-only
   checker. The updater below reads the new value from
   `/run/secrets/redis_password`, replaces `REDIS_PASSWORD` in both files
   (adding it to `.secrets` if absent), and updates any `REDIS_URL` password
   component; it preserves each file's mode and owner and prints only paths.
   ```sh
   python3 - <<'PY'
   import os, stat, tempfile
   from pathlib import Path
   from urllib.parse import quote, urlsplit, urlunsplit

   new = Path("/run/secrets/redis_password").read_text(encoding="utf-8").strip()
   if not new:
       raise SystemExit("empty new redis password file")
   prod = Path("/home/development/src/active/sowknow4")
   for name in (".env", ".secrets"):
       path = prod / name
       st = path.stat()
       out = []
       seen = False
       for line in path.read_text(encoding="utf-8").splitlines():
           prefix, body = "", line
           if body.startswith("export "):
               prefix, body = "export ", body[len("export "):]
           if body.startswith("REDIS_PASSWORD="):
               out.append(prefix + "REDIS_PASSWORD=" + new)
               seen = True
           elif body.startswith("REDIS_URL="):
               raw = body.split("=", 1)[1].strip()
               parts = urlsplit(raw)
               if parts.netloc and "@" in parts.netloc:
                   userinfo, hostinfo = parts.netloc.rsplit("@", 1)
                   user = userinfo.split(":", 1)[0]
                   netloc = (user + ":" if user else ":") + quote(new, safe="") + "@" + hostinfo
                   out.append(prefix + "REDIS_URL=" + urlunsplit(
                       (parts.scheme, netloc, parts.path, parts.query, parts.fragment)))
               else:
                   out.append(line)
           else:
               out.append(line)
       if not seen:
           out.append("REDIS_PASSWORD=" + new)
       fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
       try:
           with os.fdopen(fd, "w", encoding="utf-8") as fh:
               fh.write("\n".join(out) + "\n")
           os.chmod(tmp, stat.S_IMODE(st.st_mode))
           try:
               os.chown(tmp, st.st_uid, st.st_gid)
           except PermissionError:
               pass
           os.replace(tmp, path)
       except Exception:
           try:
               os.unlink(tmp)
           except OSError:
               pass
           raise
       print("updated " + str(path))
   PY

   cd /home/development/src/active/sowknow4
   python3 scripts/verify_redis_env.py \
     --env-file /home/development/src/active/sowknow4/.env \
     --secrets-file /home/development/src/active/sowknow4/.secrets \
     --live-secret /run/secrets/redis_password \
     --require-in-both
   ```
   Expected: every present credential row is `MATCH_LIVE`, the effective
   `telegram-bot` `REDIS_PASSWORD` row is `MATCH_LIVE`, and `RESULT=OK`. Any
   `UPDATED` or `MISSING` is a stop condition. `NOT_SET` is normal for `REDIS_URL`. The checker prints only
   8-character SHA-256 prefixes (never values, lengths, or full digests).
6. **Recreate the 9 Redis-credential SOWKNOW client services**:
   `backend`, `celery-light`, `celery-entities`, `celery-articles`,
   `celery-heavy`, `celery-collections`, `celery-beat`, `telegram-bot`,
   `guardian-hc`. If Guardian was kept stopped in step 3, start the confirmed
   gated new Guardian now. Keep the gate ON throughout. Count basis: eight
   services use Redis credentials from env files (the five celery workers,
   backend, celery-beat, telegram-bot; telegram-bot also reads `.secrets`),
   plus `guardian-hc`, which reaches Redis through its probes and `docker
   exec`. Reconcile against the operator's plan list before recreating if it
   differs.
7. **Verify**: all 9 services healthy; zero new `-a` lines in a bounded
   `tail -n 200 /var/log/sowknow-docker-events.log` (count only, never print
   raw event lines); host `/run/secrets/redis_password` and `redis.conf` still
   root-owned 0600; kodam containers untouched (compare their pre-rotation
   inspect state; do not operate on them).
8. **Hold 15–30 minutes**, then disable the gate by removing only the flag
   file (`rm -f /var/lib/guardian-maintenance/redis-rotation.flag`). Keep the
   directory and read-only mount present: with the mount present and flag
   absent, the gate returns to normal disabled behavior. Never remove the
   mount directory to turn maintenance off (missing mount fails closed).
9. **Hard rollback rule**: never restore the old `7c776372` credential. Any
   rollback rotates to a fresh credential; code rollback must not reintroduce
   `--requirepass` argv, `redis-cli -a`, or the old fallback. If Redis is
   unhealthy, keep the gate ON and roll forward with a new secret.

## Completion record

- **2026-12-21 — rotation executed.** Live credential prefix `4ef11f55`;
  `7c776372` rejected and never restored. Gate disabled after a 20-minute hold.
- **"9 clients" (step 6) means 8 + 1:** eight env-credential services were
  recreated. `guardian-hc` was already the new gated container and holds no
  Redis env credential, so it was deliberately not recreated.
- **2026-12-22 — re-verified.** Unauthenticated access gets `NOAUTH`, the live
  secret gets `PONG`, and the effective `REDIS_PASSWORD` matches live in 8/8
  containers. `REDIS_URL` matches in 7/7; `telegram-bot` has none by design.
- **Gate 2 accepted 2026-12-22: checker `RESULT=OK`.** It first returned `FAIL`
  only because it required `REDIS_URL` in `.env`. That requirement was wrong:
  Compose builds all seven service URLs from `REDIS_PASSWORD`. The operator
  approved correcting the rule. A `REDIS_URL` that is set must still match.
- **Reboot persistence was missing** from the original procedure and was added
  on 2026-12-22. The restore was tested on a scratch path, not by a real reboot.
- **Restarts after the hold came from Guardian**, per `guardian_heal_audit`, not
  from external automation. Guardian restarted Redis on one failed TCP probe; it
  now needs three, and the audit records the reason and the true outcome.
