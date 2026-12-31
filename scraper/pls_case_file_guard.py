
"""Shared PakistanLawSite backoff, empty-case review records and reopen rate limiting."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import select, text

PAUSE_KEY = "pls_case_file_pause_until"
PAUSE_REASON_KEY = "pls_case_file_pause_reason"
STREAK_KEY = "pls_empty_body_streak"
REOPEN_THROTTLE_KEY = "pls_reopen_throttle"
DEFAULT_PAUSE = timedelta(minutes=30)

REOPEN_RATE_PER_HOUR = 80
REOPEN_COOLDOWN_EVERY = 175
REOPEN_COOLDOWN = timedelta(minutes=15)


def iso(value: Any) -> Optional[datetime]:
    from scraper.pls_grid_health import parse_iso

    return parse_iso(value)


def active_pause(cfg: Optional[Dict[str, Any]], *, now: Optional[datetime] = None) -> Optional[str]:
    until = str((cfg or {}).get(PAUSE_KEY) or "")
    if not until:
        return None
    now = now or datetime.now(timezone.utc)
    end = iso(until)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if end is None:
        # An unreadable pause must not silently allow requests during a possible throttle.
        return until
    if end > now:
        return until
    return None


def parse_retry_after(value: Any, *, now: Optional[datetime] = None) -> Optional[float]:
    if value is None:
        return None
    now = now or datetime.now(timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        if math.isfinite(seconds):
            return max(0.0, seconds)
        return None
    except ValueError:
        pass
    try:
        at = parsedate_to_datetime(raw)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return max(0.0, (at - now).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def retry_after_header(headers: Any) -> Optional[str]:
    if not headers:
        return None
    try:
        items = headers.items()
    except AttributeError:
        return None
    for key, value in items:
        if str(key).lower() == "retry-after" and value is not None:
            return str(value)
    return None


def page_throttle_reason(page: Any) -> Optional[str]:
    """Throttle signal from a page, including the background GetCaseFile response."""
    if page is None:
        return None
    meta = getattr(page, "metadata", None) or {}
    for value in (meta.get("case_file_status"), getattr(page, "status", None), meta.get("search_throttled_status")):
        try:
            code = int(value) if value is not None else None
        except (TypeError, ValueError):
            code = None
        if code in (429, 503):
            return f"HTTP {code}"
    reason = str(meta.get("case_file_reason") or "")
    if reason in ("throttled_429", "usage_limit", "throttled_503"):
        return reason
    retry = parse_retry_after(meta.get("case_file_retry_after"))
    if retry:
        return "Retry-After"
    html = str(getattr(page, "html", "") or "")
    if html and len(html) < 200_000 and "archivedpatientgrid" not in html.lower():
        from scraper.pls_case_classification import is_judgment_body, visible_text

        if meta.get("case_file_reason") == "ok" and is_judgment_body(meta.get("case_description_modal_text")):
            return None
        low = visible_text(html).lower()
        if len(low) <= 2000 and not is_judgment_body(low) and any(
            k in low for k in ("too many requests", "rate limit exceeded", "you are sending requests too quickly")
        ):
            return "rate-limit page"
    return None


def page_retry_after(page: Any) -> Optional[float]:
    meta = getattr(page, "metadata", None) or {}
    return parse_retry_after(meta.get("case_file_retry_after") or meta.get("retry_after"))


async def source_config(db: Any, *, lock: bool = False) -> Dict[str, Any]:
    from scraper.models import ScraperSource

    stmt = select(ScraperSource.config_json).where(ScraperSource.source_name == "PakistanLawSite")
    if lock:
        stmt = stmt.with_for_update()
    return dict((await db.execute(stmt)).scalar() or {})


async def write_config(db: Any, patch: Dict[str, Any]) -> None:
    from scraper.auth.session_manager import merge_source_config
    from scraper.models import ScraperSource

    source = (
        await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))
    ).scalars().first()
    if source is None:
        raise RuntimeError("source PakistanLawSite not seeded")
    await merge_source_config(db, source, patch)


async def reset_expired_pause(db: Any, *, now: Optional[datetime] = None) -> bool:
    """Clear an expired pause and the empty-body streak that caused it."""
    now = now or datetime.now(timezone.utc)
    cfg = await source_config(db)
    raw = cfg.get(PAUSE_KEY)
    if not raw:
        return False
    end = iso(raw)
    if end is None or end > now:
        return False
    cfg = await source_config(db, lock=True)
    raw = cfg.get(PAUSE_KEY)
    end = iso(raw)
    if raw and end is not None and end <= now:
        await write_config(db, {PAUSE_KEY: "", PAUSE_REASON_KEY: "", STREAK_KEY: 0})
        await db.commit()
        return True
    return False


def new_reopen_throttle(*, rate: int = REOPEN_RATE_PER_HOUR) -> Dict[str, Any]:
    if not 72 <= int(rate) <= 90:
        raise ValueError("reopen rate must be between 72 and 90 detail fetches per hour")
    return {
        "enabled": True,
        "rate_per_hour": int(rate),
        "fetches": [],
        "batch_count": 0,
        "cooldown_every": REOPEN_COOLDOWN_EVERY,
        "cooldown_until": "",
        "stopped": False,
    }


async def mark_reopen_stop(db: Any, reason: str) -> None:
    cfg = await source_config(db)
    state = cfg.get(REOPEN_THROTTLE_KEY)
    if isinstance(state, dict) and state.get("enabled"):
        cfg = await source_config(db, lock=True)
        state = dict(cfg.get(REOPEN_THROTTLE_KEY) or {})
        if state.get("enabled"):
            state["stopped"] = True
            state["stopped_reason"] = str(reason)[:200]
            state["stopped_at"] = datetime.now(timezone.utc).isoformat()
            await write_config(db, {REOPEN_THROTTLE_KEY: state})


async def record_throttle(db: Any, reason: str, retry_after: Optional[float] = None, *, now: Optional[datetime] = None) -> str:
    """Pause every PLS task on the account and commit so a caller's rollback cannot lose it."""
    now = now or datetime.now(timezone.utc)
    pause = DEFAULT_PAUSE
    if retry_after and retry_after > 0:
        pause = max(pause, timedelta(seconds=retry_after))
    until = now + pause
    cfg = await source_config(db, lock=True)
    existing = active_pause(cfg, now=now)
    if existing:
        existing_dt = iso(existing)
        if existing_dt is not None and existing_dt > until:
            until = existing_dt
    await mark_reopen_stop(db, reason)
    await write_config(db, {PAUSE_KEY: until.isoformat(), PAUSE_REASON_KEY: str(reason)[:200]})
    await db.commit()
    return until.isoformat()


def reopen_block(cfg: Optional[Dict[str, Any]], *, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Why the shared reopen throttle forbids a detail fetch now, or None."""
    state = (cfg or {}).get(REOPEN_THROTTLE_KEY)
    if not isinstance(state, dict) or not state.get("enabled"):
        return None
    now = now or datetime.now(timezone.utc)
    if state.get("stopped"):
        return {"until": None, "stopped": True, "reason": "reopen throttled mode stopped on the first throttle: " + str(state.get("stopped_reason") or "")}
    blocks = []
    cool = iso(state.get("cooldown_until"))
    if cool and cool > now:
        blocks.append((cool, "reopen cool-down"))
    rate = int(state.get("rate_per_hour") or REOPEN_RATE_PER_HOUR)
    rate = min(90, max(1, rate))
    fetches = sorted(t for t in (iso(v) for v in (state.get("fetches") or [])) if t is not None)
    recent = [t for t in fetches if t > now - timedelta(hours=1)]
    if len(recent) >= rate:
        blocks.append((recent[len(recent) - rate] + timedelta(hours=1), "reopen hourly limit"))
    if fetches:
        nxt = fetches[-1] + timedelta(seconds=3600.0 / rate)
        if nxt > now:
            blocks.append((nxt, "reopen spacing"))
    if not blocks:
        return None
    until, reason = max(blocks, key=lambda b: b[0])
    return {"until": until.isoformat(), "stopped": False, "reason": reason}


async def reserve_reopen_fetch(db: Any, *, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Atomically reserve one detail fetch shared by both slots and every PLS task."""
    cfg = await source_config(db)
    state = cfg.get(REOPEN_THROTTLE_KEY)
    if not isinstance(state, dict) or not state.get("enabled"):
        return None
    cfg = await source_config(db, lock=True)
    now = now or datetime.now(timezone.utc)
    block = reopen_block(cfg, now=now)
    if block:
        return block
    state = dict(cfg.get(REOPEN_THROTTLE_KEY) or {})
    if not state.get("enabled"):
        return None
    recent = [v for v in (state.get("fetches") or []) if (iso(v) is not None and iso(v) > now - timedelta(hours=1))]
    recent.append(now.isoformat())
    state["fetches"] = recent
    count = int(state.get("batch_count") or 0) + 1
    every = int(state.get("cooldown_every") or REOPEN_COOLDOWN_EVERY)
    if count >= every:
        state["cooldown_until"] = (now + REOPEN_COOLDOWN).isoformat()
        count = 0
    state["batch_count"] = count
    await write_config(db, {REOPEN_THROTTLE_KEY: state})
    await db.commit()
    return None


def case_key(url: Optional[str]) -> str:
    raw = str(url or "")
    ident = raw
    try:
        for k, v in parse_qsl(urlsplit(raw).query):
            if k.lower() == "casename" and v:
                ident = "casename:" + v.upper()
                break
    except ValueError:
        pass
    return "pls_empty_case:" + hashlib.sha256(ident.encode("utf-8")).hexdigest()


async def get_case_record(db: Any, url: Optional[str]) -> Optional[Dict[str, Any]]:
    raw = (await db.execute(text("select value from corpus_metadata where key=:k"), {"k": case_key(url)})).scalar()
    return json.loads(raw) if raw else None


async def save_case_record(db: Any, url: Optional[str], record: Dict[str, Any]) -> None:
    await db.execute(
        text(
            "insert into corpus_metadata (key, value, updated_at) values (:k, :v, now()) "
            "on conflict (key) do update set value=excluded.value, updated_at=now()"
        ),
        {"k": case_key(url), "v": json.dumps(record, default=str)},
    )


async def clear_case_record(db: Any, url: Optional[str]) -> None:
    await db.execute(text("delete from corpus_metadata where key=:k"), {"k": case_key(url)})
