from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scraper import pls_account_limit as account
from scraper import pls_case_file_guard as guard
from scraper.tasks.pakistanlawsite import CaseFilePaused


async def _cfg(db):
    return await guard.source_config(db)


@pytest.mark.asyncio
async def test_default_account_limit_is_60_per_hour_with_60s_spacing(db):
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert await account.reserve_account_fetch("detail", now=now, wait=False) is None
    blocked = await account.reserve_account_fetch("detail", now=now + timedelta(seconds=30), wait=False)
    assert blocked and blocked["reason"] == "account spacing"
    assert await account.reserve_account_fetch("detail", now=now + timedelta(seconds=60), wait=False) is None
    cfg = await _cfg(db)
    assert account.effective_rate(cfg) == 60
    assert account.spacing_seconds(60) == 60


@pytest.mark.asyncio
async def test_hourly_cap_blocks_the_61st_fetch(db):
    now = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
    for i in range(60):
        assert await account.reserve_account_fetch("detail", now=now + timedelta(seconds=60 * i), wait=False) is None
    blocked = await account.reserve_account_fetch("spot", now=now + timedelta(seconds=60 * 60 - 1), wait=False)
    assert blocked and blocked["reason"] in ("account hourly limit", "account spacing")
    state = account.account_state(await _cfg(db))
    assert len(state["fetches"]) == 60


@pytest.mark.asyncio
async def test_cooldown_every_175_fetches(db):
    now = datetime(2027, 1, 1, 1, 0, tzinfo=timezone.utc)
    # Raise the hourly ceiling only inside this test by spacing across hours is slow;
    # set batch_count directly and reserve one fetch.
    await guard.write_config(db, {account.ACCOUNT_KEY: {"batch_count": 174, "fetches": [], "rate_level": 0}})
    await db.commit()
    assert await account.reserve_account_fetch("detail", now=now, wait=False) is None
    state = account.account_state(await _cfg(db))
    cool = guard.iso(state["cooldown_until"])
    assert cool == now + timedelta(minutes=15)
    blocked = await account.reserve_account_fetch("detail", now=now + timedelta(minutes=14), wait=False)
    assert blocked and blocked["reason"] == "account cool-down"
    assert await account.reserve_account_fetch("detail", now=now + timedelta(minutes=15, seconds=1), wait=False) is None


@pytest.mark.asyncio
async def test_pause_blocks_reservation(db):
    now = datetime.now(timezone.utc)
    await guard.write_config(db, {guard.PAUSE_KEY: (now + timedelta(hours=1)).isoformat()})
    await db.commit()
    blocked = await account.reserve_account_fetch("spot", now=now, wait=False)
    assert blocked and blocked["reason"] == "shared pause"


@pytest.mark.asyncio
async def test_force_stop_blocks_even_without_pause(db):
    await guard.write_config(db, {account.FORCE_STOP_KEY: {"stopped": True, "reason": "operator stop"}})
    await db.commit()
    blocked = await account.reserve_account_fetch("detail", wait=False)
    assert blocked and blocked["stopped"] is True


@pytest.mark.asyncio
async def test_legacy_reopen_stop_does_not_block_after_pause(db):
    now = datetime.now(timezone.utc)
    await guard.write_config(
        db,
        {
            guard.PAUSE_KEY: (now - timedelta(minutes=1)).isoformat(),
            guard.REOPEN_THROTTLE_KEY: {"enabled": True, "stopped": True, "stopped_reason": "HTTP 429"},
        },
    )
    await db.commit()
    assert await account.reserve_account_fetch("detail", now=now, wait=False) is None


@pytest.mark.asyncio
async def test_early_429_escalates_pause_and_lowers_rate(db):
    t0 = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    until = await guard.record_throttle(db, "HTTP 429", 3600, now=t0)
    assert guard.iso(until) == t0 + timedelta(hours=1)
    state = account.account_state(await _cfg(db))
    assert int(state["escalation_level"]) == 0
    assert account.effective_rate(await _cfg(db), state) == 60

    # Pause ends, then a 429 within the first requests.
    t1 = t0 + timedelta(hours=1, seconds=1)
    assert await account.reserve_account_fetch("detail", now=t1, wait=False) is None
    until = await guard.record_throttle(db, "HTTP 429", 3600, now=t1 + timedelta(seconds=5))
    assert guard.iso(until) == t1 + timedelta(seconds=5) + timedelta(hours=2)
    cfg = await _cfg(db)
    state = account.account_state(cfg)
    assert int(state["escalation_level"]) == 1
    assert account.effective_rate(cfg, state) == 40
    reopen = cfg.get(guard.REOPEN_THROTTLE_KEY) or {}
    assert not (isinstance(reopen, dict) and reopen.get("stopped"))

    t2 = guard.iso(until) + timedelta(seconds=1)
    assert await account.reserve_account_fetch("detail", now=t2, wait=False) is None
    until = await guard.record_throttle(db, "HTTP 429", None, now=t2 + timedelta(seconds=5))
    assert guard.iso(until) >= t2 + timedelta(seconds=5) + timedelta(hours=4)
    cfg = await _cfg(db)
    assert account.effective_rate(cfg) == 30

    t3 = guard.iso(until) + timedelta(seconds=1)
    assert await account.reserve_account_fetch("detail", now=t3, wait=False) is None
    until = await guard.record_throttle(db, "HTTP 429", None, now=t3 + timedelta(seconds=5))
    assert guard.iso(until) >= t3 + timedelta(seconds=5) + timedelta(hours=8)
    cfg = await _cfg(db)
    assert int(account.account_state(cfg)["escalation_level"]) == 3
    assert account.effective_rate(cfg) == 30


@pytest.mark.asyncio
async def test_clean_hours_step_rate_back_up(db):
    now = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    await guard.write_config(
        db,
        {account.ACCOUNT_KEY: {"rate_level": 2, "escalation_level": 2, "clean_since": now.isoformat(), "fetches": []}},
    )
    await db.commit()
    assert await account.reserve_account_fetch("detail", now=now + timedelta(hours=3, seconds=1), wait=False) is None
    cfg = await _cfg(db)
    state = account.account_state(cfg)
    assert int(state["rate_level"]) == 1
    assert account.effective_rate(cfg, state) == 40


def test_every_pls_browser_load_goes_through_the_account_limiter():
    root = Path(__file__).resolve().parents[1]
    browser = (root / "scraper/auth/session_manager.py").read_text()
    assert browser.count("await before_pls_request(") >= 2
    goto = browser.index("    async def goto(self, url: str, **kwargs: Any) -> PageResult:\n        archived_grid_start_row")
    download = browser.index("    async def download(self, url: str) -> bytes:\n        try:")
    assert "before_pls_request" in browser[goto:goto + 1800]
    assert "before_pls_request" in browser[download:download + 900]
    submit = browser.index("    async def submit_search(self, search_map: Dict[str, Any], values: Dict[str, str], **kwargs: Any) -> PageResult:\n        from scraper.search_form_roles")
    assert "before_pls_request" in browser[submit:submit + 1600]
    click = browser.index("    async def activate_citation_search_from_dashboard(")
    assert "before_pls_request" in browser[click:click + 900]
    login = (root / "scraper/auth/browser_login.py").read_text()
    assert "auto-recovery" in login and "before_pls_request" in login
    pipeline = (root / "scraper/tasks/pakistanlawsite.py").read_text()
    for name in ("ensure_search_map", "_run_citation_grid_window", "fetch_detail", "fetch_results", "download"):
        idx = pipeline.index(f"async def {name}(")
        assert "_shared_pls_guard" in pipeline[idx - 80:idx]
    verify = (root / "scraper/tasks/login_recovery.py").read_text()
    assert "probe_allowed" in verify
    spot = (root / "scraper/tasks/spot_check.py").read_text()
    assert "browser.goto" in spot


@pytest.mark.asyncio
async def test_direct_browser_request_is_blocked_during_pause(db, monkeypatch):
    now = datetime.now(timezone.utc)
    await guard.write_config(db, {guard.PAUSE_KEY: (now + timedelta(hours=1)).isoformat()})
    await db.commit()
    with pytest.raises(CaseFilePaused):
        await account.before_pls_request("spot")


class _FakePage:
    def __init__(self):
        self.calls = []
        self.url = "https://www.pakistanlawsite.com/Login/Check"

    async def goto(self, url, **kwargs):
        self.calls.append(("goto", url))
        raise AssertionError("PLS page loaded")

    def locator(self, selector):
        self.calls.append(("locator", selector))
        raise AssertionError("PLS dashboard click reached the page")


class _FakeContext:
    def __init__(self, page):
        self.page = page

    class _Req:
        def __init__(self, page):
            self.page = page

        async def get(self, url):
            self.page.calls.append(("download", url))
            raise AssertionError("PLS download loaded")

    @property
    def request(self):
        return self._Req(self.page)


def _browser():
    from scraper.auth.session_manager import PlaywrightBrowser

    browser = PlaywrightBrowser({}, 1, base_url="https://www.pakistanlawsite.com")
    page = _FakePage()
    browser._page = page
    browser._context = _FakeContext(page)
    browser._assert_url_policy = lambda url: url
    return browser, page


@pytest.mark.asyncio
async def test_no_pls_browser_path_loads_during_pause(db):
    now = datetime.now(timezone.utc)
    await guard.write_config(db, {guard.PAUSE_KEY: (now + timedelta(hours=1)).isoformat()})
    await db.commit()
    browser, page = _browser()
    url = "https://www.pakistanlawsite.com/Login/ReferenceCaseLawSearch?CaseName=1986L3210"
    for call in (
        lambda: browser.goto(url),
        lambda: browser.download("https://www.pakistanlawsite.com/x.pdf"),
        lambda: browser.submit_search({}, {}),
        lambda: browser.activate_citation_search_from_dashboard(check_page=type("P", (), {"url": url})(), discovery=[]),
    ):
        with pytest.raises(CaseFilePaused):
            await call()
    assert page.calls == []


@pytest.mark.asyncio
async def test_no_pls_browser_path_loads_above_hourly_cap(db):
    now = datetime.now(timezone.utc)
    fetches = [(now - timedelta(seconds=90 + i)).isoformat() for i in range(60)]
    await guard.write_config(db, {account.ACCOUNT_KEY: {"fetches": fetches, "batch_count": 1}})
    await db.commit()
    browser, page = _browser()
    url = "https://www.pakistanlawsite.com/Login/Check"
    for call in (
        lambda: browser.goto(url),
        lambda: browser.download("https://www.pakistanlawsite.com/x.pdf"),
        lambda: browser.submit_search({}, {}),
        lambda: browser.activate_citation_search_from_dashboard(check_page=type("P", (), {"url": url})(), discovery=[]),
    ):
        with pytest.raises(CaseFilePaused):
            await call()
    assert page.calls == []
    blocked = await account.probe_allowed("session_probe")
    assert blocked and blocked["reason"] in ("account hourly limit", "account spacing")
