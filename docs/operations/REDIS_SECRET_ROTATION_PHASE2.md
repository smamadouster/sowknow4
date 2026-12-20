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

Set the source config path used by the old Redis (`SRC_REDIS_CONF` = the
currently deployed root-only config source; never print it). Run as root.

```sh
# 1. Gate ON directory/file BEFORE any new gated Guardian starts.
install -d -o root -g root -m 0755 /var/lib/guardian-maintenance
install -o root -g root -m 0644 /dev/null \
  /var/lib/guardian-maintenance/redis-rotation.flag

# 2. Host secrets directory.
install -d -o root -g root -m 0755 /run/secrets
umask 077

# New credential written directly to a root-only file: no stdout, no argv.
openssl rand -hex 48 > /run/secrets/redis_password
chown root:root /run/secrets/redis_password
chmod 0600 /run/secrets/redis_password

# Render the full Redis config from the current config, replacing only the
# requirepass line. All other Redis settings (appendonly, maxmemory, policy,
# etc.) are preserved. The password is read from a file into a shell variable;
# it is never echoed or passed as an argument to an external command.
IFS= read -r NEW_REDIS_PASSWORD < /run/secrets/redis_password
{
  grep -v '^[[:space:]]*requirepass[[:space:]]' "$SRC_REDIS_CONF"
  printf 'requirepass %s\n' "$NEW_REDIS_PASSWORD"
} > /run/secrets/redis.conf
unset NEW_REDIS_PASSWORD
chown root:root /run/secrets/redis.conf
chmod 0600 /run/secrets/redis.conf
```

The redis entrypoint wrapper validates both files are root-owned regular files
mode 0600, copies `redis.conf` into the private tmpfs `/run/sowknow-redis`
(mode 0600, redis uid 999 / gid 1000), and drops privileges with `setpriv`.
No secret enters the server argv or environment.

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
4. **Recreate Redis** with the host secret/config and wrapper
   (`docker compose ... up -d --force-recreate redis`). Then prove, without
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
   `UPDATED` or `MISSING` is a stop condition. The checker prints only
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
