"""Empty PLS judgment bodies (GetCaseFile HTTP 429) must be retried, not skipped."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from scraper.config import settings

import pytest

from scraper.auth.session_manager import classify_case_file_response
from scraper.pls_search_harvest_core import detail_result_counts_as_known, search_gap_detail_result


def test_getcasefile_429_json_is_classified_as_throttled():
    body = '{"throttled":true,"message":"You are sending requests too quickly. Please wait a minute and try again."}'
    assert classify_case_file_response(429, body) == "throttled_429"
    assert classify_case_file_response(200, "<div>Before Mr Justice X</div>" + "x" * 3000) == "ok"
    assert classify_case_file_response(200, "1") == "site_error_or_empty"


def test_empty_detail_is_not_counted_as_known():
    assert detail_result_counts_as_known("empty") is False
    assert detail_result_counts_as_known("empty_body") is False
    assert detail_result_counts_as_known("non_judgment") is True
    assert search_gap_detail_result("headnote", "case_description_modal_empty", "") == "empty"


def test_empty_body_pause_constants():
    from scraper.tasks import pls_search_harvest as harvest

    assert harvest.EMPTY_BODY_PAUSE_STREAK >= 2
    src = open(harvest.__file__).read()
    # Guard: the empty-body branch keeps the cursor on the same row and stops the page.
    assert 'cursor["row_index"] = idx' in src
    assert "empty_body_stop = True" in src
    empty_branch = src.split('if str(result or "").strip().lower().startswith("empty"):', 1)[1].split('if cursor.get(EMPTY_BODY_STREAK_KEY):', 1)[0]
    assert 'cursor["row_index"] = idx + 1' not in empty_branch


@pytest.mark.asyncio
async def test_watchdog_recent_zero_yield_is_not_producing(db):
    from scraper.models import Judgment
    from scraper.pls_grid_health import search_harvest_low_yield_view

    now = datetime.now(timezone.utc)
    db.add(Judgment(canonical_citation="1987 CLC 1757", source_name="PakistanLawSite", promoted_at=now - timedelta(hours=3)))
    await db.commit()
    view = await search_harvest_low_yield_view(db, now=now)
    assert view["promoted_in_window"] >= 1
    assert view["promoted_recent"] == 0
    assert view["cause"] != "producing"
    assert view["cause"] == "zero_yield_recent" or view.get("recent_zero_yield")


@pytest.mark.asyncio
async def test_watchdog_reports_producing_when_recent_promotion_exists(db):
    from scraper.models import Judgment
    from scraper.pls_grid_health import search_harvest_low_yield_view

    now = datetime.now(timezone.utc)
    db.add(Judgment(canonical_citation="1986 PCrLJ 1", source_name="PakistanLawSite", promoted_at=now - timedelta(minutes=20)))
    await db.commit()
    view = await search_harvest_low_yield_view(db, now=now)
    assert view["cause"] == "producing"


def test_reopen_script_defaults_to_dry_run():
    import pathlib
    src = pathlib.Path("scripts/reopen_empty_detail_cases.py").read_text()
    assert "--apply" in src
    assert "set transaction read only" in src
    assert "dec31" in src and "dec30" in src


# ---------------------------------------------------------------- behavioural guard: cursor never passes an empty body

def _empty_harness(db, monkeypatch, results):
    from tests.test_pls_search_harvest_budget import PAGES, _runner

    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_TICK_SECONDS", 0)
    runner = _runner(db, monkeypatch, [0.0])
    seq = list(results)

    async def preserve(detail, route, row):
        return seq.pop(0) if seq else "staged"

    async def fetch_detail(url):
        if url in PAGES:
            return SimpleNamespace(html=url, url=url)
        runner.pipeline.fetched_details.append(url)
        return SimpleNamespace(
            html="",
            url=url,
            metadata={"case_file_status": 429, "case_file_reason": "throttled_429", "case_file_retry_after": "3600"},
        )

    runner.pipeline.preserve_and_extract = preserve
    runner.pipeline.fetch_detail = fetch_detail
    return runner


async def _pls_cfg(db):
    from sqlalchemy import select
    from scraper.models import ScraperSource

    return dict((await db.execute(select(ScraperSource.config_json).where(ScraperSource.source_name == "PakistanLawSite"))).scalar() or {})


async def test_empty_body_never_advances_the_cursor(db, monkeypatch):
    from scraper.models import PlsSearchHarvestQuery
    from scraper.tasks import pls_search_harvest as harvest

    q = PlsSearchHarvestQuery(source_name="PakistanLawSite", query_key="empty-guard", query_json={}, status="in_progress")
    db.add(q)
    await db.flush()

    # Row 1 stages, row 2 comes back empty: the cursor must stay on row 2 (index 1).
    runner = _empty_harness(db, monkeypatch, ["staged", "empty"])
    await runner.run_query(q, {})
    assert runner.pipeline.fetched_details == ["https://example.test/case/1", "https://example.test/case/2"]
    assert q.cursor_json["row_index"] == 1
    assert q.status != "done"
    assert q.cursor_json.get("empty_body_reason") == "throttled_429"
    assert q.cursor_json.get("empty_body_case_file_status") == 429

    # Next tick fetches row 2 again, not row 3.
    runner = _empty_harness(db, monkeypatch, ["empty"])
    await runner.run_query(q, {})
    assert runner.pipeline.fetched_details == ["https://example.test/case/2"]
    assert q.cursor_json["row_index"] == 1

    # Third empty in a row pauses the slot; cursor still on row 2, query pending with a backoff.
    runner = _empty_harness(db, monkeypatch, ["empty"])
    out = await runner.run_query(q, {})
    assert out.get("paused") is True
    assert q.cursor_json["row_index"] == 1
    assert q.status == "pending"
    cfg = await _pls_cfg(db)
    until = harvest.case_file_pause_active(cfg)
    assert until is not None
    # Retry-After 3600 is honoured: the pause is about an hour, not 30 minutes.
    assert datetime.fromisoformat(until) > datetime.now(timezone.utc) + timedelta(minutes=50)

    # While paused, a tick on either slot claims nothing.
    assert harvest.case_file_pause_active({"pls_case_file_pause_until": until}) == until
    assert harvest.case_file_pause_active({"pls_case_file_pause_until": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()}) is None

    # Once the body comes back, the row is staged and the cursor moves on.
    from scraper.auth.session_manager import merge_source_config
    from sqlalchemy import select
    from scraper.models import ScraperSource

    src = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))).scalar_one()
    await merge_source_config(db, src, {harvest.CASE_FILE_PAUSE_UNTIL_KEY: "", harvest.EMPTY_BODY_STREAK_CONFIG_KEY: 0})
    q.cursor_json = {k: v for k, v in q.cursor_json.items() if k != "harvest_retry_after"}
    runner = _empty_harness(db, monkeypatch, ["staged"] * 6)
    await runner.run_query(q, {})
    assert runner.pipeline.fetched_details[0] == "https://example.test/case/2"
    assert q.status == "done"
    await db.rollback()


async def test_empty_bodies_across_one_case_queries_pause_the_slot(db, monkeypatch):
    from scraper.models import PlsSearchHarvestQuery
    from scraper.tasks import pls_search_harvest as harvest

    for n in range(3):
        q = PlsSearchHarvestQuery(source_name="PakistanLawSite", query_key=f"empty-cite-{n}", query_json={}, status="in_progress")
        db.add(q)
        await db.flush()
        runner = _empty_harness(db, monkeypatch, ["empty"])
        out = await runner.run_query(q, {})
        assert q.cursor_json["row_index"] == 0
        if n < 2:
            assert not out.get("paused")
    assert out.get("paused") is True
    assert harvest.case_file_pause_active(await _pls_cfg(db)) is not None
    await db.rollback()


def test_case_file_status_is_stored_with_the_page():
    import inspect
    from scraper.tasks import pakistanlawsite

    src = inspect.getsource(pakistanlawsite.PakistanLawSitePipeline.preserve_and_extract)
    assert 'route[key] = meta.get(key)' in src
    assert src.index("case_file_status") < src.index("record_provenance(")

