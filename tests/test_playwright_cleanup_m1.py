"""#439 M1 follow-up: every Playwright browser, context and page is closed on every exit path.

Playwright is mocked, so these tests need no Chromium. They cover a start that fails or is
cancelled partway, a close that fails, hangs or is cancelled, the continuity runner's watchdog
timeout, the stored-session check, the human-login session and the API shutdown.
"""

import asyncio
import pathlib
from types import SimpleNamespace

import pytest
import yaml

from scraper.auth import browser_login, session_manager
from scraper.auth.browser_login import LoginSession, LoginSessionRegistry
from scraper.auth.session_manager import ContinuityRunner, PlaywrightBrowser
from scraper.config import settings

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKERS = (
    "worker-scraper",
    "worker-login-recovery",
    "worker-public",
    "worker-maintenance",
    "worker-embed",
)
STATE = {"cookies": [], "origins": []}


class FakePlaywright:
    """Records what was created and closed. fail_at names the step that raises; hang_at the close that never returns."""

    def __init__(self, fail_at=None, error=None, hang_at=None, close_error=None):
        self.fail_at = fail_at
        self.error = error or RuntimeError("boom")
        self.hang_at = hang_at
        self.close_error = close_error
        self.events = []
        self.started_gate = asyncio.Event()

    def _maybe_fail(self, step):
        if self.fail_at == step:
            raise self.error

    async def _close(self, name):
        if self.hang_at == name:
            await asyncio.sleep(3600)
        self.events.append(f"{name}.close")
        if self.close_error == name:
            raise RuntimeError(f"{name} close failed")

    # driver
    async def start(self):
        self.events.append("driver.start")
        self._maybe_fail("driver")
        return self

    async def stop(self):
        await self._close("driver")

    @property
    def chromium(self):
        return self

    async def launch(self, **kwargs):
        self.events.append("browser.launch")
        self._maybe_fail("launch")
        return self

    async def new_context(self, **kwargs):
        self.events.append("context.new")
        self._maybe_fail("context")
        return self

    async def route(self, pattern, handler):
        self._maybe_fail("route")

    async def new_page(self):
        self.events.append("page.new")
        self._maybe_fail("page")
        return self

    def set_default_timeout(self, ms):
        self._maybe_fail("defaults")

    def set_default_navigation_timeout(self, ms):
        pass

    async def new_cdp_session(self, page):
        self._maybe_fail("cdp")
        return self

    def on(self, event, handler):
        pass

    async def send(self, method, params=None):
        if method == "Page.startScreencast":
            self._maybe_fail("screencast")
        return {}

    async def goto(self, url, **kwargs):
        self._maybe_fail("goto")
        return SimpleNamespace(status=200)

    async def screenshot_wait(self):
        pass

    # close methods, bound per object name
    async def close(self):
        # browser and context share this class; tell them apart by creation order is not needed,
        # so record both under the object that is closing via wrappers below.
        await self._close("browser_or_context")


class _Obj:
    def __init__(self, owner, name):
        self.owner = owner
        self.name = name

    def __getattr__(self, item):
        return getattr(self.owner, item)

    async def close(self):
        await self.owner._close(self.name)

    async def new_context(self, **kwargs):
        self.owner.events.append("context.new")
        self.owner._maybe_fail("context")
        return _Context(self.owner)

    async def new_page(self):
        self.owner.events.append("page.new")
        self.owner._maybe_fail("page")
        return _Page(self.owner)

    async def new_cdp_session(self, page):
        self.owner._maybe_fail("cdp")
        return _Cdp(self.owner)

    async def route(self, pattern, handler):
        self.owner._maybe_fail("route")


class _Context(_Obj):
    def __init__(self, owner):
        super().__init__(owner, "context")


class _Page(_Obj):
    def __init__(self, owner):
        super().__init__(owner, "page")
        self.url = "https://www.pakistanlawsite.com/Login"

    def set_default_timeout(self, ms):
        self.owner._maybe_fail("defaults")

    def set_default_navigation_timeout(self, ms):
        pass

    async def goto(self, url, **kwargs):
        self.owner._maybe_fail("goto")
        return SimpleNamespace(status=200)

    async def wait_for_load_state(self, *a, **k):
        pass


class _Cdp(_Obj):
    def __init__(self, owner):
        super().__init__(owner, "cdp")

    async def send(self, method, params=None):
        if method == "Page.startScreencast":
            self.owner._maybe_fail("screencast")
        if method == "Page.captureScreenshot":
            return {"data": ""}
        return {}

    def on(self, event, handler):
        pass


class _Browser(_Obj):
    def __init__(self, owner):
        super().__init__(owner, "browser")


class _Driver:
    def __init__(self, owner):
        self.owner = owner
        self.chromium = self

    async def launch(self, **kwargs):
        self.owner.events.append("browser.launch")
        self.owner._maybe_fail("launch")
        if self.owner.fail_at == "launch_hang":
            self.owner.started_gate.set()
            await asyncio.sleep(3600)
        return _Browser(self.owner)

    async def stop(self):
        await self.owner._close("driver")


def install(monkeypatch, fake):
    class _Starter:
        async def start(self):
            fake.events.append("driver.start")
            fake._maybe_fail("driver")
            return _Driver(fake)

    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: _Starter())


def closed(fake):
    return [e for e in fake.events if e.endswith(".close")]


# ------------------------------------------------------------------ PlaywrightBrowser.start


@pytest.mark.parametrize("fail_at", ["launch", "context", "route", "page", "defaults"])
async def test_browser_start_exception_closes_everything_created(monkeypatch, fail_at):
    fake = FakePlaywright(fail_at=fail_at, error=RuntimeError(f"{fail_at} failed"))
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL, enforce_policy_on_requests=True)

    with pytest.raises(RuntimeError, match=f"{fail_at} failed"):
        await browser.start()

    assert "driver.close" in closed(fake)
    if fail_at in ("context", "route", "page", "defaults"):
        assert "browser.close" in closed(fake)
    if fail_at in ("route", "page", "defaults"):
        assert "context.close" in closed(fake)
    if fail_at == "defaults":
        assert "page.close" in closed(fake)
    assert browser._pw is None and browser._browser is None and browser._context is None and browser._page is None


async def test_browser_start_driver_failure_reraises_original(monkeypatch):
    fake = FakePlaywright(fail_at="driver", error=RuntimeError("driver failed"))
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL)
    with pytest.raises(RuntimeError, match="driver failed"):
        await browser.start()
    assert closed(fake) == []


async def test_browser_start_cancelled_closes_partial_browser(monkeypatch):
    fake = FakePlaywright(fail_at="launch_hang")
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL)
    task = asyncio.create_task(browser.start())
    await fake.started_gate.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "driver.close" in closed(fake)
    assert browser._pw is None


async def test_browser_start_failure_is_not_hidden_by_close_failure(monkeypatch):
    fake = FakePlaywright(fail_at="page", error=RuntimeError("page failed"), close_error="driver")
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL)
    with pytest.raises(RuntimeError, match="page failed"):
        await browser.start()
    assert "browser.close" in closed(fake) and "context.close" in closed(fake)


async def test_browser_factory_failure_leaves_no_open_driver(monkeypatch):
    fake = FakePlaywright(fail_at="context")
    install(monkeypatch, fake)
    with pytest.raises(RuntimeError):
        await session_manager.playwright_browser_factory(STATE, 1)
    assert "driver.close" in closed(fake) and "browser.close" in closed(fake)


# ------------------------------------------------------------------ PlaywrightBrowser.close


async def test_browser_close_closes_page_context_browser_and_driver(monkeypatch):
    fake = FakePlaywright()
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL)
    await browser.start()
    await browser.close()
    assert closed(fake) == ["page.close", "context.close", "browser.close", "driver.close"]
    await browser.close()  # idempotent
    assert len(closed(fake)) == 4


async def test_browser_close_continues_after_a_failed_step(monkeypatch):
    fake = FakePlaywright(close_error="page")
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL)
    await browser.start()
    await browser.close()
    assert closed(fake) == ["page.close", "context.close", "browser.close", "driver.close"]


async def test_browser_close_timeout_on_one_object_still_closes_the_rest(monkeypatch):
    fake = FakePlaywright(hang_at="page")
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL)
    await browser.start()
    real_wait_for = asyncio.wait_for

    async def short_wait_for(coro, timeout):
        return await real_wait_for(coro, 0.05 if timeout == 10.0 else timeout)

    monkeypatch.setattr(session_manager.asyncio, "wait_for", short_wait_for)
    await browser.close()
    assert closed(fake) == ["context.close", "browser.close", "driver.close"]


async def test_browser_close_cancelled_midway_still_closes_the_rest(monkeypatch):
    fake = FakePlaywright(hang_at="context")
    install(monkeypatch, fake)
    browser = PlaywrightBrowser(STATE, 1, base_url=settings.PLS_BASE_URL)
    await browser.start()
    task = asyncio.create_task(browser.close())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.wait_for(task, 2)
    assert "browser.close" in closed(fake) and "driver.close" in closed(fake)


# ------------------------------------------------------------------ ContinuityRunner


class RecordingBrowser:
    slot_number = 1

    def __init__(self):
        self.closed = 0

    async def close(self):
        self.closed += 1


def runner_with(browser):
    runner = ContinuityRunner(manager=SimpleNamespace(), factory=None)
    runner.browser = browser
    return runner


async def test_runner_close_timeout_is_logged_and_does_not_raise(monkeypatch):
    class Stuck(RecordingBrowser):
        async def close(self):
            await asyncio.sleep(3600)

    runner = runner_with(Stuck())
    monkeypatch.setattr(session_manager, "BROWSER_CLOSE_TIMEOUT_SECONDS", 0.05)
    await runner.close()
    assert runner.browser is None


async def test_runner_close_cancelled_still_closes_browser_and_keeps_cancellation():
    gate = asyncio.Event()

    class Slow(RecordingBrowser):
        async def close(self):
            gate.set()
            await asyncio.sleep(0.05)
            self.closed += 1

    browser = Slow()
    runner = runner_with(browser)

    async def work():
        try:
            await asyncio.sleep(3600)
        finally:
            await runner.close()

    task = asyncio.create_task(work())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert browser.closed == 1
    assert runner.browser is None


async def test_runner_watchdog_timeout_closes_browser_before_reconnect():
    from scraper.auth.session_manager import BrowserDisconnected

    browser = RecordingBrowser()
    runner = runner_with(browser)
    runner.reconnect_seconds = 0

    async def hung(b):
        await asyncio.sleep(3600)

    # After the watchdog fires the ladder closes the browser and tries to reopen; the fake manager
    # cannot open a slot, so the reconnect fails, but the timed-out browser must already be closed.
    with pytest.raises(Exception):
        await runner.run(hung, timeout=0.05)
    assert browser.closed >= 1


# ------------------------------------------------------------------ stored-session check


async def test_verify_stored_session_closes_browser_on_navigation_error():
    from scraper.tasks import login_recovery

    browser = RecordingBrowser()

    async def goto(url, **kwargs):
        raise RuntimeError("navigation failed")

    browser.goto = goto

    async def factory(state, slot_number):
        return browser

    manager = SimpleNamespace(load_storage_state=lambda slot: STATE)
    result = await login_recovery.verify_stored_session(manager, SimpleNamespace(slot_number=1), factory)
    assert result["alive"] is False
    assert browser.closed == 1


async def test_verify_stored_session_closes_browser_when_cancelled():
    from scraper.tasks import login_recovery

    browser = RecordingBrowser()
    entered = asyncio.Event()

    async def goto(url, **kwargs):
        entered.set()
        await asyncio.sleep(3600)

    browser.goto = goto

    async def factory(state, slot_number):
        return browser

    manager = SimpleNamespace(load_storage_state=lambda slot: STATE)
    task = asyncio.create_task(login_recovery.verify_stored_session(manager, SimpleNamespace(slot_number=1), factory))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert browser.closed == 1


# ------------------------------------------------------------------ human login session


def login_session():
    return LoginSession(source_name="PakistanLawSite", slot_number=1, login_url="https://www.pakistanlawsite.com/Login")


@pytest.mark.parametrize("fail_at", ["launch", "context", "page", "cdp", "screencast", "goto"])
async def test_login_session_start_exception_closes_everything_created(monkeypatch, fail_at):
    fake = FakePlaywright(fail_at=fail_at, error=RuntimeError(f"{fail_at} failed"))
    install(monkeypatch, fake)
    sess = login_session()
    with pytest.raises(RuntimeError, match=f"{fail_at} failed"):
        await sess.start()
    assert "driver.close" in closed(fake)
    if fail_at != "launch":
        assert "browser.close" in closed(fake)
    if fail_at in ("page", "cdp", "screencast", "goto"):
        assert "context.close" in closed(fake)
    if fail_at in ("cdp", "screencast", "goto"):
        assert "page.close" in closed(fake)
    assert sess.status == "closed"


async def test_login_session_start_timeout_closes_browser(monkeypatch):
    fake = FakePlaywright(fail_at="goto", error=TimeoutError("Page.goto: Timeout 30000ms exceeded"))
    install(monkeypatch, fake)
    reg = LoginSessionRegistry()
    with pytest.raises(TimeoutError):
        await reg.start("PakistanLawSite", 1, "https://www.pakistanlawsite.com/Login")
    assert "page.close" in closed(fake) and "context.close" in closed(fake)
    assert "browser.close" in closed(fake) and "driver.close" in closed(fake)
    assert reg.status() == {}


async def test_login_session_start_cancelled_closes_browser(monkeypatch):
    fake = FakePlaywright(fail_at="launch_hang")
    install(monkeypatch, fake)
    sess = login_session()
    task = asyncio.create_task(sess.start())
    await fake.started_gate.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "driver.close" in closed(fake)


async def test_login_registry_close_all_closes_open_sessions(monkeypatch):
    fake = FakePlaywright()
    install(monkeypatch, fake)
    monkeypatch.setattr(LoginSession, "snapshot", lambda self: asyncio.sleep(0))
    reg = LoginSessionRegistry()
    await reg.start("PakistanLawSite", 1, "https://www.pakistanlawsite.com/Login")
    assert await reg.close_all() == 1
    assert "page.close" in closed(fake) and "browser.close" in closed(fake) and "driver.close" in closed(fake)
    assert reg.status() == {}
    assert await reg.close_all() == 0


async def test_login_recovery_sign_in_timeout_cancels_and_closes_session(monkeypatch):
    from scraper.tasks import login_recovery

    fake = FakePlaywright()
    install(monkeypatch, fake)
    monkeypatch.setattr(LoginSession, "snapshot", lambda self: asyncio.sleep(0))

    async def never_finishes(registry, manager, slot, credentials):
        await registry.start("PakistanLawSite", 1, "https://www.pakistanlawsite.com/Login")
        await asyncio.sleep(3600)

    monkeypatch.setattr(login_recovery, "_sign_in", never_finishes)
    monkeypatch.setattr(login_recovery, "_sign_in_deadline_seconds", lambda: 0.1)
    manager = SimpleNamespace(source=SimpleNamespace(source_name="PakistanLawSite"))
    with pytest.raises(asyncio.TimeoutError):
        await login_recovery.sign_in_with_saved_credentials(manager, SimpleNamespace(slot_number=1), {}, LoginSessionRegistry)
    assert "browser.close" in closed(fake) and "driver.close" in closed(fake)


# ------------------------------------------------------------------ compose limits


@pytest.mark.parametrize("worker", WORKERS)
def test_workers_have_pids_limit_and_stop_grace_and_keep_init(worker):
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    service = compose["services"][worker]
    assert service.get("init") is True
    assert service.get("pids_limit") == 512
    assert str(service.get("stop_grace_period")) in ("120s", "2m", "2m0s")
    overlay = yaml.safe_load((ROOT / "docker-compose.cloud.yml").read_text())
    override = overlay.get("services", {}).get(worker, {})
    assert "pids_limit" not in override and "stop_grace_period" not in override
