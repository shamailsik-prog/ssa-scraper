from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from scraper import pls_account_limit as account
from scraper import pls_case_file_guard as guard
from scraper.tasks.pakistanlawsite import CaseFilePaused
from tests.test_pls_empty_followup import DETAIL, _pipeline

PIPE = {
    "detail": lambda p: p.fetch_detail(DETAIL),
    "next": lambda p: p.fetch_detail("https://www.pakistanlawsite.com/Login/CitationSearch?page=2"),
    "results": lambda p: p.fetch_results({}, {}),
    "index": lambda p: p.fetch_index_surface({}),
    "advance": lambda p: p.fetch_advance_surface({}),
    "smart": lambda p: p.fetch_smart_surface({}),
    "grid_map": lambda p: p.ensure_search_map(),
    "grid_window": lambda p: p._run_citation_grid_window({}, {}),
    "download": lambda p: p.download("https://www.pakistanlawsite.com/x.pdf"),
}


async def _block(db, mode):
    now = datetime.now(timezone.utc)
    if mode == "pause":
        patch = {guard.PAUSE_KEY: (now + timedelta(hours=1)).isoformat()}
    elif mode == "cap":
        patch = {account.ACCOUNT_KEY: {
            "fetches": [(now - timedelta(seconds=200 + i)).isoformat() for i in range(60)],
            "batch_count": 60,
        }}
    else:
        patch = {account.FORCE_STOP_KEY: True}
    await guard.write_config(db, patch)
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pause", "cap", "force_stop"])
async def test_every_pipeline_path_and_session_probe_is_blocked(db, mode):
    from scraper.tasks.login_recovery import verify_stored_session

    p, calls = await _pipeline(db)
    await _block(db, mode)
    for name, call in PIPE.items():
        with pytest.raises(CaseFilePaused):
            await call(p)
    assert calls == []

    class Browser:
        async def goto(self, url, **kwargs):
            calls.append(url)
            raise AssertionError("session probe loaded PLS")

        async def close(self):
            return None

    async def factory(state, slot):
        return Browser()

    manager = SimpleNamespace(db=db, load_storage_state=lambda slot: {})
    result = await verify_stored_session(manager, SimpleNamespace(slot_number=1), factory)
    assert result["verdict"] == "skipped"
    assert calls == []


@pytest.mark.asyncio
async def test_expired_pause_reset_preserves_escalation_and_resumes(db):
    t0 = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    await guard.record_throttle(db, "HTTP 429", 3600, now=t0)
    end = t0 + timedelta(hours=1, seconds=1)
    # Harvest ticks and pipeline calls clear an expired pause before reserving.
    assert await guard.reset_expired_pause(db, now=end)
    assert await account.reserve_account_fetch("detail", now=end, wait=False) is None
    until = await guard.record_throttle(db, "HTTP 429", None, now=end + timedelta(seconds=1))
    assert guard.iso(until) == end + timedelta(seconds=1, hours=2)
    cfg = await guard.source_config(db)
    assert account.effective_rate(cfg) == 40
    assert not (cfg.get(guard.REOPEN_THROTTLE_KEY) or {}).get("stopped")


@pytest.mark.asyncio
async def test_db_configuration_overrides_defaults(db):
    now = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    await guard.write_config(db, {account.ACCOUNT_KEY: {
        "base_rate_per_hour": 60,
        "min_spacing_seconds": 90,
        "cooldown_every": 2,
        "cooldown_minutes": 20,
    }})
    await db.commit()
    assert await account.reserve_account_fetch("detail", now=now, wait=False) is None
    blocked = await account.reserve_account_fetch("detail", now=now + timedelta(seconds=60), wait=False)
    assert blocked and blocked["reason"] == "account spacing"
    assert await account.reserve_account_fetch("detail", now=now + timedelta(seconds=90), wait=False) is None
    blocked = await account.reserve_account_fetch("detail", now=now + timedelta(minutes=10), wait=False)
    assert blocked and blocked["reason"] == "account cool-down"
    cfg = await guard.source_config(db)
    assert cfg[account.ACCOUNT_KEY]["cooldown_every"] == 2
    assert await account.reserve_account_fetch("detail", now=now + timedelta(minutes=22), wait=False) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pause", "cap"])
async def test_http_fetcher_and_pdf_downloader_are_blocked(db, mode):
    import httpx
    from sqlalchemy import select

    from scraper.fetchers import HttpFetcher
    from scraper.models import ScraperSource
    from scraper.parsers.pdf_extractor import download_pdf

    await _block(db, mode)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=b"ok")

    source = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))).scalar_one()
    source.respect_robots = False
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = HttpFetcher(source, client=client)
        fetcher._check = lambda url: url
        with pytest.raises(CaseFilePaused):
            await fetcher.get("https://www.pakistanlawsite.com/Login/Check")
        with pytest.raises(CaseFilePaused):
            await download_pdf("https://www.pakistanlawsite.com/x.pdf", client)
    assert calls == []


@pytest.mark.asyncio
async def test_reservation_is_consumed_once_across_child_tasks(db):
    import asyncio

    token = account.mark_reserved()
    try:
        async def consume():
            return account.consume_reservation()

        assert await asyncio.wait_for(consume(), timeout=5) is True
        assert await asyncio.wait_for(consume(), timeout=5) is False
    finally:
        account.reset_reservation(token)


def test_raw_browser_navigation_is_limited_to_known_gated_functions():
    import ast

    root = Path(__file__).resolve().parents[1]
    allowed = {
        ("scraper/auth/session_manager.py", "goto"),
        ("scraper/auth/session_manager.py", "release_citation_grid_dom"),
        ("scraper/auth/browser_login.py", "_start"),
        ("scraper/auth/browser_login.py", "input_event"),
        ("scraper/auth/browser_login.py", "is_authenticated_for"),
    }
    found = []
    for base in ("scraper", "scripts"):
        for path in sorted((root / base).rglob("*.py")):
            tree = ast.parse(path.read_text())
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(fn):
                    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                        continue
                    if node.func.attr not in ("goto", "reload", "go_back", "go_forward"):
                        continue
                    recv = ast.unparse(node.func.value)
                    if recv in ("browser", "self", "sc") or recv.endswith("_browser"):
                        continue
                    rel = str(path.relative_to(root))
                    found.append((rel, fn.name))
    unexpected = [item for item in found if item not in allowed]
    assert not unexpected, unexpected
