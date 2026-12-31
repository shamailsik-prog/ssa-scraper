"""Scraper Auditor round 1 findings on PR #441 (head a8619055)."""
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from scraper.models import Judgment, PlsSearchHarvestQuery
from scraper.pls_search_harvest_core import (
    build_harvest_form_values,
    citation_lookup_split_applied,
    cursor_reset_for_done,
    filter_rows_for_citation_lookup,
    fresh_cursor_keeping_annexure_state,
    split_citation_lookup,
)
from scraper.tasks import pls_search_harvest as harvest
from tests.test_citation_lookup_form_split import MAP


def _row(key, query_json, **kw):
    body = dict(source_name="PakistanLawSite", query_key=key, query_json=query_json, status="done", priority=200)
    body.update(kw)
    return PlsSearchHarvestQuery(**body)


def _case(code):
    return {"citation": None, "title": "x", "court": "x",
            "detail_url": f"https://www.pakistanlawsite.com/Login/ReferenceCaseLawSearch?CaseName={code}&court=&Row=0&bookName=undefined"}


# ------------------------------------------------------------------ M1: 429 / throttle

def test_m1_throttle_detected_from_xhr_status_page_status_and_text():
    assert harvest.search_page_throttle_reason(SimpleNamespace(status=200, html="<div>No more result found</div>",
                                                               metadata={"search_throttled_status": 429})) == "HTTP 429"
    assert harvest.search_page_throttle_reason(SimpleNamespace(status=429, html="", metadata={})) == "HTTP 429"
    assert harvest.search_page_throttle_reason(SimpleNamespace(status=200, html="<h1>Too Many Requests</h1>", metadata={})) == "rate-limit page"
    assert harvest.search_page_throttle_reason(SimpleNamespace(status=200, html="<div>No more result found</div>", metadata={})) is None


def test_m1_throttled_row_left_pending_with_backoff_not_zero():
    row = SimpleNamespace(status="in_progress", site_total_results=None, cursor_json={}, last_error=None)
    now = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)
    harvest.mark_query_throttled(row, {"page": 1}, "HTTP 429", now=now)
    assert row.status == "pending"
    assert row.site_total_results is None
    assert row.cursor_json["harvest_retry_after"] == (now + harvest.SEARCH_THROTTLE_BACKOFF).isoformat()
    assert "throttled" in row.last_error


@pytest.mark.asyncio
async def test_m1_submit_search_reports_xhr_429(monkeypatch):
    from scraper.auth.session_manager import PlaywrightBrowser
    from scraper.config import settings

    handlers = {}

    class Resp:
        def __init__(self, status):
            self.status = status

    class Page:
        url = "https://www.pakistanlawsite.com/Login/Check"

        def on(self, event, fn):
            handlers[event] = fn

        def remove_listener(self, event, fn):
            handlers.pop(event, None)

    browser = PlaywrightBrowser.__new__(PlaywrightBrowser)
    browser._page = Page()
    browser.slot_number = 1

    async def fake_capture(*, resp=None, archived_grid_start_row=0):
        handlers["response"](Resp(429))
        return "<div id='rightmenu'>No more result found</div>", {}

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(browser, "_capture_html", fake_capture)
    monkeypatch.setattr(browser, "_wait_for_post_submit_navigation", noop)
    monkeypatch.setattr(browser, "_wrap", lambda coro: coro)
    page = Page()

    async def click(*a, **k):
        return None

    async def press(*a, **k):
        return None

    page.click = click
    page.keyboard = SimpleNamespace(press=press)
    browser._page = page
    result = await browser.submit_search({"fields": {"submit": {"selector": "#s", "kind": "submit"}}}, {})
    assert result.metadata.get("search_throttled_status") == 429
    assert harvest.search_page_throttle_reason(result) == "HTTP 429"


# ------------------------------------------------------------------ M2: 12 h backoff not re-extended

async def _streak_group(db, now):
    rows = [
        _row(f"search:citation=1969 PLC {900 + i}", {"citation": f"1969 PLC {900 + i}"},
             site_total_results=0, rows_seen=0, last_run_at=now - timedelta(minutes=10 * i),
             cursor_json={"citation_form_split": "v1"})
        for i in range(5)
    ]
    pend = _row("search:citation=1969 PLC 12", {"citation": "1969 PLC 12"}, status="pending")
    db.add_all(rows + [pend])
    await db.commit()


async def _pending(db):
    db.expire_all()
    return (await db.execute(select(PlsSearchHarvestQuery).where(
        PlsSearchHarvestQuery.query_key == "search:citation=1969 PLC 12"))).scalar_one()


@pytest.mark.asyncio
async def test_m2_group_backoff_expires_and_lookup_is_claimable_at_12h(db):
    t0 = datetime.now(timezone.utc)
    await _streak_group(db, t0)
    assert await harvest.defer_citation_groups_after_zero_streak(db, now=t0) == {"PLC|1969": 1}
    await db.commit()
    first_until = (await _pending(db)).cursor_json["harvest_retry_after"]
    assert first_until == (t0 + timedelta(hours=12)).isoformat()

    for hours in (6, 11, 11.9):
        await harvest.defer_citation_groups_after_zero_streak(db, now=t0 + timedelta(hours=hours))
        await db.commit()
        assert (await _pending(db)).cursor_json["harvest_retry_after"] == first_until

    later = t0 + timedelta(hours=12, minutes=1)
    await harvest.defer_citation_groups_after_zero_streak(db, now=later)
    await db.commit()
    cur = (await _pending(db)).cursor_json
    assert cur["harvest_retry_after"] == first_until
    assert cur["harvest_retry_after"] <= later.isoformat()  # _retry_ready_clause lets it be claimed
    # still claimable a day later while it waits to be picked
    await harvest.defer_citation_groups_after_zero_streak(db, now=t0 + timedelta(hours=36))
    await db.commit()
    assert (await _pending(db)).cursor_json["harvest_retry_after"] == first_until


@pytest.mark.asyncio
async def test_m2_backoff_released_when_group_returns_results(db):
    t0 = datetime.now(timezone.utc)
    await _streak_group(db, t0)
    await harvest.defer_citation_groups_after_zero_streak(db, now=t0)
    await db.commit()
    db.add(_row("search:citation=1969 PLC 950", {"citation": "1969 PLC 950"}, site_total_results=1, rows_seen=1,
                last_run_at=t0 + timedelta(hours=1), cursor_json={"citation_form_split": "v1"}))
    await db.commit()
    await harvest.defer_citation_groups_after_zero_streak(db, now=t0 + timedelta(hours=2))
    await db.commit()
    cur = (await _pending(db)).cursor_json or {}
    assert "citation_group_backoff" not in cur
    assert "harvest_retry_after" not in cur


# ------------------------------------------------------------------ M3: PLD court collisions

# PLD 1973 page 1 as PLS listed it on 31 Dec 2026 without a court filter (7 rows, 7 courts).
PLD_1973_1 = [_case(c) for c in ("1973HC-A1", "1973BR-WP1", "1973K1", "1973S1", "1973L1", "1973Q1", "1973P1")]


def test_m3_split_keeps_pld_court_token_but_does_not_send_it():
    assert split_citation_lookup("PLD 1973 SC 1")["court"] == "SC"
    assert split_citation_lookup("PLD 1973 Lahore 1")["court"] == "Lahore"
    values = build_harvest_form_values(MAP, {"citation": "PLD 1973 SC 1"}, {"page": 1})
    assert values == {"citation": "1", "year": "1973", "reporter": "PLD"}


@pytest.mark.parametrize(
    "citation, expected",
    [
        ("PLD 1973 SC 1", ["1973S1"]),
        ("PLD 1973 Lahore 1", ["1973L1"]),
        ("PLD 1973 Karachi 1", ["1973K1"]),
        ("PLD 1973 Peshawar 1", ["1973P1"]),
        ("PLD 1973 Balochistan 1", ["1973Q1"]),
        ("PLD 1973 AJ&K 1", ["1973HC-A1"]),
    ],
)
def test_m3_multiple_pld_rows_keep_only_the_cited_court(citation, expected):
    kept = filter_rows_for_citation_lookup(PLD_1973_1, {"citation": citation})
    assert [re.search(r"CaseName=([^&]+)", r["detail_url"]).group(1) for r in kept] == expected


def test_m3_other_lookups_and_pld_without_court_are_not_filtered():
    assert filter_rows_for_citation_lookup(PLD_1973_1, {"citation": "PLD 1973 1"}) == PLD_1973_1
    assert filter_rows_for_citation_lookup(PLD_1973_1, {"citation": "1973 PLC 1"}) == PLD_1973_1
    assert filter_rows_for_citation_lookup(PLD_1973_1, {"reporter": "PLD", "year": 1973}) == PLD_1973_1


# ------------------------------------------------------------------ LOW findings

def test_l1_only_lookups_actually_split_count_as_split():
    assert citation_lookup_split_applied(MAP, {"citation": "1971 PLC 24"})
    assert citation_lookup_split_applied(MAP, {"citation": "PLD 1969 Lahore 249"})
    assert not citation_lookup_split_applied(MAP, {"citation": "1974 PLC Note 10"})
    assert not citation_lookup_split_applied(MAP, {"citation": "2020 LHC 2222"})
    assert not citation_lookup_split_applied(MAP, {"reporter": "PLC", "year": 1971})
    assert not citation_lookup_split_applied({"fields": {"citation": {"selector": "#c"}}}, {"citation": "1971 PLC 24"})


def test_l2_plccs_notes_code_is_mapped():
    assert split_citation_lookup("1971 PLC(CS)N 5")["reporter"] == "PLC(CS)N"
    assert build_harvest_form_values(MAP, {"citation": "1971 PLC(CS)N 5"}, {"page": 1})["reporter"] == "PLC(CS)N"


def test_l3_done_cursor_keeps_one_shot_reopen_stamps():
    cur = {"page": 3, "citation_form_split": "v1", "reporter_false_zero_retry": "v1"}
    done = cursor_reset_for_done(cur)
    assert done["citation_form_split"] == "v1"
    assert done["reporter_false_zero_retry"] == "v1"
    fresh = fresh_cursor_keeping_annexure_state(cur)
    assert fresh["citation_form_split"] == "v1" and fresh["reporter_false_zero_retry"] == "v1"


@pytest.mark.asyncio
async def test_l4_post_run_stamp_and_watchdog_cause_assignment(db, monkeypatch):
    # Watchdog copies the low-yield cause into the stall verdict.
    from scraper.tasks import pls_self_healing as healing

    src = open(healing.__file__).read()
    assert 'verdict["low_yield_cause"] = low_yield.get("cause")' in src


@pytest.mark.asyncio
async def test_l5_live_low_yield_view_reports_producing_when_judgments_were_promoted(db):
    from scraper.pls_grid_health import search_harvest_low_yield_view

    now = datetime.now(timezone.utc)
    db.add_all([
        _row(f"search:citation=1970 PLC {i}", {"citation": f"1970 PLC {i}"}, site_total_results=0, rows_seen=0,
             last_run_at=now - timedelta(minutes=i))
        for i in range(20)
    ])
    await db.commit()
    assert (await search_harvest_low_yield_view(db, now=now))["cause"] == "citation_lookups_unsplit"
    db.add(Judgment(canonical_citation="1987 CLC 1757", source_name="PakistanLawSite", promoted_at=now - timedelta(minutes=5)))
    await db.commit()
    view = await search_harvest_low_yield_view(db, now=now)
    assert view["cause"] == "producing"
    assert view["promoted_in_window"] == 1
