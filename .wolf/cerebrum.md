# Cerebrum

> OpenWolf's learning memory. Updated automatically as the AI learns from interactions.
> Do not edit manually unless correcting an error.
> Last updated: 2026-04-05

## User Preferences

<!-- How the user likes things done. Code style, tools, patterns, communication. -->

## Key Learnings

- **Project:** sowknow4
- **Description:** [![Docker Compliance](https://github.com/anomalyco/sowknow4/actions/workflows/docker-compliance.yml/badge.svg)](https://github.com/anomalyco/sowknow4/actions/workflows/docker-compliance.yml)

## Do-Not-Repeat

<!-- Mistakes made and corrected. Each entry prevents the same mistake recurring. -->
<!-- Format: [YYYY-MM-DD] Description of what went wrong and what to do instead. -->
- [2026-04-07] NEVER use AsyncSessionLocal inside Celery tasks with asyncio.run(). The module-level async engine's connection pool binds to the first event loop; subsequent asyncio.run() calls create new loops → "Future attached to different loop". Use sync SessionLocal for DB ops, only asyncio.run() for HTTP calls.
- [2026-04-07] After adding columns to SQLAlchemy models, ALWAYS verify the migration was actually applied to the database (not just that alembic_version is correct). A partial migration can break every query touching that model.
- [2026-04-07] Production bind mount is /var/docker/sowknow4/backend, NOT /home/development/src/active/sowknow4/backend. Editing dev files doesn't change production. Must copy to /var/docker/sowknow4/ and clear __pycache__.
- [2026-04-10] Guardian HC plugin heals MUST go through RestartTracker. Without it, a probe bug (wrong import, missing auth) causes infinite restart loops — the container was healthy but kept being restarted every 2min because the probe kept failing.
- [2026-04-10] Guardian HC probes MUST classify their own errors. If a probe fails due to its own misconfiguration (wrong import path, missing credentials), it must return needs_healing=False — otherwise Guardian will restart a healthy container in a futile loop. Check stderr for ModuleNotFoundError/ImportError, stdout for NOAUTH.
- [2026-04-10] When writing `docker exec ... python3 -c` probes against the backend container: the bind mount is ./backend:/app, so code lives at /app/app/... → always use `from app.tasks.X import Y`, never `from tasks.X import Y`.
- [2026-04-10] Guardian v2 plugin heals log `success: True/False` but the dashboard/report counted healed via `h.get("healed")` (v1 field only). All plugin heal results must be checked as: `h.get("healed") or h.get("success") is True`.
- [2026-04-11] NEVER use `--pool=prefork` with `concurrency=1` for celery-heavy. fork() doubles the ~1.3GB model in memory → RSS hits cgroup limit → OOM kill. Use `--pool=solo`: single process, model loaded once, no fork overhead. solo pool ignores `--max-tasks-per-child` (use `--max-memory-per-child` as a safety valve instead).
- [2026-04-11] NUL bytes (0x00) in OCR'd text cause PostgreSQL "string literal cannot contain NUL characters" errors during chunk insert. Always strip with `text.replace('\x00', '')` before passing to the DB.
- [2026-05-01] NEVER let the pipeline sweeper run without a dispatch cap. With a large backlog, an unbounded sweeper floods queues every 5 minutes, causing embed-server CPU saturation and celery-light memory pressure. Cap sweeper dispatches per run (default 1000) and add embed-queue backpressure (default depth 250).
- [2026-05-01] Process-alive healthchecks (`grep -q celery`) hide zombie Celery workers that lost their Redis connection. Use broker-connectivity checks (`celery inspect ping`) so Docker restarts workers that are alive but useless.
- [2026-05-01] Prefork Celery workers running OCR / whisper / LLM tasks accumulate memory fragmentation. `--max-tasks-per-child=20` forces process recycle before RSS hits the cgroup limit. This is cheaper than an OOM-kill restart loop.
- [2026-05-01] Embed-server CPU >100% is usually a *symptom* of upstream queue flooding, not a root cause. Always check `pipeline.embed` queue depth and sweeper metrics before restarting embed-server. Restarting the victim without fixing the source just recreates the spike.
- [2026-05-18] In React useCallback, NEVER use state variables (like `isSearching`) as guard conditions — they capture stale values. Use `useRef` for values that need to be read synchronously inside async callbacks.
- [2026-05-18] Search query sanitization (_FILLER_WORDS) must be minimal — stripping common words like "is", "the", "how", "get" destroys semantic search quality for conversational queries. Only strip truly empty conversational words ("please", "show me", "find").
- [2026-05-18] SSE event parsers must NOT use `continue` after handling one field — a single SSE data line can contain multiple logical fields (stage + intent, results + total_found). Always let all field checks run.
- [2026-05-18] When two code paths serve the same feature (streaming vs non-streaming search), keep timeouts and behavior aligned. Use shared constants or at minimum document the expected values.
- [2026-12-22] /run is a tmpfs. Any secret staged under /run/secrets needs a persistent root-only copy plus a tmpfiles.d rule, or the service dies at the next reboot. Refresh the copy on every rotation.
- [2026-12-22] A new config section is not live until core.py `_init_v2` passes it to the plugin; checkers silently fall back to defaults. Test the wiring, not only the checker.
- [2026-12-22] To find who restarted a container, query `guardian_heal_audit` first, before suspecting external automation.
- [2026-12-22] One asyncpg connection runs one operation at a time. Never share a raw connection between concurrent asyncio tasks: serialise it or use a pool.

## Decision Log

<!-- Significant technical decisions with rationale. Why X was chosen over Y. -->
- [2026-04-10] Guardian HC runbook system: YAML runbooks in monitoring/guardian-hc/runbooks/ matched by check_name. Runbooks take priority over generic plugin.heal(). RunbookEngine handles exec/restart/http_check/alert/wait steps with on_success/on_failure branching. Rationale: probe bugs caused infinite restart loops — runbooks add diagnosis before destructive actions.
- [2026-04-10] Guardian HC Dockerfile: added docker-ce-cli + postgresql-client. Without these, all docker exec and psql probes silently fail (exit 127). The Docker socket was mounted but no CLI was installed — this caused silent probe failures.
- [2026-04-10] Guardian HC guardian_hc/ and runbooks/ are now bind-mounted in docker-compose.yml (:ro). This means code changes in dev are reflected after docker restart, no image rebuild needed.
