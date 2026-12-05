"""Pre-1990 reporter-year harvest and idempotent requeue of stuck ledger rows.

The search-harvest plan used one floor, PLS_EARLIEST_YEAR (1990 in production), so
PLD, SCMR, CLC, PCrLJ, PLC and the other journals never queued a year before 1990.
Stuck 2017-2026 rows (failed, paused, split, pending) need a requeue that does not
mark a query done unless the fetched count reconciles with the known count.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import func, select

from scraper.config import settings
from scraper.models import PlsSearchHarvestQuery
from scraper.pls_search_harvest_core import (
    base_query_priority,
    counts_reconcile_for_done,
    is_paused_harvest_error,
    page_reports_zero_results,
    parse_requeue_statuses,
    parse_requeue_years,
    priority_frontier_year,
    reporter_start_year,
    search_harvest_may_mark_done,
)
from scraper.tasks import pls_search_harvest as harvest


def test_known_reporters_start_at_the_pls_floor_and_unknown_reporters_at_1947():
    assert reporter_start_year("PLD") == 1947
    assert reporter_start_year("SCMR") == 1968
    assert reporter_start_year("CLC") == 1979
    assert reporter_start_year("PCrLJ") == 1968
    assert reporter_start_year("P.Cr.L.J.") == 1968
    assert reporter_start_year("PLC") == 1975
    assert reporter_start_year("PLC (C.S.)") == 1980
    assert reporter_start_year("PLC_CS") == 1980
    assert reporter_start_year("MLD") == 1981
    assert reporter_start_year("PLJ") == 1973
    assert reporter_start_year("GBLR") == 2010
    assert reporter_start_year("YLR") == 1999
    assert reporter_start_year("CLD") == 2002
    assert reporter_start_year("PTD") == 1959
    assert reporter_start_year("NLR") == 1981
    assert reporter_start_year("KLR") == 1982
    assert reporter_start_year("NOTAREPORTER", default=1947) == 1947
    assert reporter_start_year("PTD", overrides={"PTD": 1952}) == 1952
    assert reporter_start_year(
        "CLC",
        search_map={"limits": {"reporter_earliest_years": {"CLC": 1981}}},
    ) == 1981
    assert reporter_start_year(
        "CLC",
        overrides={"CLC": 1979},
        search_map={"limits": {"reporter_earliest_years": {"CLC": 1981}}},
    ) == 1979


def test_pre_1990_priority_sorts_after_every_1990_to_current_year():
    frontier = priority_frontier_year(0)
    assert frontier == 1990
    assert priority_frontier_year(1990) == 1990
    current = 2026
    newest = base_query_priority(current, current, frontier)
    floor = base_query_priority(frontier, current, frontier)
    historical = base_query_priority(1947, current, frontier)
    assert newest < floor < historical
    assert base_query_priority(1989, current, frontier) > floor
    assert base_query_priority(1989, current, frontier) < historical


def test_empty_page_does_not_close_a_year_whose_site_total_is_still_short():
    done, reason = search_harvest_may_mark_done(site_total=50, rows_seen=10, rows_on_page=0)
    assert done is False
    assert "50" in reason
    assert search_harvest_may_mark_done(site_total=None, rows_seen=0, rows_on_page=0) == (True, "")
    assert search_harvest_may_mark_done(site_total=0, rows_seen=0, rows_on_page=0) == (True, "")
    assert page_reports_zero_results("No more result found on your search")
    assert page_reports_zero_results("<p>0 results found</p>")
    assert not page_reports_zero_results("<p>12 results found</p>")


def test_done_requires_fetched_count_to_reconcile_with_the_known_count():
    assert counts_reconcile_for_done(site_total=0, rows_seen=0, rows_known=0)
    assert counts_reconcile_for_done(site_total=10, rows_seen=10, rows_known=10)
    assert not counts_reconcile_for_done(site_total=10, rows_seen=8, rows_known=8)
    assert not counts_reconcile_for_done(site_total=10, rows_seen=10, rows_known=7)
    assert not counts_reconcile_for_done(site_total=None, rows_seen=0, rows_known=0)


def test_requeue_selectors_parse_statuses_and_year_spans():
    assert parse_requeue_statuses("failed,paused") == {"failed", "paused"}
    assert parse_requeue_statuses(" failed , PAUSED , split ") == {"failed", "paused", "split"}
    assert parse_requeue_years("2017-2026") == set(range(2017, 2027))
    assert parse_requeue_years("2017,2019") == {2017, 2019}
    assert is_paused_harvest_error("PAGES_PER_HOUR=40 spent for 2026-12-05T07 on PakistanLawSite")
    assert is_paused_harvest_error("RSS 900 MiB >= hard limit 800 MiB")
    assert not is_paused_harvest_error("reopened: citation grid saturated while this query still has a gap")
    assert not is_paused_harvest_error(None)


async def test_seed_inserts_pre_1990_years_behind_the_current_band(db, monkeypatch):
    monkeypatch.setattr(settings, "PLS_SUBSCRIBED_REPORTERS", "PLD,SCMR,CLC,GBLR")
    monkeypatch.setattr(settings, "PLS_EARLIEST_YEAR", 1990)
    monkeypatch.setattr(settings, "PLS_REPORTER_EARLIEST_YEARS", "")
    monkeypatch.setattr(settings, "PLS_REPORTER_EARLIEST_YEAR_DEFAULT", 1947)

    async def _no_map(*_args, **_kwargs):
        return None

    monkeypatch.setattr(harvest, "active_map", _no_map)
    first = await harvest.seed_search_harvest_plan(db, dry_run=False)
    await db.commit()
    rows = (await db.execute(select(PlsSearchHarvestQuery))).scalars().all()
    by_reporter: dict[str, list[int]] = {}
    for row in rows:
        by_reporter.setdefault(row.query_json["reporter"], []).append(int(row.query_json["year"]))
    assert min(by_reporter["PLD"]) == 1947
    assert min(by_reporter["SCMR"]) == 1968
    assert min(by_reporter["CLC"]) == 1979
    assert min(by_reporter["GBLR"]) == 2010
    assert 1989 not in by_reporter["GBLR"]
    assert 1989 in by_reporter["PLD"]
    assert 1990 in by_reporter["PLD"]
    current = datetime.now(timezone.utc).year
    pld = {int(row.query_json["year"]): row.priority for row in rows if row.query_json["reporter"] == "PLD"}
    assert pld[current] < pld[1990] < pld[1947]
    assert int(first["inserted"]) == len(rows)
    second = await harvest.seed_search_harvest_plan(db, dry_run=False)
    assert int(second["inserted"]) == 0


async def test_gap_focus_claims_current_work_before_a_larger_pre_1990_gap(db, monkeypatch):
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_GAP_FOCUS", True)
    monkeypatch.setattr(settings, "PLS_EARLIEST_YEAR", 1990)
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_SLOT1_REPORTERS", "PLD,SCMR")
    current = PlsSearchHarvestQuery(
        source_name="PakistanLawSite",
        query_key="search:reporter=PLD|year=2017",
        query_json={"reporter": "PLD", "year": 2017},
        status="pending",
        priority=100,
        gap_size=0,
        rows_seen=0,
        rows_known=0,
    )
    historical = PlsSearchHarvestQuery(
        source_name="PakistanLawSite",
        query_key="search:reporter=SCMR|year=1968",
        query_json={"reporter": "SCMR", "year": 1968},
        status="pending",
        priority=100,
        gap_size=500,
        site_total_results=500,
        rows_seen=500,
        rows_known=0,
    )
    db.add(current)
    db.add(historical)
    await db.commit()
    picked = await harvest.pick_next_query(db, slot=1)
    assert picked is not None
    assert picked.query_key == current.query_key


def _runner(db, monkeypatch, *, html, rows, total):
    class FakePipeline:
        def __init__(self):
            self.runner = SimpleNamespace(browser=None)
            self.local_engine = None
            self.redis_client = None

        async def fetch_results(self, search_map, values):
            return SimpleNamespace(html=html, url="https://example.test/search")

        async def fetch_detail(self, url):
            return SimpleNamespace(html="", url=url)

        async def preserve_and_extract(self, detail, route, row):
            return "staged"

        async def sleep(self, seconds):
            return None

    async def extract_result_rows(self, *, html, search_map, base_url):
        return SimpleNamespace(data={"result_rows": rows, "next_page": None, "total_results_if_shown": total})

    monkeypatch.setattr("scraper.extractors.hybrid_extractor.HybridExtractor.extract_result_rows", extract_result_rows)
    monkeypatch.setattr("scraper.extractors.hybrid_extractor.HybridExtractor.__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(harvest, "unmapped_harvest_reason", lambda *a, **k: None)
    monkeypatch.setattr(harvest, "build_harvest_form_values", lambda *a, **k: {})
    monkeypatch.setattr(harvest, "release_page_result", lambda page: None)
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_TICK_SECONDS", 0)

    runner = harvest.SearchHarvestRunner.__new__(harvest.SearchHarvestRunner)
    runner.db = db
    runner.source = None
    runner.dry_run = False
    runner.pipeline = FakePipeline()
    runner.memory = SimpleNamespace(note_window=lambda: None)
    runner.pacing_profile = {"login_delay_min": 0, "login_delay_max": 0}
    runner.spot_check_between_pages = False
    runner.slot_is_active = True

    async def no_recycle():
        return None

    runner._maybe_recycle_browser = no_recycle
    return runner


async def _year_query(db, *, year=1948, status="in_progress", **overrides):
    body = dict(
        source_name="PakistanLawSite",
        query_key=f"search:reporter=PLD|year={year}",
        query_json={"reporter": "PLD", "year": year},
        status=status,
        priority=10043,
        gap_size=0,
    )
    body.update(overrides)
    row = PlsSearchHarvestQuery(**body)
    db.add(row)
    await db.commit()
    return row


async def test_zero_row_year_is_done_with_a_reconciled_zero_count(db, monkeypatch):
    row = await _year_query(db, year=1948)
    runner = _runner(
        db,
        monkeypatch,
        html="<p>No more result found on your search</p>",
        rows=[],
        total=None,
    )
    await runner.run_query(row, {})
    assert row.status == "done"
    assert row.site_total_results == 0
    assert row.rows_seen == 0
    assert row.rows_known == 0
    assert row.gap_size == 0
    assert row.last_error is None
    assert counts_reconcile_for_done(
        site_total=row.site_total_results,
        rows_seen=row.rows_seen,
        rows_known=row.rows_known,
    )


async def test_failure_page_with_no_rows_is_not_recorded_as_a_zero_year(db, monkeypatch):
    row = await _year_query(db, year=1950)
    runner = _runner(
        db,
        monkeypatch,
        html="Error Code:700 Sorry Something went wrong",
        rows=[],
        total=None,
    )
    await runner.run_query(row, {})
    assert row.status != "done"
    assert row.site_total_results != 0
    assert row.last_error


async def test_short_site_total_stays_open_when_the_page_is_empty(db, monkeypatch):
    row = await _year_query(db, year=1960, rows_seen=10, rows_known=10)
    runner = _runner(db, monkeypatch, html="<p>nothing</p>", rows=[], total=50)
    await runner.run_query(row, {})
    assert row.status != "done"
    assert not counts_reconcile_for_done(
        site_total=row.site_total_results,
        rows_seen=row.rows_seen,
        rows_known=row.rows_known,
    )


async def test_empty_short_page_stays_put_so_the_next_tick_can_confirm_it(db, monkeypatch):
    """An empty page that is still short of the site total is not a next page.

    Advancing the cursor skips the confirming reread, so later empty responses
    walk page numbers forever and never record the Soft-M2 site-total gap.
    """
    row = await _year_query(
        db,
        year=1961,
        rows_seen=10,
        rows_known=10,
        site_total_results=50,
        gap_size=40,
        cursor_json={"page": 1, "row_index": 0, "next_url": "https://example.test/page-1"},
    )
    runner = _runner(db, monkeypatch, html="<p>nothing</p>", rows=[], total=50)
    await runner.run_query(row, {})
    assert row.status != "done"
    assert (row.cursor_json or {}).get("page") == 1
    assert "next_url" not in (row.cursor_json or {})
    assert int(row.pages_enumerated or 0) >= 1

    await runner.run_query(row, {})
    assert row.status == "done"
    assert row.rows_seen == 10
    assert row.rows_known == 10
    assert row.site_total_results == 50


def _stuck(year, status, *, reporter="PLD", last_error=None, cursor=None, parent_id=None, **counts):
    return PlsSearchHarvestQuery(
        source_name="PakistanLawSite",
        query_key=f"search:reporter={reporter}|year={year}|status={status}|err={last_error or ''}"[:180],
        query_json={"reporter": reporter, "year": year},
        status=status,
        priority=120,
        last_error=last_error,
        cursor_json=cursor or {},
        parent_id=parent_id,
        rows_seen=int(counts.get("rows_seen", 0)),
        rows_known=int(counts.get("rows_known", 0)),
        site_total_results=counts.get("site_total"),
        gap_size=int(counts.get("gap_size", 0)),
        pages_enumerated=int(counts.get("pages", 0)),
    )


async def test_requeue_failed_and_paused_is_idempotent_and_keeps_counts(db, monkeypatch):
    monkeypatch.setattr(settings, "PLS_EARLIEST_YEAR", 1990)
    failed = _stuck(
        2017,
        "failed",
        last_error="capped at 500 results and no narrower dimension left to split on (exhausted); NOT complete",
        rows_seen=82,
        rows_known=40,
        site_total=82,
        gap_size=42,
        cursor={"page": 2, "row_index": 0, "harvest_attempts": 5, "harvest_retry_after": "2999-01-01T00:00:00+00:00"},
    )
    paused = _stuck(
        2025,
        "pending",
        reporter="SCMR",
        last_error="PAGES_PER_HOUR=40 spent for 2026-12-05T07 on PakistanLawSite",
        rows_seen=20,
        rows_known=20,
        site_total=263,
        gap_size=243,
        cursor={"page": 3, "harvest_retry_after": "2999-01-01T00:00:00+00:00"},
    )
    clean_pending = _stuck(2018, "pending", reporter="CLC", last_error=None, rows_seen=0, rows_known=0)
    outside = _stuck(2016, "failed", last_error="boom", rows_seen=1, rows_known=0, site_total=4)
    citation = PlsSearchHarvestQuery(
        source_name="PakistanLawSite",
        query_key="search:citation=2017 SCMR 1",
        query_json={"citation": "2017 SCMR 1"},
        status="failed",
        last_error="boom",
    )
    db.add_all([failed, paused, clean_pending, outside, citation])
    await db.commit()
    failed_seen = failed.rows_seen

    first = await harvest.requeue_reporter_year_queries(
        db,
        statuses="failed,paused",
        years="2017-2026",
        dry_run=False,
    )
    await db.commit()
    assert first["requeued"] == 2
    assert failed.status == "pending"
    assert failed.rows_seen == failed_seen
    assert failed.rows_known == 40
    assert failed.status != "done"
    assert "harvest_retry_after" not in (failed.cursor_json or {})
    assert "harvest_attempts" not in (failed.cursor_json or {})
    assert failed.cursor_json.get("harvest_parent_walk") is True
    assert failed.cursor_json.get("page") == 1
    assert paused.status == "pending"
    assert paused.last_error is None
    assert paused.rows_seen == 20
    assert "harvest_parent_walk" not in (paused.cursor_json or {})
    assert paused.cursor_json.get("page") == 3
    assert clean_pending.status == "pending"
    assert clean_pending.last_error is None
    assert outside.status == "failed"
    assert citation.status == "failed"
    assert not counts_reconcile_for_done(
        site_total=failed.site_total_results,
        rows_seen=failed.rows_seen,
        rows_known=failed.rows_known,
    )

    second = await harvest.requeue_reporter_year_queries(
        db,
        statuses="failed,paused",
        years="2017-2026",
        dry_run=False,
    )
    assert second["requeued"] == 0


async def test_requeue_split_keeps_children_and_resplits_a_childless_parent(db):
    parent = _stuck(
        2017,
        "split",
        reporter="PCrLJ",
        last_error=None,
        site_total=43,
        rows_seen=43,
        rows_known=0,
        gap_size=43,
        pages=1,
    )
    db.add(parent)
    await db.flush()
    child_failed = _stuck(
        2017,
        "failed",
        reporter="PCrLJ",
        last_error="pagination interrupted: timeout",
        parent_id=parent.id,
        rows_seen=10,
        rows_known=4,
        site_total=20,
    )
    child_failed.query_json = {"reporter": "PCrLJ", "year": 2017, "keyword": "a"}
    child_failed.query_key = "search:reporter=PCrLJ|year=2017|keyword=a"
    child_done = _stuck(
        2017,
        "done",
        reporter="PCrLJ",
        parent_id=parent.id,
        rows_seen=5,
        rows_known=5,
        site_total=5,
    )
    child_done.query_json = {"reporter": "PCrLJ", "year": 2017, "keyword": "b"}
    child_done.query_key = "search:reporter=PCrLJ|year=2017|keyword=b"
    orphan = _stuck(
        2026,
        "split",
        reporter="PLC",
        site_total=80,
        rows_seen=80,
        rows_known=10,
        gap_size=70,
        pages=2,
        cursor={"page": 4, "row_index": 3},
    )
    db.add_all([child_failed, child_done, orphan])
    await db.commit()
    child_ids = {child_failed.id, child_done.id}

    result = await harvest.requeue_reporter_year_queries(
        db,
        statuses="failed,paused,split",
        years="2017-2026",
        dry_run=False,
    )
    await db.commit()
    assert parent.status == "split"
    assert child_failed.status == "pending"
    assert child_failed.rows_seen == 10
    assert child_done.status == "done"
    assert orphan.status == "pending"
    assert orphan.pages_enumerated == 0
    assert orphan.rows_seen == 0
    assert orphan.cursor_json.get("page") == 1
    assert orphan.status != "done"
    remaining = (
        await db.execute(
            select(func.count())
            .select_from(PlsSearchHarvestQuery)
            .where(PlsSearchHarvestQuery.id.in_(child_ids))
        )
    ).scalar()
    assert int(remaining or 0) == 2
    assert result["children_requeued"] >= 1
    assert result["resplit"] >= 1

    again = await harvest.requeue_reporter_year_queries(
        db,
        statuses="failed,paused,split",
        years="2017-2026",
        dry_run=False,
    )
    assert again["resplit"] == 0
    assert child_done.status == "done"
    assert parent.status == "split"


async def test_requeue_dry_run_does_not_write(db):
    row = _stuck(2024, "failed", last_error="boom", rows_seen=3, rows_known=1, site_total=9)
    db.add(row)
    await db.commit()
    out = await harvest.requeue_reporter_year_queries(
        db,
        statuses="failed",
        years="2017-2026",
        dry_run=True,
    )
    assert out["dry_run"] is True
    assert out["requeued"] == 1
    assert row.status == "failed"
    assert row.rows_seen == 3


def test_requeue_cli_dry_run_on_an_empty_ledger():
    assert harvest.cli_requeue(["--status", "failed,paused", "--years", "2017-2026"]) == 0


def _judgment_with_citation(*, citation: str, reporter: str, year: int, primary: bool, source: str = "PakistanLawSite"):
    from scraper.models import Citation, Judgment

    judgment = Judgment(
        canonical_citation=citation,
        full_text=f"text of {citation}",
        full_text_hash=f"hash-{citation}-{primary}",
        source_name=source,
        access_method="login_session",
        year=year,
        reporter=reporter,
    )
    row = Citation(
        citation_string=citation,
        reporter=reporter,
        year=year,
        is_primary=primary,
        judgment=judgment,
    )
    return judgment, row


def _keyword_child(parent, letter, status):
    child = _stuck(
        int(parent.query_json["year"]),
        status,
        reporter=parent.query_json["reporter"],
        parent_id=parent.id,
        rows_seen=5,
        rows_known=5,
        site_total=5,
        gap_size=0,
    )
    child.query_json = {"reporter": parent.query_json["reporter"], "year": int(parent.query_json["year"]), "keyword": letter}
    child.query_key = f"search:reporter={parent.query_json['reporter']}|year={parent.query_json['year']}|keyword={letter}"
    return child


async def test_requeue_closes_a_split_parent_when_primary_citations_cover_site_total(db):
    parent = _stuck(
        2025,
        "split",
        reporter="SCMR",
        site_total=2,
        rows_seen=0,
        rows_known=0,
        gap_size=263,
        pages=4,
    )
    db.add(parent)
    await db.flush()
    kids = [_keyword_child(parent, "a", "done"), _keyword_child(parent, "b", "done")]
    db.add_all(kids)
    first, primary = _judgment_with_citation(citation="2025 SCMR 1", reporter="S.C.M.R.", year=2025, primary=True)
    second, also = _judgment_with_citation(citation="2025 SCMR 2", reporter="SCMR", year=2025, primary=True)
    mentioned, aside = _judgment_with_citation(
        citation="2025 SCMR 9", reporter="SCMR", year=2025, primary=False
    )
    other_source, foreign = _judgment_with_citation(
        citation="2025 SCMR 10", reporter="SCMR", year=2025, primary=True, source="PakistanCode"
    )
    db.add_all([first, primary, second, also, mentioned, aside, other_source, foreign])
    await db.commit()
    child_ids = [kid.id for kid in kids]

    preview = await harvest.requeue_reporter_year_queries(
        db, statuses="split", years="2017-2026", dry_run=True
    )
    assert preview["parents_closed"] == 1
    assert preview["parent_walks"] == 0
    assert parent.status == "split"

    applied = await harvest.requeue_reporter_year_queries(
        db, statuses="split", years="2017-2026", dry_run=False
    )
    await db.commit()
    assert applied["parents_closed"] == 1
    assert parent.status == "done"
    assert parent.gap_size == 0
    assert parent.last_error is None
    assert parent.rows_seen == parent.rows_known
    assert parent.rows_seen >= parent.site_total_results
    assert counts_reconcile_for_done(
        site_total=parent.site_total_results,
        rows_seen=parent.rows_seen,
        rows_known=parent.rows_known,
    )
    remaining = (
        await db.execute(
            select(func.count()).select_from(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.id.in_(child_ids))
        )
    ).scalar()
    assert int(remaining or 0) == 2
    again = await harvest.requeue_reporter_year_queries(
        db, statuses="split", years="2017-2026", dry_run=False
    )
    assert again["parents_closed"] == 0
    assert again["parent_walks"] == 0


async def test_requeue_walks_a_split_parent_when_primary_citations_are_short(db):
    parent = _stuck(
        2017,
        "split",
        reporter="PLD",
        site_total=82,
        rows_seen=40,
        rows_known=40,
        gap_size=82,
        pages=3,
        cursor={"page": 4, "row_index": 2, "next_url": "https://example.test/page"},
    )
    db.add(parent)
    await db.flush()
    done_child = _keyword_child(parent, "a", "done")
    skipped_child = _keyword_child(parent, "b", "skipped")
    db.add_all([done_child, skipped_child])
    judgment, primary = _judgment_with_citation(citation="2017 PLD 1", reporter="PLD", year=2017, primary=True)
    _parallel_judgment, parallel = _judgment_with_citation(
        citation="2017 PLD 2", reporter="PLD", year=2017, primary=False
    )
    db.add_all([judgment, primary, _parallel_judgment, parallel])
    await db.commit()

    preview = await harvest.requeue_reporter_year_queries(
        db, statuses="failed,paused,split", years="2017-2026", dry_run=True
    )
    assert preview["dry_run"] is True
    assert preview["parent_walks"] == 1
    assert preview["parents_closed"] == 0
    assert parent.status == "split"
    assert parent.rows_seen == 40

    applied = await harvest.requeue_reporter_year_queries(
        db, statuses="failed,paused,split", years="2017-2026", dry_run=False
    )
    await db.commit()
    assert applied["parent_walks"] == 1
    assert parent.status == "pending"
    assert parent.status != "done"
    assert parent.rows_seen == 40
    assert parent.rows_known == 40
    assert parent.site_total_results == 82
    assert parent.gap_size == 82
    assert parent.cursor_json.get("harvest_parent_walk") is True
    assert parent.cursor_json.get("page") == 1
    assert "next_url" not in parent.cursor_json
    assert done_child.status == "done"
    assert skipped_child.status == "skipped"
    assert not counts_reconcile_for_done(
        site_total=parent.site_total_results,
        rows_seen=parent.rows_seen,
        rows_known=parent.rows_known,
    )
    again = await harvest.requeue_reporter_year_queries(
        db, statuses="failed,paused,split", years="2017-2026", dry_run=False
    )
    assert again["parent_walks"] == 0
    assert parent.cursor_json.get("harvest_parent_walk") is True


async def test_requeue_includes_an_attempts_exhausted_failure_like_cld_2025(db):
    row = _stuck(
        2025,
        "failed",
        reporter="CLD",
        last_error="harvest attempts exhausted after stale in_progress lease; pagination interrupted",
        rows_seen=12,
        rows_known=4,
        site_total=40,
        gap_size=36,
        cursor={"page": 2, "harvest_attempts": 5, "harvest_retry_after": "2999-01-01T00:00:00+00:00"},
    )
    db.add(row)
    await db.commit()
    result = await harvest.requeue_reporter_year_queries(
        db, statuses="failed,paused", years="2017-2026", dry_run=False
    )
    await db.commit()
    assert result["requeued"] == 1
    assert row.status == "pending"
    assert row.rows_seen == 12
    assert row.rows_known == 4
    assert row.cursor_json.get("harvest_parent_walk") is True
    assert "harvest_attempts" not in row.cursor_json
    assert row.status != "done"


async def test_parent_walk_does_not_mark_done_or_recount_known_rows(db, monkeypatch):
    parent = await _year_query(
        db,
        year=2017,
        status="in_progress",
        rows_seen=10,
        rows_known=10,
        site_total_results=50,
        gap_size=40,
        pages_enumerated=0,
        cursor_json={"page": 1, "row_index": 0, "harvest_parent_walk": True},
    )
    child = _keyword_child(parent, "a", "done")
    db.add(child)
    await db.commit()
    runner = _runner(
        db,
        monkeypatch,
        html="<p>one known row</p>",
        rows=[{"citation": "2017 PLD 1", "detail_url": "https://example.test/?CaseName=2017L1"}],
        total=50,
    )

    async def _known(_db, keys):
        return set(keys)

    monkeypatch.setattr(harvest, "load_known_citation_keys", _known)
    await runner.run_query(parent, {})
    assert parent.status == "split"
    assert parent.status != "done"
    assert parent.rows_seen == 10
    assert parent.rows_known == 10
    assert parent.site_total_results == 50
    assert parent.cursor_json.get("harvest_parent_walk_done") is True
    assert "harvest_parent_walk" not in parent.cursor_json
    assert child.status == "done"


async def test_seed_historical_inserts_only_pre_frontier_years_and_is_idempotent(db, monkeypatch):
    monkeypatch.setattr(settings, "PLS_SUBSCRIBED_REPORTERS", "PLD,YLR,CLD,PTD,GBLR")
    monkeypatch.setattr(settings, "PLS_EARLIEST_YEAR", 1990)
    monkeypatch.setattr(settings, "PLS_REPORTER_EARLIEST_YEARS", "")
    monkeypatch.setattr(settings, "PLS_REPORTER_EARLIEST_YEAR_DEFAULT", 1947)

    async def _no_map(*_args, **_kwargs):
        return None

    monkeypatch.setattr(harvest, "active_map", _no_map)
    current = PlsSearchHarvestQuery(
        source_name="PakistanLawSite",
        query_key="search:reporter=PLD|year=2024",
        query_json={"reporter": "PLD", "year": 2024},
        status="pending",
        priority=100,
    )
    db.add(current)
    await db.commit()

    preview = await harvest.seed_historical_reporter_years(db, dry_run=True)
    assert preview["historical_only"] is True
    assert preview["frontier"] == 1990
    assert int(preview["would_insert"]) > 0
    stored = (await db.execute(select(func.count()).select_from(PlsSearchHarvestQuery))).scalar()
    assert int(stored or 0) == 1

    first = await harvest.seed_historical_reporter_years(db, dry_run=False)
    await db.commit()
    rows = (await db.execute(select(PlsSearchHarvestQuery))).scalars().all()
    by_reporter: dict[str, list[int]] = {}
    for row in rows:
        by_reporter.setdefault(row.query_json["reporter"], []).append(int(row.query_json["year"]))
    assert min(by_reporter["PLD"]) == 1947
    assert 1989 in by_reporter["PLD"]
    assert 1990 not in by_reporter["PLD"]
    assert 2024 in by_reporter["PLD"]
    assert "YLR" not in by_reporter
    assert "CLD" not in by_reporter
    assert "GBLR" not in by_reporter
    assert min(by_reporter["PTD"]) == 1959
    assert 1947 not in by_reporter["PTD"]
    assert all(year < 1990 for year in by_reporter["PTD"])
    pld = {int(row.query_json["year"]): row.priority for row in rows if row.query_json["reporter"] == "PLD"}
    assert pld[1989] > 100
    assert int(first["inserted"]) == int(preview["would_insert"])
    second = await harvest.seed_historical_reporter_years(db, dry_run=False)
    assert int(second["inserted"]) == 0


async def test_ensure_seeds_historical_years_while_the_current_band_is_pending(db, monkeypatch):
    monkeypatch.setattr(settings, "PLS_SUBSCRIBED_REPORTERS", "PLD")
    monkeypatch.setattr(settings, "PLS_EARLIEST_YEAR", 1990)
    monkeypatch.setattr(settings, "PLS_REPORTER_EARLIEST_YEARS", "")
    monkeypatch.setattr(settings, "PLS_SEARCH_HARVEST_SLOT1_REPORTERS", "PLD")

    async def _no_map(*_args, **_kwargs):
        return None

    monkeypatch.setattr(harvest, "active_map", _no_map)
    current = PlsSearchHarvestQuery(
        source_name="PakistanLawSite",
        query_key="search:reporter=PLD|year=2017",
        query_json={"reporter": "PLD", "year": 2017},
        status="pending",
        priority=100,
    )
    db.add(current)
    await db.commit()
    opened = await harvest.ensure_search_harvest_frontier(db, reporter_shard=0)
    await db.commit()
    historical = (
        await db.execute(
            select(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.query_key == "search:reporter=PLD|year=1947")
        )
    ).scalars().first()
    assert historical is not None
    assert historical.status == "pending"
    assert historical.priority > current.priority
    assert int(opened["inserted"]) > 0
    assert current.status == "pending"


def test_seed_historical_cli_dry_run_on_an_empty_ledger():
    assert harvest.cli_seed_historical([]) == 0


async def test_parent_walk_keeps_its_flag_and_counts_across_pages(db, monkeypatch):
    parent = await _year_query(
        db,
        year=2018,
        status="in_progress",
        rows_seen=10,
        rows_known=10,
        site_total_results=50,
        gap_size=40,
        pages_enumerated=0,
        cursor_json={"page": 1, "row_index": 0, "harvest_parent_walk": True},
    )
    child = _keyword_child(parent, "a", "done")
    db.add(child)
    await db.commit()
    runner = _runner(
        db,
        monkeypatch,
        html="<p>known</p>",
        rows=[{"citation": "2018 PLD 1", "detail_url": "https://example.test/?CaseName=2018L1"}],
        total=50,
    )
    calls = {"n": 0}

    async def extract_result_rows(self, *, html, search_map, base_url):
        calls["n"] += 1
        nxt = "https://example.test/page-2" if calls["n"] == 1 else None
        row = {"citation": f"2018 PLD {calls['n']}", "detail_url": f"https://example.test/?CaseName=2018L{calls['n']}"}
        return SimpleNamespace(data={"result_rows": [row], "next_page": nxt, "total_results_if_shown": 50})

    monkeypatch.setattr("scraper.extractors.hybrid_extractor.HybridExtractor.extract_result_rows", extract_result_rows)

    async def _known(_db, keys):
        return set(keys)

    monkeypatch.setattr(harvest, "load_known_citation_keys", _known)
    await runner.run_query(parent, {})
    assert calls["n"] == 2
    assert parent.rows_seen == 10
    assert parent.rows_known == 10
    assert parent.status == "split"
    assert parent.cursor_json.get("harvest_parent_walk_done") is True
    assert "harvest_parent_walk" not in parent.cursor_json


async def test_requeue_does_not_close_a_filtered_parent_from_the_year_wide_count(db):
    parent = _stuck(
        2025,
        "split",
        reporter="SCMR",
        site_total=1,
        rows_seen=0,
        rows_known=0,
        gap_size=80,
        pages=1,
    )
    parent.query_json = {"reporter": "SCMR", "year": 2025, "court": "Lahore"}
    parent.query_key = "search:reporter=SCMR|year=2025|court=Lahore"
    db.add(parent)
    await db.flush()
    child = _keyword_child(parent, "a", "done")
    db.add(child)
    judgment, primary = _judgment_with_citation(citation="2025 SCMR 40", reporter="SCMR", year=2025, primary=True)
    db.add_all([judgment, primary])
    await db.commit()

    applied = await harvest.requeue_reporter_year_queries(
        db, statuses="split", years="2017-2026", dry_run=False
    )
    await db.commit()
    assert applied["parents_closed"] == 0
    assert applied["parent_walks"] == 1
    assert parent.status == "pending"
    assert parent.rows_seen == 0
    assert parent.rows_known == 0
    assert parent.site_total_results == 1
    assert parent.cursor_json.get("harvest_parent_walk") is True


async def test_automatic_progress_reaches_a_finished_parent_behind_kept_splits(db):
    kept = []
    for index in range(20):
        parent = _stuck(
            2000 + index,
            "split",
            reporter="PLD",
            site_total=10,
            rows_seen=0,
            rows_known=0,
            gap_size=10,
            last_error=f"kept-{index}",
        )
        kept.append(parent)
    db.add_all(kept)
    await db.flush()
    children = []
    for parent in kept:
        child = _keyword_child(parent, "a", "failed")
        child.last_error = "still open"
        children.append(child)
    target = _stuck(
        2025,
        "split",
        reporter="SCMR",
        site_total=1,
        rows_seen=0,
        rows_known=0,
        gap_size=263,
        pages=2,
    )
    db.add(target)
    await db.flush()
    children.append(_keyword_child(target, "a", "done"))
    db.add_all(children)
    judgment, primary = _judgment_with_citation(citation="2025 SCMR 77", reporter="SCMR", year=2025, primary=True)
    db.add_all([judgment, primary])
    await db.commit()

    result = await harvest.progress_finished_split_parents(db, dry_run=False, limit=1)
    await db.commit()
    assert result["parents_closed"] == 1
    assert target.status == "done"
    assert target.rows_seen == target.rows_known
    assert target.rows_seen >= target.site_total_results
    for parent in kept:
        assert parent.status == "split"


def _capture_harvest_logs():
    import logging

    records: list[str] = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Handler()
    harvest.logger.addHandler(handler)
    return records, handler


def test_env_example_reporter_floor_examples_match_builtin_years():
    """The sample PLS_REPORTER_EARLIEST_YEARS override uses the built-in floors.

    PTD=1952 and YLR=1992 disagree with the floors listed on the lines above
    (PTD 1959, YLR 1999) and with REPORTER_EARLIEST_YEARS.
    """
    from pathlib import Path

    from scraper.pls_search_harvest_core import REPORTER_EARLIEST_YEARS

    text = Path(".env.example").read_text(encoding="utf-8")
    assert "PTD=1952" not in text
    assert "YLR=1992" not in text
    assert f"PTD={REPORTER_EARLIEST_YEARS['PTD']}" in text
    assert f"YLR={REPORTER_EARLIEST_YEARS['YLR']}" in text


async def test_parent_walk_at_cap_requeues_a_child_that_still_has_a_gap(db, monkeypatch):
    """SCMR 2025 / PLD 2017: cap with no new parent split must move a gapped child.

    The parent returns to split, the child with the gap becomes pending, and a
    later automatic pass does not arm the same walk again.
    """
    parent = await _year_query(
        db,
        year=2025,
        status="in_progress",
        rows_seen=500,
        rows_known=500,
        site_total_results=763,
        gap_size=263,
        pages_enumerated=4,
        cursor_json={"page": 4, "row_index": 0, "harvest_parent_walk": True},
        query_key="search:reporter=SCMR|year=2025|keyword=a",
        query_json={"reporter": "SCMR", "year": 2025, "keyword": "a"},
        priority=900,
    )
    child = _keyword_child(parent, "a", "done")
    child.query_json = {"reporter": "SCMR", "year": 2025, "keyword": "a", "court": "SC"}
    child.query_key = "search:reporter=SCMR|year=2025|court=SC|keyword=a"
    child.rows_seen = 40
    child.rows_known = 28
    child.site_total_results = 40
    child.gap_size = 12
    db.add(child)
    await db.commit()
    records, handler = _capture_harvest_logs()
    try:
        runner = _runner(db, monkeypatch, html="<p>capped page</p>", rows=[], total=763)
        await runner.run_query(parent, {})
    finally:
        harvest.logger.removeHandler(handler)

    assert parent.status == "split"
    assert parent.gap_size == 263
    assert parent.cursor_json.get("harvest_parent_walk_done") is True
    assert "harvest_parent_walk" not in parent.cursor_json
    assert int((parent.cursor_json.get("harvest_parent_walk_resume") or {}).get("page") or 0) == 4
    assert child.status == "pending"
    assert child.rows_known == 28
    assert child.gap_size == 12
    assert "progressed" in (parent.last_error or "")
    assert "requeued=1" in (parent.last_error or "")
    assert any("progressed" in line and "requeued=1" in line for line in records)

    armed = await harvest.progress_finished_split_parents(db, dry_run=False, limit=5)
    assert armed["parent_walks"] == 0
    assert parent.status == "split"
    assert "harvest_parent_walk" not in (parent.cursor_json or {})


async def test_parent_walk_at_cap_is_terminal_when_no_child_has_a_gap(db, monkeypatch):
    parent = await _year_query(
        db,
        year=2017,
        status="in_progress",
        rows_seen=500,
        rows_known=418,
        site_total_results=500,
        gap_size=82,
        pages_enumerated=3,
        cursor_json={"page": 3, "row_index": 0, "harvest_parent_walk": True},
        query_key="search:reporter=PLD|year=2017|keyword=i",
        query_json={"reporter": "PLD", "year": 2017, "keyword": "i"},
        priority=918,
    )
    child = _keyword_child(parent, "i", "done")
    child.query_json = {"reporter": "PLD", "year": 2017, "keyword": "i", "court": "SC"}
    child.query_key = "search:reporter=PLD|year=2017|court=SC|keyword=i"
    db.add(child)
    await db.commit()
    records, handler = _capture_harvest_logs()
    try:
        runner = _runner(db, monkeypatch, html="<p>capped page</p>", rows=[], total=500)
        await runner.run_query(parent, {})
    finally:
        harvest.logger.removeHandler(handler)

    assert parent.status == "split"
    assert parent.gap_size == 82
    assert child.status == "done"
    assert parent.cursor_json.get("harvest_parent_walk_done") is True
    assert "terminal" in (parent.last_error or "")
    assert "added no new split" not in (parent.last_error or "")
    assert any("terminal" in line for line in records)

    armed = await harvest.progress_finished_split_parents(db, dry_run=False, limit=5)
    assert armed["parent_walks"] == 0
    assert parent.status == "split"


async def test_parent_walk_at_cap_splits_a_capped_child_further(db, monkeypatch):
    parent = await _year_query(
        db,
        year=2025,
        status="in_progress",
        rows_seen=500,
        rows_known=400,
        site_total_results=763,
        gap_size=363,
        pages_enumerated=2,
        cursor_json={"page": 2, "row_index": 0, "harvest_parent_walk": True},
        query_key="search:reporter=SCMR|year=2025",
        query_json={"reporter": "SCMR", "year": 2025},
        priority=900,
    )
    child = _stuck(
        2025,
        "done",
        reporter="SCMR",
        parent_id=parent.id,
        rows_seen=500,
        rows_known=400,
        site_total=800,
        gap_size=400,
    )
    child.query_json = {"reporter": "SCMR", "year": 2025, "court": "SC"}
    child.query_key = "search:reporter=SCMR|year=2025|court=SC"
    db.add(child)
    await db.commit()
    search_map = {"fields": {"court": {"options": ["SC"]}, "keyword": {}}}
    records, handler = _capture_harvest_logs()
    try:
        runner = _runner(db, monkeypatch, html="<p>capped page</p>", rows=[], total=763)
        await runner.run_query(parent, search_map)
    finally:
        harvest.logger.removeHandler(handler)

    assert parent.status == "split"
    assert child.status == "split"
    assert "further_splits=" in (parent.last_error or "")
    assert "further_splits=0" not in (parent.last_error or "")
    assert any("further_splits=" in line and "further_splits=0" not in line for line in records)
    grandchildren = (
        await db.execute(
            select(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.parent_id == child.id)
        )
    ).scalars().all()
    assert grandchildren
    assert all(row.status == "pending" for row in grandchildren)
    assert any(row.query_json.get("keyword") for row in grandchildren)


async def test_parent_walk_resume_is_kept_when_the_walk_is_armed_again(db, monkeypatch):
    parent = await _year_query(
        db,
        year=2017,
        status="split",
        rows_seen=500,
        rows_known=418,
        site_total_results=500,
        gap_size=82,
        pages_enumerated=6,
        cursor_json={
            "page": 1,
            "row_index": 0,
            "harvest_parent_walk_done": True,
            "harvest_parent_walk_resume": {"page": 6, "rows_seen": 500},
        },
        query_key="search:reporter=PLD|year=2017",
        query_json={"reporter": "PLD", "year": 2017},
    )
    harvest._arm_parent_walk(parent)
    assert parent.cursor_json.get("page") == 6
    assert parent.cursor_json.get("harvest_parent_walk") is True
    assert "harvest_parent_walk_done" not in parent.cursor_json
    assert parent.cursor_json.get("harvest_parent_walk_resume", {}).get("page") == 6
    assert int(parent.pages_enumerated or 0) == 6
