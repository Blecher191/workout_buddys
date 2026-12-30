import sys
import time
from pathlib import Path

import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import local_db  # noqa: E402
from support import FIXTURES, Admission, AuthClient, Backend, Database, Recorder  # noqa: E402


@pytest.fixture(scope="session")
def stack():
    """The verified local stack. Every fixture that can write depends on this one."""
    return local_db.verify_target()


@pytest.fixture(scope="session")
def db(stack):
    with psycopg.connect(stack.db_url, autocommit=True) as connection:
        # Last check before any write: the server we reached is the one inside our container.
        reached = connection.execute(
            "select system_identifier from pg_control_system()"
        ).fetchone()[0]
        if str(reached) != local_db.container_system_identifier():
            raise local_db.UnsafeTargetError("DB_URL does not reach this project's container.")
        yield Database(connection, stack.db_url)


@pytest.fixture(scope="session")
def http():
    # trust_env=False: never send local traffic through a proxy.
    with httpx2.Client(trust_env=False, timeout=30, follow_redirects=False) as client:
        yield client


@pytest.fixture
def admission(db):
    """Invitations for synthetic people. They and their accounts are removed after the test."""
    db.delete_test_users()
    yield Admission(db)
    db.delete_test_users()


@pytest.fixture
def auth(stack, http, admission):
    return AuthClient(stack, http, admission)


@pytest.fixture
def backend_env(stack, monkeypatch):
    """Point the application at the verified local stack, whatever a local .env file says."""
    from app.config import get_settings

    for name, value in {
        "APP_ENV": "test",
        "LOG_LEVEL": "INFO",
        "SUPABASE_URL": stack.api_url,
        "SUPABASE_PUBLISHABLE_KEY": stack.anon_key,
        "LOGIN_MIN_SECONDS": "0.5",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def backend(backend_env, admission):
    """The real application, talking to the real local Auth and Data APIs."""
    from app.main import create_app

    recorder = Recorder()
    app = create_app(recorder)
    with TestClient(app) as client:
        yield Backend(app, client, recorder)


@pytest.fixture
def notes(db, stack, http):
    """A throwaway table with an owner-only policy, reachable through the real Data API."""
    db.execute("drop table if exists public.harness_notes")
    db.execute((FIXTURES / "rls_harness.sql").read_text(encoding="utf-8"))
    db.reload_api_schema()
    url = f"{stack.api_url}/rest/v1/harness_notes"
    headers = {"apikey": stack.anon_key, "Authorization": f"Bearer {stack.service_role_key}"}
    deadline = time.monotonic() + 15
    while http.get(url, headers=headers).status_code != 200:
        assert time.monotonic() < deadline, "the Data API did not pick up the test table"
        time.sleep(0.1)
    yield "harness_notes"
    db.execute("drop table if exists public.harness_notes")
    db.reload_api_schema()
