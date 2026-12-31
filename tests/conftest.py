"""
Test fixtures. The settings singleton is built at import time, so the environment is prepared
here before any `scraper` module is imported.

Requires a reachable PostgreSQL 16 with pgvector and a Redis (DATABASE_URL / REDIS_URL;
defaults match docker-compose run on localhost). Every test runs against a truncated database.
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile

from cryptography.fernet import Fernet

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="corpus-test-"))
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://legal:legal@localhost:5432/legal_scraper_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
# asyncpg connections are bound to the event loop that opened them; pytest-asyncio uses a
# function-scoped loop, so pooled connections must not be reused across tests.
os.environ.setdefault("DATABASE_NULL_POOL", "1")
# xdist workers use per-worker DBs; session advisory locks must serialize on postgres (see database.py).
if os.environ.get("PYTEST_XDIST_WORKER"):
    os.environ.setdefault("DB_LOCK_ON_CATALOG", "1")

from tests.xdist_db import (  # noqa: E402
    apply_worker_database_url,
    apply_worker_redis_url,
    database_name_from_url,
)

os.environ["_CORPUS_TEST_DATABASE_BASE"] = database_name_from_url(os.environ["DATABASE_URL"])
apply_worker_database_url()
apply_worker_redis_url()
os.environ["ENCRYPTION_KEY"] = os.environ.get("ENCRYPTION_KEY") or Fernet.generate_key().decode()
os.environ["ADMIN_API_KEY"] = "test-admin-key"
os.environ["SIKANDER_READER_PASSWORD"] = os.environ.get("SIKANDER_READER_PASSWORD") or "readerpw"
os.environ["CORPUS_WRITER_PASSWORD"] = os.environ.get("CORPUS_WRITER_PASSWORD") or "writerpw"
os.environ["CORPUS_API_READER_PASSWORD"] = os.environ.get("CORPUS_API_READER_PASSWORD") or "corpusapipw"
os.environ["ENVIRONMENT"] = "chambers"
os.environ["ALLOW_LOGIN_SCRAPING"] = "true"
os.environ["APP_ENV"] = "development"
os.environ["DEBUG"] = "true"
os.environ["RAW_STORAGE_PATH"] = str(_TMP / "raw")
os.environ["PDF_STORAGE_PATH"] = str(_TMP / "live")
os.environ["STATE_STORAGE_PATH"] = str(_TMP / "state")
os.environ["ARCHIVE_LOCAL_PATH"] = ""
os.environ["SGAI_API_KEY"] = ""
# Connector tests exercise every source's code, including the two retired in production.
os.environ["RETIRED_SOURCES"] = ""
os.environ["SGAI_LOCAL_LLM_BASE_URL"] = ""
os.environ["SGAI_LOCAL_LLM_MODEL"] = ""
os.environ["SGAI_DAILY_CREDIT_CAP"] = ""
os.environ["SGAI_TIMEOUT_SECONDS"] = "2"
os.environ["SGAI_MAX_RETRIES"] = "0"
os.environ["SCRAPER_DELAY_MIN"] = "0"
os.environ["SCRAPER_DELAY_MAX"] = "0"
os.environ["SCRAPER_RETRY_ATTEMPTS"] = "1"
os.environ["OPENAI_API_KEY"] = ""
os.environ["RECONNECT_SECONDS"] = "30"
os.environ["CORPUS_CHAIN_ENABLED"] = "false"  # tests that exercise the chain switch it on
os.environ["DISPATCH_DEDUPE_ENABLED"] = "false"  # tests that exercise dispatch dedupe switch it on
for k in ("PLS_USER", "PLS_PASS", "PLS_USER_B", "PLS_PASS_B"):
    os.environ.pop(k, None)
if not os.environ.get("PLAYWRIGHT_EXECUTABLE_PATH"):
    _pw_root = pathlib.Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/opt/pw-browsers"))
    _candidates = sorted(_pw_root.glob("chromium-*/chrome-linux/chrome")) + sorted(_pw_root.glob("chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"))
    if _candidates:
        os.environ["PLAYWRIGHT_EXECUTABLE_PATH"] = str(_candidates[-1])

import asyncio  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy import event as sa_event  # noqa: E402
from sqlalchemy import text  # noqa: E402

from scraper.config import settings  # noqa: E402
from scraper.database import (  # noqa: E402
    TEST_DB_ADVISORY_LOCK_ID,
    Base,
    SessionLocal,
    engine,
    init_db,
    seed_data,
)
from scraper.models import ScraperSource  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402
from tests.fixtures import FixtureServer  # noqa: E402

TMP = _TMP
_DB_FIXTURES = frozenset({"db", "source", "login_source"})
_forbid_db_checkout = False


def _title_test_file() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent / "test_na_statute_title.py"


def _skips_title_truncate(node, fixturenames) -> bool:
    """True when this test does not need a fresh database.

    The statute-title file is matched by its path, not its basename. A ``no_db``
    test that asks for ``db``, ``source``, or ``login_source`` is rejected at
    collection and does not skip isolation here.
    """
    names = set(fixturenames or ())
    if _DB_FIXTURES.intersection(names):
        return False
    path = getattr(node, "path", None)
    if path is not None and pathlib.Path(path).resolve() == _title_test_file():
        return True
    return node.get_closest_marker("no_db") is not None


def _on_db_checkout(*_args) -> None:
    if _forbid_db_checkout:
        raise AssertionError("a title test opened a database connection")


sa_event.listen(engine.sync_engine, "checkout", _on_db_checkout)

import asyncpg  # noqa: E402

_original_asyncpg_connect = asyncpg.connect


async def _guarded_asyncpg_connect(*args, **kwargs):
    """A skipped title test must not open a driver connection of its own."""
    if _forbid_db_checkout:
        raise AssertionError("a title test opened a database connection")
    return await _original_asyncpg_connect(*args, **kwargs)


asyncpg.connect = _guarded_asyncpg_connect


async def _ensure_judgment_case_hash_includes_unreported(conn) -> None:
    """Migration downgrade tests can leave a 4-column unique; B2/models require unreported in the key."""
    row = await conn.execute(
        text(
            "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
            "WHERE conname = 'uq_judgment_case_text_hash'"
        )
    )
    defn = (row.scalar() or "").lower()
    if defn and "unreported" not in defn:
        import importlib

        mig = importlib.import_module("migrations.020_judgment_case_hash_unreported_scope")
        await mig.upgrade(conn)


@pytest.fixture(scope="session", autouse=True)
def _initialised_database():
    from tests.xdist_db import (
        drop_worker_databases_best_effort,
        ensure_worker_database_exists,
    )

    db_url = os.environ["DATABASE_URL"]
    try:
        asyncio.run(ensure_worker_database_exists(db_url))
        asyncio.run(init_db())
        asyncio.run(engine.dispose())
        yield
    finally:
        asyncio.run(drop_worker_databases_best_effort(db_url))


@pytest_asyncio.fixture(autouse=True)
async def clean_db(request):
    """Truncate every table except schema_migrations, then re-seed. Per-xdist-worker DB names avoid
    cross-worker contention; session advisory lock serialises truncate+seed on the shared default DB.

    Title matrices marked ``no_db`` only call pure functions and the extractor.
    A skipped test that opens a connection fails.
    """
    global _forbid_db_checkout
    if _skips_title_truncate(request.node, request.fixturenames):
        _forbid_db_checkout = True
        try:
            yield
        finally:
            _forbid_db_checkout = False
        return
    tables = [t for t in Base.metadata.sorted_tables if t.name != "schema_migrations"]
    truncate_sql = text("TRUNCATE " + ", ".join(f'"{t.name}"' for t in tables) + " RESTART IDENTITY CASCADE")

    async def _truncate_and_seed() -> None:
        async with engine.begin() as conn:
            await conn.execute(truncate_sql)
            await _ensure_judgment_case_hash_includes_unreported(conn)
        await seed_data()

    from tests.xdist_db import xdist_worker_id

    if xdist_worker_id():
        await _truncate_and_seed()
    else:
        from tests.xdist_db import admin_database_url

        lock_engine = create_async_engine(admin_database_url(settings.DATABASE_URL), poolclass=NullPool)
        async with lock_engine.connect() as lock_conn:
            await lock_conn.execute(
                text("SELECT pg_advisory_lock(:k)"),
                {"k": TEST_DB_ADVISORY_LOCK_ID},
            )
            try:
                await _truncate_and_seed()
            finally:
                await lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:k)"),
                    {"k": TEST_DB_ADVISORY_LOCK_ID},
                )
        await lock_engine.dispose()
    from scraper.extractors.scrapegraph_base import LOCAL_BREAKER, MANAGED_BREAKER
    from scraper.security import reset_robots_cache

    MANAGED_BREAKER.reset()
    LOCAL_BREAKER.reset()
    reset_robots_cache()
    yield


@pytest_asyncio.fixture
async def db(clean_db):
    async with SessionLocal() as session:
        yield session
        await session.rollback()


@pytest_asyncio.fixture
async def source(db):
    from sqlalchemy import select

    s = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "SupremeCourt"))).scalars().first()
    s.allow_list = ["127.0.0.1", "localhost"]
    s.respect_robots = True
    await db.commit()
    return s


@pytest_asyncio.fixture
async def login_source(db):
    from sqlalchemy import select

    s = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))).scalars().first()
    s.allow_list = ["127.0.0.1", "localhost", "www.pakistanlawsite.com"]
    await db.commit()
    return s


@pytest.fixture
def fixture_server():
    srv = FixtureServer()
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture
def admin_headers():
    return {"X-API-Key": "test-admin-key"}


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from scraper.main import app

    with TestClient(app) as c:
        yield c


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Default xdist_group per test file so --dist loadgroup matches loadfile distribution."""
    for item in items:
        if item.get_closest_marker("no_db") is not None and _DB_FIXTURES.intersection(item.fixturenames):
            raise pytest.UsageError(
                f"{item.nodeid} is marked no_db and requests a database fixture"
            )
        if item.get_closest_marker("xdist_group") is not None:
            continue
        group = pathlib.Path(item.fspath).stem
        item.add_marker(pytest.mark.xdist_group(group))

@pytest.fixture(autouse=True)
def _fast_pls_account_spacing(monkeypatch):
    """Simulate the PLS spacing wait without sleeping in real time.

    The limiter stays enabled: only the wait is replaced, by moving recorded fetch times
    back as if that many seconds had passed. Pauses, caps and cool-downs remain.
    """
    from datetime import timedelta

    from sqlalchemy.exc import DBAPIError

    from scraper import pls_account_limit as account
    from scraper import pls_case_file_guard as guard

    async def _shift(db, delay, commit):
        cfg = await guard.source_config(db, lock=True)
        if account.ACCOUNT_KEY in cfg:
            state = dict(cfg[account.ACCOUNT_KEY] or {})
            shifted = []
            for value in state.get("fetches") or []:
                parsed = guard.iso(value)
                shifted.append((parsed - timedelta(seconds=delay + 0.05)).isoformat() if parsed else value)
            state["fetches"] = shifted
            await guard.write_config(db, {account.ACCOUNT_KEY: state})
        if commit:
            await db.commit()
        else:
            await db.flush()

    async def _wait(delay):
        bound = account._bound_db.get()
        try:
            async with SessionLocal() as session:
                await session.execute(text("SET LOCAL lock_timeout = '1500ms'"))
                await _shift(session, delay, True)
        except DBAPIError as exc:
            if bound is None or "lock timeout" not in str(exc).lower():
                raise
            await _shift(bound, delay, True)

    monkeypatch.setattr(account, "_spacing_wait", _wait)
    yield
