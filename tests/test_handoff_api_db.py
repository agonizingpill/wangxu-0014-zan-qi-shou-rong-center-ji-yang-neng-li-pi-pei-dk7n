"""PostgreSQL integration tests for the handoff batch store/API persistence.

Runs only when a reachable database URL is provided via ``HANDOFF_TEST_DATABASE_URL``
or ``DATABASE_URL``.  A scratch database is created on the same server and the
self-contained ``db_integration_check.py`` script runs in a subprocess (so the
application's environment-driven config is imported with the scratch URL).
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
CHECK_SCRIPT = Path(__file__).parent / "db_integration_check.py"

DB_URL = os.environ.get("HANDOFF_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="no database URL configured")


def _reachable(url: str) -> bool:
    try:
        import psycopg
        with psycopg.connect(url, connect_timeout=3):
            pass
        return True
    except Exception:
        return False


if DB_URL and not _reachable(DB_URL):
    pytest.skip("configured database is unreachable", allow_module_level=True)


def _maintenance_url(url: str, dbname: str) -> str:
    parts = urlparse(url)
    return urlunparse((parts.scheme, parts.netloc, f"/{dbname}",
                       parts.params, parts.query, parts.fragment))


@pytest.fixture(scope="module")
def scratch_db_url():
    import psycopg
    parsed = urlparse(DB_URL)
    admin_url = _maintenance_url(DB_URL, "postgres")
    db_name = f"handoff_pytest_{uuid.uuid4().hex[:12]}"
    conn = None
    try:
        try:
            conn = psycopg.connect(admin_url, autocommit=True, connect_timeout=5)
        except Exception:
            # Some servers do not expose a 'postgres' maintenance DB; try the given db.
            conn = psycopg.connect(DB_URL, autocommit=True, connect_timeout=5)
        conn.execute(f"DROP DATABASE IF EXISTS {db_name}")
        conn.execute(f"CREATE DATABASE {db_name}")
    except Exception as exc:
        pytest.skip(f"cannot create scratch database on {parsed.netloc}: {exc}")
    finally:
        if conn is not None:
            conn.close()
    scratch = urlunparse((parsed.scheme, parsed.netloc, f"/{db_name}",
                          parsed.params, parsed.query, parsed.fragment))
    yield scratch
    try:
        conn = psycopg.connect(admin_url, autocommit=True, connect_timeout=5)
        conn.execute(f"DROP DATABASE IF EXISTS {db_name}")
        conn.close()
    except Exception:
        pass


def test_db_store_crash_resume_reconcile(scratch_db_url):
    env = dict(os.environ)
    env.update({
        "DATABASE_URL": scratch_db_url,
        "REDIS_URL": env.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
        "PROJECT_ID": "handoff-pytest",
        "JWT_SECRET": "pytest-secret-key-at-least-32-characters-long",
        "PYTHONPATH": str(BACKEND_DIR) + os.pathsep + env.get("PYTHONPATH", ""),
    })
    proc = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT)], cwd=str(BACKEND_DIR),
        env=env, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    lines = [line for line in proc.stdout.strip().splitlines() if line.startswith("{")]
    result = __import__("json").loads(lines[-1])
    assert result["ok"] is True, result
    assert result["assigned"] == 600
    assert result["recovered_batch_items"] == 600
    assert result["ratio"] <= 1.05
