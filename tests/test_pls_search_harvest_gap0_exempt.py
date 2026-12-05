"""GAP_FOCUS gap-0 throttle must not stall seed-historical rows or an operator requeue.

Live after ee626f24 (2026-12-05 17:08 PKT): both slots skipped with
"no pending search harvest query in slot's share". PLC 2025 in_progress,
PLD 2024, and CLD 2025 counted as the one gap-0 row inside the 6h window, so
the 163 pre-1990 rows from ``pls_admin seed-historical`` and the requeued
CLD 2025 row were not claimable. A stale in_progress row held that window
until last_run_at aged out of the full 6h, not the lease.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from scraper.config import settings
from scraper.models import PlsSearchHarvestQuery
from scraper.pls_search_harvest_core import PRE_FRONTIER_PRIORITY_BASE
from scraper.tasks import pls_search_harvest as harvest

SLOT1 = "PLC,PLD,CLD,SCMR"


def _enable(monkeypatch, *, budget: int = 0, tick_seconds: int = 30) -> None:
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_GAP_FOCUS", True)
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_SLOT1_REPORTERS", SLOT1)
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_TICK_SECONDS", tick_seconds)
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_LEASE_FACTOR", 2)
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_CROSS_SLOT_CLAIM", False)
    monkeypatch.setattr(settings, "PLS_EARLIEST_YEAR", 1990)
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_GAP0_EXEMPT_BUDGET", budget)


def _row(**kwargs) -> PlsSearchHarvestQuery:
    body = dict(
        source_name="PakistanLawSite",
        status="pending",
        priority=100,
        gap_size=0,
        rows_seen=0,
        rows_known=0,
        query_json={"reporter": "PLD", "year": 2024},
    )
    body.update(kwargs)
    return PlsSearchHarvestQuery(**body)


async def _claim(db, slot: int = 1):
    row, lock = await harvest.claim_next_query(db, slot, redis_client=None)
    try:
        return row
    finally:
        if lock is not None:
            await lock.release()


@pytest.mark.asyncio
async def test_historical_gap0_is_claimed_while_a_current_gap0_holds_the_window(db, monkeypatch):
    """Pre-1990 seed rows stay claimable under GAP_FOCUS=1.

    One current-band gap-0 inside the 6h window still blocks other ordinary
    gap-0 rows. It does not block a never-run historical row.
    """
    _enable(monkeypatch)
    now = datetime.now(timezone.utc)
    db.add(
        _row(
            query_key="search:reporter=PLC|year=2025",
            query_json={"reporter": "PLC", "year": 2025},
            status="in_progress",
            # Inside the lease (tick 30s × factor 2). Older than the lease is reclaimed
            # and must not hold the window; that case is a separate test.
            last_run_at=now - timedelta(seconds=10),
        )
    )
    ordinary = _row(
        query_key="search:reporter=PLD|year=2024",
        query_json={"reporter": "PLD", "year": 2024},
        status="pending",
        last_run_at=now - timedelta(hours=8),
    )
    historical = _row(
        query_key="search:reporter=PLD|year=1947",
        query_json={"reporter": "PLD", "year": 1947},
        status="pending",
        priority=PRE_FRONTIER_PRIORITY_BASE + 43,
        last_run_at=None,
    )
    db.add(ordinary)
    db.add(historical)
    await db.commit()

    row = await _claim(db)
    assert row is not None
    assert row.query_key == historical.query_key

    again = await _claim(db)
    assert again is None or again.query_key != ordinary.query_key


@pytest.mark.asyncio
async def test_ordinary_gap0_stays_on_the_six_hour_throttle(db, monkeypatch):
    _enable(monkeypatch)
    now = datetime.now(timezone.utc)
    db.add(
        _row(
            query_key="search:reporter=PLC|year=2025",
            query_json={"reporter": "PLC", "year": 2025},
            status="in_progress",
            last_run_at=now - timedelta(seconds=10),
        )
    )
    db.add(
        _row(
            query_key="search:reporter=PLD|year=2024",
            query_json={"reporter": "PLD", "year": 2024},
            status="pending",
            last_run_at=now - timedelta(hours=8),
        )
    )
    await db.commit()

    assert await _claim(db) is None


@pytest.mark.asyncio
async def test_operator_requeue_gap0_bypasses_the_throttle_once(db, monkeypatch):
    """A row pls_admin requeue just released is claimable inside the window.

    The exemption is one claim. After that the row is an ordinary gap-0 again
    and holds the window for other ordinary rows.
    """
    _enable(monkeypatch)
    now = datetime.now(timezone.utc)
    db.add(
        _row(
            query_key="search:reporter=PLC|year=2025",
            query_json={"reporter": "PLC", "year": 2025},
            status="pending",
            last_run_at=now - timedelta(hours=1),
        )
    )
    requeued = _row(
        query_key="search:reporter=CLD|year=2025",
        query_json={"reporter": "CLD", "year": 2025},
        status="pending",
        last_run_at=now - timedelta(minutes=30),
        cursor_json={harvest.OPERATOR_REQUEUE_CURSOR_KEY: True},
    )
    cooled = _row(
        query_key="search:reporter=PLD|year=2024",
        query_json={"reporter": "PLD", "year": 2024},
        status="pending",
        last_run_at=now - timedelta(hours=8),
    )
    db.add(requeued)
    db.add(cooled)
    await db.commit()

    row = await _claim(db)
    assert row is not None
    assert row.query_key == requeued.query_key
    assert harvest.OPERATOR_REQUEUE_CURSOR_KEY not in (row.cursor_json or {})

    assert await _claim(db) is None


@pytest.mark.asyncio
async def test_requeue_apply_stamps_an_already_pending_gap0_inside_the_window(db, monkeypatch):
    """CLD 2025 was requeued before the flag existed. A second --apply stamps it.

    A later --apply does not queue it again.
    """
    _enable(monkeypatch)
    now = datetime.now(timezone.utc)
    row = _row(
        query_key="search:reporter=CLD|year=2025",
        query_json={"reporter": "CLD", "year": 2025},
        status="pending",
        gap_size=0,
        rows_seen=4,
        rows_known=4,
        site_total_results=4,
        last_run_at=now - timedelta(minutes=20),
        cursor_json={"page": 1, "row_index": 0},
    )
    db.add(row)
    await db.commit()

    dry = await harvest.requeue_reporter_year_queries(
        db, statuses="pending", years="2025", reporters="CLD", dry_run=True
    )
    assert dry["requeued"] == 1
    assert harvest.OPERATOR_REQUEUE_CURSOR_KEY not in (row.cursor_json or {})

    applied = await harvest.requeue_reporter_year_queries(
        db, statuses="pending", years="2025", reporters="CLD", dry_run=False
    )
    await db.commit()
    assert applied["requeued"] == 1
    assert row.cursor_json.get(harvest.OPERATOR_REQUEUE_CURSOR_KEY) is True
    assert row.rows_seen == 4
    assert row.status == "pending"

    again = await harvest.requeue_reporter_year_queries(
        db, statuses="pending", years="2025", reporters="CLD", dry_run=False
    )
    assert again["requeued"] == 0


@pytest.mark.asyncio
async def test_stale_in_progress_gap0_does_not_hold_the_throttle(db, monkeypatch):
    """An in_progress row older than the lease is not the 6h gap-0 token.

    A fresh in_progress row inside the lease still is.
    """
    _enable(monkeypatch, tick_seconds=30)
    now = datetime.now(timezone.utc)
    stale = _row(
        query_key="search:reporter=PLC|year=2025",
        query_json={"reporter": "PLC", "year": 2025},
        status="in_progress",
        last_run_at=now - timedelta(hours=2),
        last_error=None,
    )
    cooled = _row(
        query_key="search:reporter=PLD|year=2024",
        query_json={"reporter": "PLD", "year": 2024},
        status="pending",
        last_run_at=now - timedelta(hours=8),
    )
    db.add(stale)
    db.add(cooled)
    await db.commit()

    row = await _claim(db)
    assert row is not None
    assert row.query_key == cooled.query_key


@pytest.mark.asyncio
async def test_fresh_in_progress_gap0_still_blocks_ordinary_rows(db, monkeypatch):
    _enable(monkeypatch, tick_seconds=30)
    now = datetime.now(timezone.utc)
    db.add(
        _row(
            query_key="search:reporter=PLC|year=2025",
            query_json={"reporter": "PLC", "year": 2025},
            status="in_progress",
            last_run_at=now - timedelta(seconds=20),
        )
    )
    db.add(
        _row(
            query_key="search:reporter=PLD|year=2024",
            query_json={"reporter": "PLD", "year": 2024},
            status="pending",
            last_run_at=now - timedelta(hours=8),
        )
    )
    await db.commit()

    assert await _claim(db) is None


@pytest.mark.asyncio
async def test_exempt_budget_caps_historical_gap0_inside_the_window(db, monkeypatch):
    """A positive budget bounds exempt rows. The default (0) does not."""
    now = datetime.now(timezone.utc)
    recent = _row(
        query_key="search:reporter=PLD|year=1948",
        query_json={"reporter": "PLD", "year": 1948},
        status="pending",
        priority=PRE_FRONTIER_PRIORITY_BASE + 50,
        last_run_at=now - timedelta(minutes=10),
    )
    waiting = _row(
        query_key="search:reporter=PLD|year=1947",
        query_json={"reporter": "PLD", "year": 1947},
        status="pending",
        # Lower priority number sorts first, so the never-run row is the one a budget of 0 claims.
        priority=PRE_FRONTIER_PRIORITY_BASE + 1,
        last_run_at=None,
    )
    db.add(recent)
    db.add(waiting)
    await db.commit()

    recent.status = "done"
    recent.cursor_json = {harvest.GAP0_EXEMPT_CLAIM_AT_KEY: (now - timedelta(minutes=10)).isoformat()}
    await db.commit()

    _enable(monkeypatch, budget=1)
    assert await _claim(db) is None

    _enable(monkeypatch, budget=0)
    row = await _claim(db)
    assert row is not None
    assert row.query_key == waiting.query_key


@pytest.mark.asyncio
async def test_exempt_budget_counts_a_finished_claim_after_the_flag_is_consumed(db, monkeypatch):
    """A positive budget counts the claim, not the row's later status or flag.

    The operator flag is removed when the row is claimed, and a historical row
    that finishes is done. Both still occupy the window.
    """
    _enable(monkeypatch, budget=0)
    now = datetime.now(timezone.utc)
    requeued = _row(
        query_key="search:reporter=CLD|year=2025",
        query_json={"reporter": "CLD", "year": 2025},
        status="pending",
        last_run_at=now - timedelta(minutes=30),
        cursor_json={harvest.OPERATOR_REQUEUE_CURSOR_KEY: True},
    )
    waiting = _row(
        query_key="search:reporter=PLD|year=1947",
        query_json={"reporter": "PLD", "year": 1947},
        status="pending",
        priority=PRE_FRONTIER_PRIORITY_BASE + 1,
        last_run_at=None,
    )
    db.add(requeued)
    db.add(waiting)
    await db.commit()

    claimed = await _claim(db)
    assert claimed is not None
    assert claimed.query_key == requeued.query_key
    assert harvest.OPERATOR_REQUEUE_CURSOR_KEY not in (claimed.cursor_json or {})
    stamp = (claimed.cursor_json or {}).get(harvest.GAP0_EXEMPT_CLAIM_AT_KEY)
    assert stamp
    assert datetime.fromisoformat(stamp) >= now - timedelta(minutes=1)

    claimed.status = "done"
    await db.commit()
    _enable(monkeypatch, budget=1)
    assert await _claim(db) is None


def test_done_cursor_keeps_the_exempt_claim_stamp():
    from scraper.pls_search_harvest_core import cursor_reset_for_done

    stamp = "2026-12-05T10:00:00+00:00"
    kept = cursor_reset_for_done({"page": 4, "row_index": 2, harvest.GAP0_EXEMPT_CLAIM_AT_KEY: stamp})
    assert kept[harvest.GAP0_EXEMPT_CLAIM_AT_KEY] == stamp
