"""One PakistanLawSite account limiter: shared pause, spacing, hourly cap and escalation.

Settings live in scraper_sources.config_json under pls_account_rate. Code defaults apply
when a key is absent. Nothing here reads the environment.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

ACCOUNT_KEY = "pls_account_rate"
FORCE_STOP_KEY = "pls_account_force_stop"

DEFAULT_RATE = 60
RATE_STEPS = (60, 40, 30)
PAUSE_HOURS = (1, 2, 4, 8)
MIN_SPACING_SECONDS = 60
COOLDOWN_EVERY = 175
COOLDOWN_MINUTES = 15
EARLY_429_REQUESTS = 5
CLEAN_HOURS_BEFORE_STEP_UP = 3
MAX_SPACING_WAIT_SECONDS = 130

_reserved: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("pls_account_reserved", default=None)
_bound_db: contextvars.ContextVar[Any] = contextvars.ContextVar("pls_account_bound_db", default=None)


def _now(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now


DEFAULT_CONFIG = {
    "base_rate_per_hour": DEFAULT_RATE,
    "min_spacing_seconds": MIN_SPACING_SECONDS,
    "cooldown_every": COOLDOWN_EVERY,
    "cooldown_minutes": COOLDOWN_MINUTES,
    "early_429_requests": EARLY_429_REQUESTS,
    "clean_hours_before_step_up": CLEAN_HOURS_BEFORE_STEP_UP,
}


def setting(cfg: Optional[Dict[str, Any]], name: str, *, state: Optional[Dict[str, Any]] = None) -> int:
    raw = state if state is not None else (cfg or {}).get(ACCOUNT_KEY)
    default = DEFAULT_CONFIG[name]
    if isinstance(raw, dict) and raw.get(name) is not None:
        try:
            value = int(raw[name])
        except (TypeError, ValueError):
            return default
        if value < 1:
            return default
        if name == "min_spacing_seconds":
            return max(MIN_SPACING_SECONDS, value)
        if name == "base_rate_per_hour":
            return min(DEFAULT_RATE, value)
        return value
    return default


def account_state(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = (cfg or {}).get(ACCOUNT_KEY)
    state = dict(raw) if isinstance(raw, dict) else {}
    state.setdefault("fetches", [])
    state.setdefault("batch_count", 0)
    state.setdefault("cooldown_until", "")
    state.setdefault("escalation_level", 0)
    state.setdefault("rate_level", 0)
    state.setdefault("pause_ended_at", "")
    state.setdefault("requests_since_pause_end", None)
    state.setdefault("clean_since", "")
    state.setdefault("last_429_at", "")
    return state


def configured_base_rate(cfg: Optional[Dict[str, Any]]) -> int:
    raw = (cfg or {}).get(ACCOUNT_KEY)
    if isinstance(raw, dict) and raw.get("base_rate_per_hour") is not None:
        try:
            value = int(raw["base_rate_per_hour"])
        except (TypeError, ValueError):
            value = DEFAULT_RATE
        return max(1, min(value, DEFAULT_RATE))
    return DEFAULT_RATE


def effective_rate(cfg: Optional[Dict[str, Any]], state: Optional[Dict[str, Any]] = None) -> int:
    state = state or account_state(cfg)
    level = int(state.get("rate_level") or 0)
    level = max(0, min(level, len(RATE_STEPS) - 1))
    base = configured_base_rate(cfg)
    if level == 0:
        return base
    return min(base, RATE_STEPS[level])


def spacing_seconds(rate: int) -> float:
    return max(float(MIN_SPACING_SECONDS), 3600.0 / max(1, int(rate)))


def force_stopped(cfg: Optional[Dict[str, Any]]) -> Optional[str]:
    value = (cfg or {}).get(FORCE_STOP_KEY)
    if value is True or value == "true" or value == 1:
        return "manual force-stop"
    if isinstance(value, dict) and value.get("stopped"):
        return str(value.get("reason") or "manual force-stop")[:200]
    return None


def pause_hours_for_level(level: int) -> int:
    level = max(0, min(int(level), len(PAUSE_HOURS) - 1))
    return PAUSE_HOURS[level]


def bind_db(db):
    """Use the caller's session when it already holds the source row lock."""
    return _bound_db.set(db)


def unbind_db(token) -> None:
    _bound_db.reset(token)


def mark_reserved():
    # A mutable holder is shared with child tasks: asyncio.wait_for copies the context,
    # so a plain boolean would let a retried browser operation reuse the same reservation.
    return _reserved.set({"available": True, "at": _now()})


def consume_reservation() -> bool:
    holder = _reserved.get()
    if holder and holder.get("available"):
        holder["available"] = False
        return True
    return False


def reset_reservation(token) -> None:
    _reserved.reset(token)


async def note_pause_end(db, cfg: Dict[str, Any], *, now: datetime) -> Dict[str, Any]:
    from scraper.pls_case_file_guard import PAUSE_KEY, active_pause, iso, write_config

    raw = cfg.get(PAUSE_KEY)
    if not raw or active_pause(cfg, now=now):
        return cfg
    end = iso(raw)
    state = account_state(cfg)
    ended = end.isoformat() if end is not None else str(raw)
    if state.get("pause_ended_at") != ended:
        state["pause_ended_at"] = ended
        state["requests_since_pause_end"] = 0
        state["clean_since"] = ended
        legacy = cfg.get("pls_reopen_throttle")
        if not state.get("last_429_at") and isinstance(legacy, dict) and legacy.get("stopped"):
            state["last_429_at"] = str(legacy.get("stopped_at") or ended)
        await write_config(db, {ACCOUNT_KEY: state, PAUSE_KEY: "", "pls_case_file_pause_reason": "", "pls_empty_body_streak": 0})
        cfg = dict(cfg)
        cfg[ACCOUNT_KEY] = state
        cfg[PAUSE_KEY] = ""
    return cfg


def _step_up_if_clean(state: Dict[str, Any], *, now: datetime) -> bool:
    from scraper.pls_case_file_guard import iso

    if int(state.get("rate_level") or 0) <= 0 and int(state.get("escalation_level") or 0) <= 0:
        return False
    clean = iso(state.get("clean_since"))
    if clean is None:
        state["clean_since"] = now.isoformat()
        return False
    if now - clean < timedelta(hours=setting(None, "clean_hours_before_step_up", state=state)):
        return False
    if int(state.get("rate_level") or 0) > 0:
        state["rate_level"] = int(state["rate_level"]) - 1
    if int(state.get("escalation_level") or 0) > 0:
        state["escalation_level"] = int(state["escalation_level"]) - 1
    state["clean_since"] = now.isoformat()
    return True


def account_block(cfg: Dict[str, Any], *, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    from scraper.pls_case_file_guard import active_pause, iso

    now = _now(now)
    stopped = force_stopped(cfg)
    if stopped:
        return {"until": None, "stopped": True, "reason": stopped}
    until = active_pause(cfg, now=now)
    if until:
        return {"until": until, "stopped": False, "reason": "shared pause"}
    state = account_state(cfg)
    rate = effective_rate(cfg, state)
    blocks = []
    cool = iso(state.get("cooldown_until"))
    if cool and cool > now:
        blocks.append((cool, "account cool-down"))
    fetches = sorted(t for t in (iso(v) for v in (state.get("fetches") or [])) if t is not None)
    recent = [t for t in fetches if t > now - timedelta(hours=1)]
    if len(recent) >= rate:
        blocks.append((recent[len(recent) - rate] + timedelta(hours=1), "account hourly limit"))
    if fetches:
        gap = max(spacing_seconds(rate), float(setting(cfg, "min_spacing_seconds")))
        nxt = fetches[-1] + timedelta(seconds=gap)
        if nxt > now:
            blocks.append((nxt, "account spacing"))
    if not blocks:
        return None
    when, reason = max(blocks, key=lambda item: item[0])
    return {"until": when.isoformat(), "stopped": False, "reason": reason}


async def _reserve_on(db, kind: str, *, now: datetime, commit: bool) -> Optional[Dict[str, Any]]:
    from scraper.pls_case_file_guard import iso, write_config

    cfg = await db_locked(db)
    cfg = await note_pause_end(db, cfg, now=now)
    state = account_state(cfg)
    _step_up_if_clean(state, now=now)
    cfg = dict(cfg)
    cfg[ACCOUNT_KEY] = state
    block = account_block(cfg, now=now)
    if block is None:
        recent = []
        for value in state.get("fetches") or []:
            parsed = iso(value)
            if parsed is not None and parsed > now - timedelta(hours=1):
                recent.append(parsed.isoformat())
        recent.append(now.isoformat())
        state["fetches"] = recent
        count = int(state.get("batch_count") or 0) + 1
        if count >= setting(cfg, "cooldown_every"):
            state["cooldown_until"] = (now + timedelta(minutes=setting(cfg, "cooldown_minutes"))).isoformat()
            count = 0
        state["batch_count"] = count
        if state.get("requests_since_pause_end") is not None:
            state["requests_since_pause_end"] = int(state.get("requests_since_pause_end") or 0) + 1
        state["last_kind"] = str(kind)[:40]
        await write_config(db, {ACCOUNT_KEY: state})
    if commit:
        await db.commit()
    else:
        await db.flush()
    return block


async def reserve_account_fetch(kind: str = "page", *, now: Optional[datetime] = None, wait: bool = True) -> Optional[Dict[str, Any]]:
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from scraper.database import SessionLocal
    from scraper.pls_case_file_guard import iso

    fixed_now = now is not None
    now = _now(now)
    waited = 0.0
    while True:
        block = None
        try:
            async with SessionLocal() as db:
                await db.execute(text("SET LOCAL lock_timeout = '1500ms'"))
                block = await _reserve_on(db, kind, now=now, commit=True)
        except DBAPIError as exc:
            message = str(exc).lower()
            bound = _bound_db.get()
            if bound is None or "lock timeout" not in message:
                raise
            block = await _reserve_on(bound, kind, now=now, commit=True)
        delay = None
        if block and block.get("until") and not block.get("stopped"):
            end = iso(block["until"])
            if end is not None:
                delay = (end - now).total_seconds()
        if (
            wait
            and not fixed_now
            and delay is not None
            and block.get("reason") == "account spacing"
            and 0 < delay <= MAX_SPACING_WAIT_SECONDS
            and waited + delay <= MAX_SPACING_WAIT_SECONDS
        ):
            await _spacing_wait(delay)
            waited += delay
            now = _now()
            continue
        return block


async def _spacing_wait(delay: float) -> None:
    await asyncio.sleep(delay)


async def db_locked(db):
    from scraper.pls_case_file_guard import source_config
    return await source_config(db, lock=True)


async def before_pls_request(kind: str = "page") -> None:
    from scraper.tasks.pakistanlawsite import CaseFilePaused

    if consume_reservation():
        from scraper.database import SessionLocal
        from scraper.pls_case_file_guard import active_pause, source_config

        async with SessionLocal() as db:
            cfg = await source_config(db)
            stopped = force_stopped(cfg)
            until = active_pause(cfg)
        if stopped:
            raise CaseFilePaused(f"PLS force-stopped: {stopped}", until=None, kind=kind, rate_limited=True)
        if until:
            raise CaseFilePaused(f"PLS paused until {until}: GetCaseFile backoff", until=until, kind=kind)
        return
    block = await reserve_account_fetch(kind)
    if block:
        raise CaseFilePaused(
            "PLS paused: " + str(block.get("reason")) + ((" until " + str(block["until"])) if block.get("until") else ""),
            until=block.get("until"),
            kind=kind,
            rate_limited=True,
        )


async def probe_allowed(kind: str = "probe") -> Optional[Dict[str, Any]]:
    """Skip during a pause, force-stop, hourly cap or cool-down. Wait out spacing only."""
    block = await reserve_account_fetch(kind, wait=True)
    if block is None:
        mark_reserved()
    return block


async def _record_on(db, reason: str, retry_after: Optional[float], *, now: datetime, commit: bool) -> str:
    from scraper.pls_case_file_guard import PAUSE_KEY, PAUSE_REASON_KEY, active_pause, iso, source_config, write_config

    cfg = await source_config(db, lock=True)
    state = account_state(cfg)
    since_end = state.get("requests_since_pause_end")
    early = since_end is not None and int(since_end) <= setting(cfg, "early_429_requests")
    level = int(state.get("escalation_level") or 0)
    if early:
        level = min(level + 1, len(PAUSE_HOURS) - 1) if state.get("last_429_at") else 0
        state["rate_level"] = min(int(state.get("rate_level") or 0) + 1, len(RATE_STEPS) - 1) if state.get("last_429_at") else int(state.get("rate_level") or 0)
        if state.get("last_429_at") and level >= 1 and int(state.get("rate_level") or 0) < 1:
            state["rate_level"] = 1
    state["escalation_level"] = level
    hours = pause_hours_for_level(level)
    pause = timedelta(hours=hours)
    if retry_after and retry_after > 0:
        pause = max(pause, timedelta(seconds=float(retry_after)))
    until = now + pause
    existing = active_pause(cfg, now=now)
    if existing:
        existing_dt = iso(existing)
        if existing_dt is not None and existing_dt > until:
            until = existing_dt
    state["last_429_at"] = now.isoformat()
    state["clean_since"] = now.isoformat()
    state["requests_since_pause_end"] = None
    state["last_throttle_reason"] = str(reason)[:200]
    await write_config(db, {ACCOUNT_KEY: state, PAUSE_KEY: until.isoformat(), PAUSE_REASON_KEY: str(reason)[:200]})
    if commit:
        await db.commit()
    else:
        await db.flush()
    return until.isoformat()


async def record_account_throttle(reason: str, retry_after: Optional[float] = None, *, now: Optional[datetime] = None) -> str:
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from scraper.database import SessionLocal

    now = _now(now)
    try:
        async with SessionLocal() as db:
            await db.execute(text("SET LOCAL lock_timeout = '1500ms'"))
            return await _record_on(db, reason, retry_after, now=now, commit=True)
    except DBAPIError as exc:
        bound = _bound_db.get()
        if bound is None or "lock timeout" not in str(exc).lower():
            raise
        return await _record_on(bound, reason, retry_after, now=now, commit=True)
