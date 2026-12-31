"""
Login-session management for PakistanLawSite (Amendment §9; Cursor command §2, §5).

* Two continuity slots hold Fernet-encrypted Playwright storage state captured by a HUMAN login.
* Slot states: EMPTY → ACTIVE ↔ NEEDS_HUMAN_LOGIN / PAUSED / HALTED.
* Login-session lock: exclusive by default; two holders only when harvest concurrency is 2.
* Ordinary disconnect: wait RECONNECT_SECONDS, reconnect the SAME slot, resume the SAME cursor;
  only if that fails may the alternate slot continue the same cursor. Never restart from page one.
* Verification / login expiry: slot → NEEDS_HUMAN_LOGIN, notify, continue with another valid slot
  or PAUSE the source. Nothing here solves a CAPTCHA.
* Explicit block: HALT the source, notify, no slot switch, no proxy, no stealth, admin review.
* No automatic recovery to the primary slot: once the alternate slot is in use it stays until a human acts.

The `Browser` protocol lets the pipeline run against real Playwright in production and a
scripted fake in tests; both raise the same exceptions.
"""

from __future__ import annotations

import asyncio
import html
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from scraper.config import settings
from scraper.extractors.deterministic import search_map_uses_dashboard_citation_panel
from scraper.models import BrowserSessionSlot, ScraperSource
from scraper.notify import notify
from scraper.security import (
    DNSUnavailable,
    ExplicitBlock,
    URLPolicyError,
    VerificationRequired,
    check_url_policy,
    classify_response,
    scrub_secrets,
)

logger = logging.getLogger(__name__)

ARCHIVED_GRID_SEEK_JS = (Path(__file__).resolve().parent / "archived_grid_seek.js").read_text(encoding="utf-8")

LOCK_KEY = "corpus:login_session_lock:{source}"
LOCK_TTL_SECONDS = 3600


class LoginRequired(RuntimeError):
    """The session is no longer authenticated (login page / 401)."""


class BrowserDisconnected(RuntimeError):
    """Ordinary transport/browser failure — eligible for the 30-second same-slot reconnect."""


class NoActiveSlot(RuntimeError):
    pass


class SessionLockHeld(RuntimeError):
    """Another worker already holds the single login-session lock."""


@dataclass
class PageResult:
    url: str
    html: str
    status: int = 200
    content_type: str = "text/html"
    pdf_bytes: Optional[bytes] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def classify(self):
        return classify_response(self.status, self.html, self.url)


_MAX_PLS_CITATION_NAV_ATTEMPTS = 24
# HTTP statuses that mean the site is refusing or throttling requests, not that a search found nothing.
THROTTLE_HTTP_STATUSES = frozenset({429, 503})
_PLS_PAGE_HEAVY_METADATA_KEYS = frozenset(
    {
        "case_description_modal_text",
        "pls_citation_search_nav",
    }
)


def trim_pls_citation_search_nav(nav: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Bound navigation diagnostics kept on PageResult.metadata (fast reload runs many windows)."""
    if not nav:
        return {}
    slim = dict(nav)
    attempts = list(slim.get("attempts") or [])
    if len(attempts) > _MAX_PLS_CITATION_NAV_ATTEMPTS:
        slim["attempts"] = attempts[-_MAX_PLS_CITATION_NAV_ATTEMPTS :]
        slim["attempts_truncated"] = len(attempts)
    discovered = slim.get("discovered")
    if isinstance(discovered, list) and len(discovered) > 32:
        slim["discovered"] = discovered[:32]
        slim["discovered_truncated"] = len(discovered)
    return slim


def release_page_result(page: Optional[PageResult]) -> None:
    """Drop large HTML and harvest nav blobs so multi-window jobs do not retain every surface."""
    if page is None:
        return
    page.html = ""
    page.pdf_bytes = None
    meta = page.metadata
    if not meta:
        return
    for key in _PLS_PAGE_HEAVY_METADATA_KEYS:
        meta.pop(key, None)


class Browser(Protocol):
    """What the pipeline needs from a browser bound to one slot's storage state."""

    slot_number: int

    async def goto(self, url: str, **kwargs: Any) -> PageResult: ...

    async def submit_search(self, search_map: Dict[str, Any], values: Dict[str, str], **kwargs: Any) -> PageResult: ...

    async def visible_text(self) -> str: ...

    async def download(self, url: str) -> bytes: ...

    async def release_citation_grid_dom(self) -> None: ...

    async def close(self) -> None: ...


_LIVE_FORM_JS = r"""
() => {
  const esc = (v) => String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
  const grid = document.getElementById('archivedpatientGrid');
  const inGrid = (el) => !!(grid && grid.contains(el));
  const attrs = (el, names) => names.filter((n) => el.getAttribute(n) != null).map((n) => ` ${n}="${esc(el.getAttribute(n))}"`).join('');
  const labelFor = (el) => {
    if (!el.id) return '';
    const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    return lab ? `<label for="${esc(el.id)}">${esc(lab.textContent.trim().slice(0, 120))}</label>` : '';
  };
  const control = (el) => {
    const tag = el.tagName.toLowerCase();
    const base = attrs(el, ['id', 'name', 'type', 'value', 'title', 'aria-label', 'place' + 'holder', 'disabled', 'readonly']);
    if (tag === 'select') {
      const opts = Array.from(el.options).slice(0, 300).map((o) => `<option value="${esc(o.value)}">${esc(o.text.trim().slice(0, 120))}</option>`).join('');
      return `${labelFor(el)}<select${base}>${opts}</select>`;
    }
    if (tag === 'button') return `<button${base}>${esc(el.textContent.trim().slice(0, 60))}</button>`;
    if (tag === 'textarea') return `${labelFor(el)}<textarea${base}></textarea>`;
    return `${labelFor(el)}<input${base}>`;
  };
  const pick = (root) => Array.from(root.querySelectorAll('select, input, textarea, button')).filter((el) => !inGrid(el)).slice(0, 300);
  const out = [];
  const owned = new Set();
  for (const form of Array.from(document.forms).slice(0, 20)) {
    const els = pick(form);
    els.forEach((el) => owned.add(el));
    if (!els.length) continue;
    out.push(`<form${attrs(form, ['id', 'name', 'action', 'method', 'class'])}>${els.map(control).join('')}</form>`);
  }
  const loose = pick(document).filter((el) => !owned.has(el));
  if (loose.length) out.push(`<form id="live_citationsearch_controls">${loose.map(control).join('')}</form>`);
  return `<html><body>${out.join('')}</body></html>`.slice(0, 400000);
}
"""


def raise_for_verdict(page: PageResult) -> None:
    """Translate a page classification into the pipeline's exceptions."""
    v = page.classify()
    if v.kind == "block":
        raise ExplicitBlock(v.kind, v.detail)
    where = f" (landed on {safe_url_for_record(page.url)})" if page.url else ""
    if v.kind == "verification":
        raise VerificationRequired(f"{v.detail}{where}")
    if v.kind in ("login", "multilogin"):
        raise LoginRequired(f"{v.detail}{where}")


def safe_url_for_record(url: Optional[str]) -> str:
    """Scheme, host and path of a URL only: the query string and fragment (where return-URL tokens,
    session ids or credential-shaped parameters would sit) are never persisted or logged."""
    if not url:
        return ""
    try:
        parts = urlsplit(str(url))
    except Exception:
        return "[unparseable url]"
    if not parts.scheme or not parts.netloc:
        return scrub_secrets(str(url).split("?", 1)[0])[:300]
    return scrub_secrets(f"{parts.scheme}://{parts.netloc}{parts.path or '/'}")[:300]


def cookie_summary(storage_state: Optional[Dict[str, Any]]) -> List[str]:
    """Names, domains and expiry times of the cookies in a storage state: never their values.
    Logged when a slot is opened or refreshed so a lost login can be traced to an expired cookie."""
    out: List[str] = []
    for c in (storage_state or {}).get("cookies") or []:
        if not isinstance(c, dict):
            continue
        exp = c.get("expires")
        try:
            exp_txt = "session" if exp in (None, -1, "-1") else datetime.fromtimestamp(float(exp), tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        except Exception:
            exp_txt = str(exp)
        out.append(f"{c.get('name')}@{c.get('domain')} exp={exp_txt}")
    return out


# --------------------------------------------------------------------------- lock
class SessionLock:
    def __init__(
        self,
        source_name: str,
        redis_client=None,
        *,
        max_holders: int = 1,
        holder_identity: bool = False,
        track_shutdown: bool = False,
    ):
        holders = 1 if int(max_holders or 1) <= 1 else 2
        self.max_holders = holders
        self.exclusive_key = LOCK_KEY.format(source=source_name)
        self.key = self.exclusive_key if holders == 1 else f"{self.exclusive_key}:holders"
        self._redis = redis_client
        self._own_client = redis_client is None
        self._holder_identity = bool(holder_identity)
        self._track_shutdown = bool(track_shutdown)
        if self._holder_identity:
            from scraper.pls_lock_holder import lock_holder_token

            self._token = lock_holder_token()
        else:
            self._token = hashlib.sha256(f"{source_name}{datetime.now(timezone.utc).timestamp()}".encode()).hexdigest()
        self._held = False

    async def _client(self):
        if self._redis is None:
            import redis.asyncio as aioredis

            self._redis = aioredis.from_url(settings.REDIS_URL)
        return self._redis

    # The shared form keeps one member per holder in a sorted set scored by that holder's own expiry (ms), so a
    # holder that crashed drops out on its own instead of keeping its place while the other holder refreshes the
    # key. An older plain set left by a previous release is converted on first sight (its members get a full TTL).
    _SHARED_PRELUDE = """
        local t = redis.call('time')
        local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
        if redis.call('type', KEYS[2]).ok == 'set' then
            local old = redis.call('smembers', KEYS[2])
            redis.call('del', KEYS[2])
            for _, m in ipairs(old) do redis.call('zadd', KEYS[2], now + tonumber(ARGV[3]) * 1000, m) end
        end
        redis.call('zremrangebyscore', KEYS[2], '-inf', now)
    """

    async def _try_acquire_once(self) -> bool:
        r = await self._client()
        shared_key = f"{self.exclusive_key}:holders"
        ok = await r.eval(
            self._SHARED_PRELUDE
            + """
            if tonumber(ARGV[2]) == 1 then
                if redis.call('exists', KEYS[1]) == 1 or redis.call('zcard', KEYS[2]) > 0 then return 0 end
                return redis.call('set', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[3]) and 1 or 0
            end
            if redis.call('exists', KEYS[1]) == 1 then return 0 end
            if redis.call('zcard', KEYS[2]) >= tonumber(ARGV[2]) then return 0 end
            redis.call('zadd', KEYS[2], now + tonumber(ARGV[3]) * 1000, ARGV[1])
            redis.call('expire', KEYS[2], ARGV[3])
            return 1
            """,
            2,
            self.exclusive_key,
            shared_key,
            self._token,
            str(self.max_holders),
            str(LOCK_TTL_SECONDS),
        )
        return bool(ok)

    async def _clear_exclusive_if_value(self, value: str) -> bool:
        r = await self._client()
        ok = await r.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
            1,
            self.exclusive_key,
            value,
        )
        return int(ok or 0) == 1

    async def acquire(self, *, dead_holder_takeover: bool = False) -> None:
        # The exclusive and shared forms protect the same login. Check and acquire both keys in
        # one script so a recovery browser cannot overlap a dual-shard harvest browser.
        if await self._try_acquire_once():
            self._held = True
            if self._holder_identity:
                from scraper.pls_lock_holder import touch_worker_alive

                await touch_worker_alive(await self._client())
            self._register_shutdown_track()
            return
        from scraper.config import settings as _settings

        if dead_holder_takeover and not _settings.PLS_LOCK_DEAD_HOLDER_TAKEOVER:
            dead_holder_takeover = False
        if dead_holder_takeover and self.max_holders == 1 and self._holder_identity:
            from scraper.pls_lock_holder import lock_value_holder_stale, touch_worker_alive

            r = await self._client()
            raw = await r.get(self.exclusive_key)
            if raw is not None:
                current = raw.decode() if isinstance(raw, bytes) else str(raw)
                if await lock_value_holder_stale(r, current):
                    if await self._clear_exclusive_if_value(current):
                        if await self._try_acquire_once():
                            self._held = True
                            await touch_worker_alive(r)
                            self._register_shutdown_track()
                            return
        raise SessionLockHeld(f"login-session lock {self.key} is held by another worker")

    def _register_shutdown_track(self) -> None:
        if not self._track_shutdown or self.max_holders != 1:
            return
        from scraper.config import settings

        if not settings.PLS_LOCK_RELEASE_ON_WORKER_SHUTDOWN:
            return
        from scraper.pls_lock_registry import register_lock

        register_lock(self.exclusive_key, self._token)

    def _unregister_shutdown_track(self) -> None:
        if not self._track_shutdown or self.max_holders != 1:
            return
        from scraper.pls_lock_registry import unregister_lock

        unregister_lock(self.exclusive_key, self._token)

    async def refresh(self) -> None:
        if self._held:
            r = await self._client()
            if self._holder_identity:
                from scraper.pls_lock_holder import touch_worker_alive

                await touch_worker_alive(r)
            if self.max_holders == 1:
                ok = await r.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end",
                    1,
                    self.key,
                    self._token,
                    str(LOCK_TTL_SECONDS),
                )
            else:
                ok = await r.eval(
                    self._SHARED_PRELUDE
                    + """
                    if redis.call('zscore', KEYS[2], ARGV[1]) == false then return 0 end
                    redis.call('zadd', KEYS[2], 'XX', now + tonumber(ARGV[3]) * 1000, ARGV[1])
                    return redis.call('expire', KEYS[2], ARGV[3])
                    """,
                    2,
                    self.exclusive_key,
                    self.key,
                    self._token,
                    str(self.max_holders),
                    str(LOCK_TTL_SECONDS),
                )
            if int(ok or 0) != 1:
                self._held = False
                self._unregister_shutdown_track()
                raise SessionLockHeld(f"login-session lock {self.key} is no longer held by this worker")

    async def release(self) -> None:
        try:
            if not self._held:
                return
            self._unregister_shutdown_track()
            r = await self._client()
            # Compare-and-delete in one step: a lock that expired and was taken by another worker
            # between a read and a delete would otherwise be deleted from under that worker.
            if self.max_holders == 1:
                await r.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                    1,
                    self.key,
                    self._token,
                )
            else:
                await r.eval(
                    self._SHARED_PRELUDE
                    + """
                    redis.call('zrem', KEYS[2], ARGV[1])
                    if redis.call('zcard', KEYS[2]) == 0 then redis.call('del', KEYS[2]) end
                    return 1
                    """,
                    2,
                    self.exclusive_key,
                    self.key,
                    self._token,
                    str(self.max_holders),
                    str(LOCK_TTL_SECONDS),
                )
            self._held = False
        finally:
            if self._own_client and self._redis is not None:
                try:
                    await self._redis.aclose()
                except Exception:
                    pass
                self._redis = None

    async def __aenter__(self) -> "SessionLock":
        await self.acquire()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.release()


# --------------------------------------------------------------------------- source config
async def merge_source_config(db: AsyncSession, source: ScraperSource, patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge top-level keys into scraper_sources.config_json atomically (JSONB `||`).

    Two reporter shards run at the same time in two worker processes, each holding its own copy of
    the source row; writing the whole JSON back from either copy would overwrite the other shard's
    cursor and pacing counters. Each writer therefore sends only its own keys, and the in-memory
    row is set to the merged value the database returns."""
    if not patch:
        return dict(source.config_json or {})
    stmt = (
        update(ScraperSource)
        .where(ScraperSource.id == source.id)
        .values(config_json=ScraperSource.config_json.op("||")(patch))
        .returning(ScraperSource.config_json)
    )
    merged = (await db.execute(stmt)).scalar_one()
    set_committed_value(source, "config_json", dict(merged or {}))
    return dict(merged or {})


# --------------------------------------------------------------------------- slot manager
class SessionManager:
    def __init__(self, db: AsyncSession, source: ScraperSource):
        self.db = db
        self.source = source

    async def slots(self) -> List[BrowserSessionSlot]:
        rows = (await self.db.execute(select(BrowserSessionSlot).where(BrowserSessionSlot.source_name == self.source.source_name).order_by(BrowserSessionSlot.slot_number))).scalars().all()
        if not rows:
            for n in (1, 2):
                self.db.add(BrowserSessionSlot(source_name=self.source.source_name, slot_number=n, role="primary" if n == 1 else "alternate", state="EMPTY"))
            await self.db.flush()
            rows = (await self.db.execute(select(BrowserSessionSlot).where(BrowserSessionSlot.source_name == self.source.source_name).order_by(BrowserSessionSlot.slot_number))).scalars().all()
        return list(rows)

    async def slot(self, number: int) -> BrowserSessionSlot:
        for s in await self.slots():
            if s.slot_number == number:
                return s
        raise NoActiveSlot(f"slot {number} does not exist")

    async def current_slot(self) -> Optional[BrowserSessionSlot]:
        """The slot in use. Sticky: never auto-recovers to the primary slot."""
        cfg = dict(self.source.config_json or {})
        wanted = cfg.get("current_slot")
        slots = await self.slots()
        if wanted:
            for s in slots:
                if s.slot_number == wanted and s.state == "ACTIVE":
                    return s
        for s in slots:
            if s.state == "ACTIVE":
                await merge_source_config(self.db, self.source, {"current_slot": s.slot_number})
                return s
        return None

    async def alternate_active_slot(self, exclude: int) -> Optional[BrowserSessionSlot]:
        for s in await self.slots():
            if s.slot_number != exclude and s.state == "ACTIVE":
                return s
        return None

    async def switch_current(self, slot_number: int, reason: str) -> None:
        await merge_source_config(self.db, self.source, {"current_slot": slot_number, "current_slot_reason": reason})
        await self.db.flush()

    # ---------------------------------------------------------------- storage state
    async def save_storage_state(self, slot_number: int, storage_state: Dict[str, Any], *, by: str = "human") -> BrowserSessionSlot:
        s = await self.slot(slot_number)
        raw = json.dumps(storage_state, separators=(",", ":"))
        s.storage_state_encrypted = settings.encrypt_value(raw)
        s.storage_state_hash = hashlib.sha256(raw.encode()).hexdigest()
        s.state = "ACTIVE"
        s.state_reason = "human login completed" if by not in ("auto-recovery", "recovery") else f"login completed by {by} with the saved credentials"
        s.logged_in_by = by
        s.logged_in_at = datetime.now(timezone.utc)
        s.last_verified_at = s.logged_in_at
        await self._resume_source_if_paused(respect_admin=by in ("auto-recovery", "recovery"))
        await self.db.flush()
        await notify(self.db, level="info", code="SLOT_ACTIVE", message=f"slot {slot_number} active (login by {by})", source_name=self.source.source_name)
        return s

    def is_admin_paused(self) -> bool:
        """A pause an admin set from the dashboard is never lifted by automatic recovery."""
        if self.source.state != "PAUSED":
            return False
        cfg = dict(self.source.config_json or {})
        if cfg.get("paused_by_admin"):
            return True
        return "admin" in (self.source.state_reason or "").lower()

    async def _resume_source_if_paused(self, *, respect_admin: bool = False) -> None:
        if self.source.state != "PAUSED":
            return
        if respect_admin and self.is_admin_paused():
            return
        self.source.state = "ACTIVE"
        self.source.state_reason = None
        self.source.state_changed_at = datetime.now(timezone.utc)
        self.source.next_scrape_at = datetime.now(timezone.utc)
        cfg = dict(self.source.config_json or {})
        if cfg.get("paused_by_admin"):
            await merge_source_config(self.db, self.source, {"paused_by_admin": False})

    async def reactivate_slot(self, slot_number: int, reason: str, *, by: str = "recovery") -> BrowserSessionSlot:
        """A slot the site had bounced turns out to hold a live session after a cool-down (the site
        throttled the account rather than ending the login): put it back into rotation."""
        s = await self.slot(slot_number)
        s.state = "ACTIVE"
        s.state_reason = reason[:1000]
        s.last_verified_at = datetime.now(timezone.utc)
        await self._resume_source_if_paused(respect_admin=True)
        await self.db.flush()
        await notify(self.db, level="info", code="SLOT_ACTIVE", message=f"slot {slot_number} active again: {reason} ({by})", source_name=self.source.source_name)
        return s

    def load_storage_state(self, slot: BrowserSessionSlot) -> Dict[str, Any]:
        if not slot.storage_state_encrypted:
            raise NoActiveSlot(f"slot {slot.slot_number} has no storage state")
        return json.loads(settings.decrypt_value(slot.storage_state_encrypted))

    async def refresh_storage_state(
        self,
        slot_number: int,
        storage_state: Dict[str, Any],
        *,
        expected_hash: Optional[str] = None,
    ) -> Optional[str]:
        """Keep an ACTIVE slot's stored session current with the cookies the site has renewed during
        a run. The login itself is still the human's; only its live continuation is stored, so the next
        job opens with the renewed cookies instead of the ones captured at login time.

        Compare-and-update: the row is written only while it is still ACTIVE and still holds the state
        this browser was opened with (`expected_hash`). A human login completed meanwhile, or an admin
        clear, changes that hash or state and therefore wins; the stale browser's cookies never
        overwrite it. Returns the new hash when the stored state changed, else None."""
        if not isinstance(storage_state, dict) or not storage_state.get("cookies"):
            return None
        raw = json.dumps(storage_state, separators=(",", ":"))
        digest = hashlib.sha256(raw.encode()).hexdigest()
        now = datetime.now(timezone.utc)
        guard = [
            BrowserSessionSlot.source_name == self.source.source_name,
            BrowserSessionSlot.slot_number == slot_number,
            BrowserSessionSlot.state == "ACTIVE",
            BrowserSessionSlot.storage_state_encrypted.isnot(None),
        ]
        if expected_hash is not None:
            guard.append(BrowserSessionSlot.storage_state_hash == expected_hash)
        if expected_hash is not None and digest == expected_hash:
            await self.db.execute(update(BrowserSessionSlot).where(*guard).values(last_verified_at=now))
            return None
        result = await self.db.execute(
            update(BrowserSessionSlot)
            .where(*guard, BrowserSessionSlot.storage_state_hash != digest)
            .values(storage_state_encrypted=settings.encrypt_value(raw), storage_state_hash=digest, last_verified_at=now)
        )
        changed = int(result.rowcount or 0) > 0
        # Refresh the in-memory row so later reads in this session see what the database holds.
        for row in await self.slots():
            if row.slot_number == slot_number:
                await self.db.refresh(row)
        if not changed:
            logger.info(
                "slot %s storage state not refreshed: the row changed meanwhile (new human login, admin clear or paused slot); the newer state is kept",
                slot_number,
            )
            return None
        logger.info("slot %s storage state refreshed from the live browser: %s", slot_number, ", ".join(cookie_summary(storage_state)) or "no cookies")
        return digest

    async def save_login_credentials(self, slot_number: int, username: str, password: str, *, by: str = "operator") -> BrowserSessionSlot:
        s = await self.slot(slot_number)
        now = datetime.now(timezone.utc)
        s.login_username_encrypted = settings.encrypt_value(username.strip())
        s.login_password_encrypted = settings.encrypt_value(password)
        s.login_credentials_updated_at = now
        s.login_credentials_updated_by = by
        await self.db.flush()
        return s

    def load_login_credentials(self, slot: BrowserSessionSlot) -> Optional[Dict[str, str]]:
        if not slot.login_username_encrypted or not slot.login_password_encrypted:
            return None
        try:
            username = settings.decrypt_value(slot.login_username_encrypted).strip()
            password = settings.decrypt_value(slot.login_password_encrypted)
        except Exception as exc:
            logger.warning(
                "Ignoring malformed saved credentials for %s slot %s: %s",
                self.source.source_name,
                slot.slot_number,
                exc,
            )
            return None
        if not username or not password:
            return None
        return {"username": username, "password": password}

    async def clear_login_credentials(self, slot_number: int) -> BrowserSessionSlot:
        s = await self.slot(slot_number)
        s.login_username_encrypted = None
        s.login_password_encrypted = None
        s.login_credentials_updated_at = None
        s.login_credentials_updated_by = None
        await self.db.flush()
        return s

    # ---------------------------------------------------------------- state transitions
    async def mark_needs_human_login(self, slot_number: int, reason: str) -> None:
        s = await self.slot(slot_number)
        s.state = "NEEDS_HUMAN_LOGIN"
        s.state_reason = reason[:1000]
        await self.db.flush()
        await notify(self.db, level="warning", code="NEEDS_HUMAN_LOGIN", message=f"slot {slot_number}: {reason}", source_name=self.source.source_name)
        if await self.alternate_active_slot(slot_number) is None:
            await self.pause_source(f"no valid slot; slot {slot_number}: {reason}")

    async def pause_source(self, reason: str) -> None:
        self.source.state = "PAUSED"
        self.source.state_reason = reason[:1000]
        self.source.state_changed_at = datetime.now(timezone.utc)
        await self.db.flush()
        await notify(self.db, level="warning", code="SOURCE_PAUSED", message=reason, source_name=self.source.source_name)

    async def halt_source(self, reason: str, slot_number: Optional[int] = None) -> None:
        """Explicit block. No slot switch, no managed fetch, no proxy/stealth. Admin must re-enable."""
        self.source.state = "HALTED"
        self.source.state_reason = reason[:1000]
        self.source.state_changed_at = datetime.now(timezone.utc)
        self.source.requires_admin_review = True
        if slot_number is not None:
            s = await self.slot(slot_number)
            s.state = "HALTED"
            s.state_reason = reason[:1000]
            s.halted_at = datetime.now(timezone.utc)
        await self.db.flush()
        await notify(self.db, level="critical", code="SOURCE_HALTED", message=f"explicit block — {reason}. No bypass attempted; admin review required.", source_name=self.source.source_name)

    async def touch(self, slot_number: int) -> None:
        s = await self.slot(slot_number)
        s.last_used_at = datetime.now(timezone.utc)
        s.last_verified_at = s.last_used_at
        await self.db.flush()


# --------------------------------------------------------------------------- Playwright browser

def classify_case_file_response(status, body, *, captured_body=None) -> str:
    """Why POST /Login/GetCaseFile did or did not return the judgment text."""
    from scraper.pls_case_classification import (
        THROTTLE_RE, USAGE_RE, is_judgment_body, response_parts,
    )

    text = str(body or "")
    low = text.lower()
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None
    if code == 429:
        return "throttled_429"
    if code == 503:
        return "throttled_503"

    visible, flagged = response_parts(text)
    message = visible.lower()
    judgment = is_judgment_body(visible) or (
        not text.strip() and code in (None, 200)
        and bool(captured_body) and is_judgment_body(captured_body)
    )
    # A successful response containing a judgment is not a throttle because of words
    # in that judgment (for example, an employment quota or a rate limit).
    if judgment and code in (None, 200):
        return "ok"

    limited_context = len(visible) <= 2000
    if not judgment and (flagged or (limited_context and code in (None, 200) and THROTTLE_RE.search(message))):
        return "throttled_429"
    if not judgment and (
        code in (401, 403)
        or (limited_context and ("/login/mainpage" in low or "session has expired" in message))
    ):
        return "session_error"
    if not judgment and limited_context and (
        USAGE_RE.search(message)
        or message.strip(" .!:") in ("quota", "subscription", "quota limit", "subscription limit")
    ):
        return "usage_limit"
    if code is not None and code >= 500:
        return f"server_error_{code}"
    if code is not None and code != 200:
        return f"http_{code}"
    if text.strip() in ("1", ""):
        return "site_error_or_empty"
    return "ok"

class PlaywrightBrowser:
    """Headless Chromium bound to one slot's storage state. Ordinary search-page fields are
    automated normally; verification pages are never solved."""

    def __init__(
        self,
        storage_state: Dict[str, Any],
        slot_number: int,
        *,
        base_url: str,
        headless: Optional[bool] = None,
        allow_list: Optional[List[str]] = None,
        document_cdn_hosts: Optional[List[str]] = None,
        enforce_policy_on_requests: bool = False,
        allow_private_for_tests: Optional[bool] = None,
        user_agent: Optional[str] = None,
    ):
        self.slot_number = slot_number
        self._storage_state = storage_state
        self.base_url = base_url
        self._headless = settings.PLAYWRIGHT_HEADLESS if headless is None else headless
        # With enforce_policy_on_requests every request the browser makes is checked before it
        # leaves: a navigation (a redirect included) must pass the full URL policy, and any other
        # request (script, style, image, XHR) must at least not reach a private, loopback,
        # link-local or metadata address. Disallowed requests are aborted.
        self._enforce_policy_on_requests = enforce_policy_on_requests
        self._allow_private = bool(settings.DEBUG) if allow_private_for_tests is None else bool(allow_private_for_tests)
        # None keeps Chromium's own User-Agent (the login browser looks like the operator's
        # browser); a public source's browser identifies itself as the public fetcher does, so the
        # robots rules evaluated for that agent are the ones that apply to the request made.
        self._user_agent = user_agent
        host = ""
        try:
            from urllib.parse import urlparse

            host = (urlparse(base_url).hostname or "").lower()
        except Exception:
            host = ""
        self._allow_list = list(allow_list or ([host] if host else ["www.pakistanlawsite.com"]))
        self._document_cdn_hosts = list(document_cdn_hosts or [])
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    def _assert_url_policy(self, url: str) -> str:
        return check_url_policy(
            url,
            self._allow_list,
            document_cdn_hosts=self._document_cdn_hosts,
            allow_private_for_tests=self._allow_private,
        )

    def request_allowed(self, url: str, resource_type: str = "document") -> bool:
        """Whether a request the page wants to make may leave: navigations under the full URL
        policy (allow-list and address guard), everything else under the address guard alone."""
        if resource_type == "document":
            try:
                self._assert_url_policy(url)
                return True
            except URLPolicyError:
                return False
        from scraper.security import METADATA_HOSTS, resolve_is_safe

        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host or host in METADATA_HOSTS:
            return False
        return True if self._allow_private else resolve_is_safe(host)

    async def _route_request(self, route, request) -> None:
        if getattr(settings, "PLS_BLOCK_HEAVY_RESOURCES", False) and request.resource_type in (
            "image",
            "media",
            "font",
        ):
            await route.abort("blockedbyclient")
            return
        if self.request_allowed(request.url, request.resource_type):
            await route.continue_()
        else:
            logger.info("browser request aborted by policy: %s (%s)", safe_url_for_record(request.url), request.resource_type)
            await route.abort("blockedbyclient")

    async def start(self) -> "PlaywrightBrowser":
        from playwright.async_api import async_playwright

        try:
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(headless=self._headless, executable_path=settings.PLAYWRIGHT_EXECUTABLE_PATH or None)
            self._context = await self._browser.new_context(storage_state=self._storage_state, user_agent=self._user_agent)
            if self._enforce_policy_on_requests:
                await self._context.route("**/*", self._route_request)
            self._page = await self._context.new_page()
            self._page.set_default_timeout(settings.PLAYWRIGHT_TIMEOUT_MS)
            self._page.set_default_navigation_timeout(settings.PLAYWRIGHT_TIMEOUT_MS)
        except BaseException:
            # Starting failed or was cancelled partway (launch, context, page or route setup).
            # Whatever was already created is closed here: the caller never receives this
            # instance, so nothing else could close it and its Chromium would stay alive.
            # close() never raises, so the original error or cancellation propagates unchanged.
            await self.close()
            raise
        return self

    async def _wrap(self, coro):
        from playwright.async_api import Error as PWError

        try:
            return await coro
        except PWError as exc:
            msg = str(exc)
            if any(k in msg for k in ("Target closed", "Browser has been closed", "net::ERR_", "Navigation failed", "Timeout", "disconnected", "Connection closed", "Download is starting")):
                raise BrowserDisconnected(msg) from exc
            raise

    @staticmethod
    def _header_int(resp, name: str) -> Optional[int]:
        if resp is None:
            return None
        raw = resp.headers.get(name) or resp.headers.get(name.lower())
        if raw in (None, ""):
            return None
        try:
            return int(str(raw).strip())
        except Exception:
            return None

    async def _dom_shape(self) -> Dict[str, Any]:
        # Keep this evaluate cheap: never walk every DataTables row or serialize
        # multi-MB innerText/outerHTML here — that is what hung CitationSearch.
        return await self._wrap(
            self._page.evaluate(
                """() => {
                    const body = document.body;
                    const grid = document.getElementById('archivedpatientGrid');
                    let archivedpatient_rows = 0;
                    if (grid) {
                        const tbody = grid.tBodies && grid.tBodies[0];
                        archivedpatient_rows = tbody && tbody.rows ? tbody.rows.length : 0;
                    }
                    // innerText forces style + layout of the whole document: on the 20k-row
                    // CitationSearch grid that alone takes seconds. Build the preview from the
                    // chrome around the grid instead (textContent needs no layout).
                    let body_preview = '';
                    if (grid && archivedpatient_rows > 500) {
                        const parts = [];
                        const children = body ? body.children : [];
                        for (let i = 0; i < children.length && parts.join(' ').length < 400; i += 1) {
                            const el = children[i];
                            if (!el || el === grid || el.contains(grid) || el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
                            const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
                            if (t) parts.push(t);
                        }
                        body_preview = parts.join(' ').slice(0, 400);
                    } else {
                        body_preview = (body && body.innerText ? body.innerText : '').slice(0, 400);
                    }
                    return {
                        forms: document.forms ? document.forms.length : 0,
                        inputs: document.querySelectorAll('input').length,
                        has_archivedpatient_grid: Boolean(grid),
                        archivedpatient_rows,
                        has_logout: Boolean(document.querySelector('a[href*="logout" i], a[href*="logoff" i]')),
                        body_preview,
                    };
                }"""
            )
        )

    async def _capture_archived_grid_snapshot(self, *, start_row: int = 0, max_rows_override: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Compact row extract for archivedpatientGrid without page.content().

        Critical performance rules:
        - iterate tbody.rows up to maxRows (do NOT Array.from(querySelectorAll(...)))
        - never read tr.innerHTML (re-serializes huge row markup)
        - synthesize detail URLs from casetypeid when anchors are absent
        """
        max_rows = int(max_rows_override or settings.PLS_ARCHIVED_GRID_MAX_ROWS)
        safe_start_row = max(0, int(start_row or 0))
        logger.info(
            "archivedpatientGrid compact snapshot starting slot=%s max_rows=%s start_row=%s url=%s",
            self.slot_number,
            max_rows,
            safe_start_row,
            self._page.url if self._page else None,
        )
        started = datetime.now(timezone.utc)
        try:
            snapshot = await asyncio.wait_for(
                self._wrap(
                    self._page.evaluate(
                        "async ({ maxRows, startRow }) => {\n"
                        + ARCHIVED_GRID_SEEK_JS
                        + """
                    const table = document.getElementById('archivedpatientGrid');
                    if (!table) return null;
                    const requestedStartRow = Number.isFinite(Number(startRow)) ? Math.max(0, Math.floor(Number(startRow))) : 0;
                    let appliedStartRow = 0;
                    let totalRows = null;
                    let pageLength = null;
                    let seekMode = 'none';
                    try {
                        const seek = await seekArchivedGridAbsolute(table, startRow, maxRows);
                        if (seek) {
                            totalRows = seek.total_rows;
                            pageLength = seek.page_length;
                            seekMode = seek.seek_mode || 'none';
                            if (seekMode === 'datatable' || seekMode === 'dom_absolute') {
                                appliedStartRow = Number.isFinite(Number(seek.start_row)) ? Math.max(0, Math.floor(Number(seek.start_row))) : 0;
                            } else {
                                appliedStartRow = 0;
                            }
                        }
                    } catch (_seekError) {
                        // Keep compact snapshot resilient; live path is DOM slice, DT is optional.
                        appliedStartRow = 0;
                        seekMode = 'none';
                    }
                    if (seekMode !== 'datatable' && seekMode !== 'dom_absolute') {
                        appliedStartRow = 0;
                        const tbody = (table.tBodies && table.tBodies[0]) || table.querySelector('tbody');
                        const trCollection = tbody && tbody.rows ? tbody.rows : [];
                        // Only scroll a row that is actually in this DOM page. Do not map a
                        // deep start_row onto the last first-page row — that invents an offset.
                        const inDom = requestedStartRow < trCollection.length ? trCollection[requestedStartRow] : null;
                        if (inDom && inDom.scrollIntoView) {
                            try {
                                inDom.scrollIntoView({ block: 'nearest' });
                                if (seekMode === 'unavailable' || seekMode === 'none') {
                                    seekMode = 'scroll';
                                }
                            } catch (_scrollError) {
                                if (seekMode === 'unavailable' || seekMode === 'none') {
                                    seekMode = 'dom';
                                }
                            }
                        } else if (seekMode === 'unavailable' || seekMode === 'none') {
                            seekMode = 'dom';
                        }
                    }
                    const headers = Array.from(table.querySelectorAll('thead th')).map((th) => (th.textContent || '').trim());
                    const normalizedHeaders = headers.map((h) => h.toLowerCase().replace(/\\s+/g, ' ').trim());
                    const pickIndex = (hints, fallbackIndex) => {
                        for (let i = 0; i < normalizedHeaders.length; i += 1) {
                            const header = normalizedHeaders[i];
                            if (hints.some((hint) => header.includes(hint))) {
                                return i;
                            }
                        }
                        return fallbackIndex;
                    };
                    const nonReadIndexes = normalizedHeaders
                        .map((h, idx) => ({ h, idx }))
                        .filter((entry) => !entry.h.includes('read'))
                        .map((entry) => entry.idx);
                    const citationIdx = pickIndex(['citation'], nonReadIndexes[0] ?? 0);
                    const titleIdx = pickIndex(['title', 'party'], nonReadIndexes[1] ?? 1);
                    const courtIdx = pickIndex(['court'], nonReadIndexes[2] ?? 2);
                    const cellAt = (cells, idx) => (idx >= 0 && idx < cells.length ? (cells[idx] || '') : '');
                    const rows = [];
                    const tbody = (table.tBodies && table.tBodies[0]) || table.querySelector('tbody');
                    const trCollection = tbody && tbody.rows ? tbody.rows : [];
                    // Live default: full <tr> list — slice [offset : offset+page_size].
                    // DataTables fallback already materialized the window; harvest from 0.
                    const harvestStart = (seekMode === 'dom_absolute') ? appliedStartRow : 0;
                    const limit = Math.min(trCollection.length || 0, harvestStart + maxRows);
                    for (let i = harvestStart; i < limit; i += 1) {
                        const tr = trCollection[i];
                        if (!tr) continue;
                        const tdNodes = tr.cells || tr.querySelectorAll('td');
                        const cells = [];
                        for (let c = 0; c < tdNodes.length; c += 1) {
                            cells.push((tdNodes[c].textContent || '').trim());
                        }
                        const anchors = tr.querySelectorAll('a[href]');
                        let detailUrl = null;
                        let pdfUrl = null;
                        for (let a = 0; a < anchors.length; a += 1) {
                            const href = anchors[a].href || '';
                            if (!href) continue;
                            if (!pdfUrl && href.toLowerCase().endsWith('.pdf')) {
                                pdfUrl = href;
                            } else if (!detailUrl) {
                                detailUrl = href;
                            }
                        }
                        if (!detailUrl) {
                            const readControl = tr.querySelector(
                                'input.courtWiseSearchBtn[casetypeid], .courtWiseSearchBtn[casetypeid], [casetypeid]'
                            );
                            const caseTypeId = readControl && readControl.getAttribute('casetypeid')
                                ? readControl.getAttribute('casetypeid').trim()
                                : '';
                            if (caseTypeId) {
                                detailUrl = `${window.location.origin}/Login/ReferenceCaseLawSearch?CaseName=${encodeURIComponent(caseTypeId)}&court=&Row=0&bookName=undefined`;
                            }
                        }
                        rows.push({
                            citation: cellAt(cells, citationIdx),
                            title: cellAt(cells, titleIdx),
                            court: cellAt(cells, courtIdx),
                            detail_url: detailUrl,
                            pdf_url: pdfUrl,
                        });
                    }
                    const nextRoot = document.getElementById('archivedpatientGrid_next');
                    const nextLink = (nextRoot && nextRoot.querySelector('a'))
                        || document.querySelector('.dataTables_paginate a.next, a[rel="next"]');
                    const nextDisabled = nextLink
                        ? (nextLink.classList.contains('disabled') || (nextLink.parentElement && nextLink.parentElement.classList.contains('disabled')))
                        : true;
                    const domTotalRows = trCollection.length || 0;
                    const resolvedTotalRows = Number.isFinite(totalRows) && totalRows >= 0
                        ? totalRows
                        : domTotalRows;
                    return {
                        headers,
                        rows,
                        next_url: !nextDisabled && nextLink && nextLink.href ? nextLink.href : null,
                        // Do not read document.body.innerText here: it forces layout of the entire
                        // CitationSearch grid regardless of the compact row window.
                        body_preview: '',
                        has_logout: Boolean(document.querySelector('a[href*="logout" i], a[href*="logoff" i]')),
                        total_rows: resolvedTotalRows,
                        requested_start_row: requestedStartRow,
                        start_row: appliedStartRow,
                        seek_mode: seekMode,
                        page_length: Number.isFinite(pageLength) && pageLength > 0 ? Math.floor(pageLength) : null,
                    };
                }""",
                        {"maxRows": max_rows, "startRow": safe_start_row},
                    )
                ),
                timeout=max(8.0, float(getattr(settings, "PLS_ARCHIVED_GRID_SNAPSHOT_TIMEOUT_SECONDS", 20) or 20)),
            )
        except asyncio.TimeoutError as exc:
            elapsed = (datetime.now(timezone.utc) - started).total_seconds()
            logger.warning(
                "archivedpatientGrid compact snapshot timed out after %.1fs slot=%s max_rows=%s",
                elapsed,
                self.slot_number,
                max_rows,
            )
            if max_rows > 50:
                # The page is still open: try a smaller window before treating the browser as gone
                # (a reconnect re-renders the whole 10-16 MB grid and would time out the same way).
                smaller = max(50, max_rows // 2)
                logger.warning("archivedpatientGrid retrying compact snapshot with max_rows=%s", smaller)
                return await self._capture_archived_grid_snapshot(start_row=start_row, max_rows_override=smaller)
            raise BrowserDisconnected(
                f"archivedpatientGrid compact snapshot timed out after {elapsed:.1f}s"
            ) from exc
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        row_count = len((snapshot or {}).get("rows") or []) if snapshot else 0
        total_rows = (snapshot or {}).get("total_rows") if snapshot else None
        logger.info(
            "archivedpatientGrid compact snapshot done slot=%s rows=%s total_rows=%s start_row=%s seek_mode=%s elapsed=%.1fs",
            self.slot_number,
            row_count,
            total_rows,
            (snapshot or {}).get("start_row") if snapshot else None,
            (snapshot or {}).get("seek_mode") if snapshot else None,
            elapsed,
        )
        return snapshot

    @staticmethod
    def _render_compact_archived_grid_html(snapshot: Dict[str, Any]) -> str:
        # Body cells are always citation/title/court/read — ignore live DataTables headers
        # (often include a leading "#") so introspect column indexes stay aligned.
        headers = ["Citation", "Title", "Court", "Read"]
        rows = snapshot.get("rows") or []
        parts: List[str] = ["<html><body>"]
        if snapshot.get("has_logout"):
            parts.append("<a href=\"/logout\">Logout</a>")
        parts.append("<table id=\"archivedpatientGrid\"><thead><tr>")
        for h in headers:
            parts.append(f"<th>{html.escape(str(h))}</th>")
        parts.append("</tr></thead><tbody>")
        for row in rows:
            parts.append("<tr>")
            parts.append(f"<td>{html.escape(str(row.get('citation') or ''))}</td>")
            parts.append(f"<td>{html.escape(str(row.get('title') or ''))}</td>")
            parts.append(f"<td>{html.escape(str(row.get('court') or ''))}</td>")
            href = row.get("detail_url") or row.get("pdf_url")
            if href:
                parts.append(f"<td><a href=\"{html.escape(str(href), quote=True)}\">Read</a></td>")
            else:
                parts.append("<td></td>")
            parts.append("</tr>")
        parts.append("</tbody></table>")
        if snapshot.get("next_url"):
            parts.append(f"<a rel=\"next\" href=\"{html.escape(str(snapshot['next_url']), quote=True)}\">Next</a>")
        preview = snapshot.get("body_preview") or ""
        if preview:
            parts.append(f"<div id=\"guard_preview\">{html.escape(str(preview))}</div>")
        parts.append("</body></html>")
        return "".join(parts)

    @staticmethod
    def _render_oversize_stub(dom: Dict[str, Any], *, content_length: Optional[int]) -> str:
        preview = dom.get("body_preview") or ""
        fields = [
            ("inputs", dom.get("inputs", 0)),
            ("forms", dom.get("forms", 0)),
            ("content_length", content_length if content_length is not None else "unknown"),
        ]
        attrs = " ".join(f"data-{k}=\"{html.escape(str(v), quote=True)}\"" for k, v in fields)
        return (
            f"<html><body><div id=\"oversize_guard\" {attrs}>"
            "oversized page skipped by Playwright guard"
            "</div>"
            f"<div id=\"guard_preview\">{html.escape(str(preview))}</div>"
            "</body></html>"
        )

    async def _capture_html(self, *, resp=None, archived_grid_start_row: int = 0) -> tuple[str, Dict[str, Any]]:
        dom = await self._dom_shape()
        content_length = self._header_int(resp, "content-length")
        has_grid = bool(dom.get("has_archivedpatient_grid"))
        oversized = False
        if content_length is not None and content_length >= settings.PLAYWRIGHT_MAX_HTML_BYTES:
            oversized = True
        if int(dom.get("inputs") or 0) >= settings.PLAYWRIGHT_OVERSIZE_INPUT_THRESHOLD:
            oversized = True
        # CitationSearch often omits Content-Length (chunked/gzip) and can sit under the
        # input threshold while the live DOM is still ~10-16MB. Always compact when the
        # archived grid is present — never call page.content() on that surface.
        if has_grid:
            snapshot = await self._capture_archived_grid_snapshot(start_row=archived_grid_start_row)
            if snapshot:
                html_compact = self._render_compact_archived_grid_html(snapshot)
                metadata = {
                    "content_guard": "archivedpatientGrid_compact",
                    "inputs": int(dom.get("inputs") or 0),
                    "forms": int(dom.get("forms") or 0),
                    "content_length": content_length,
                    "rows": len(snapshot.get("rows") or []),
                    "row_cap": int(settings.PLS_ARCHIVED_GRID_MAX_ROWS),
                    "total_rows": snapshot.get("total_rows"),
                    "start_row": snapshot.get("start_row"),
                    "requested_start_row": snapshot.get("requested_start_row"),
                    "seek_mode": snapshot.get("seek_mode"),
                    "page_length": snapshot.get("page_length"),
                    "oversized_hint": oversized,
                }
                snapshot.clear()
                await self.release_citation_grid_dom()
                return html_compact, metadata
            logger.warning(
                "archivedpatientGrid present but compact snapshot failed slot=%s url=%s; refusing page.content()",
                self.slot_number,
                self._page.url,
            )
            stub = self._render_oversize_stub(dom, content_length=content_length)
            return stub, {
                "content_guard": "archivedpatientGrid_snapshot_failed",
                "inputs": int(dom.get("inputs") or 0),
                "forms": int(dom.get("forms") or 0),
                "content_length": content_length,
                "grid_snapshot_failed": True,
            }
        if oversized:
            logger.warning(
                "oversized HTML guard tripped for slot=%s url=%s inputs=%s content_length=%s",
                self.slot_number,
                self._page.url,
                dom.get("inputs"),
                content_length,
            )
            stub = self._render_oversize_stub(dom, content_length=content_length)
            return stub, {
                "content_guard": "oversize_stub",
                "inputs": int(dom.get("inputs") or 0),
                "forms": int(dom.get("forms") or 0),
                "content_length": content_length,
            }
        return await self._wrap(self._page.content()), {}

    async def _capture_case_description_modal(self) -> Dict[str, Any]:
        wait_ms = int(max(0.0, float(getattr(settings, "PLS_CASE_DESCRIPTION_WAIT_SECONDS", 6.0) or 0.0)) * 1000)
        return await self._wrap(
            self._page.evaluate(
                """async ({ waitMs }) => {
                const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
                const findTrigger = () => document.querySelector(
                    'input.caseDescription[value="Case Description"], input.caseDescription'
                );
                let trigger = findTrigger();
                // The control is rendered by the page's own scripts after domcontentloaded; a page
                // classified before it appears would be recorded as headnote-only by mistake.
                const deadline = Date.now() + Math.max(0, Number(waitMs) || 0);
                while (!trigger && Date.now() < deadline) {
                    await sleep(150);
                    trigger = findTrigger();
                }
                if (!trigger) {
                    return {
                        case_description_selector_found: false,
                        case_description_modal_found: false,
                        case_description_modal_text: null,
                        case_description_modal_text_length: 0,
                    };
                }
                try {
                    if (trigger.scrollIntoView) {
                        trigger.scrollIntoView({ block: 'center', inline: 'nearest' });
                    }
                } catch (_scrollError) {}
                try {
                    trigger.click();
                } catch (_clickError) {
                    try {
                        trigger.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
                    } catch (_dispatchError) {}
                }
                let modal = null;
                let text = '';
                for (let i = 0; i < 80; i += 1) {
                    modal = document.querySelector('#ExceptionResponseScreen1');
                    text = modal && modal.innerText ? modal.innerText.trim() : '';
                    const hasBeforeMarker = /Before.+/i.test(text);
                    const hasReporterMarker = /CLC|SCMR|PLD/i.test(text);
                    if (text.length >= 2000 || hasBeforeMarker || hasReporterMarker) {
                        break;
                    }
                    await sleep(150);
                }
                return {
                    case_description_selector_found: true,
                    case_description_modal_found: Boolean(modal),
                    case_description_modal_text: text || null,
                    case_description_modal_text_length: text.length,
                };
            }""",
                {"waitMs": wait_ms},
            )
        )

    async def activate_citation_search_from_dashboard(
        self,
        *,
        check_page: PageResult,
        discovery: List[Dict[str, Any]],
        archived_grid_start_row: int = 0,
    ) -> Optional[PageResult]:
        """Click a dashboard citation-search control when link navigation is required."""
        selectors = [
            'a[href*="GetStatuesSearch" i]',
            'a[href*="GetStatue" i]',
            'a[href*="CitationSearch" i]',
        ]
        if "pakistanlawsite" in str(self.base_url or "").lower():
            from scraper.pls_account_limit import before_pls_request

            await before_pls_request("dashboard_click")
        for selector in selectors:
            locator = self._page.locator(selector).first
            try:
                if await locator.count() == 0:
                    continue
            except Exception:
                continue
            try:
                async with self._page.expect_navigation(
                    wait_until="domcontentloaded",
                    timeout=settings.PLAYWRIGHT_TIMEOUT_MS,
                ):
                    await self._wrap(locator.click())
            except Exception:
                await self._wrap(locator.click())
            html_text, metadata = await self._capture_html(archived_grid_start_row=archived_grid_start_row)
            return PageResult(
                url=self._page.url,
                html=html_text,
                status=200,
                metadata={**(metadata or {}), "requested_url": check_page.url, "final_url": self._page.url},
            )
        return None

    async def goto(self, url: str, **kwargs: Any) -> PageResult:
        archived_grid_start_row = kwargs.get("archived_grid_start_row", 0)
        capture_case_description_modal = bool(kwargs.get("capture_case_description_modal", False))
        referer = (kwargs.get("referer") or "").strip() or None
        try:
            url = self._assert_url_policy(url)
        except DNSUnavailable as exc:
            raise BrowserDisconnected(str(exc)) from exc
        except URLPolicyError as exc:
            raise ExplicitBlock("url_policy", str(exc)) from exc
        goto_kwargs: Dict[str, Any] = {
            "wait_until": "domcontentloaded",
            "timeout": settings.PLAYWRIGHT_TIMEOUT_MS,
        }
        if referer:
            goto_kwargs["referer"] = referer
        if "pakistanlawsite" in str(self.base_url or "").lower() or "pakistanlawsite" in str(url or "").lower():
            from scraper.pls_account_limit import before_pls_request

            await before_pls_request("goto")
        resp = await self._wrap(self._page.goto(url, **goto_kwargs))
        try:
            self._assert_url_policy(self._page.url)
        except DNSUnavailable as exc:
            raise BrowserDisconnected(str(exc)) from exc
        except URLPolicyError as exc:
            raise ExplicitBlock("url_policy", str(exc)) from exc
        try:
            html_text, metadata = await self._capture_html(resp=resp, archived_grid_start_row=archived_grid_start_row)
        finally:
            if resp is not None:
                try:
                    await resp.finished()
                except Exception:
                    pass
        if capture_case_description_modal:
            case_file_responses: list = []

            def _note_case_file(resp) -> None:
                try:
                    if "getcasefile" in str(resp.url or "").lower():
                        case_file_responses.append(resp)
                except Exception:
                    pass

            listening = False
            if self._page is not None and hasattr(self._page, "on"):
                try:
                    self._page.on("response", _note_case_file)
                    listening = True
                except Exception:
                    listening = False
            try:
                modal_meta = await self._capture_case_description_modal()
                metadata.update(modal_meta or {})
            except Exception as exc:
                logger.warning(
                    "caseDescription modal capture failed slot=%s url=%s: %s",
                    self.slot_number,
                    self._page.url if self._page else url,
                    exc,
                )
                metadata["case_description_modal_error"] = str(exc)[:500]
            finally:
                if listening and hasattr(self._page, "remove_listener"):
                    try:
                        self._page.remove_listener("response", _note_case_file)
                    except Exception:
                        pass
            # The judgment text comes from POST /Login/GetCaseFile. A 429 there leaves the modal
            # empty while the outer page is HTTP 200, so record that request's own status.
            if case_file_responses:
                last = case_file_responses[-1]
                try:
                    metadata["case_file_status"] = int(last.status)
                except Exception:
                    metadata["case_file_status"] = None
                retry_after = None
                try:
                    from scraper.pls_case_file_guard import retry_after_header

                    retry_after = retry_after_header(last.headers)
                except Exception:
                    retry_after = None
                if retry_after:
                    metadata["case_file_retry_after"] = str(retry_after)[:40]
                try:
                    body = await last.text()
                except Exception:
                    body = ""
                metadata["case_file_reason"] = classify_case_file_response(
                    metadata.get("case_file_status"),
                    body,
                    captured_body=metadata.get("case_description_modal_text"),
                )
            elif metadata.get("case_description_selector_found"):
                metadata["case_file_reason"] = "no_getcasefile_response"
        status = resp.status if resp else 200
        if status in (429, 503) and ("pakistanlawsite" in str(self.base_url or "").lower() or "pakistanlawsite" in str(url or "").lower()):
            from scraper.pls_account_limit import record_account_throttle
            from scraper.pls_case_file_guard import parse_retry_after, retry_after_header

            retry = parse_retry_after(retry_after_header(resp.headers) if resp is not None else None)
            await record_account_throttle(f"HTTP {status}", retry)
        ctype = (resp.headers.get("content-type", "") if resp else "")
        requested_url = url
        if resp is not None and status in (429, 503):
            from scraper.pls_case_file_guard import retry_after_header

            outer_retry = retry_after_header(resp.headers)
            if outer_retry:
                metadata["retry_after"] = str(outer_retry)[:40]
        final_url = self._page.url
        metadata["requested_url"] = requested_url
        metadata["final_url"] = final_url
        if referer:
            metadata["referer"] = referer
        has_case_content = bool(re.search(r"Citation\s*Name\s*:", html_text or "", flags=re.IGNORECASE))
        requested_reference_path = bool(re.search(r"ReferenceCaseLawSearch", requested_url or "", flags=re.IGNORECASE))
        rewrite_login_check = (
            bool(re.search(r"/login/check(?:[/?#]|$)", final_url or "", flags=re.IGNORECASE))
            and (requested_reference_path or has_case_content)
        )
        result_url = requested_url if rewrite_login_check else final_url
        if rewrite_login_check:
            metadata["url_rewritten_from_login_check"] = True
        page = PageResult(url=result_url, html=html_text, status=status, content_type=ctype, metadata=metadata)
        if "pakistanlawsite" in str(self.base_url or "").lower():
            from scraper.pls_case_file_guard import page_retry_after, page_throttle_reason
            from scraper.pls_account_limit import record_account_throttle

            reason = page_throttle_reason(page)
            if reason and status not in (429, 503):
                await record_account_throttle(reason, page_retry_after(page))
        return page

    async def _wait_for_post_submit_navigation(self, trigger) -> None:
        from playwright.async_api import TimeoutError as PWTimeoutError

        try:
            async with self._page.expect_navigation(
                wait_until="domcontentloaded",
                timeout=settings.PLAYWRIGHT_TIMEOUT_MS,
            ):
                await self._wrap(trigger())
        except PWTimeoutError:
            # Some search surfaces update in-place without a full document navigation.
            return

    async def ensure_dashboard_citation_search_panel_visible(self) -> None:
        """Select the Citation Search tab on /Login/Check so #Citation_* controls are visible."""
        if self._page is None:
            return
        url = (self._page.url or "").lower()
        if "/login/check" not in url:
            # The panel lives only on the dashboard. Jobs reach submit_search from CitationSearch or a
            # judgment page; returning here left select_option waiting 90 s for a control that is not
            # on the page, and every job and search tick failed that way (7 October 2026).
            check_url = (getattr(settings, "PLS_CHECK_URL", None) or "").strip() or f"{settings.PLS_BASE_URL.rstrip('/')}/Login/Check"
            await self.goto(check_url)
        dropdown = self._page.locator("#Citation_Category_Search_dropdown").first
        try:
            if await dropdown.is_visible():
                return
        except Exception:
            pass
        activation_js = """() => {
          const tab = document.querySelector('input.searchButton[searchtype="citation"]');
          if (tab) {
            try { tab.click(); } catch (_e) {
              tab.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
            }
          }
          document.querySelectorAll('.citationSearchDiv').forEach((el) => {
            el.style.display = '';
            el.style.visibility = 'visible';
            el.hidden = false;
            el.classList.remove('hidden');
          });
        }"""
        try:
            await self._wrap(
                self._page.click('input.searchButton[searchtype="citation"]', timeout=10_000)
            )
        except Exception:
            try:
                await self._wrap(self._page.evaluate(activation_js))
            except Exception:
                pass
        try:
            await self._wrap(
                self._page.wait_for_selector(
                    "#Citation_Category_Search_dropdown",
                    state="visible",
                    timeout=min(15_000, int(settings.PLAYWRIGHT_TIMEOUT_MS)),
                )
            )
        except Exception as exc:
            raise BrowserDisconnected(
                f"Citation Search panel stayed hidden on dashboard (slot {self.slot_number}): {exc}"
            ) from exc

    async def _resolve_select_option(self, selector: str, value: str) -> str:
        """Resolve value against a live <select>'s <option> values/labels before select_option.

        Prevents 90s Playwright timeouts when option casing/spacing differs from the
        canonical query value (e.g. 'PCrLJ' vs 'PCRLJ') and fails fast with the
        available options when the option is genuinely absent.
        """
        if self._page is None:
            return value
        opts = await self._wrap(
            self._page.evaluate(
                """(sel) => {
                  const el = document.querySelector(sel);
                  if (!el || !el.options) return null;
                  return Array.from(el.options).map((o) => [String(o.value ?? ''), String(o.text ?? '')]);
                }""",
                selector,
            )
        )
        if not opts:
            return value
        raw = str(value or "")
        low = raw.strip().lower()
        compact = "".join(low.split())
        for ov, _ol in opts:
            if ov == raw:
                return ov
        for ov, ol in opts:
            if ov.strip().lower() == low or ol.strip().lower() == low:
                return ov
        for ov, ol in opts:
            if "".join(ov.lower().split()) == compact or "".join(ol.lower().split()) == compact:
                return ov
        avail = [ov for ov, _ in opts[:25]]
        raise ValueError(
            f"select_option {selector!r}: value {raw!r} not found in live options {avail}"
        )

    async def submit_search(self, search_map: Dict[str, Any], values: Dict[str, str], **kwargs: Any) -> PageResult:
        from scraper.search_form_roles import resolve_harvest_fields

        archived_grid_start_row = int(kwargs.get("archived_grid_start_row", 0) or 0)
        wait_for_ajax_results = bool(kwargs.get("wait_for_ajax_results"))
        observed_statuses: list = []

        def _note_status(resp) -> None:
            try:
                observed_statuses.append(int(resp.status))
            except Exception:
                pass

        if "pakistanlawsite" in str(self.base_url or "").lower():
            from scraper.pls_account_limit import before_pls_request

            await before_pls_request("submit_search")
        if self._page is not None and hasattr(self._page, "on"):
            try:
                self._page.on("response", _note_status)
            except Exception:
                pass
        if search_map_uses_dashboard_citation_panel(search_map):
            await self.ensure_dashboard_citation_search_panel_visible()
        fields = resolve_harvest_fields(search_map)
        for role, value in values.items():
            f = fields.get(role)
            if not f:
                continue
            sel, kind = f["selector"], f.get("kind", "text")
            if kind == "select":
                resolved_val = await self._resolve_select_option(sel, value)
                await self._wrap(self._page.select_option(sel, value=resolved_val))
            elif kind == "checkbox":
                if value in ("1", "true", "on"):
                    await self._wrap(self._page.check(sel))
                else:
                    await self._wrap(self._page.uncheck(sel))
            else:
                await self._wrap(self._page.fill(sel, value))
        submit = fields.get("submit")
        if submit:
            await self._wait_for_post_submit_navigation(
                lambda: self._page.click(submit["selector"])
            )
        else:
            await self._wait_for_post_submit_navigation(
                lambda: self._page.keyboard.press("Enter")
            )
        if wait_for_ajax_results:
            # Dashboard Citation Search POSTs via XHR into #rightmenu; wait for the grid or a clear result shell.
            try:
                await self._wrap(
                    self._page.wait_for_function(
                        """() => {
                          if (document.getElementById('archivedpatientGrid')) return true;
                          const rm = document.getElementById('rightmenu');
                          if (!rm) return false;
                          const text = (rm.innerText || '').trim();
                          if (/no more result found/i.test(text)) return true;
                          return !!(rm.querySelector('table') || rm.querySelector('a[href]'));
                        }""",
                        timeout=min(45_000, int(settings.PLAYWRIGHT_TIMEOUT_MS)),
                    )
                )
            except Exception as exc:
                logger.warning("submit_search ajax results wait timed out slot=%s: %s", self.slot_number, exc)
        html_text, metadata = await self._capture_html(resp=None, archived_grid_start_row=archived_grid_start_row)
        throttled = sorted({s for s in observed_statuses if s in THROTTLE_HTTP_STATUSES})
        if self._page is not None and hasattr(self._page, "remove_listener"):
            try:
                self._page.remove_listener("response", _note_status)
            except Exception:
                pass
        if throttled:
            # The dashboard search is an XHR; a 429 there leaves the page itself on 200 with an
            # empty or "No more result found" shell. Report the throttle so the harvest does not
            # record the search as a zero.
            metadata = dict(metadata or {})
            metadata["search_throttled_status"] = throttled[0]
            logger.warning("submit_search saw HTTP %s on slot %s; search treated as throttled", throttled[0], self.slot_number)
            if "pakistanlawsite" in str(self.base_url or "").lower():
                from scraper.pls_account_limit import record_account_throttle

                await record_account_throttle(f"HTTP {throttled[0]}")
        return PageResult(url=self._page.url, html=html_text, status=200, metadata=metadata)

    async def live_search_form_html(self) -> str:
        """The current page's form controls only, as small HTML: every <form> with its own attributes and the
        selects, inputs and buttons it owns (labels kept, options capped), never the citation grid. The
        CitationSearch DOM is 10-16 MB, so page.content() is not an option there."""
        if self._page is None:
            return ""
        return await self._wrap(self._page.evaluate(_LIVE_FORM_JS))

    async def visible_text(self) -> str:
        """The text of the page as the browser shows it (the rendered document's innerText)."""
        return await self._wrap(self._page.evaluate("() => (document.body && document.body.innerText) || ''"))

    async def release_citation_grid_dom(self) -> None:
        """Navigate away from CitationSearch after a compact snapshot so the live grid DOM is freed."""
        if self._page is None:
            return
        try:
            await self._wrap(
                self._page.goto(
                    "about:blank",
                    wait_until="domcontentloaded",
                    timeout=min(15_000, int(settings.PLAYWRIGHT_TIMEOUT_MS)),
                )
            )
        except Exception as exc:
            logger.debug("release_citation_grid_dom slot=%s: %s", self.slot_number, exc)

    async def download(self, url: str) -> bytes:
        try:
            url = self._assert_url_policy(url)
        except DNSUnavailable as exc:
            raise BrowserDisconnected(str(exc)) from exc
        except URLPolicyError as exc:
            raise ExplicitBlock("url_policy", str(exc)) from exc
        if "pakistanlawsite" in str(self.base_url or "").lower() or "pakistanlawsite" in str(url or "").lower():
            from scraper.pls_account_limit import before_pls_request

            await before_pls_request("download")
        resp = await self._wrap(self._context.request.get(url))
        try:
            self._assert_url_policy(resp.url)
        except DNSUnavailable as exc:
            raise BrowserDisconnected(str(exc)) from exc
        except URLPolicyError as exc:
            raise ExplicitBlock("url_policy", str(exc)) from exc
        if resp.status in (429, 503) and ("pakistanlawsite" in str(self.base_url or "").lower() or "pakistanlawsite" in str(url or "").lower()):
            from scraper.pls_account_limit import record_account_throttle
            from scraper.pls_case_file_guard import parse_retry_after, retry_after_header

            await record_account_throttle(f"HTTP {resp.status}", parse_retry_after(retry_after_header(resp.headers)))
        if resp.status >= 400:
            if resp.status >= 500:
                raise BrowserDisconnected(f"download HTTP {resp.status}")
            raise RuntimeError(f"download HTTP {resp.status}")
        return await self._wrap(resp.body())

    async def storage_state(self) -> Dict[str, Any]:
        return await self._context.storage_state()

    async def export_storage_state(self) -> Dict[str, Any]:
        """The live session (cookies + localStorage) as the site has renewed it during this run."""
        return await self._wrap(self._context.storage_state())

    async def close(self) -> None:
        """Close the page, context, browser and Playwright driver. Never raises: a failure or a
        cancellation during teardown is logged and the next object is still closed, so teardown
        cannot hide the error that ended the caller's work. Safe to call more than once."""
        page, context, browser, pw = self._page, self._context, self._browser, self._pw
        # Drop the references first so a second close (or a close racing this one) does nothing.
        self._page = None
        self._context = None
        self._browser = None
        self._pw = None

        async def _timed_close(name: str, coro, timeout: float = 10.0) -> None:
            if coro is None:
                return
            try:
                await asyncio.wait_for(coro, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("PlaywrightBrowser slot %s: %s did not close within %.0fs", self.slot_number, name, timeout)
            except asyncio.CancelledError:
                # Teardown was cancelled (abandoned close, worker shutdown): keep closing the rest.
                logger.warning("PlaywrightBrowser slot %s: %s close was cancelled; closing the rest", self.slot_number, name)
            except Exception as exc:
                logger.warning("PlaywrightBrowser slot %s: %s close failed: %s", self.slot_number, name, str(exc)[:300])

        # Page, then context, then browser, then the driver. A hung object must not block the
        # rest of the teardown (ContinuityRunner abandons after 30s).
        await _timed_close("page", page.close() if page is not None else None)
        await _timed_close("context", context.close() if context is not None else None)
        await _timed_close("browser", browser.close() if browser is not None else None)
        await _timed_close("driver", pw.stop() if pw is not None else None)


class BrowserFactory(Protocol):
    async def __call__(self, storage_state: Dict[str, Any], slot_number: int) -> Browser: ...


async def playwright_browser_factory(storage_state: Dict[str, Any], slot_number: int) -> Browser:
    b = PlaywrightBrowser(storage_state, slot_number, base_url=settings.PLS_BASE_URL)
    return await b.start()


# --------------------------------------------------------------------------- continuity runner
BROWSER_CLOSE_TIMEOUT_SECONDS = 30


@dataclass
class ContinuityRunner:
    """Runs operations against the current slot with the mandated recovery ladder."""

    manager: SessionManager
    factory: Any
    reconnect_seconds: int = field(default_factory=lambda: settings.RECONNECT_SECONDS)
    sleep: Any = asyncio.sleep
    browser: Optional[Browser] = None
    reconnects: int = 0
    preferred_slot_number: Optional[int] = None
    # Hash of the storage state the current browser was opened with; a live-state refresh is
    # written only while the slot still holds it (compare-and-update).
    opened_state_hash: Optional[str] = None
    # True for a reporter shard: it may never continue on the other shard's slot, because that slot
    # is in use by the other shard at the same time (one login per account on the site).
    exclusive_slot: bool = False

    async def open(self, slot: BrowserSessionSlot) -> Browser:
        state = self.manager.load_storage_state(slot)
        logger.info(
            "opening slot %s (logged in %s by %s): cookies %s",
            slot.slot_number,
            slot.logged_in_at.isoformat() if slot.logged_in_at else "unknown",
            slot.logged_in_by or "unknown",
            ", ".join(cookie_summary(state)) or "none",
        )
        self.browser = await self.factory(state, slot.slot_number)
        self.opened_state_hash = slot.storage_state_hash
        return self.browser

    async def ensure_browser(self) -> Browser:
        if self.browser is not None:
            return self.browser
        if self.preferred_slot_number:
            preferred = await self.manager.slot(self.preferred_slot_number)
            if preferred.state == "ACTIVE":
                return await self.open(preferred)
        slot = await self.manager.current_slot()
        if slot is None:
            raise NoActiveSlot("no ACTIVE slot")
        return await self.open(slot)

    async def close(self) -> None:
        browser, self.browser = self.browser, None
        if browser is None:
            return
        try:
            # a frozen browser can hang its own close too: give up on it after a short wait
            await asyncio.wait_for(browser.close(), timeout=BROWSER_CLOSE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("browser did not close within %ss; abandoning it", BROWSER_CLOSE_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            # The caller is being cancelled or stopped. Finish closing this browser (bounded by the
            # per-object timeouts in PlaywrightBrowser.close) and do not raise, so the cancellation
            # or error that ended the caller's work is the one that propagates.
            logger.warning("browser close was cancelled; finishing teardown")
            try:
                await browser.close()
            except BaseException as exc:  # teardown must never raise
                logger.warning("browser close after cancellation failed: %s", str(exc)[:300])
        except Exception as exc:
            logger.warning("browser close failed: %s", str(exc)[:300])

    async def _call(self, op, browser: Browser, timeout: float):
        """The watchdog: an operation that makes no progress for `timeout` seconds is a frozen
        browser. It is reported as a disconnect, so the recovery ladder below closes the browser,
        opens a fresh one on the same slot and re-runs the operation from the same cursor."""
        if timeout <= 0:
            return await op(browser)
        try:
            return await asyncio.wait_for(op(browser), timeout=timeout)
        except asyncio.TimeoutError:
            raise BrowserDisconnected(f"browser operation made no progress for {timeout:.0f}s; restarting the browser") from None

    async def run(self, op, *, timeout: Optional[float] = None):
        """op(browser) -> result. Same cursor is the caller's responsibility: the op is re-invoked
        unchanged, so whatever cursor it closed over is the cursor it resumes. `timeout` (seconds,
        default PLS_BROWSER_OP_TIMEOUT_SECONDS) is the watchdog limit for one attempt."""
        limit = float(settings.PLS_BROWSER_OP_TIMEOUT_SECONDS if timeout is None else timeout)
        browser = await self.ensure_browser()
        slot_no = browser.slot_number
        try:
            result = await self._call(op, browser, limit)
            await self.manager.touch(slot_no)
            return result
        except BrowserDisconnected as exc:
            logger.warning("slot %s disconnected: %s; waiting %ss then reconnecting SAME slot", slot_no, exc, self.reconnect_seconds)
            await self.close()
            await self.sleep(self.reconnect_seconds)
            slot = await self.manager.slot(slot_no)
            try:
                if slot.state != "ACTIVE":
                    raise BrowserDisconnected(f"slot {slot_no} no longer ACTIVE")
                browser = await self.open(slot)
                result = await self._call(op, browser, limit)
                slot.reconnect_count += 1
                self.reconnects += 1
                await self.manager.touch(slot_no)
                return result
            except BrowserDisconnected as exc2:
                logger.warning("same-slot reconnect failed for slot %s: %s", slot_no, exc2)
                await self.close()
                if self.exclusive_slot:
                    raise
                alt = await self.manager.alternate_active_slot(slot_no)
                if alt is None:
                    await self.manager.pause_source(f"slot {slot_no} unreachable after reconnect and no alternate slot")
                    raise
                await self.manager.switch_current(alt.slot_number, f"continuity recovery from slot {slot_no}")
                browser = await self.open(alt)
                result = await self._call(op, browser, limit)
                self.reconnects += 1
                await self.manager.touch(alt.slot_number)
                return result
        except (LoginRequired, VerificationRequired) as exc:
            await self.close()
            await self.manager.mark_needs_human_login(slot_no, f"{type(exc).__name__}: {exc}")
            if self.exclusive_slot:
                raise
            alt = await self.manager.alternate_active_slot(slot_no)
            if alt is None:
                raise
            await self.manager.switch_current(alt.slot_number, f"slot {slot_no} needs human login")
            browser = await self.open(alt)
            result = await self._call(op, browser, limit)
            await self.manager.touch(alt.slot_number)
            return result
        except ExplicitBlock as exc:
            await self.close()
            await self.manager.halt_source(str(exc), slot_number=slot_no)
            raise
