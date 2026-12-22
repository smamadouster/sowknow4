"""Phase 1 (Redis rotation) script-level tests.

These tests use dummy credentials and temp files only. They do not read
production .env/.secrets files, do not start containers, and do not use the
network.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKER = REPO_ROOT / "scripts" / "verify_redis_env.py"
UNBLOCK = REPO_ROOT / "scripts" / "unblock_pipeline.py"
WRAPPER = REPO_ROOT / "docker" / "redis" / "redis-entrypoint.sh"


def _run_checker(tmp_path: Path, env_text: str, secrets_text: str, live_text: str | None,
                 *extra: str) -> subprocess.CompletedProcess:
    env_path = tmp_path / ".env"
    secrets_path = tmp_path / ".secrets"
    live_path = tmp_path / "live_secret"
    env_path.write_text(env_text, encoding="utf-8")
    secrets_path.write_text(secrets_text, encoding="utf-8")
    args = [sys.executable, str(CHECKER), "--env-file", str(env_path),
            "--secrets-file", str(secrets_path), "--live-secret", str(live_path),
            *extra]
    if live_text is not None:
        live_path.write_text(live_text, encoding="utf-8")
    return subprocess.run(args, capture_output=True, text=True, timeout=20)


def _assert_hash_only(output: str, *raw_values: str) -> None:
    for raw in raw_values:
        assert raw not in output
    assert not re.search(r"[0-9a-f]{64}", output)


def test_checker_reports_match_and_updated_and_effective_bot_value(tmp_path):
    proc = _run_checker(
        tmp_path,
        "REDIS_PASSWORD=dummy-old-value-111\n",
        "REDIS_PASSWORD=dummy-new-value-222\n",
        "dummy-new-value-222\n",
    )
    assert proc.returncode == 1
    assert re.search(r"REDIS_PASSWORD\s+UPDATED", proc.stdout)
    assert re.search(r"REDIS_PASSWORD\s+MATCH_LIVE", proc.stdout)
    assert "effective[telegram-bot] REDIS_PASSWORD MATCH_LIVE" in proc.stdout
    assert "RESULT=FAIL" in proc.stdout
    _assert_hash_only(proc.stdout, "dummy-old-value-111", "dummy-new-value-222")


def test_checker_passes_only_when_all_present_rows_match_live(tmp_path):
    proc = _run_checker(
        tmp_path,
        "REDIS_PASSWORD=dummy-new-value-222\n"
        "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
        "REDIS_PASSWORD=dummy-new-value-222\n"
        "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
        "dummy-new-value-222\n",
        "--require-in-both",
    )
    assert proc.returncode == 0
    assert proc.stdout.count("MATCH_LIVE") >= 3
    assert "RESULT=OK" in proc.stdout
    _assert_hash_only(proc.stdout, "dummy-new-value-222")


def test_checker_accepts_unset_redis_url(tmp_path):
    """Compose builds REDIS_URL from REDIS_PASSWORD, so neither file needs it."""
    proc = _run_checker(
        tmp_path,
        "REDIS_PASSWORD=dummy-new-value-222\n",
        "REDIS_PASSWORD=dummy-new-value-222\n",
        "dummy-new-value-222\n",
    )
    assert proc.returncode == 0
    assert re.search(r"REDIS_URL\s+NOT_SET", proc.stdout)
    assert "RESULT=OK" in proc.stdout
    _assert_hash_only(proc.stdout, "dummy-new-value-222")


@pytest.mark.parametrize("bad_url", [
    "REDIS_URL=redis://:dummy-old-value-111@redis:6379/0\n",  # stale
    "REDIS_URL=redis://redis:6379/0\n",  # no credential
    "REDIS_URL=\n",  # empty
])
@pytest.mark.parametrize("in_secrets", [False, True])
def test_checker_rejects_bad_redis_url_when_set(tmp_path, bad_url, in_secrets):
    password = "REDIS_PASSWORD=dummy-new-value-222\n"
    proc = _run_checker(
        tmp_path,
        password + ("" if in_secrets else bad_url),
        password + (bad_url if in_secrets else ""),
        "dummy-new-value-222\n",
    )
    assert proc.returncode == 1
    assert "RESULT=FAIL" in proc.stdout


def test_compose_derives_every_redis_url_from_redis_password():
    """The premise that makes REDIS_URL optional in the env files."""
    text = (REPO_ROOT / "docker-compose.production.yml").read_text(encoding="utf-8")
    urls = re.findall(r"^\s*-?\s*REDIS_URL\s*[=:]\s*(.+)$", text, re.M)
    assert len(urls) == 7
    assert all("${REDIS_PASSWORD" in url for url in urls)


@pytest.mark.parametrize(
    "env_text, secrets_text, expected",
    [
        (
            "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
            "REDIS_PASSWORD=dummy-new-value-222\n"
            "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
            r"REDIS_PASSWORD\s+MISSING",
        ),
        (
            "REDIS_PASSWORD=dummy-new-value-222\n"
            "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
            "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
            r"REDIS_PASSWORD\s+MISSING",
        ),
        (
            "REDIS_PASSWORD=dummy-old-value-111\n"
            "REDIS_URL=redis://:dummy-old-value-111@redis:6379/0\n",
            "REDIS_PASSWORD=dummy-new-value-222\n"
            "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
            r"REDIS_PASSWORD\s+UPDATED",
        ),
        (
            "REDIS_PASSWORD=dummy-new-value-222\n"
            "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
            "REDIS_PASSWORD=dummy-old-value-111\n"
            "REDIS_URL=redis://:dummy-old-value-111@redis:6379/0\n",
            r"REDIS_PASSWORD\s+UPDATED",
        ),
    ],
)
def test_checker_fails_closed_on_missing_or_stale_password(
    tmp_path, env_text, secrets_text, expected
):
    proc = _run_checker(
        tmp_path, env_text, secrets_text, "dummy-new-value-222\n"
    )
    assert proc.returncode == 1
    assert re.search(expected, proc.stdout)
    assert "RESULT=FAIL" in proc.stdout
    _assert_hash_only(
        proc.stdout, "dummy-old-value-111", "dummy-new-value-222"
    )


def test_checker_allows_missing_redis_url_in_secrets_when_env_matches(tmp_path):
    proc = _run_checker(
        tmp_path,
        "REDIS_PASSWORD=dummy-new-value-222\n"
        "REDIS_URL=redis://:dummy-new-value-222@redis:6379/0\n",
        "REDIS_PASSWORD=dummy-new-value-222\n",
        "dummy-new-value-222\n",
    )
    assert proc.returncode == 0
    assert re.search(r"REDIS_URL\s+NOT_SET", proc.stdout)
    assert "effective[env] REDIS_URL MATCH_LIVE" in proc.stdout
    assert "RESULT=OK" in proc.stdout
    _assert_hash_only(proc.stdout, "dummy-new-value-222")


def test_checker_reports_missing_and_requires_presence_in_both_files(tmp_path):
    proc = _run_checker(
        tmp_path,
        "# no redis key here\n",
        "REDIS_PASSWORD=dummy-new-value-222\n",
        "dummy-new-value-222\n",
        "--require-in-both",
    )
    assert proc.returncode == 1
    assert re.search(r"REDIS_PASSWORD\s+MISSING", proc.stdout)
    assert "effective[telegram-bot] REDIS_PASSWORD MATCH_LIVE" in proc.stdout
    assert "RESULT=FAIL" in proc.stdout


def test_checker_supports_percent_encoded_password_in_redis_url(tmp_path):
    proc = _run_checker(
        tmp_path,
        "REDIS_PASSWORD=p@ss-dummy\n"
        "REDIS_URL=redis://:p%40ss-dummy@redis:6379/0\n",
        "REDIS_PASSWORD=p@ss-dummy\n"
        "REDIS_URL=redis://:p%40ss-dummy@redis:6379/0\n",
        "p@ss-dummy\n",
        "--require-in-both",
    )
    assert proc.returncode == 0
    assert re.search(r"REDIS_URL\s+MATCH_LIVE", proc.stdout)
    assert "effective[env] REDIS_URL MATCH_LIVE" in proc.stdout
    _assert_hash_only(proc.stdout, "p@ss-dummy", "p%40ss-dummy")


def test_checker_exit_2_when_live_secret_missing(tmp_path):
    proc = _run_checker(
        tmp_path,
        "REDIS_PASSWORD=dummy-new-value-222\n",
        "REDIS_PASSWORD=dummy-new-value-222\n",
        None,
    )
    assert proc.returncode == 2
    assert "live_secret=" in proc.stdout
    assert "MISSING" in proc.stdout


def _clean_unblock_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("REDIS_PASSWORD", "REDIS_PASSWORD_FILE")}
    env.update(overrides)
    return env


def test_unblock_pipeline_fails_closed_with_env_and_file_absent(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(UNBLOCK)],
        env=_clean_unblock_env(),
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode != 0
    assert "refusing to fall back to a hardcoded credential" in proc.stderr
    assert "ModuleNotFoundError" not in proc.stderr


def test_unblock_pipeline_fails_closed_with_missing_password_file(tmp_path):
    missing = tmp_path / "absent-password-file"
    proc = subprocess.run(
        [sys.executable, str(UNBLOCK)],
        env=_clean_unblock_env(REDIS_PASSWORD_FILE=str(missing)),
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode != 0
    assert "refusing to fall back to a hardcoded credential" in proc.stderr


def test_unblock_pipeline_fails_closed_with_empty_password_file(tmp_path):
    empty = tmp_path / "empty-password-file"
    empty.write_text("", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(UNBLOCK)],
        env=_clean_unblock_env(REDIS_PASSWORD_FILE=str(empty)),
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode != 0
    assert "refusing to fall back to a hardcoded credential" in proc.stderr


def _prepare_wrapper(tmp_path: Path, config_text: str):
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    password_file = secrets_dir / "redis_password"
    password_file.write_text("dummy-password-file-value\n", encoding="utf-8")
    config_file = secrets_dir / "redis.conf"
    config_file.write_text(config_text, encoding="utf-8")
    for secret in (password_file, config_file):
        secret.chmod(0o600)
    wrapper_text = WRAPPER.read_text(encoding="utf-8")
    wrapper_text = wrapper_text.replace(
        "/run/secrets/redis_password", str(password_file)
    )
    wrapper_text = wrapper_text.replace(
        "/run/secrets/redis.conf", str(config_file)
    )
    wrapper_text = wrapper_text.replace(
        "/run/sowknow-redis", str(runtime_dir)
    )
    wrapper = tmp_path / "redis-entrypoint.sh"
    wrapper.write_text(wrapper_text, encoding="utf-8")
    wrapper.chmod(0o755)
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    marker = tmp_path / "setpriv-invoked"
    stub = stub_dir / "setpriv"
    stub.write_text(
        "#!/bin/sh\n"
        'printf "invoked\\n" > "$SETPRIV_STUB_MARKER"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return wrapper, runtime_dir / "redis.conf", marker, stub_dir


def _run_wrapper(tmp_path: Path, config_text: str):
    wrapper, runtime_config, marker, stub_dir = _prepare_wrapper(
        tmp_path, config_text
    )
    env = os.environ.copy()
    env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"
    env["SETPRIV_STUB_MARKER"] = str(marker)
    proc = subprocess.run(
        ["/bin/sh", str(wrapper)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return proc, runtime_config, marker


@pytest.mark.skipif(
    os.geteuid() != 0,
    reason="redis-entrypoint requires starting as root (uid 0)",
)
@pytest.mark.parametrize(
    "config_text",
    [
        "port 6379\n",
        "requirepass\n",
        "requirepass    \n",
        'requirepass ""\n',
        "requirepass ''\n",
        'requirepass "   "\n',
        "requirepass '   '\n",
    ],
)
def test_wrapper_rejects_missing_or_empty_requirepass(
    tmp_path: Path, config_text: str
) -> None:
    proc, runtime_config, marker = _run_wrapper(tmp_path, config_text)
    assert proc.returncode != 0
    assert not runtime_config.exists()
    assert not marker.exists()


@pytest.mark.skipif(
    os.geteuid() != 0,
    reason="redis-entrypoint requires starting as root (uid 0)",
)
@pytest.mark.parametrize(
    "config_text",
    [
        "requirepass dummy-unquoted-value\n",
        'requirepass "dummy-quoted-value"\n',
    ],
)
def test_wrapper_accepts_non_empty_requirepass(
    tmp_path: Path, config_text: str
) -> None:
    proc, runtime_config, marker = _run_wrapper(tmp_path, config_text)
    assert proc.returncode == 0
    assert runtime_config.exists()
    assert (runtime_config.stat().st_mode & 0o777) == 0o600
    assert marker.exists()
