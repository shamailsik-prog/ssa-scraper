"""
PakistanLawSite search-driven gap harvester: systematic search-bar queries, full result pagination,
gap accounting, and resumable progress in pls_search_harvest_query.
"""

from __future__ import annotations

import json
import re
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from celery import shared_task
from celery.utils.log import get_task_logger
from sqlalchemy import Integer, and_, case, cast, exists, false, func, or_, select, true
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from scraper.auth.session_manager import (
    LOCK_KEY,
    LoginRequired,
    SessionLock,
    SessionLockHeld,
    merge_source_config,
    release_page_result,
)
from scraper.security import ExplicitBlock
from scraper.config import settings
from scraper.database import SessionLocal, run_async
from scraper.extractors.pls_failure_page import detect_pls_case_detail_failure
from scraper.extractors.scrapegraph_local import LocalScrapeGraphEngine
from scraper.harvest_lock import harvest_run_pg_lock
from scraper.harvest_mode import get_harvest_mode, login_pacing_profile
from scraper.models import (
    BrowserSessionSlot,
    Citation,
    Judgment,
    PlsSearchHarvestQuery,
    ScraperSource,
    ScraperStaging,
)
from scraper.pls_browser_memory import PlsBrowserMemoryHardLimit, PlsBrowserMemoryState, check_rss_limits
from scraper.pls_search_harvest_core import (
    SEARCH_HARVEST_SLOTS,
    build_harvest_form_values,
    citation_lookup_split_applied,
    filter_rows_for_citation_lookup,
    CASE_KEY_PREFIX,
    CASE_NAME_URL_SUBSTRING_PATTERN,
    citation_keys_for_row,
    append_gap_sample,
    classify_persistent_annexure_stub,
    drop_unmatched_gap_row,
    remember_unmatched_gap_row,
    close_phantom_linked_gap,
    compute_gap_size,
    stamp_multi_page_linked_gap,
    detail_result_counts_as_known,
    fresh_cursor_keeping_annexure_state,
    is_annexure_stub_row,
    mapped_annexure_names,
    citation_only_sql_clause,
    refreshed_rows_known,
    UNRESOLVED_LINKED_GAP_PREFIX,
    UNRESOLVED_SITE_TOTAL_GAP_PREFIX,
    gap_report_sort_key,
    row_gap_diagnostics,
    cursor_reset_for_done,
    gap_diagnostics_slice,
    note_unlinked_row,
    reset_lap_gap_diagnostics,
    rows_unlinked_from_cursor,
    search_harvest_may_mark_done_unlinked,
    unlinked_done_safety_error,
    iter_base_plan_queries,
    iter_reporter_year_plan,
    base_query_priority,
    priority_frontier_year,
    page_reports_zero_results,
    is_paused_harvest_error,
    parse_requeue_statuses,
    parse_requeue_years,
    counts_reconcile_for_done,
    children_all_finished,
    attempts_exhausted_error,
    PARENT_WALK_CURSOR_KEY,
    PARENT_WALK_DONE_CURSOR_KEY,
    PARENT_WALK_RESUME_KEY,
    GAP0_EXEMPT_CLAIM_AT_KEY,
    PRE_FRONTIER_PRIORITY_BASE,
    is_citation_only_query,
    normalise_reporter,
    is_base_reporter_year_query,
    parent_walk_cursor_state,
    DEFAULT_REPORTER_EARLIEST_YEAR,
    make_query_key,
    normalize_query_json,
    parse_total_results_from_html,
    partition_rows_by_known,
    search_harvest_may_mark_done,
    reporters_for_plan,
    slot1_reporter_share,
    cited_citations_in_text,
    is_capped,
    iter_extended_plan_queries,
    page_continuity_gaps,
    split_oversized_query,
    keyword_child_redundant_with_parent,
    unmapped_harvest_reason,
    years_for_plan,
)
from scraper.worker_drain import drain_requested
from scraper.tasks.pakistanlawsite import (
    CaseFilePaused,
    PacingBudgetExceeded,
    PakistanLawSitePipeline,
    SOURCE_NAME,
)
from scraper.tasks.search_map import active_map, map_as_dict

# Celery's task logger owns the worker handler and does not propagate. A plain
# module logger's INFO never reached worker-scraper (zero "PLS search harvest"
# lines on the 2026-11-03 tip), so unmatched rows and phantom-gap closes were
# invisible next to the task result.
logger = get_task_logger(__name__)
logger.setLevel(logging.INFO)

# Set by pls_admin requeue / resplit. One claim, then the row is an ordinary gap-0 again.
OPERATOR_REQUEUE_CURSOR_KEY = "harvest_operator_requeue"
# Set when a gap-0 in_progress row is reclaimed after the lease. It must not keep the 6h window.
GAP0_STALE_RELEASE_KEY = "harvest_gap0_stale"


async def _source_row(db: AsyncSession) -> ScraperSource:
    row = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == SOURCE_NAME))).scalars().first()
    if row is None:
        raise RuntimeError(f"source {SOURCE_NAME} not seeded")
    return row


async def load_known_citation_keys(db: AsyncSession, keys: Set[str]) -> Set[str]:
    if not keys:
        return set()
    known: Set[str] = set()
    case_names = {k[len(CASE_KEY_PREFIX):] for k in keys if k.startswith(CASE_KEY_PREFIX)}
    if case_names:
        # a judgment page's CaseName in a promoted or staged (any status) capture: already held
        for model in (Judgment, ScraperStaging):
            name_col = func.upper(func.substring(model.source_url, CASE_NAME_URL_SUBSTRING_PATTERN))
            q = select(name_col).where(model.source_name == SOURCE_NAME, name_col.in_(list(case_names)))
            for (name,) in (await db.execute(q)).all():
                if name:
                    known.add(CASE_KEY_PREFIX + str(name))
    key_list = [k for k in keys if not k.startswith(CASE_KEY_PREFIX)]
    if not key_list:
        return known
    for canonical, in (await db.execute(select(Judgment.canonical_citation).where(Judgment.canonical_citation.in_(key_list)))).all():
        if canonical:
            known.add(str(canonical))
    for citation_string, in (
        await db.execute(select(Citation.citation_string).where(Citation.citation_string.in_(key_list)))
    ).all():
        if citation_string:
            known.add(str(citation_string))
    if bool(getattr(settings, "PLS_CITATION_GRID_SKIP_STAGED", True)):
        for extracted, in (
            await db.execute(
                select(ScraperStaging.extracted_citation).where(
                    ScraperStaging.source_name == SOURCE_NAME,
                    ScraperStaging.extracted_citation.in_(key_list),
                    ScraperStaging.status.in_(["extracted", "promoted", "duplicate", "quarantined"]),
                )
            )
        ).all():
            if extracted:
                known.add(str(extracted))
    return known


def _court_options_from_map(search_map: Dict[str, Any]) -> List[str]:
    fields = search_map.get("fields") or {}
    court = fields.get("court") or {}
    opts = [str(o).strip() for o in (court.get("options") or []) if str(o).strip()]
    return opts


def _reporter_options_from_map(search_map: Dict[str, Any]) -> List[str]:
    limits = search_map.get("limits") or {}
    offered = limits.get("reporters_offered") or []
    if offered:
        return [str(x).strip() for x in offered if str(x).strip()]
    fields = search_map.get("fields") or {}
    reporter = fields.get("reporter") or {}
    return [str(o).strip() for o in (reporter.get("options") or []) if str(o).strip()]


async def seed_search_harvest_plan(
    db: AsyncSession,
    *,
    dry_run: bool = False,
    search_map: Optional[Dict[str, Any]] = None,
    historical_only: bool = False,
) -> Dict[str, Any]:
    """Idempotently insert base (reporter × year) queries.

    ``PLS_EARLIEST_YEAR`` is the priority frontier, not a year cap. ``historical_only``
    inserts just the years before that frontier, which is the pre-1990 backfill when
    the frontier is 1990. Existing keys are left alone, including their priority.
    """
    now = datetime.now(timezone.utc)
    current_year = now.year
    frontier = priority_frontier_year(int(settings.PLS_EARLIEST_YEAR or 0))
    default_year = int(getattr(settings, "PLS_REPORTER_EARLIEST_YEAR_DEFAULT", DEFAULT_REPORTER_EARLIEST_YEAR) or DEFAULT_REPORTER_EARLIEST_YEAR)
    smap = search_map
    if smap is None:
        m = await active_map(db, SOURCE_NAME)
        smap = map_as_dict(m) if m else {}
    reporters = reporters_for_plan(
        subscribed=settings.subscribed_reporters,
        map_reporters=_reporter_options_from_map(smap),
    )
    planned = list(
        iter_reporter_year_plan(
            reporters,
            current_year,
            search_map=smap,
            overrides=settings.reporter_earliest_year_overrides,
            default_year=default_year,
        )
    )
    if historical_only:
        planned = [query for query in planned if int(query["year"]) < frontier]
    years = {int(query["year"]) for query in planned}
    existing = {
        r.query_key
        for r in (await db.execute(select(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.source_name == SOURCE_NAME))).scalars().all()
    }
    to_add: List[PlsSearchHarvestQuery] = []
    for query_json in planned:
        key = make_query_key(query_json)
        if key in existing:
            continue
        to_add.append(
            PlsSearchHarvestQuery(
                source_name=SOURCE_NAME,
                query_key=key,
                query_json=query_json,
                status="pending",
                priority=base_query_priority(int(query_json["year"]), current_year, frontier),
            )
        )
        existing.add(key)
    summary = {
        "reporters": len(reporters),
        "years": len(years),
        "frontier": frontier,
        "historical_only": historical_only,
    }
    if dry_run:
        return {"would_insert": len(to_add), **summary}
    for row in to_add:
        db.add(row)
    await db.flush()
    return {"inserted": len(to_add), **summary}


async def seed_historical_reporter_years(
    db: AsyncSession,
    *,
    dry_run: bool = True,
    search_map: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Insert reporter-year rows strictly before the priority frontier.

    Production keeps ``PLS_EARLIEST_YEAR=1990``. That value decides which years
    sort after the current band. It does not stop a pre-1990 row from being
    inserted. A second run inserts nothing.
    """
    return await seed_search_harvest_plan(
        db,
        dry_run=dry_run,
        search_map=search_map,
        historical_only=True,
    )


GAPPED_REOPEN_LIMIT = 24
REPORTER_YEAR_REOPEN_LIMIT = 4
GAPPED_REOPEN_COOLDOWN = timedelta(hours=6)
# A smaller positive gap that has already run is interleaved ahead of a larger gap
# that ran more recently, once it has waited this many cooldowns (8 * 6h = 48h).
# Never-run positive gaps stay in the same lane and still sort by size, so a
# never-run SCMR|2025 is not hidden behind an old size-1 row.
GAP_PRIORITY_BURST = 8


def _terminal_gap_clause(model=PlsSearchHarvestQuery):
    """Rows already marked with an unresolved linked or site-total gap (must wait out cooldown)."""
    return or_(
        model.last_error.ilike(f"{UNRESOLVED_LINKED_GAP_PREFIX}%"),
        model.last_error.ilike(f"{UNRESOLVED_SITE_TOTAL_GAP_PREFIX}%"),
    )


async def reopen_gapped_search_harvest_queries(
    db: AsyncSession,
    *,
    reporter_shard: Optional[int] = None,
    limit: int = GAPPED_REOPEN_LIMIT,
    now: Optional[datetime] = None,
) -> int:
    """Return done queries that still record a gap to pending.

    A linked gap that has not been marked unresolved is reopened immediately, including inside the
    cooldown, so a reporter-year that just finished with rows_known short of rows_seen is searched
    again on the next tick. A query that already reported an unresolved linked gap, or an unresolved
    site-total gap, waits out the cooldown instead of occupying every tick.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - GAPPED_REOPEN_COOLDOWN
    cooled = or_(PlsSearchHarvestQuery.last_run_at.is_(None), PlsSearchHarvestQuery.last_run_at < cutoff)
    terminal_gap = _terminal_gap_clause()
    fresh_gap = or_(PlsSearchHarvestQuery.last_error.is_(None), ~terminal_gap)
    stmt = select(PlsSearchHarvestQuery).where(
        PlsSearchHarvestQuery.source_name == SOURCE_NAME,
        PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
        PlsSearchHarvestQuery.gap_size > 0,
        or_(cooled, fresh_gap),
    )
    if reporter_shard in (0, 1):
        stmt = stmt.where(_share_filter(int(reporter_shard) + 1))
    rows = (
        await db.execute(stmt.order_by(PlsSearchHarvestQuery.gap_size.desc(), PlsSearchHarvestQuery.last_run_at.asc().nullsfirst()).limit(limit))
    ).scalars().all()
    for row in rows:
        row.status = "pending"
        row.last_error = "reopened: citation grid saturated while this query still has a gap"
    if rows:
        await db.flush()
    return len(rows)


def _base_reporter_year(query_json: Any) -> bool:
    body = dict(query_json or {})
    if not body.get("reporter") or body.get("year") in (None, ""):
        return False
    return set(body) <= {"reporter", "year"}


async def reopen_finished_reporter_year_queries(
    db: AsyncSession,
    *,
    reporter_shard: Optional[int] = None,
    limit: Optional[int] = None,
    now: Optional[datetime] = None,
) -> int:
    """Re-queue finished reporter×year searches from page 1, newest year first.

    A citation-grid lap that staged nothing does not mean those reporter-years have no new judgments
    on the search form. The cooldown stops a query that finishes immediately from being reopened on
    the next dispatch. Newer years are the productive frontier; empty citation lookups are not.
    """
    if limit is None:
        limit = REPORTER_YEAR_REOPEN_LIMIT
    now = now or datetime.now(timezone.utc)
    cutoff = now - GAPPED_REOPEN_COOLDOWN
    year_text = PlsSearchHarvestQuery.query_json["year"].astext
    stmt = select(PlsSearchHarvestQuery).where(
        PlsSearchHarvestQuery.source_name == SOURCE_NAME,
        PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
        or_(PlsSearchHarvestQuery.last_run_at.is_(None), PlsSearchHarvestQuery.last_run_at < cutoff),
    )
    if reporter_shard in (0, 1):
        stmt = stmt.where(_share_filter(int(reporter_shard) + 1))
    rows = (
        await db.execute(
            stmt.order_by(year_text.desc().nullslast(), PlsSearchHarvestQuery.last_run_at.asc().nullsfirst()).limit(200)
        )
    ).scalars().all()
    reopened = 0
    for row in rows:
        if not _base_reporter_year(row.query_json):
            continue
        row.status = "pending"
        row.pages_enumerated = 0
        row.rows_seen = 0
        row.rows_known = 0
        row.rows_new = 0
        row.gap_size = 0
        row.cursor_json = fresh_cursor_keeping_annexure_state(row.cursor_json)
        row.last_error = "reopened: citation grid saturated; reporter-year search walked again"
        reopened += 1
        if reopened >= limit:
            break
    if reopened:
        await db.flush()
    return reopened


def _citation_only_clause():
    """Ledger rows whose only constraint is a citation string (snowball lookups)."""
    return citation_only_sql_clause()


async def _structured_pending_count(
    db: AsyncSession,
    reporter_shard: Optional[int],
    *,
    current_band_only: bool = False,
) -> int:
    """Pending rows a tick should actually run. Citation-only lookups do not count: a backlog of
    them (1967 PTD, 1979 SCMR, …) used to look like work and blocked reporter-year reopens.

    ``current_band_only`` ignores pre-frontier years so a 1947 backfill does not block reopening
    the 1990-current reporter-years. The dispatcher still sees those rows in the full count and
    keeps the search-harvest slot on them instead of moving on to case-serial walk.
    """
    stmt = (
        select(func.count())
        .select_from(PlsSearchHarvestQuery)
        .where(
            PlsSearchHarvestQuery.source_name == SOURCE_NAME,
            PlsSearchHarvestQuery.status.in_(("pending", "in_progress")),
            ~_citation_only_clause(),
        )
    )
    if current_band_only:
        stmt = stmt.where(~_pre_frontier_year_clause())
    if reporter_shard in (0, 1):
        stmt = stmt.where(_share_filter(int(reporter_shard) + 1))
    return int((await db.execute(stmt)).scalar() or 0)


CITATION_SPLIT_CURSOR_KEY = "citation_form_split"
CITATION_SPLIT_VERSION = "v1"
FALSE_ZERO_REPORTER_CURSOR_KEY = "reporter_false_zero_retry"
# Slot 1 recorded site_total=0 for reporter-year searches from 21:18 PKT 30 Dec to 01:36 PKT 31 Dec 2026,
# starting right after an HTTP 429 block at 21:16 PKT. The same searches return hundreds of rows
# (CLC 1980: 494, PLD 1986: 412, SCMR 2012: 274 on 31 Dec 2026).
FALSE_ZERO_REPORTER_WINDOW = (
    datetime(2026, 12, 30, 16, 16, tzinfo=timezone.utc),
    datetime(2026, 12, 30, 20, 37, tzinfo=timezone.utc),
)


async def reopen_citation_lookups_searched_unsplit(
    db: AsyncSession,
    *,
    limit: int = 500,
) -> int:
    """Re-queue citation-only lookups that finished with 0 results before the form split fix.

    Those lookups put the whole citation in the Code/Page box and left Year at the current
    year, so a zero there says nothing about whether PLS holds the citation. Each row is
    re-queued once: the cursor is stamped with the split version, and a lookup that ran
    with the split stamps the same key itself.
    """
    stamped = PlsSearchHarvestQuery.cursor_json[CITATION_SPLIT_CURSOR_KEY].astext
    rows = (
        await db.execute(
            select(PlsSearchHarvestQuery)
            .where(
                PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
                citation_only_sql_clause(),
                or_(PlsSearchHarvestQuery.site_total_results == 0, PlsSearchHarvestQuery.site_total_results.is_(None)),
                func.coalesce(PlsSearchHarvestQuery.rows_seen, 0) == 0,
                or_(stamped.is_(None), stamped != CITATION_SPLIT_VERSION),
            )
            .order_by(PlsSearchHarvestQuery.last_run_at.desc().nullslast())
            .limit(limit)
        )
    ).scalars().all()
    for row in rows:
        cursor = dict(row.cursor_json or {})
        for key in ("harvest_retry_after", "harvest_empty_passes", "harvest_attempts", "harvest_reclaim_open"):
            cursor.pop(key, None)
        cursor[CITATION_SPLIT_CURSOR_KEY] = CITATION_SPLIT_VERSION
        cursor["page"] = 1
        cursor["row_index"] = 0
        row.cursor_json = cursor
        row.status = "pending"
        row.site_total_results = None
        row.pages_enumerated = 0
        row.last_error = "reopened: citation lookup searched without year/reporter; retry with split form"
    if rows:
        await db.flush()
    return len(rows)


async def reopen_reporter_years_falsely_zero(
    db: AsyncSession,
    *,
    limit: int = 500,
) -> int:
    """Re-queue reporter-year searches that slot 1 recorded as empty during the false-zero window."""
    stamped = PlsSearchHarvestQuery.cursor_json[FALSE_ZERO_REPORTER_CURSOR_KEY].astext
    start, end = FALSE_ZERO_REPORTER_WINDOW
    rows = (
        await db.execute(
            select(PlsSearchHarvestQuery)
            .where(
                PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
                ~citation_only_sql_clause(),
                PlsSearchHarvestQuery.site_total_results == 0,
                func.coalesce(PlsSearchHarvestQuery.rows_seen, 0) == 0,
                PlsSearchHarvestQuery.slot == 1,
                PlsSearchHarvestQuery.last_run_at >= start,
                PlsSearchHarvestQuery.last_run_at <= end,
                or_(stamped.is_(None), stamped != "v1"),
            )
            .limit(limit)
        )
    ).scalars().all()
    for row in rows:
        cursor = dict(row.cursor_json or {})
        for key in ("harvest_retry_after", "harvest_empty_passes", "harvest_attempts", "harvest_reclaim_open"):
            cursor.pop(key, None)
        cursor[FALSE_ZERO_REPORTER_CURSOR_KEY] = "v1"
        cursor["page"] = 1
        cursor["row_index"] = 0
        row.cursor_json = cursor
        row.status = "pending"
        row.site_total_results = None
        row.pages_enumerated = 0
        row.rows_known = 0
        row.gap_size = 0
        row.last_error = "reopened: reporter-year recorded 0 results during the slot-1 false-zero window"
    if rows:
        await db.flush()
    return len(rows)


CITATION_GROUP_ZERO_STREAK = 5
CITATION_GROUP_BACKOFF = timedelta(hours=12)
CITATION_GROUP_BACKOFF_KEY = "citation_group_backoff"


def citation_lookup_group(query_json: Any) -> Optional[str]:
    """reporter|year of a citation-only lookup, e.g. 'PLC|1969'. None when it cannot be split."""
    from scraper.pls_search_harvest_core import split_citation_lookup

    body = dict(query_json or {})
    parts = split_citation_lookup(str(body.get("citation") or ""))
    if not parts:
        return None
    return f"{parts['reporter']}|{parts['year']}"


async def defer_citation_groups_after_zero_streak(
    db: AsyncSession,
    *,
    now: Optional[datetime] = None,
    streak: int = CITATION_GROUP_ZERO_STREAK,
) -> Dict[str, int]:
    """Back off pending citation-only lookups whose reporter/year just returned N zeros in a row.

    Only lookups that ran with the split form count: a zero from the old unsplit form says
    nothing about the site. While a group is backed off its pending lookups are not claimed,
    so the fallback pass reaches other groups and the reopened reporter-year searches instead.
    """
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=3)
    rows = (
        await db.execute(
            select(PlsSearchHarvestQuery).where(
                PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                citation_only_sql_clause(),
                PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
                PlsSearchHarvestQuery.last_run_at >= since,
                PlsSearchHarvestQuery.cursor_json[CITATION_SPLIT_CURSOR_KEY].astext == CITATION_SPLIT_VERSION,
            )
        )
    ).scalars().all()
    by_group: Dict[str, List[PlsSearchHarvestQuery]] = {}
    for row in rows:
        group = citation_lookup_group(row.query_json)
        if group:
            by_group.setdefault(group, []).append(row)
    backed_off: Dict[str, int] = {}
    for group, items in by_group.items():
        items.sort(key=lambda r: r.last_run_at or since, reverse=True)
        recent = items[:streak]
        if len(recent) < streak:
            continue
        if any(int(r.site_total_results or 0) > 0 or int(r.rows_seen or 0) > 0 for r in recent):
            continue
        backed_off[group] = streak
    pending = (
        await db.execute(
            select(PlsSearchHarvestQuery).where(
                PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                citation_only_sql_clause(),
                PlsSearchHarvestQuery.status == "pending",
            )
        )
    ).scalars().all()
    deferred: Dict[str, int] = {}
    now_iso = now.isoformat()
    until = (now + CITATION_GROUP_BACKOFF).isoformat()
    changed = False
    for row in pending:
        group = citation_lookup_group(row.query_json)
        cursor = dict(row.cursor_json or {})
        if group not in backed_off:
            # The streak ended: a lookup of this reporter/year returned results. Release the
            # deferral this function wrote so the group's pending lookups can run again.
            if cursor.get(CITATION_GROUP_BACKOFF_KEY):
                cursor.pop(CITATION_GROUP_BACKOFF_KEY, None)
                cursor.pop("harvest_retry_after", None)
                row.cursor_json = cursor
                changed = True
            continue
        if cursor.get(CITATION_GROUP_BACKOFF_KEY) == group:
            # Deferred once for this streak already. Never push it forward again, so once the
            # 12 h have passed the lookup is claimable and the streak can change.
            continue
        current = str(cursor.get("harvest_retry_after") or "")
        if current and current > now_iso:
            # Another backoff is still running; leave it.
            continue
        cursor["harvest_retry_after"] = until
        cursor[CITATION_GROUP_BACKOFF_KEY] = group
        row.cursor_json = cursor
        deferred[group] = deferred.get(group, 0) + 1
        changed = True
    if changed:
        await db.flush()
    return deferred


async def ensure_search_harvest_frontier(
    db: AsyncSession,
    *,
    reporter_shard: Optional[int] = None,
) -> Dict[str, int]:
    """Make sure a saturated citation-grid shard has claimable search-harvest rows.

    Done queries that still record a gap are reopened first, even when citation-only lookups are
    pending and even inside the cooldown, unless that gap was already marked unresolved. Missing
    base reporter×year queries, including years before the priority frontier, are inserted on
    every call. The current band being busy must not leave the pre-1990 rows unseeded. Finished
    reporter×year searches are walked again from page 1 only when the current band has nothing
    claimable. ``pending`` counts structured rows, historical ones included, so a historical
    backlog does not start a case-serial walk. The reopen of finished current-band rows still
    looks at the current band only.
    """
    reopened = await reopen_gapped_search_harvest_queries(db, reporter_shard=reporter_shard)
    reopened += await reopen_citation_lookups_searched_unsplit(db)
    reopened += await reopen_reporter_years_falsely_zero(db)
    await defer_citation_groups_after_zero_streak(db)
    seeded = await seed_search_harvest_plan(db, dry_run=False)
    inserted = int(seeded.get("inserted") or 0)
    current_pending = await _structured_pending_count(db, reporter_shard, current_band_only=True)
    if current_pending <= 0:
        reopened += await reopen_finished_reporter_year_queries(db, reporter_shard=reporter_shard)
    pending = await _structured_pending_count(db, reporter_shard)
    return {"pending": int(pending), "inserted": inserted, "reopened": reopened}


async def seed_extended_plan(
    db: AsyncSession,
    *,
    dry_run: bool = False,
    keywords: Optional[List[str]] = None,
    parties: Optional[List[str]] = None,
    judge_limit: int = 300,
    statute_limit: int = 40,
    sections_per_statute: int = 25,
) -> Dict[str, Any]:
    """Phase 2 families beyond journal x year: court x year, judge x year, statute (per section for the Acts we hold),
    keyword x court, party-word x year. Values come from the court directory, judge and statute tables and the caller
    lists (never invented). Idempotent (query_key unique)."""
    from scraper.models import Court, Judge, Statute, StatuteSection

    now_year = datetime.now(timezone.utc).year
    earliest = int(settings.PLS_EARLIEST_YEAR or 0) or now_year
    years = years_for_plan(earliest, now_year)
    smap = {}
    m = await active_map(db, SOURCE_NAME)
    if m is not None:
        smap = map_as_dict(m)
    courts = _court_options_from_map(smap) or [c for (c,) in (await db.execute(select(Court.name).where(Court.is_active.is_(True)))).all()]
    judges = [n for (n,) in (await db.execute(select(Judge.name).limit(judge_limit))).all() if n]
    statutes = []
    for st_id, st_name in (await db.execute(select(Statute.id, Statute.name).limit(statute_limit))).all():
        secs = [r for (r,) in (await db.execute(select(StatuteSection.section_number).where(StatuteSection.statute_id == st_id).limit(sections_per_statute))).all()]
        statutes.append({"statute": st_name, "sections": secs})
    existing = {r for (r,) in (await db.execute(select(PlsSearchHarvestQuery.query_key).where(PlsSearchHarvestQuery.source_name == SOURCE_NAME))).all()}
    to_add = []
    for q in iter_extended_plan_queries(years=years, courts=courts, judges=judges, statutes=statutes, keywords=keywords or [], parties=parties or []):
        key = make_query_key(q)
        if key in existing:
            continue
        existing.add(key)
        to_add.append(PlsSearchHarvestQuery(source_name=SOURCE_NAME, query_key=key, query_json=q, status="pending", priority=300))
    if not dry_run:
        for row in to_add:
            db.add(row)
        await db.flush()
    return {("would_insert" if dry_run else "inserted"): len(to_add), "courts": len(courts), "judges": len(judges), "statutes": len(statutes), "years": len(years)}


async def seed_snowball(
    db: AsyncSession,
    *,
    limit: int = 2000,
    dry_run: bool = False,
    max_queries: Optional[int] = None,
) -> Dict[str, Any]:
    """Phase 5: citations that appear inside downloaded PLS judgments but are not in the corpus become citation
    lookups. A round that adds no new query means the snowball has converged."""
    from scraper.models import Judgment

    rows = (await db.execute(select(Judgment.id, Judgment.full_text).where(Judgment.source_name == SOURCE_NAME).order_by(Judgment.promoted_at.desc()).limit(limit))).all()
    cited: Set[str] = set()
    for _id, text_ in rows:
        cited.update(cited_citations_in_text(text_ or ""))
    known = set()
    cl = list(cited)
    for i in range(0, len(cl), 1000):
        known |= await load_known_citation_keys(db, set(cl[i : i + 1000]))
    fresh = sorted(cited - known)
    existing = {r for (r,) in (await db.execute(select(PlsSearchHarvestQuery.query_key).where(PlsSearchHarvestQuery.source_name == SOURCE_NAME))).all()}
    added = 0
    for cit in fresh:
        q = normalize_query_json({"citation": cit})
        key = make_query_key(q)
        if key in existing:
            continue
        existing.add(key)
        added += 1
        if not dry_run:
            db.add(PlsSearchHarvestQuery(source_name=SOURCE_NAME, query_key=key, query_json=q, status="pending", priority=200))
        if max_queries is not None and added >= max_queries:
            break
    if not dry_run:
        await db.flush()
    out = {
        "judgments_scanned": len(rows),
        "distinct_cited": len(cited),
        "not_in_corpus": len(fresh),
        "queries_added": added,
        "converged": added == 0,
    }
    if max_queries is not None and added >= max_queries and len(fresh) > added:
        out["truncated_at_max_queries"] = max_queries
    return out


async def completeness_report(db: AsyncSession, *, known_sample: int = 200) -> Dict[str, Any]:
    """Phase 6 proof: job-queue state, capped-but-unsplit jobs (never complete), page-continuity holes per reporter
    and year, the site-total comparison, and a random known-citation test against the corpus."""
    from sqlalchemy import func

    from scraper.models import Citation, Judgment

    status_counts = {st: int(n) for st, n in (await db.execute(select(PlsSearchHarvestQuery.status, func.count()).where(PlsSearchHarvestQuery.source_name == SOURCE_NAME).group_by(PlsSearchHarvestQuery.status))).all()}
    cap = int(getattr(settings, "PLS_SEARCH_RESULT_CAP", 500) or 500)
    capped_open = int(
        (
            await db.execute(
                select(func.count())
                .select_from(PlsSearchHarvestQuery)
                .where(
                    PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                    PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
                    PlsSearchHarvestQuery.site_total_results >= cap,
                )
            )
        ).scalar()
        or 0
    )
    exhausted = int((await db.execute(select(func.count()).select_from(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.source_name == SOURCE_NAME, PlsSearchHarvestQuery.status == "failed", PlsSearchHarvestQuery.last_error.ilike("%exhausted%")))).scalar() or 0)
    totals = (
        await db.execute(
            select(
                func.coalesce(func.sum(PlsSearchHarvestQuery.site_total_results), 0),
                func.coalesce(func.sum(PlsSearchHarvestQuery.rows_known), 0),
            ).where(
                PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
            )
        )
    ).one()
    page_rows = (await db.execute(select(Citation.reporter, Citation.year, Citation.page).join(Judgment, Judgment.id == Citation.judgment_id).where(Judgment.source_name == SOURCE_NAME, Citation.is_primary.is_(True), Citation.page.isnot(None)))).all()
    by_ry: Dict[Any, List[int]] = {}
    for rep, yr, pg in page_rows:
        by_ry.setdefault((rep, yr), []).append(pg)
    holes = {f"{rep} {yr}": page_continuity_gaps(pgs) for (rep, yr), pgs in by_ry.items()}
    holes = {k: v for k, v in holes.items() if v}
    sample = (await db.execute(select(Judgment.canonical_citation).where(Judgment.source_name == SOURCE_NAME).order_by(func.random()).limit(known_sample))).scalars().all()
    known = await load_known_citation_keys(db, set(sample)) if sample else set()
    return {
        "queue": status_counts,
        "done_but_capped": capped_open,
        "capped_exhausted_not_complete": exhausted,
        "site_total_done_queries": int(totals[0]),
        "rows_known_done_queries": int(totals[1]),
        "page_continuity_holes": {"reporter_years_with_holes": len(holes), "examples": dict(list(holes.items())[:20])},
        "known_citation_test": {"sampled": len(sample), "found": len(known & set(sample))},
        "complete": bool(status_counts.get("pending", 0) + status_counts.get("in_progress", 0) + status_counts.get("failed", 0) + capped_open == 0 and not holes),
    }


async def reopen_premature_done_queries(
    db: AsyncSession,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Re-queue search harvest jobs marked done after only page 1 with no parsed site total."""
    reopen_reason = "reopened: marked done without known site total and at most one page enumerated"
    stmt = select(PlsSearchHarvestQuery).where(
        PlsSearchHarvestQuery.source_name == SOURCE_NAME,
        PlsSearchHarvestQuery.status.in_(("done", "done_unlinked")),
        PlsSearchHarvestQuery.site_total_results.is_(None),
        func.coalesce(PlsSearchHarvestQuery.pages_enumerated, 0) <= 1,
    )
    rows = (await db.execute(stmt)).scalars().all()
    if dry_run:
        return {
            "would_reopen": len(rows),
            "query_keys": [row.query_key for row in rows[:100]],
        }
    for row in rows:
        row.status = "in_progress"
        row.pages_enumerated = 0
        row.rows_seen = 0
        row.rows_known = 0
        row.rows_new = 0
        row.gap_size = 0
        row.cursor_json = fresh_cursor_keeping_annexure_state(row.cursor_json)
        row.last_error = reopen_reason
    await db.flush()
    return {"reopened": len(rows)}


async def gap_report_rows(db: AsyncSession, *, limit: int = 500) -> List[Dict[str, Any]]:
    rows = (
        await db.execute(
            select(PlsSearchHarvestQuery)
            .where(PlsSearchHarvestQuery.source_name == SOURCE_NAME)
            .order_by(PlsSearchHarvestQuery.gap_size.desc(), PlsSearchHarvestQuery.site_total_results.desc().nullslast())
            .limit(limit)
        )
    ).scalars().all()
    out: List[Dict[str, Any]] = []
    for row in rows:
        unlinked = rows_unlinked_from_cursor(row.cursor_json or {})
        gap = compute_gap_size(
            row.site_total_results,
            row.rows_known,
            row.rows_seen,
            rows_unlinked=unlinked,
        )
        out.append(
            {
                "query_key": row.query_key,
                "status": row.status,
                "query": row.query_json,
                "site_total_results": row.site_total_results,
                "pages_enumerated": row.pages_enumerated,
                "rows_seen": row.rows_seen,
                "rows_known": row.rows_known,
                "rows_new": row.rows_new,
                "rows_unlinked": unlinked,
                "gap_size": gap,
                "last_error": row.last_error,
                "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
            }
        )
    out.sort(key=gap_report_sort_key)
    return out


def _remaining_gap_sql(model=None):
    """Remaining gap used for claim order and positive-gap eligibility.

    greatest(stored gap_size, site_total - rows_known, rows_seen - rows_known).
    Same shape as compute_gap_size, without the JSON unlinked credit. A pending
    year whose gap_size column was left at 0 still sorts as site_total - rows_known
    (SCMR|2025 remaining 263 before a size-0 citation).
    """
    model = model or PlsSearchHarvestQuery
    known = func.coalesce(model.rows_known, 0)
    seen = func.coalesce(model.rows_seen, 0)
    stored = func.coalesce(model.gap_size, 0)
    from_total = case(
        (and_(model.site_total_results.is_not(None), model.site_total_results > known), model.site_total_results - known),
        else_=0,
    )
    from_seen = case((seen > known, seen - known), else_=0)
    return func.greatest(stored, from_total, from_seen)


def _gap_priority_columns(model=None):
    """Exact claim order. See the docstring on _gap_priority_order."""
    model = model or PlsSearchHarvestQuery
    gap = _remaining_gap_sql(model)
    cutoff = datetime.now(timezone.utc) - GAPPED_REOPEN_COOLDOWN * GAP_PRIORITY_BURST
    long_wait = and_(gap > 0, model.last_run_at.is_not(None), model.last_run_at < cutoff)
    never_run = and_(gap > 0, model.last_run_at.is_(None))
    lane = case((or_(long_wait, never_run), 0), else_=1)
    return lane, gap


def _gap_priority_order(stmt, model=None):
    """Claim rule, largest remaining gap first, without starving smaller due work.

    1. Lane 0, then lane 1. Lane 0 is a positive remaining gap that has never run,
       or one that has already waited GAP_PRIORITY_BURST cooldowns (48h). Lane 1
       is everything else, including size-0 citations and a large gap that ran
       more recently than 48h.
    2. Remaining gap descending. A due size-263 year therefore precedes a due
       size-0 citation whenever both are in lane 1, and a never-run size-263
       stays ahead of an old size-1 row because both are lane 0 and size breaks
       the tie. The bounded interleave is the lane: after 48h a smaller positive
       gap moves ahead of a *recently run* larger gap, so the large one cannot
       hold the slot forever.
    3. Citation-only rows after structured rows of the same size (stable, the
       pre-existing tie break).
    4. priority ascending, then last_run_at ascending NULLS FIRST, then
       created_at, then id. Equal sizes keep the old priority order, and the
       oldest due row / lowest id is the stable secondary key so equal gaps
       are not skipped forever.
    """
    model = model or PlsSearchHarvestQuery
    lane, gap = _gap_priority_columns(model)
    # Pre-frontier years (before PLS_EARLIEST_YEAR, or 1990 when that is unset) sort
    # after every current-band row, including a gap-0 year, so the 1990-current
    # gaps finish before the historical backfill. Within each band the order is
    # unchanged.
    historical = case((_pre_frontier_year_clause(model), 1), else_=0)
    return stmt.order_by(
        historical.asc(),
        lane.asc(),
        gap.desc(),
        _citation_only_clause().asc() if model is PlsSearchHarvestQuery else citation_only_sql_clause(model).asc(),
        model.priority.asc(),
        model.last_run_at.asc().nulls_first(),
        model.created_at.asc(),
        model.id.asc(),
    )


def _pick_order(stmt):
    return _gap_priority_order(stmt)


def _reporter_sql(model=None):
    body = (model or PlsSearchHarvestQuery).query_json
    return func.upper(func.regexp_replace(func.coalesce(body["reporter"].astext, ""), r"[\s.]", "", "g"))


def _pre_frontier_year_clause(model=None):
    """A reporter-year (or a split of one) whose year is before the current harvest floor.

    Citation lookups have no reporter year and stay in the current band. The floor is
    PLS_EARLIEST_YEAR when that is set, otherwise 1990.
    """
    model = model or PlsSearchHarvestQuery
    frontier = priority_frontier_year(int(settings.PLS_EARLIEST_YEAR or 0))
    year = model.query_json["year"].astext
    reporter = model.query_json["reporter"].astext
    year_int = case((year.op("~")(r"^[0-9]+$"), cast(year, Integer)), else_=None)
    return and_(
        reporter.is_not(None),
        reporter != "",
        year_int.is_not(None),
        year_int < frontier,
    )


def _share_filter(slot: int, model=None):
    share = sorted(slot1_reporter_share(settings.PLS_SEARCH_HARVEST_SLOT1_REPORTERS))
    reporter = _reporter_sql(model)
    if slot == 1:
        return reporter.in_(share) if share else false()
    return reporter.notin_(share) if share else true()


def _has_harvest_children(parent):
    """True when this ledger row already has keyword (or other) shards."""
    child = aliased(PlsSearchHarvestQuery)
    return exists(
        select(child.id).where(
            child.source_name == SOURCE_NAME,
            child.parent_id == parent.id,
        )
    )


def _gap_focus_cutoff() -> datetime:
    return datetime.now(timezone.utc) - GAPPED_REOPEN_COOLDOWN


def _scoped(stmt, model, *, slot: Optional[int], take_over: bool):
    if slot in SEARCH_HARVEST_SLOTS and not take_over:
        return stmt.where(_share_filter(slot, model))
    return stmt


def _due_positive_gap_exists(cutoff: datetime, *, slot: Optional[int], take_over: bool):
    """A gap>0 row this tick should still work: an open one, or a cooled done/split shard."""
    other = aliased(PlsSearchHarvestQuery)
    cooled = or_(other.last_run_at.is_(None), other.last_run_at < cutoff)
    stmt = select(other.id).where(
        other.source_name == SOURCE_NAME,
        _remaining_gap_sql(other) > 0,
        ~citation_only_sql_clause(other),
        ~_pre_frontier_year_clause(other),
        _retry_ready_clause(model=other),
        or_(
            other.status.in_(("pending", "in_progress")),
            and_(
                other.status.in_(("done", "split")),
                cooled,
                ~_has_harvest_children(other),
            ),
        ),
    )
    return exists(_scoped(stmt, other, slot=slot, take_over=take_over))


def _cursor_flag_true(model, key: str):
    """JSON true, as stored for cursor flags.

    A missing key is false, not NULL. ``astext IN (...)`` is NULL when the key
    is absent, and OR-ing that into the exemption would drop ordinary gap-0 rows.
    """
    raw = model.cursor_json[key].astext
    return and_(raw.is_not(None), raw.in_(("true", "True", "1")))


def _cursor_flag_absent(model, key: str):
    """True when the flag is missing or not JSON true.

    ``NOT (astext = 'true')`` is NULL when the key is absent, and a WHERE drops
    those rows. An absent flag must stay in the ordinary gap-0 window.
    """
    raw = model.cursor_json[key].astext
    return or_(raw.is_(None), raw == "", ~raw.in_(("true", "True", "1")))


def _gap0_throttle_exempt_clause(model=None):
    """Seed-historical rows and a pls_admin requeue are outside the gap-0 window.

    A year before the priority frontier, a historical priority, or the operator
    flag. Ordinary current-band gap-0 rows are not exempt.
    """
    model = model or PlsSearchHarvestQuery
    return or_(
        _pre_frontier_year_clause(model),
        model.priority >= PRE_FRONTIER_PRIORITY_BASE,
        _cursor_flag_true(model, OPERATOR_REQUEUE_CURSOR_KEY),
    )


def _recent_open_gap0_exists(cutoff: datetime, *, slot: Optional[int], take_over: bool):
    """An ordinary open gap-0 row already took a tick inside the cooldown window.

    Pending rows count for the full 6h. An in_progress row counts only while its
    lease is still fresh, so a stale in_progress row cannot hold the window until
    the 6h mark. Seed-historical rows, operator requeues, and a gap-0 row released
    by lease reclaim are not the token.
    """
    recent = aliased(PlsSearchHarvestQuery)
    lease_cutoff = datetime.now(timezone.utc) - search_harvest_lease()
    holds_window = or_(
        and_(recent.status == "pending", recent.last_run_at >= cutoff),
        and_(recent.status == "in_progress", recent.last_run_at >= lease_cutoff),
    )
    stmt = select(recent.id).where(
        recent.source_name == SOURCE_NAME,
        holds_window,
        _remaining_gap_sql(recent) <= 0,
        recent.last_run_at.is_not(None),
        ~citation_only_sql_clause(recent),
        ~_gap0_throttle_exempt_clause(recent),
        _cursor_flag_absent(recent, GAP0_STALE_RELEASE_KEY),
    )
    return exists(_scoped(stmt, recent, slot=slot, take_over=take_over))


def _exempt_gap0_budget_open(cutoff: datetime, *, slot: Optional[int], take_over: bool):
    """Whether another exempt gap-0 row may run inside this window.

    0 (the default) is no window cap: each slot still claims one row per tick.
    A positive budget counts harvest_gap0_exempt_at stamps inside the window,
    including after the row is done and after its operator flag is consumed.
    """
    budget = int(getattr(settings, "PLS_SEARCH_HARVEST_GAP0_EXEMPT_BUDGET", 0) or 0)
    if budget <= 0:
        return true()
    recent = aliased(PlsSearchHarvestQuery)
    stamp = recent.cursor_json[GAP0_EXEMPT_CLAIM_AT_KEY].astext
    stmt = select(func.count(recent.id)).where(
        recent.source_name == SOURCE_NAME,
        stamp.is_not(None),
        stamp != "",
        stamp >= cutoff.isoformat(),
    )
    counted = _scoped(stmt, recent, slot=slot, take_over=take_over).scalar_subquery()
    return counted < budget


def search_harvest_lease() -> timedelta:
    """How long an in_progress row may sit before a tick that does not hold it may reclaim it."""
    tick = int(settings.PLS_SEARCH_HARVEST_TICK_SECONDS or 0)
    if tick <= 0:
        tick = 1200
    factor = int(getattr(settings, "PLS_SEARCH_HARVEST_LEASE_FACTOR", 2) or 2)
    return timedelta(seconds=max(1, tick) * max(1, factor))


def search_harvest_max_attempts() -> int:
    return max(1, int(getattr(settings, "PLS_SEARCH_HARVEST_MAX_ATTEMPTS", 5) or 5))


def _lease_backoff(attempts: int, lease: timedelta) -> timedelta:
    """First reclaim is immediate. Later failures wait lease, 2*lease, 4*lease, … capped at 24 hours."""
    if attempts <= 1:
        return timedelta(0)
    shift = min(max(int(attempts) - 2, 0), 10)
    return min(lease * (2 ** shift), timedelta(hours=24))


def _zero_yield_backoff(empty_passes: int) -> timedelta:
    """Every completed rows_new=0 / staged=0 pass waits. First wait is one lease, then doubles, cap 24h."""
    lease = search_harvest_lease()
    shift = min(max(int(empty_passes) - 1, 0), 10)
    return min(lease * (2 ** shift), timedelta(hours=24))


SEARCH_THROTTLE_BACKOFF = timedelta(minutes=30)
EMPTY_BODY_STREAK_KEY = "empty_body_streak"
EMPTY_BODY_PAUSE_STREAK = 3
EMPTY_BODY_PAUSE = timedelta(minutes=30)
# Higher than the global streak so three consecutive empties still pause both slots
# before one persistently empty case is retired for review.
EMPTY_CASE_MAX_ATTEMPTS = 5
EMPTY_AFTER_RETRIES = "empty_after_retries"

# The streak and the pause are kept on the source row, shared by both login slots: the GetCaseFile
# throttle is on the site side, and one-case citation lookups never reach three empties on their own.
EMPTY_BODY_STREAK_CONFIG_KEY = "pls_empty_body_streak"
CASE_FILE_PAUSE_UNTIL_KEY = "pls_case_file_pause_until"
CASE_FILE_PAUSE_REASON_KEY = "pls_case_file_pause_reason"


def case_file_pause_active(cfg, *, now=None):
    """The pause-until time while a GetCaseFile empty-body pause is running, else None."""
    from scraper.pls_grid_health import parse_iso

    until = str((cfg or {}).get(CASE_FILE_PAUSE_UNTIL_KEY) or "")
    if not until:
        return None
    now = now or datetime.now(timezone.utc)
    end = parse_iso(until)
    if end is None:
        return until
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return until if end > now else None


def case_file_retry_after_seconds(value, *, now=None):
    """Seconds requested by a Retry-After header: delta-seconds or an HTTP date."""
    if value is None:
        return None
    now = now or datetime.now(timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        import math
        seconds = float(raw)
        if math.isfinite(seconds):
            return max(0.0, seconds)
        return None
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        at = parsedate_to_datetime(raw)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return max(0.0, (at - now).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


async def _source_config_fresh(db):
    source = await _source_row(db)
    cfg = (
        await db.execute(select(ScraperSource.config_json).where(ScraperSource.id == source.id))
    ).scalar()
    return dict(cfg or {})
_THROTTLE_TEXT_RE = re.compile(
    r"(?i)(?:too many requests|rate limit exceeded|http\s*429|429\s+too many|request(?:s)? (?:was |were )?throttled)"
)


def search_page_throttle_reason(page: Any) -> Optional[str]:
    """Why a search/detail page is a rate-limit answer, or None.

    A 429 on the dashboard CitationSearch XHR leaves the browser page on HTTP 200 with an empty
    or "No more result found" shell, and submit_search reports status 200. Such an answer is a
    retryable failure, never a zero-result search (MAIN slot 1, 21:18 PKT 30 Dec - 01:36 PKT 31 Dec:
    145 reporter-year searches recorded done with site_total_results=0 after an HTTP 429).
    """
    if page is None:
        return None
    meta = getattr(page, "metadata", None) or {}
    status = meta.get("search_throttled_status")
    if status:
        return f"HTTP {status}"
    try:
        code = int(getattr(page, "status", 200) or 200)
    except (TypeError, ValueError):
        code = 200
    if code in (429, 503):
        return f"HTTP {code}"
    html = str(getattr(page, "html", "") or "")
    if html and len(html) < 200_000 and _THROTTLE_TEXT_RE.search(html):
        from scraper.pls_case_classification import is_judgment_body

        captured = meta.get("case_description_modal_text")
        if (
            "archivedpatientgrid" not in html.lower()
            and not (meta.get("case_file_reason") == "ok" and is_judgment_body(captured))
        ):
            return "rate-limit page"
    return None


def mark_query_throttled(query_row: Any, cursor: Dict[str, Any], reason: str, *, now: Optional[datetime] = None) -> None:
    """Leave the row open (pending) with a backoff; never done and never site_total_results=0."""
    now = now or datetime.now(timezone.utc)
    cursor = dict(cursor or {})
    cursor["harvest_retry_after"] = (now + SEARCH_THROTTLE_BACKOFF).isoformat()
    cursor["search_throttled_at"] = now.isoformat()
    query_row.cursor_json = cursor
    query_row.status = "pending"
    query_row.last_error = f"paused: search throttled ({reason}); retry after backoff"[:1000]


def _note_search_yield(
    row: PlsSearchHarvestQuery,
    *,
    rows_new_at_start: int,
    rows_new_after: int,
    staged_this_tick: int,
    out_of_time: bool,
) -> None:
    """Backoff a finished search that staged nothing, and clear that backoff when a later pass yields.

    Empty passes increment harvest_empty_passes and set harvest_retry_after. They do not
    touch harvest_attempts: that counter is only for stale-lease failures, and spending it
    here would fail a real gap after PLS_SEARCH_HARVEST_MAX_ATTEMPTS empty searches.
    A done/done_unlinked pass that added rows clears the empty counter and the backoff,
    and leaves harvest_attempts in place. A tick that stops early keeps every lease key.
    """
    if out_of_time:
        return
    cursor = dict(row.cursor_json or {})
    gained = int(rows_new_after) > int(rows_new_at_start) or int(staged_this_tick) > 0
    if gained:
        if row.status in ("done", "done_unlinked"):
            cursor.pop("harvest_retry_after", None)
            cursor.pop("harvest_empty_passes", None)
            row.cursor_json = cursor
        return
    if row.status in ("failed", "skipped", "split"):
        return
    if (row.last_error or "").startswith("pagination interrupted"):
        return
    if int(staged_this_tick) != 0 or int(rows_new_after) != 0:
        return
    passes = int(cursor.get("harvest_empty_passes") or 0) + 1
    cursor["harvest_empty_passes"] = passes
    cursor["harvest_retry_after"] = (datetime.now(timezone.utc) + _zero_yield_backoff(passes)).isoformat()
    row.cursor_json = cursor


def _retry_ready_clause(now: Optional[datetime] = None, model=None):
    now = now or datetime.now(timezone.utc)
    model = model or PlsSearchHarvestQuery
    raw = model.cursor_json["harvest_retry_after"].astext
    return or_(raw.is_(None), raw == "", raw <= now.isoformat())


def _citation_bucket_eq(slot: int, model=None):
    """True when md5(query_key)'s first byte selects this login. Same rule as citation_backlog_slot."""
    model = model or PlsSearchHarvestQuery
    width = len(SEARCH_HARVEST_SLOTS)
    bucket = func.mod(func.get_byte(func.decode(func.md5(model.query_key), "hex"), 0), width)
    return bucket == SEARCH_HARVEST_SLOTS.index(int(slot))


def _fallback_share_filter(slot: int, model=None):
    """Reporter share, plus this slot's hash of citation-only rows (slot column NULL until claimed)."""
    model = model or PlsSearchHarvestQuery
    citation = citation_only_sql_clause(model)
    return or_(
        and_(~citation, _share_filter(slot, model)),
        and_(citation, _citation_bucket_eq(slot, model)),
    )


def _backlog_fallback_clause():
    """Pending citation lookups, and rows this tick just returned from a stale in_progress lease.

    Structured gap-0 rows stay on the gap-focus cooldown. The reclaim flag is set only for the
    lease return, so an old attempt count on a later reopen does not jump the cooldown.
    """
    opened = PlsSearchHarvestQuery.cursor_json["harvest_reclaim_open"].astext
    return and_(
        PlsSearchHarvestQuery.status == "pending",
        _retry_ready_clause(),
        or_(_citation_only_clause(), opened == "true"),
    )


def _gap_focus_eligibility(*, slot: Optional[int], take_over: bool):
    """Largest remaining gaps first. Ordinary open gap-0 rows wait until that pass cools.

    Done and split rows with a gap are eligible once the gapped-reopen cooldown
    has elapsed. A split parent that already has shards is not: the shard with
    the gap is the row to claim. An ordinary gap-0 row runs only when no positive
    gap is due, the row itself has cooled, and no other ordinary gap-0 row holds
    the window. A seed-historical row or a pls_admin requeue skips that window
    (and its own cooldown) so the backlog keeps moving one row per tick. A
    positive PLS_SEARCH_HARVEST_GAP0_EXEMPT_BUDGET caps how many of those may
    run inside one window.
    """
    cutoff = _gap_focus_cutoff()
    cooled = or_(
        PlsSearchHarvestQuery.last_run_at.is_(None),
        PlsSearchHarvestQuery.last_run_at < cutoff,
    )
    gap_positive = and_(
        _remaining_gap_sql() > 0,
        ~_citation_only_clause(),
        or_(
            PlsSearchHarvestQuery.status.in_(("pending", "in_progress")),
            and_(
                PlsSearchHarvestQuery.status.in_(("done", "split")),
                cooled,
                ~_has_harvest_children(PlsSearchHarvestQuery),
            ),
        ),
    )
    exempt = _gap0_throttle_exempt_clause()
    gap0 = and_(
        PlsSearchHarvestQuery.status.in_(("pending", "in_progress")),
        _remaining_gap_sql() <= 0,
        ~_citation_only_clause(),
        ~_due_positive_gap_exists(cutoff, slot=slot, take_over=take_over),
        or_(
            and_(exempt, _exempt_gap0_budget_open(cutoff, slot=slot, take_over=take_over)),
            and_(
                ~exempt,
                cooled,
                ~_recent_open_gap0_exists(cutoff, slot=slot, take_over=take_over),
            ),
        ),
    )
    return and_(_retry_ready_clause(), or_(gap_positive, gap0))


def _gap_focus_order(stmt):
    return _gap_priority_order(stmt)


def _hot_positive_gap_clause():
    """A positive-gap row the 6h cooldown is still holding (done/split, or any status).

    Split parents that already have shards stay out: the shard is the row to claim.
    Rows already marked with a terminal unresolved linked or site-total gap (e.g.
    multi-page linked gap with no row identity such as PLC|2017) must respect the
    6h cooldown instead of re-claiming on every tick and starving the citation backlog.
    """
    return and_(
        _remaining_gap_sql() > 0,
        ~_citation_only_clause(),
        ~_pre_frontier_year_clause(),
        _retry_ready_clause(),
        PlsSearchHarvestQuery.status.in_(("pending", "in_progress", "done", "split")),
        ~_has_harvest_children(PlsSearchHarvestQuery),
        or_(PlsSearchHarvestQuery.last_error.is_(None), ~_terminal_gap_clause()),
    )


def _due_citation_backlog_exists(slot: int, take_over: bool):
    """A pending citation this slot would otherwise claim on the fallback pass."""
    other = aliased(PlsSearchHarvestQuery)
    stmt = select(other.id).where(
        other.source_name == SOURCE_NAME,
        other.status == "pending",
        citation_only_sql_clause(other),
        _retry_ready_clause(model=other),
    )
    if not take_over:
        stmt = stmt.where(_citation_bucket_eq(slot, other))
    return exists(stmt)


async def pick_next_query(
    db: AsyncSession,
    *,
    query_key: Optional[str] = None,
    priority_gaps: bool = False,
    slot: Optional[int] = None,
    take_over: bool = False,
) -> Optional[PlsSearchHarvestQuery]:
    """The next ledger row to work, without taking it (see claim_next_query). `priority_gaps` is accepted from
    ticks queued before 13 October 2026 and no longer changes the order: gap-first put every row with an unknown
    site total (gap 0) last. PLS_SEARCH_HARVEST_GAP_FOCUS is the switch that ranks by gap_size and admits
    done/split rows that still have a gap."""
    if query_key:
        return (
            await db.execute(
                select(PlsSearchHarvestQuery).where(
                    PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                    PlsSearchHarvestQuery.query_key == query_key,
                )
            )
        ).scalars().first()
    if settings.PLS_SEARCH_HARVEST_GAP_FOCUS:
        stmt = select(PlsSearchHarvestQuery).where(
            PlsSearchHarvestQuery.source_name == SOURCE_NAME,
            _gap_focus_eligibility(slot=slot, take_over=take_over),
        )
        if slot in SEARCH_HARVEST_SLOTS and not take_over:
            stmt = stmt.where(_share_filter(slot))
        return (await db.execute(_gap_focus_order(stmt).limit(1))).scalars().first()
    stmt = select(PlsSearchHarvestQuery).where(
        PlsSearchHarvestQuery.source_name == SOURCE_NAME,
        PlsSearchHarvestQuery.status.in_(("pending", "in_progress")),
    )
    if slot in SEARCH_HARVEST_SLOTS and not take_over:
        stmt = stmt.where(_share_filter(slot))
    return (await db.execute(_pick_order(stmt).limit(1))).scalars().first()


def _harvest_lock_options() -> Dict[str, bool]:
    return {
        "holder_identity": bool(settings.PLS_LOCK_HOLDER_IDENTITY),
        "track_shutdown": bool(settings.PLS_LOCK_RELEASE_ON_WORKER_SHUTDOWN),
    }


async def _acquire_harvest_lock(lock: SessionLock) -> None:
    await lock.acquire(dead_holder_takeover=bool(settings.PLS_LOCK_DEAD_HOLDER_TAKEOVER))


def _query_lock(row_id, redis_client) -> SessionLock:
    return SessionLock(f"{SOURCE_NAME}:search_harvest:query:{row_id}", redis_client, max_holders=1, **_harvest_lock_options())


def _claim_statement(slot: int, *, take_over: bool, fallback: bool):
    """Pick order: gap-focus (or pending|in_progress) on the reporter share, then the citation / lease fallback.

    The fallback runs only when the first select is empty. GAP_FOCUS still prefers gap>0. Citation-only
    rows are not in that first select; each belongs to one slot via citation_backlog_slot. A row returned
    from a stale in_progress lease is pending with harvest_reclaim_open set, so it can be picked inside
    the gap-0 cooldown instead of sitting until that window ends.
    """
    if fallback:
        # Citations, lease-reclaim rows, and — only while a citation is actually due —
        # a positive gap the 6h cooldown is still holding. The cooldown still idles
        # that gap when it is the only row (pick/claim return nothing). It does not
        # let a size-0 citation cut ahead of SCMR|2025.
        hot = false()
        if settings.PLS_SEARCH_HARVEST_GAP_FOCUS:
            hot = and_(_hot_positive_gap_clause(), _due_citation_backlog_exists(slot, take_over))
        stmt = select(PlsSearchHarvestQuery).where(
            PlsSearchHarvestQuery.source_name == SOURCE_NAME,
            or_(_backlog_fallback_clause(), hot),
        )
        order = _gap_priority_order
        share = _fallback_share_filter(slot)
    elif settings.PLS_SEARCH_HARVEST_GAP_FOCUS:
        stmt = select(PlsSearchHarvestQuery).where(
            PlsSearchHarvestQuery.source_name == SOURCE_NAME,
            _gap_focus_eligibility(slot=slot, take_over=take_over),
        )
        order = _gap_focus_order
        share = _share_filter(slot)
    else:
        stmt = select(PlsSearchHarvestQuery).where(
            PlsSearchHarvestQuery.source_name == SOURCE_NAME,
            PlsSearchHarvestQuery.status.in_(("pending", "in_progress")),
            ~_citation_only_clause(),
            _retry_ready_clause(),
        )
        order = _pick_order
        share = _share_filter(slot)
    if not take_over:
        stmt = stmt.where(share)
    return order(stmt)


async def _query_lock_held(row_id, redis_client) -> bool:
    """True when this row's per-query lock exists, so a live tick still holds it.

    No redis client (unit tests that do not pass one) means the lease time is the only guard.
    A redis error fails closed: leave the row in_progress rather than take it from a live tick.
    """
    if redis_client is None:
        return False
    key = LOCK_KEY.format(source=f"{SOURCE_NAME}:search_harvest:query:{row_id}")
    try:
        return bool(await redis_client.exists(key))
    except Exception:
        logger.warning("search harvest lease: could not read query lock for %s", row_id)
        return True


def _ledger_gap(row: PlsSearchHarvestQuery) -> int:
    return max(
        int(row.gap_size or 0),
        compute_gap_size(
            row.site_total_results,
            int(row.rows_known or 0),
            int(row.rows_seen or 0),
        ),
    )


def _release_stale_gap0_window(row: PlsSearchHarvestQuery, cursor: Dict[str, Any]) -> None:
    """A gap-0 row past the lease must not stay the 6h token after it returns to pending.

    The row itself stays on the cooldown (last_run_at is kept, and a clean reclaim
    does not set harvest_reclaim_open). Positive-gap reclaims are unchanged.
    """
    if is_citation_only_query(row.query_json):
        return
    if _ledger_gap(row) > 0:
        return
    cursor[GAP0_STALE_RELEASE_KEY] = True


def _note_lease_reclaim(row: PlsSearchHarvestQuery, *, now: datetime, lease: timedelta) -> None:
    cursor = dict(row.cursor_json or {})
    error = (row.last_error or "").strip()
    if not error:
        # A tick that ran out of time has no error. Return it to pending and leave it on the
        # gap-focus cooldown so a long gap-0 query is not picked on every lease.
        row.status = "pending"
        cursor.pop("harvest_retry_after", None)
        cursor.pop("harvest_reclaim_open", None)
        _release_stale_gap0_window(row, cursor)
        row.cursor_json = cursor
        return
    attempts = int(cursor.get("harvest_attempts") or 0) + 1
    cursor["harvest_attempts"] = attempts
    if attempts >= search_harvest_max_attempts():
        row.status = "failed"
        note = "harvest attempts exhausted after stale in_progress lease"
        row.last_error = f"{note}; {error}"[:1000]
        cursor.pop("harvest_retry_after", None)
        cursor.pop("harvest_reclaim_open", None)
    else:
        row.status = "pending"
        delay = _lease_backoff(attempts, lease)
        if delay.total_seconds() > 0:
            cursor["harvest_retry_after"] = (now + delay).isoformat()
        else:
            cursor.pop("harvest_retry_after", None)
        cursor["harvest_reclaim_open"] = True
        _release_stale_gap0_window(row, cursor)
    row.cursor_json = cursor


def _consume_reclaim_flag(row: PlsSearchHarvestQuery) -> None:
    cursor = dict(row.cursor_json or {})
    if cursor.pop("harvest_reclaim_open", None) is None:
        return
    row.cursor_json = cursor


def _row_gap0_exempt(row: PlsSearchHarvestQuery) -> bool:
    """Python twin of _gap0_throttle_exempt_clause, for the row about to be claimed."""
    if is_citation_only_query(row.query_json) or _ledger_gap(row) > 0:
        return False
    cursor = row.cursor_json or {}
    if cursor.get(OPERATOR_REQUEUE_CURSOR_KEY):
        return True
    if _row_is_pre_frontier(row):
        return True
    return int(row.priority or 0) >= PRE_FRONTIER_PRIORITY_BASE


def _note_exempt_gap0_claim(row: PlsSearchHarvestQuery, now: datetime) -> None:
    """Remember this exempt gap-0 claim for the window budget.

    The operator flag is consumed on this claim, and a finished row leaves
    pending. The stamp stays so a positive budget still counts the claim.
    """
    if not _row_gap0_exempt(row):
        return
    cursor = dict(row.cursor_json or {})
    cursor[GAP0_EXEMPT_CLAIM_AT_KEY] = now.isoformat()
    row.cursor_json = cursor


def _consume_cursor_flag(row: PlsSearchHarvestQuery, key: str) -> None:
    cursor = dict(row.cursor_json or {})
    if key not in cursor:
        return
    cursor.pop(key, None)
    row.cursor_json = cursor


async def reclaim_stale_harvest_queries(
    db: AsyncSession,
    *,
    slot: Optional[int] = None,
    take_over: bool = False,
    redis_client=None,
    now: Optional[datetime] = None,
) -> int:
    """Return in_progress rows older than the lease, and not held by a live tick, to pending.

    Rows that still have last_error count an attempt and are eligible on the fallback pass.
    The first reclaim can be picked at once. Later ones wait out a doubling backoff. At
    PLS_SEARCH_HARVEST_MAX_ATTEMPTS the row is failed and is not claimed again. A clean
    in_progress row (no last_error) is returned to pending without counting a failure and
    without jumping the gap-0 cooldown.
    """
    now = now or datetime.now(timezone.utc)
    lease = search_harvest_lease()
    cutoff = now - lease
    stmt = select(PlsSearchHarvestQuery).where(
        PlsSearchHarvestQuery.source_name == SOURCE_NAME,
        PlsSearchHarvestQuery.status == "in_progress",
        or_(PlsSearchHarvestQuery.last_run_at.is_(None), PlsSearchHarvestQuery.last_run_at < cutoff),
    )
    if slot in SEARCH_HARVEST_SLOTS and not take_over:
        stmt = stmt.where(_fallback_share_filter(slot))
    # Lock the row for this transaction. A second slot's reclaim skips it instead of
    # loading a copy whose later flush would overwrite a claim this slot already committed.
    rows = (await db.execute(stmt.with_for_update(skip_locked=True))).scalars().all()
    changed = 0
    for row in rows:
        if await _query_lock_held(row.id, redis_client):
            continue
        _note_lease_reclaim(row, now=now, lease=lease)
        changed += 1
    if changed:
        await db.flush()
        logger.info("search harvest lease reclaim: %s row(s) slot=%s", changed, slot if not take_over else "takeover")
    return changed


async def claim_next_query(
    db: AsyncSession,
    slot: int,
    *,
    redis_client=None,
    take_over: bool = False,
    candidates: int = 25,
) -> Tuple[Optional[PlsSearchHarvestQuery], Optional[SessionLock]]:
    """Take the next ledger row of `slot`'s share (both shares when it has taken over the other slot's) for this
    tick. The candidates are read with SELECT ... FOR UPDATE SKIP LOCKED, so two ticks picking at the same moment
    never read the same row, and the row taken is held by a per-row lock for the whole run, since the run commits
    after every judgment and a row lock alone would end at the first commit. Returns (row, row lock) or (None, None).

    Order: gap-focus (or pending|in_progress) on the reporter share, ranked by _gap_priority_order
    (largest remaining gap, with a 48h interleave for a smaller gap that has already waited). Then, only
    when that pass is empty, pending citation-only rows in this slot's hash share and rows reclaimed from
    a stale in_progress lease. While such a citation is due, a positive gap the 6h cooldown is still
    holding is claimed ahead of that citation; with no citation due, the cooldown still leaves the hot
    gap idle. Claiming a done or split row with a gap marks it in_progress and stamps last_run_at. It
    does not reset the cursor, the page and row counters, or last_error.
    """
    await reclaim_stale_harvest_queries(db, slot=slot, take_over=take_over, redis_client=redis_client)
    for fallback in (False, True):
        stmt = _claim_statement(slot, take_over=take_over, fallback=fallback)
        rows = (await db.execute(stmt.limit(candidates).with_for_update(skip_locked=True))).scalars().all()
        for row in rows:
            lock = _query_lock(row.id, redis_client)
            try:
                await _acquire_harvest_lock(lock)
            except SessionLockHeld:
                await lock.release()
                continue
            claimed_at = datetime.now(timezone.utc)
            _note_exempt_gap0_claim(row, claimed_at)
            _consume_reclaim_flag(row)
            _consume_cursor_flag(row, OPERATOR_REQUEUE_CURSOR_KEY)
            _consume_cursor_flag(row, GAP0_STALE_RELEASE_KEY)
            row.status = "in_progress"
            row.slot = slot
            # stamped at once, so a row that ends its run early (an interrupted page) goes behind its equals.
            # cursor_json, counters, and last_error stay so a done/split gap can resume without a reopen wipe.
            row.last_run_at = claimed_at
            await db.commit()
            return row, lock
    await db.commit()  # ends the transaction that held the candidates' row locks
    return None, None


def _slot_known_good_at(slot_row: BrowserSessionSlot) -> Optional[datetime]:
    seen = [t for t in (slot_row.last_used_at, slot_row.last_verified_at, slot_row.logged_in_at) if t is not None]
    return max(seen) if seen else slot_row.updated_at


async def cross_slot_idle_claim_allowed(db: AsyncSession, slot: int) -> bool:
    """True when this slot may claim the other slot's pending ledger rows while the other login is ACTIVE."""
    if not settings.PLS_SEARCH_HARVEST_CROSS_SLOT_CLAIM:
        return False
    other = 2 if slot == 1 else 1
    return await _slot_state(db, other) == "ACTIVE"


async def try_claim_harvest_query_for_slot(
    db: AsyncSession,
    chosen: int,
    *,
    redis_client=None,
) -> Tuple[Optional[PlsSearchHarvestQuery], Optional[SessionLock], bool, bool]:
    """Claim order: own share, optional cross-slot (flag + other ACTIVE), then logout takeover."""
    took_over = False
    cross_slot_claim = False
    query_row, query_lock = await claim_next_query(db, chosen, redis_client=redis_client)
    if query_row is None and await cross_slot_idle_claim_allowed(db, chosen):
        cross_slot_claim = True
        query_row, query_lock = await claim_next_query(db, chosen, redis_client=redis_client, take_over=True)
    if query_row is None and await slot_takeover_due(db, chosen):
        took_over = True
        query_row, query_lock = await claim_next_query(db, chosen, redis_client=redis_client, take_over=True)
    return query_row, query_lock, took_over, cross_slot_claim


async def slot_takeover_due(db: AsyncSession, slot: int, *, now: Optional[datetime] = None) -> bool:
    """True when the other login has been logged out (not ACTIVE) for PLS_SEARCH_HARVEST_TAKEOVER_MINUTES, counted
    from the last time it was known to work, so `slot` may also work the other slot's share."""
    other = 2 if slot == 1 else 1
    row = (
        await db.execute(
            select(BrowserSessionSlot).where(BrowserSessionSlot.source_name == SOURCE_NAME, BrowserSessionSlot.slot_number == other)
        )
    ).scalars().first()
    if row is None:
        return True  # there is no other login at all: its share is nobody's but this one's
    if row.state == "ACTIVE":
        return False
    since = _slot_known_good_at(row)
    if since is None:
        return True
    now = now or datetime.now(timezone.utc)
    return now - since >= timedelta(minutes=int(settings.PLS_SEARCH_HARVEST_TAKEOVER_MINUTES))


class SearchHarvestRunner:
    def __init__(
        self,
        db: AsyncSession,
        source: ScraperSource,
        *,
        redis_client=None,
        job_id=None,
        dry_run: bool = False,
    ):
        self.db = db
        self.source = source
        self.pipeline = PakistanLawSitePipeline(db, source, redis_client=redis_client, job_id=job_id)
        self.dry_run = dry_run
        self.memory = PlsBrowserMemoryState()
        self.harvest_mode = "updates"
        self.pacing_profile = login_pacing_profile("updates")
        # the 30-minute spot check of three promoted judgments runs between this run's pages, on its login
        self.spot_check_between_pages = True
        # Error-700 annexure attempts count only after run_search_harvest has
        # confirmed this tick's login slot is ACTIVE.
        self.slot_is_active = False

    async def _pace_sleep(self) -> None:
        if drain_requested():
            return
        lo = float(self.pacing_profile["login_delay_min"])
        hi = float(self.pacing_profile["login_delay_max"])
        await self.pipeline.sleep(random.uniform(lo, hi))

    async def _maybe_recycle_browser(self) -> None:
        should_recycle, stop_reason = check_rss_limits(self.memory)
        if stop_reason:
            raise PlsBrowserMemoryHardLimit(stop_reason)
        if should_recycle:
            try:
                await self.pipeline.runner.close()
            except Exception:
                pass
            self.pipeline.runner.browser = None
            self.memory.reset_recycle_counter()
            logger.info("PLS search harvest recycled browser after memory/window guard")

    async def _maybe_spot_check(self) -> None:
        """Between two pages: when the 30-minute spot-check turn is free, check three promoted judgments on this
        run's own login. The beat task found the login lock held by a harvest at every turn and never ran."""
        if self.dry_run or not getattr(self, "spot_check_between_pages", False):
            return
        from scraper.tasks.spot_check import check_judgments_between_pages, claim_spot_check_turn

        try:
            if not await claim_spot_check_turn(getattr(self.pipeline, "redis_client", None)):
                return
            results = await check_judgments_between_pages(self.db, self.pipeline)
            await self.db.commit()
            logger.info("PLS search harvest: spot check between pages: %s", results)
        except (LoginRequired, PacingBudgetExceeded):
            raise
        except Exception as exc:  # a spot check never ends the harvest
            logger.warning("PLS search harvest: spot check between pages failed: %s", exc)

    async def run_query(
        self,
        query_row: PlsSearchHarvestQuery,
        search_map: Dict[str, Any],
        *,
        max_pages: int = 0,
    ) -> Dict[str, Any]:
        query_json = dict(query_row.query_json or {})
        cursor = dict(query_row.cursor_json or {})
        if not cursor:
            cursor = {"page": 1, "row_index": 0}
        reason = unmapped_harvest_reason(search_map, query_json, cursor)
        if reason:
            query_row.status = "failed"
            query_row.last_error = reason[:1000]
            return {"status": "failed", "reason": reason}
        cap = int(getattr(settings, "PLS_SEARCH_RESULT_CAP", 500) or 500)
        pages_done = int(query_row.pages_enumerated or 0)
        page_limit = max_pages if max_pages > 0 else int(getattr(settings, "PLS_SEARCH_HARVEST_MAX_PAGES_PER_QUERY", 0) or 0)
        rows_seen = int(query_row.rows_seen or 0)
        rows_known = int(query_row.rows_known or 0)
        rows_new = int(query_row.rows_new or 0)
        rows_new_at_start = rows_new
        rows_unlinked = rows_unlinked_from_cursor(cursor)
        site_total = query_row.site_total_results
        start_row_index = int(cursor.get("row_index") or 0)
        page_idx = int(cursor.get("page") or 1)

        budget = int(getattr(settings, "PLS_SEARCH_HARVEST_TICK_SECONDS", 0) or 0)
        deadline = time.monotonic() + budget if budget > 0 else None
        out_of_time = False
        empty_body_stop = False
        pagination_stop = False
        staged_this_tick = 0
        try:
            # The shared pipeline still records throttles; this runner keeps and stores the response.
            self.pipeline.defer_case_file_throttles = True
        except AttributeError:
            pass
        from scraper import pls_case_file_guard as guard

        await guard.reset_expired_pause(self.db)

        # Judgments already met on an earlier page of this run: the site has served page 1's rows again as page 2,
        # and a repeated row is neither opened nor counted a second time.
        seen_keys: Set[str] = set()
        repeat_pages = 0

        resume_url = cursor.get("next_url") if pages_done > 0 else None
        # The run opens on a page an earlier run already finished: a page that showed no next link and no site
        # total is read once more to confirm it is the last. A matching fresh count is not added again, so the
        # confirming read can neither inflate rows_seen into a false cap split nor loop for ever
        # (12 October 2026: SCMR, CLC and PCrLJ 2017 re-read page 1 every tick). A one-page reread whose fresh
        # count differs replaces the stored rows_seen instead of keeping the stale higher value.
        rereading = not resume_url and pages_done > 0 and pages_done >= page_idx
        if page_idx == 1 and start_row_index == 0:
            reset_lap_gap_diagnostics(cursor)
        throttle_reason: Optional[str] = None
        try:
            if resume_url:
                page = await self.pipeline.fetch_detail(str(resume_url))
            else:
                values = build_harvest_form_values(search_map, query_json, cursor)
                page = await self.pipeline.fetch_results(search_map, values)
        except CaseFilePaused as exc:
            if exc.until:
                cursor["harvest_retry_after"] = exc.until
            query_row.cursor_json = dict(cursor)
            query_row.status = "pending"
            query_row.last_error = f"paused: {exc}; cursor kept"[:1000]
            await self.db.commit()
            return {
                "query_key": query_row.query_key,
                "status": query_row.status,
                "paused": True,
                "reason": query_row.last_error,
                "site_total_results": query_row.site_total_results,
                "rows_seen": int(query_row.rows_seen or 0),
                "staged_this_tick": 0,
            }
        except ExplicitBlock as exc:
            if "429" not in str(exc) and "503" not in str(exc):
                raise
            page = None
            throttle_reason = str(exc)[:120]
        if throttle_reason is None:
            throttle_reason = search_page_throttle_reason(page) or guard.page_throttle_reason(page)
        if throttle_reason:
            until = await guard.record_throttle(self.db, throttle_reason, guard.page_retry_after(page))
            mark_query_throttled(query_row, cursor, throttle_reason)
            throttled_cursor = dict(query_row.cursor_json or {})
            throttled_cursor["harvest_retry_after"] = until
            query_row.cursor_json = throttled_cursor
            if page is not None:
                release_page_result(page)
            await self.db.commit()
            logger.warning(
                "PLS search harvest %s: search throttled (%s); left pending with backoff, not recorded as zero",
                query_row.query_key,
                throttle_reason,
            )
            return {
                "query_key": query_row.query_key,
                "status": query_row.status,
                "paused": True,
                "throttled": True,
                "reason": query_row.last_error,
                "site_total_results": query_row.site_total_results,
                "rows_seen": int(query_row.rows_seen or 0),
                "staged_this_tick": 0,
            }
        self.memory.note_window()
        await self._maybe_recycle_browser()

        while True:
            confirming_single_page = bool(rereading and pages_done <= 1 and page_idx == 1)
            prior_gap_attempts = int(cursor.get("linked_gap_attempts") or 0)
            prior_site_total_attempts = int(cursor.get("site_total_gap_attempts") or 0)
            unlinked_keys_snapshot = list(cursor.get("unlinked_keys") or [])

            from scraper.extractors.hybrid_extractor import HybridExtractor

            extractor = HybridExtractor(self.db, self.source, local=self.pipeline.local_engine)
            outcome = await extractor.extract_result_rows(html=page.html, search_map=search_map, base_url=page.url)
            rows = outcome.data.get("result_rows") or []
            court_rows_dropped = 0
            if rows:
                matched_rows = filter_rows_for_citation_lookup(rows, query_json)
                if len(matched_rows) != len(rows):
                    logger.info(
                        "PLS search harvest %s: %s of %s result row(s) are from another PLD court and are not staged",
                        query_row.query_key,
                        len(rows) - len(matched_rows),
                        len(rows),
                    )
                court_rows_dropped = len(rows) - len(matched_rows)
                rows = matched_rows
            repeated = 0
            fresh_rows: List[Dict[str, Any]] = []
            for row in rows:
                keys = citation_keys_for_row(row)
                if keys and keys & seen_keys:
                    repeated += 1
                    continue
                seen_keys.update(keys)
                fresh_rows.append(row)
            fresh_ids = {id(row) for row in fresh_rows}
            if repeated:
                logger.info("PLS search harvest %s page %s: %s row(s) repeat an earlier page and are skipped", query_row.query_key, page_idx, repeated)
            # Every row of a non-empty page already met: the site is serving an earlier page again.
            repeat_pages = repeat_pages + 1 if rows and not fresh_rows else 0
            if site_total is None:
                site_total = outcome.data.get("total_results_if_shown") or parse_total_results_from_html(page.html)
            if court_rows_dropped and site_total is not None:
                # Rows of other PLD courts are not this lookup's results.
                site_total = max(0, int(site_total) - court_rows_dropped)
            lookup_keys: Set[str] = set()
            for row in fresh_rows:
                lookup_keys.update(citation_keys_for_row(row))
            known_set = await load_known_citation_keys(self.db, lookup_keys)
            known_on_page, new_rows = partition_rows_by_known(fresh_rows, known_set)
            index_of = {id(row): idx for idx, row in enumerate(rows)}
            unmatched_attempt = int(prior_gap_attempts) + 1
            for row in new_rows:
                diag = row_gap_diagnostics(row)
                logger.info(
                    "PLS search harvest %s page %s unmatched row: %s",
                    query_row.query_key,
                    page_idx,
                    diag,
                )
                append_gap_sample(cursor, row)
                already_mapped = is_annexure_stub_row(row)
                if already_mapped and already_mapped in mapped_annexure_names(cursor):
                    continue
                remember_unmatched_gap_row(
                    cursor,
                    row,
                    page=page_idx,
                    row_index=index_of.get(id(row), 0),
                    query_key=query_row.query_key,
                    attempt=unmatched_attempt,
                )
            stored_rows_seen = rows_seen
            stored_rows_known = rows_known
            fresh_count = len(fresh_rows)
            every_fresh_known = fresh_count > 0 and not new_rows
            # A confirming one-page reread replaces a stale rows_seen with this run's
            # fresh count when every fresh row is already known. Keeping the stored
            # value left a phantom linked gap after repeated citation keys were
            # dropped and no unmatched row was saved (SCMR|2017|b 238/236,
            # PLD|2017|i 259/247, 2026-11-03). An unmatched or fetch_error row skips
            # the shrink: refreshed_rows_known would otherwise clamp known up to the
            # new seen and finish gap 0 while the sample is still stored. An empty
            # read keeps the stored count. Both deltas roll back if the tick stops
            # mid-page.
            parent_walk = bool(cursor.get(PARENT_WALK_CURSOR_KEY))
            if parent_walk:
                # The parent was already counted when its keyword children ran.
                # Count a row only when this walk has not seen it before, so a
                # second pass cannot inflate rows_known up to the site total.
                new_only = max(0, fresh_count - int(known_on_page))
                if rereading:
                    rows_counted, known_counted = 0, 0
                else:
                    rows_counted, known_counted = new_only, 0
                    rows_seen += new_only
            elif confirming_single_page and every_fresh_known and fresh_count != stored_rows_seen:
                rows_seen = fresh_count
                rows_counted = fresh_count - stored_rows_seen
                known_counted = known_on_page - stored_rows_known
            elif rereading:
                rows_counted, known_counted = 0, 0
            else:
                rows_counted, known_counted = fresh_count, known_on_page
                rows_seen += rows_counted
            rows_known += known_counted
            detail_resolved = 0

            for row in fresh_rows:
                if row.get("detail_url") or row.get("pdf_url"):
                    continue
                keys = citation_keys_for_row(row)
                if keys & known_set:
                    continue
                note_unlinked_row(cursor, row)
            rows_unlinked = rows_unlinked_from_cursor(cursor)
            # Identity is committed before any detail fetch, reopen, or cooldown so a
            # worker bounce cannot leave the gap unnamed.
            if new_rows and not self.dry_run:
                query_row.cursor_json = dict(cursor)
                await self.db.commit()

            if not self.dry_run:
                route_base = {
                    "harvest": "search_gap",
                    "query_key": query_row.query_key,
                    "query": query_json,
                }
                for idx, row in enumerate(rows):
                    if idx < start_row_index:
                        # Resumed mid-page: these rows were already fetched on the previous tick.
                        # Count them resolved so a short rows_known does not look like a new gap.
                        if id(row) in fresh_ids and (row.get("detail_url") or row.get("pdf_url")):
                            detail_resolved += 1
                        continue
                    if drain_requested():
                        logger.info("PLS search harvest %s: worker shutting down; cursor kept on row %s", query_row.query_key, idx)
                        cursor["row_index"] = idx
                        query_row.cursor_json = dict(cursor)
                        out_of_time = True
                        break
                    detail_url = row.get("detail_url") or row.get("pdf_url")
                    keys = citation_keys_for_row(row)
                    if not detail_url:
                        continue
                    if keys & known_set:
                        continue
                    if id(row) not in fresh_ids:
                        continue
                    annexure_name = is_annexure_stub_row(row)
                    if annexure_name and annexure_name in mapped_annexure_names(cursor):
                        # Already classified. Do not open the dead link again.
                        detail_resolved += 1
                        continue
                    route = {**route_base, "cursor": dict(cursor), "row_index": idx}
                    prior_empty = await guard.get_case_record(self.db, detail_url)
                    if prior_empty and prior_empty.get("state") == EMPTY_AFTER_RETRIES:
                        # Terminal: waiting for review. Do not request this case again automatically.
                        continue
                    await guard.reset_expired_pause(self.db)
                    # The other login slot may have received a throttle while this tick was running.
                    active_pause = case_file_pause_active(await _source_config_fresh(self.db))
                    if active_pause:
                        cursor["row_index"] = idx
                        cursor["harvest_retry_after"] = active_pause
                        query_row.cursor_json = dict(cursor)
                        query_row.status = "pending"
                        query_row.last_error = (
                            f"paused: GetCaseFile backoff until {active_pause}; cursor kept on this case"
                        )[:1000]
                        await self.db.commit()
                        return {
                            "query_key": query_row.query_key,
                            "status": query_row.status,
                            "paused": True,
                            "reason": query_row.last_error,
                            "site_total_results": site_total,
                            "rows_seen": int(rows_seen),
                            "staged_this_tick": staged_this_tick,
                        }
                    detail_throttle: Optional[str] = None
                    try:
                        detail = await self.pipeline.fetch_detail(detail_url)
                    except CaseFilePaused as exc:
                        cursor["row_index"] = idx
                        if exc.until:
                            cursor["harvest_retry_after"] = exc.until
                        query_row.cursor_json = dict(cursor)
                        query_row.status = "pending"
                        query_row.last_error = f"paused: {exc}; cursor kept on this case"[:1000]
                        await self.db.commit()
                        return {
                            "query_key": query_row.query_key,
                            "status": query_row.status,
                            "paused": True,
                            "reason": query_row.last_error,
                            "site_total_results": site_total,
                            "rows_seen": int(rows_seen),
                            "staged_this_tick": staged_this_tick,
                        }
                    except ExplicitBlock as exc:
                        if "429" not in str(exc) and "503" not in str(exc):
                            raise
                        detail = None
                        detail_throttle = str(exc)[:120]
                    if detail_throttle is None:
                        detail_throttle = search_page_throttle_reason(detail)
                    if detail_throttle:
                        # A throttled detail page is not an empty or failed judgment. Stop here and
                        # retry this row later; the query stays open.
                        cursor["row_index"] = idx
                        await guard.mark_reopen_stop(self.db, detail_throttle)
                        mark_query_throttled(query_row, cursor, detail_throttle)
                        shared = case_file_pause_active(await _source_config_fresh(self.db))
                        if shared:
                            throttled_cursor = dict(query_row.cursor_json or {})
                            shared_dt = guard.iso(shared)
                            own_dt = guard.iso(throttled_cursor.get("harvest_retry_after"))
                            if shared_dt and (own_dt is None or shared_dt > own_dt):
                                throttled_cursor["harvest_retry_after"] = shared
                                query_row.cursor_json = throttled_cursor
                        logger.warning(
                            "PLS search harvest %s: detail throttled (%s); left pending with backoff",
                            query_row.query_key,
                            detail_throttle,
                        )
                        return {
                            "query_key": query_row.query_key,
                            "status": query_row.status,
                            "paused": True,
                            "throttled": True,
                            "reason": query_row.last_error,
                            "site_total_results": query_row.site_total_results,
                            "rows_seen": int(rows_seen),
                            "staged_this_tick": staged_this_tick,
                        }
                    result = await self.pipeline.preserve_and_extract(detail, route, row)
                    failure = route.get("pls_detail_failure") if isinstance(route, dict) else None
                    if classify_persistent_annexure_stub(
                        cursor,
                        row,
                        result=str(result or ""),
                        failure=str(failure) if failure else None,
                        slot_active=bool(getattr(self, "slot_is_active", False)),
                    ):
                        result = "non_judgment_annexure"
                    case_file_meta = getattr(detail, "metadata", None) or {}
                    case_file_throttled = (
                        str(case_file_meta.get("case_file_status") or "") in ("429", "503")
                        or case_file_meta.get("case_file_reason") in ("throttled_429", "throttled_503")
                    )
                    if case_file_throttled and result not in ("staged", "duplicate"):
                        result = "empty"
                    if prior_empty and result in ("staged", "duplicate"):
                        await guard.clear_case_record(self.db, detail_url)
                    if result in ("staged", "duplicate"):
                        drop_unmatched_gap_row(cursor, detail_url)
                    if result in ("staged", "duplicate") or detail_result_counts_as_known(result):
                        # A body we already hold does not match citation keys often enough
                        # (grid text vs canonical citation). Counting it known closes the gap
                        # instead of leaving rows_seen - rows_known for the next reopen.
                        # A non-judgment or empty body is finished the same way, without
                        # counting as a staged judgment. fetch_error is not resolved here.
                        # non_judgment_annexure is the same known path for a persistent
                        # 1-2 digit annexure stub; it does not stage a judgment.
                        detail_resolved += 1
                    if result == "staged":
                        rows_new += 1
                        staged_this_tick += 1
                    elif result == "non_judgment_annexure":
                        logger.info(
                            "PLS search harvest %s mapped non_judgment_annexure case=%s url=%s",
                            query_row.query_key,
                            annexure_name,
                            detail_url,
                        )
                        remember_unmatched_gap_row(
                            cursor,
                            row,
                            page=page_idx,
                            row_index=idx,
                            query_key=query_row.query_key,
                            attempt=unmatched_attempt,
                            result=result,
                        )
                    elif result not in ("duplicate",):
                        logger.info(
                            "PLS search harvest %s page %s detail result %s citation=%r url=%s",
                            query_row.query_key,
                            page_idx,
                            result,
                            row.get("citation"),
                            detail_url,
                        )
                        remember_unmatched_gap_row(
                            cursor,
                            row,
                            page=page_idx,
                            row_index=idx,
                            query_key=query_row.query_key,
                            attempt=unmatched_attempt,
                            result=None if result is None else str(result),
                            failure=str(failure) if failure else None,
                        )
                    if str(result or "").strip().lower().startswith("empty"):
                        # An empty body is retryable. Keep the cursor on this row so the case is
                        # fetched again, and after several empty bodies in a row pause both slots.
                        release_page_result(detail)
                        meta = getattr(detail, "metadata", None) or {}
                        reason = str(meta.get("case_file_reason") or "empty_body")[:80]
                        expired = await guard.reset_expired_pause(self.db)
                        if expired:
                            cursor.pop(EMPTY_BODY_STREAK_KEY, None)
                        cfg = await _source_config_fresh(self.db)
                        earlier_retry = case_file_retry_after_seconds(meta.get("case_file_retry_after"))
                        throttled_response = (
                            str(meta.get("case_file_status") or "") in ("429", "503")
                            or reason in ("throttled_429", "throttled_503", "usage_limit")
                            or (earlier_retry is not None and earlier_retry > 0)
                        )
                        if throttled_response:
                            await guard.mark_reopen_stop(self.db, reason if reason != "empty_body" else "throttled")
                        else:
                            # Only unexplained empty bodies count against this case. A site throttle
                            # says nothing about whether the case itself has a judgment.
                            record = dict(await guard.get_case_record(self.db, detail_url) or {})
                            attempts = int(record.get("attempts") or 0) + 1
                            record.update({
                                "state": "retrying",
                                "attempts": attempts,
                                "detail_url": detail_url,
                                "citation": row.get("citation"),
                                "query_key": query_row.query_key,
                                "page": page_idx,
                                "row_index": idx,
                                "case_file_status": meta.get("case_file_status"),
                                "reason": reason,
                                "updated_at": datetime.now(timezone.utc).isoformat(),
                            })
                            if attempts >= EMPTY_CASE_MAX_ATTEMPTS:
                                record["state"] = EMPTY_AFTER_RETRIES
                                await guard.save_case_record(self.db, detail_url, record)
                                remember_unmatched_gap_row(
                                    cursor, row, page=page_idx, row_index=idx,
                                    query_key=query_row.query_key, attempt=attempts,
                                    result=EMPTY_AFTER_RETRIES, failure=reason,
                                )
                                cursor.pop(EMPTY_BODY_STREAK_KEY, None)
                                cursor.pop("harvest_retry_after", None)
                                cursor["row_index"] = idx + 1
                                query_row.cursor_json = dict(cursor)
                                query_row.rows_new = rows_new
                                # This case ends its series; the next case starts a fresh streak.
                                await merge_source_config(
                                    self.db, await _source_row(self.db), {EMPTY_BODY_STREAK_CONFIG_KEY: 0}
                                )
                                logger.warning(
                                    "PLS search harvest %s: %s after %s empty bodies; sent to empty_after_retries for review",
                                    query_row.query_key, detail_url, attempts,
                                )
                                await self.db.commit()
                                await self._pace_sleep()
                                continue
                            await guard.save_case_record(self.db, detail_url, record)
                        # The shared counter is authoritative; fall back to the cursor only for
                        # a streak written before the shared counter existed.
                        if EMPTY_BODY_STREAK_CONFIG_KEY in cfg:
                            streak = int(cfg.get(EMPTY_BODY_STREAK_CONFIG_KEY) or 0) + 1
                        else:
                            streak = int(cursor.get(EMPTY_BODY_STREAK_KEY) or 0) + 1
                        cursor[EMPTY_BODY_STREAK_KEY] = streak
                        cursor["row_index"] = idx
                        cursor["empty_body_reason"] = reason
                        if meta.get("case_file_status") is not None:
                            cursor["empty_body_case_file_status"] = meta.get("case_file_status")
                        query_row.cursor_json = dict(cursor)
                        patch = {EMPTY_BODY_STREAK_CONFIG_KEY: streak}
                        retry_seconds = case_file_retry_after_seconds(meta.get("case_file_retry_after"))
                        # An explicit throttle or Retry-After pauses both slots at once. Only an
                        # empty body without such an instruction waits for three empties in a row.
                        explicit_throttle = (
                            str(meta.get("case_file_status") or "") in ("429", "503")
                            or reason in ("throttled_429", "throttled_503", "usage_limit")
                        )
                        paused = (
                            streak >= EMPTY_BODY_PAUSE_STREAK
                            or explicit_throttle
                            or (retry_seconds is not None and retry_seconds > 0)
                        )
                        if paused:
                            pause = EMPTY_BODY_PAUSE
                            if retry_seconds is not None and retry_seconds > 0:
                                pause = max(pause, timedelta(seconds=retry_seconds))
                            until = (datetime.now(timezone.utc) + pause).isoformat()
                            cfg_locked = await guard.source_config(self.db, lock=True)
                            existing_until = case_file_pause_active(cfg_locked)
                            if existing_until:
                                existing_dt = guard.iso(existing_until)
                                if existing_dt is not None and existing_dt > datetime.fromisoformat(until):
                                    until = existing_dt.astimezone(timezone.utc).isoformat()
                            cursor["harvest_retry_after"] = until
                            query_row.cursor_json = dict(cursor)
                            patch[CASE_FILE_PAUSE_UNTIL_KEY] = until
                            patch[CASE_FILE_PAUSE_REASON_KEY] = (
                                f"{streak} empty judgment bodies in a row ({reason})"
                            )[:200]
                            query_row.status = "pending"
                            query_row.last_error = (
                                f"paused: {streak} empty judgment bodies in a row ({reason}); cursor kept on this case"
                            )[:1000]
                        await merge_source_config(self.db, await _source_row(self.db), patch)
                        logger.warning(
                            "PLS search harvest %s: empty judgment body case_file_status=%s reason=%s streak=%s; cursor kept on row %s",
                            query_row.query_key,
                            meta.get("case_file_status"),
                            reason,
                            streak,
                            idx,
                        )
                        if paused:
                            await self.db.commit()
                            return {
                                "query_key": query_row.query_key,
                                "status": query_row.status,
                                "paused": True,
                                "empty_body_streak": streak,
                                "reason": query_row.last_error,
                                "site_total_results": site_total,
                                "rows_seen": int(rows_seen),
                                "staged_this_tick": staged_this_tick,
                            }
                        await self.db.commit()
                        empty_body_stop = True
                        break
                    if result in ("staged", "duplicate", "non_judgment", "headnote") or str(result or "").startswith("non_judgment"):
                        if cursor.get(EMPTY_BODY_STREAK_KEY) or (await _source_config_fresh(self.db)).get(EMPTY_BODY_STREAK_CONFIG_KEY):
                            await merge_source_config(self.db, await _source_row(self.db), {EMPTY_BODY_STREAK_CONFIG_KEY: 0})
                    if cursor.get(EMPTY_BODY_STREAK_KEY):
                        cursor.pop(EMPTY_BODY_STREAK_KEY, None)
                    release_page_result(detail)
                    cursor["row_index"] = idx + 1
                    # A new dict every time: the same dict changed in place and assigned back is not seen as a change
                    # after the first flush, so the stored row_index stayed at 1-9 while ticks reached row 67+. Commit
                    # per row so a killed or redeployed tick keeps its place and its staged rows.
                    query_row.cursor_json = dict(cursor)
                    query_row.rows_new = rows_new
                    await self.db.commit()
                    await self._pace_sleep()
                    await self._maybe_recycle_browser()
                    if (drain_requested() or (deadline is not None and time.monotonic() >= deadline)) and idx + 1 < len(rows):
                        out_of_time = True
                        break
            else:
                rows_new += len(new_rows)

            if empty_body_stop:
                # An empty body stopped this page. Leave the cursor on that row and the query open.
                # The next tick rereads this page, so undo this pass's counts like a time-budget stop.
                rows_seen -= rows_counted
                rows_known -= known_counted
                cursor["unlinked_keys"] = unlinked_keys_snapshot
                cursor["rows_unlinked"] = len(unlinked_keys_snapshot)
                rows_unlinked = rows_unlinked_from_cursor(cursor)
                query_row.rows_seen = rows_seen
                query_row.rows_known = rows_known
                query_row.rows_new = rows_new
                release_page_result(page)
                query_row.cursor_json = dict(cursor)
                query_row.last_run_at = datetime.now(timezone.utc)
                if query_row.status not in ("pending",):
                    query_row.status = "in_progress"
                await self.db.flush()
                break

            if out_of_time:
                # Stop mid-page and give the login worker back; the cursor (this page, next row) resumes the
                # query on the next tick, which counts this page's rows again, so they are not counted now.
                rows_seen -= rows_counted
                rows_known -= known_counted
                cursor["unlinked_keys"] = unlinked_keys_snapshot
                cursor["rows_unlinked"] = len(unlinked_keys_snapshot)
                rows_unlinked = rows_unlinked_from_cursor(cursor)
                release_page_result(page)
                query_row.rows_seen = rows_seen
                query_row.rows_known = rows_known
                query_row.rows_new = rows_new
                query_row.site_total_results = site_total
                query_row.cursor_json = dict(cursor)
                query_row.last_run_at = datetime.now(timezone.utc)
                query_row.status = "in_progress"
                await self.db.flush()
                break

            confirmed_last = rereading and not outcome.data.get("next_page")
            if not rereading:
                pages_done += 1
            rereading = False
            rows_known = refreshed_rows_known(
                rows_seen=rows_seen,
                rows_known=rows_known,
                known_on_page=known_on_page,
                detail_resolved=detail_resolved,
                confirming_single_page=confirming_single_page,
            )
            closed_phantom = False
            if confirming_single_page and not outcome.data.get("next_page"):
                rows_seen, rows_known, closed_phantom = close_phantom_linked_gap(
                    cursor,
                    rows_seen=rows_seen,
                    rows_known=rows_known,
                    rows_unlinked=rows_unlinked,
                    rows_seen_stored=stored_rows_seen,
                    fresh_rows=fresh_count,
                    known_on_page=known_on_page,
                    repeated=repeated,
                    confirming_single_page=confirming_single_page,
                )
                # Snap a site total down only when the close above accepted repeat
                # evidence. A shorter page with repeated=0 keeps the real total.
                if (
                    closed_phantom
                    and site_total is not None
                    and rows_seen < int(site_total) <= stored_rows_seen
                ):
                    site_total = rows_seen
                if closed_phantom:
                    logger.info(
                        "PLS search harvest %s confirming reread closed phantom linked gap: "
                        "stored=%s fresh=%s repeated=%s",
                        query_row.query_key,
                        stored_rows_seen,
                        fresh_count,
                        repeated,
                    )
            start_row_index = 0
            cursor["row_index"] = 0
            nxt = outcome.data.get("next_page")
            page_html = getattr(page, "html", "") or ""
            zero_result_page = page_reports_zero_results(page_html)
            failure_page = detect_pls_case_detail_failure(page_html)
            release_page_result(page)
            try:
                browser = self.pipeline.runner.browser
                if browser is not None:
                    await browser.release_citation_grid_dom()
            except Exception:
                pass

            gap = compute_gap_size(site_total, rows_known, rows_seen, rows_unlinked=rows_unlinked)
            query_row.site_total_results = site_total
            query_row.pages_enumerated = pages_done
            query_row.rows_seen = rows_seen
            query_row.rows_known = rows_known
            query_row.rows_new = rows_new
            query_row.gap_size = gap
            cursor["rows_unlinked"] = rows_unlinked
            query_row.cursor_json = dict(cursor)
            if site_total is not None:
                # Only a known site total measures the gap. With the total unknown the gap reads 0, and 1000 - 0
                # sent the row to the back of the ledger, behind every row that had one (13 October 2026); it keeps
                # its planned priority instead.
                query_row.priority = max(1, 1000 - gap)
            query_row.last_run_at = datetime.now(timezone.utc)
            await self.db.flush()

            if page_limit and pages_done >= page_limit:
                cursor["page"] = page_idx
                query_row.cursor_json = dict(cursor)
                query_row.status = "in_progress"
                break
            if not nxt:
                linked_unseen_now = max(0, int(rows_seen) - int(rows_known) - int(rows_unlinked or 0))
                if stamp_multi_page_linked_gap(
                    cursor,
                    pages_enumerated=pages_done,
                    linked_unseen=linked_unseen_now,
                    query_key=str(query_row.query_key or ""),
                    attempt=int(prior_gap_attempts) + 1,
                    rows_seen=rows_seen,
                    rows_known=rows_known,
                    page=page_idx,
                ):
                    logger.info(
                        "PLS search harvest %s multi-page linked gap has no row identity: "
                        "pages=%s linked_unseen=%s page=%s",
                        query_row.query_key,
                        pages_done,
                        linked_unseen_now,
                        page_idx,
                    )
                if query_json.get("keyword") and query_row.parent_id:
                    parent = await self.db.get(PlsSearchHarvestQuery, query_row.parent_id)
                    if parent is not None:
                        child_capped = is_capped(site_total, rows_seen, cap)
                        parent_capped = is_capped(
                            parent.site_total_results,
                            int(parent.rows_seen or 0),
                            cap,
                        )
                        if not child_capped and not parent_capped and keyword_child_redundant_with_parent(
                            parent_site_total=parent.site_total_results,
                            parent_rows_seen=int(parent.rows_seen or 0),
                            child_site_total=site_total,
                            child_rows_seen=rows_seen,
                        ):
                            query_row.status = "skipped"
                            query_row.last_error = (
                                f"keyword letter {query_json['keyword']!r} did not narrow vs parent "
                                f"(parent rows_seen={parent.rows_seen} site_total={parent.site_total_results}; "
                                f"child rows_seen={rows_seen} site_total={site_total})"
                            )[:1000]
                            query_row.cursor_json = cursor_reset_for_done(cursor)
                            break
                if is_capped(site_total, rows_seen, cap):
                    # A list that reaches the cap is truncated by the site: never complete. Narrow it, or fail it
                    # loudly when nothing narrower can be expressed.
                    children = split_oversized_query(
                        query_json,
                        int(site_total if site_total is not None else rows_seen),
                        result_cap=cap,
                        court_options=_court_options_from_map(search_map),
                        available_roles=set((search_map.get("fields") or {}).keys()) | {"court", "keyword"},
                        bench_options=[str(o) for o in ((search_map.get("fields") or {}).get("bench") or {}).get("options") or []],
                        search_map=search_map,
                    )
                    added = 0
                    if children:
                        added = await self._enqueue_split_children(query_row, children, int(site_total or rows_seen), cap)
                    if cursor.get(PARENT_WALK_CURSOR_KEY):
                        # The keyword children already exist. Do not mark the parent
                        # done, and do not walk it again on the next tick.
                        if counts_reconcile_for_done(
                            site_total=site_total, rows_seen=rows_seen, rows_known=rows_known
                        ):
                            query_row.status = "done"
                            query_row.last_error = None
                            query_row.gap_size = 0
                            query_row.cursor_json = cursor_reset_for_done(cursor)
                            break
                        if added:
                            cursor.pop(PARENT_WALK_CURSOR_KEY, None)
                            cursor[PARENT_WALK_DONE_CURSOR_KEY] = True
                            query_row.cursor_json = dict(cursor)
                            query_row.status = "split"
                            query_row.split_reason = f"site_total={site_total} rows_seen={rows_seen} reached cap={cap}"
                            break
                        await self._progress_capped_parent_walk(
                            query_row,
                            cursor,
                            search_map=search_map,
                            cap=cap,
                            site_total=site_total,
                            rows_seen=rows_seen,
                            rows_known=rows_known,
                            rows_unlinked=rows_unlinked,
                        )
                        break
                    if children:
                        query_row.status = "split"
                        query_row.split_reason = f"site_total={site_total} rows_seen={rows_seen} reached cap={cap}"
                        break
                    query_row.status = "failed"
                    query_row.last_error = f"capped at {cap} results and no narrower dimension left to split on (exhausted); NOT complete"
                    break
                if (
                    cursor.get(PARENT_WALK_CURSOR_KEY)
                    and not nxt
                    and not failure_page
                    and not counts_reconcile_for_done(
                        site_total=site_total, rows_seen=rows_seen, rows_known=rows_known
                    )
                    and not (
                        int(rows_seen) == 0
                        and (site_total is None or int(site_total) == 0 or zero_result_page)
                    )
                ):
                    # One direct walk of the parent is finished and still short of
                    # the site total. Soft-M2 must not mark that parent done.
                    await self._stop_parent_walk_short(
                        query_row,
                        cursor,
                        site_total=site_total,
                        rows_seen=rows_seen,
                        rows_known=rows_known,
                        rows_unlinked=rows_unlinked,
                        reason="parent walk finished short of site_total; not marked done",
                    )
                    break
                may_done, incomplete_reason = search_harvest_may_mark_done(
                    site_total=site_total,
                    rows_seen=rows_seen,
                    rows_on_page=len(rows),
                )
                if may_done and len(rows) == 0 and int(rows_seen) == 0:
                    if failure_page:
                        # A failure shell is not an empty year. Leave it open so the
                        # requeue path can retry it; do not record site_total=0.
                        may_done = False
                        incomplete_reason = failure_page
                    elif site_total is None or int(site_total) == 0 or zero_result_page:
                        # The site listed nothing for this reporter-year. Record a
                        # reconciled zero so a later premature-done reopen does not
                        # turn the year into an error.
                        site_total = 0
                        rows_seen = 0
                        rows_known = 0
                        rows_unlinked = 0
                        query_row.site_total_results = 0
                        query_row.rows_seen = 0
                        query_row.rows_known = 0
                        query_row.gap_size = 0
                        query_row.last_error = None
                if not may_done and confirmed_last and site_total is None and not failure_page:
                    may_done = True
                elif (
                    not may_done
                    and confirmed_last
                    and not failure_page
                    and len(rows) == 0
                    and site_total is not None
                    and int(rows_seen) < int(site_total)
                ):
                    # Confirming reread of a list that ended short of the site total.
                    # Soft-M2 (#408) still marks that finish done: a linked gap is
                    # retried, and a site-total gap is recorded and then left done.
                    # A first fetch that is short of the site total stays open above.
                    may_done = True
                done_unlinked = False
                unlinked_reason = ""
                if not may_done:
                    done_unlinked, unlinked_reason = search_harvest_may_mark_done_unlinked(
                        site_total=site_total,
                        rows_seen=rows_seen,
                        rows_known=rows_known,
                        rows_unlinked=rows_unlinked,
                        pagination_confirmed=confirmed_last,
                    )
                if may_done:
                    query_row.status = "done"
                    query_row.last_error = None if confirmed_last else query_row.last_error
                    query_row.cursor_json = cursor_reset_for_done(cursor)
                elif done_unlinked:
                    query_row.status = "done_unlinked"
                    query_row.last_error = None
                    query_row.cursor_json = cursor_reset_for_done(cursor)
                else:
                    split_children: List[Dict[str, Any]] = []
                    seen_unknown = max(0, int(rows_seen) - int(rows_known))
                    linked_unseen = max(0, seen_unknown - int(rows_unlinked or 0))
                    if (
                        gap > 0
                        and linked_unseen > 0
                        and site_total is not None
                        and rows_seen < int(site_total)
                        and incomplete_reason
                        and "pagination ended without next link" in incomplete_reason
                    ):
                        split_children = split_oversized_query(
                            query_json,
                            int(site_total),
                            result_cap=cap,
                            court_options=_court_options_from_map(search_map),
                            available_roles=set((search_map.get("fields") or {}).keys()) | {"court", "keyword", "party"},
                            bench_options=[
                                str(o)
                                for o in ((search_map.get("fields") or {}).get("bench") or {}).get("options") or []
                            ],
                            pagination_gap=True,
                            search_map=search_map,
                        )
                    if split_children:
                        await self._enqueue_split_children(query_row, split_children, int(site_total), cap)
                        query_row.status = "split"
                        query_row.split_reason = (
                            f"pagination_gap site_total={site_total} rows_seen={rows_seen} "
                            f"rows_unlinked={rows_unlinked} gap={gap}"
                        )[:1000]
                        break
                    if unlinked_reason and unlinked_done_safety_error(rows_seen, rows_unlinked):
                        logger.warning(
                            "PLS search harvest %s: %s",
                            query_row.query_key,
                            unlinked_reason,
                        )
                    query_row.status = "in_progress"
                    query_row.last_error = (unlinked_reason or incomplete_reason)[:1000]
                    # An empty page is not evidence of a further page. Stay on it
                    # and drop any stale next link so the next tick rereads it
                    # (pages_enumerated >= page, no resume URL) and Soft-M2 can
                    # confirm the list ended. Advancing here makes pages_done <
                    # page_idx, so confirmed_last stays false and empty responses
                    # walk page numbers until the budget is spent.
                    empty_short = len(rows) == 0 and site_total is not None and int(rows_seen) < int(site_total)
                    if site_total is not None and int(rows_seen) < int(site_total) and not empty_short:
                        cursor["page"] = page_idx + 1
                    else:
                        cursor["page"] = page_idx
                    if empty_short or failure_page:
                        cursor.pop("next_url", None)
                    cursor["row_index"] = 0
                    query_row.cursor_json = dict(cursor)
                self._hold_unresolved_linked_gap(
                    query_row,
                    cursor,
                    rows_seen=rows_seen,
                    rows_known=rows_known,
                    rows_unlinked=rows_unlinked,
                    prior_attempts=prior_gap_attempts,
                    prior_site_total_attempts=prior_site_total_attempts,
                )
                break
            page_idx += 1
            cursor = {
                "page": page_idx,
                "row_index": 0,
                "next_url": nxt,
                **gap_diagnostics_slice(cursor),
                **parent_walk_cursor_state(cursor),
            }
            query_row.cursor_json = dict(cursor)
            if repeat_pages >= 2:
                # Two pages in a row brought nothing new: the next link leads back over pages already read. Stop
                # here, keep the place, and say why, instead of walking the same rows until the time runs out.
                query_row.status = "in_progress"
                query_row.last_error = f"pages {page_idx - 2} and {page_idx - 1} repeated rows of earlier pages; pagination stopped for this run"[:1000]
                break
            if drain_requested() or (deadline is not None and time.monotonic() >= deadline):
                out_of_time = True
                query_row.status = "in_progress"
                break
            await self.db.commit()
            await self._maybe_spot_check()
            await self._pace_sleep()
            page_pause = None
            page_throttle = None
            await guard.reset_expired_pause(self.db)
            shared_pause = case_file_pause_active(await _source_config_fresh(self.db))
            page = None
            if shared_pause:
                page_pause = CaseFilePaused(
                    f"PLS paused until {shared_pause}: GetCaseFile backoff", until=shared_pause
                )
            else:
                try:
                    page = await self.pipeline.fetch_detail(nxt)
                except CaseFilePaused as exc:
                    page_pause = exc
                except ExplicitBlock as exc:
                    if "429" not in str(exc) and "503" not in str(exc):
                        raise
                    page_throttle = str(exc)[:120]
                except Exception as exc:
                    query_row.status = "in_progress"
                    query_row.last_error = f"pagination interrupted: {exc}"[:1000]
                    break
                if page_pause is None and page_throttle is None:
                    page_throttle = search_page_throttle_reason(page) or guard.page_throttle_reason(page)
            if page_pause is not None:
                if page_pause.until:
                    cursor["harvest_retry_after"] = page_pause.until
                query_row.cursor_json = dict(cursor)
                query_row.status = "pending"
                query_row.last_error = f"paused: {page_pause}; next page kept"[:1000]
                pagination_stop = True
                await self.db.flush()
                break
            if page_throttle:
                retry_seconds = guard.page_retry_after(page)
                until = await guard.record_throttle(self.db, page_throttle, retry_seconds)
                mark_query_throttled(query_row, cursor, page_throttle)
                throttled_cursor = dict(query_row.cursor_json or {})
                throttled_cursor["harvest_retry_after"] = until
                query_row.cursor_json = throttled_cursor
                cursor = throttled_cursor
                if page is not None:
                    release_page_result(page)
                pagination_stop = True
                await self.db.flush()
                break
            self.memory.note_window()
            await self._maybe_recycle_browser()

        if not self.dry_run:
            _note_search_yield(
                query_row,
                rows_new_at_start=rows_new_at_start,
                rows_new_after=rows_new,
                staged_this_tick=staged_this_tick,
                out_of_time=out_of_time or empty_body_stop or pagination_stop,
            )
            if (
                is_citation_only_query(query_row.query_json)
                and not out_of_time
                and not empty_body_stop
                and not pagination_stop
                and citation_lookup_split_applied(search_map, query_row.query_json)
            ):
                # Only a lookup that was actually searched with Year + reporter + page is stamped.
                # Notes editions and other forms that stay on the old query are not "split".
                cursor = dict(query_row.cursor_json or {})
                if cursor.get(CITATION_SPLIT_CURSOR_KEY) != CITATION_SPLIT_VERSION:
                    cursor[CITATION_SPLIT_CURSOR_KEY] = CITATION_SPLIT_VERSION
                    query_row.cursor_json = cursor

        return {
            "query_key": query_row.query_key,
            "status": query_row.status,
            "site_total_results": site_total,
            "pages_enumerated": pages_done,
            "rows_seen": rows_seen,
            "rows_known": rows_known,
            "rows_new": rows_new,
            "gap_size": query_row.gap_size,
            "staged_this_tick": staged_this_tick,
            "dry_run": self.dry_run,
            "out_of_time": out_of_time,
        }

    def _hold_unresolved_linked_gap(
        self,
        query_row: PlsSearchHarvestQuery,
        cursor: Dict[str, Any],
        *,
        rows_seen: int,
        rows_known: int,
        rows_unlinked: int,
        prior_attempts: int,
        prior_site_total_attempts: int = 0,
    ) -> None:
        """A confirming reread used to mark the query done while linked rows were still unknown.

        Retry that page once. A second miss is recorded as an unresolved linked gap so the
        cooldown can let other reporter-years run instead of parking the slot on one page.
        A site-total gap with nothing left to fetch gets the same one retry, then a terminal
        marker, because that gap never produces an unresolved linked-row error.

        Unmatched row identity is copied onto the ledger row before this method
        changes status or writes the cooldown marker.
        """
        samples = list((cursor or {}).get("unresolved_samples") or [])
        if samples:
            base = dict(query_row.cursor_json or {})
            base["unresolved_samples"] = samples
            query_row.cursor_json = base
        if self.dry_run or query_row.status not in ("done", "done_unlinked"):
            return
        linked_unseen = max(0, int(rows_seen) - int(rows_known) - int(rows_unlinked or 0))
        if linked_unseen <= 0:
            kept = dict(query_row.cursor_json or {})
            popped_linked = kept.pop("linked_gap_attempts", None) is not None
            gap = int(query_row.gap_size or 0)
            if gap <= 0:
                kept.pop("site_total_gap_attempts", None)
                if popped_linked or query_row.cursor_json != kept:
                    query_row.cursor_json = kept
                return
            attempts = int(prior_site_total_attempts) + 1
            kept["site_total_gap_attempts"] = attempts
            query_row.cursor_json = kept
            if attempts >= 2:
                query_row.last_error = (
                    f"{UNRESOLVED_SITE_TOTAL_GAP_PREFIX}: site total exceeds enumerated rows by {gap}"
                )[:1000]
            return
        attempts = int(prior_attempts) + 1
        kept = dict(query_row.cursor_json or cursor)
        kept["linked_gap_attempts"] = attempts
        query_row.cursor_json = kept
        if attempts < 2:
            query_row.status = "in_progress"
            query_row.last_error = f"linked rows still unmatched ({linked_unseen}); will retry detail fetch"[:1000]
            return
        query_row.status = "done"
        query_row.last_error = (
            f"{UNRESOLVED_LINKED_GAP_PREFIX}: {linked_unseen} row(s) still unmatched after detail fetch"
        )[:1000]

    async def _progress_capped_parent_walk(
        self,
        query_row: PlsSearchHarvestQuery,
        cursor: Dict[str, Any],
        *,
        search_map: Dict[str, Any],
        cap: int,
        site_total: Optional[int],
        rows_seen: int,
        rows_known: int,
        rows_unlinked: int,
    ) -> None:
        """The parent is at the cap and its next split keys already exist.

        Requeue a finished child that still has a gap, and split a capped child
        one dimension further when that yields new keys. The page reached is
        stored so a later arm continues there. The walk then stops, so the
        automatic pass does not start the same walk over from page 1.
        """
        kids = (
            await self.db.execute(
                select(PlsSearchHarvestQuery).where(
                    PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                    PlsSearchHarvestQuery.parent_id == query_row.id,
                )
            )
        ).scalars().all()
        court_options = _court_options_from_map(search_map or {})
        roles = set(((search_map or {}).get("fields") or {}).keys()) | {"court", "keyword"}
        bench_options = [
            str(o)
            for o in (((search_map or {}).get("fields") or {}).get("bench") or {}).get("options") or []
        ]
        requeued = 0
        further = 0
        finished = {"done", "done_unlinked", "skipped", "failed"}
        for child in kids:
            status = (child.status or "").lower()
            if status == "in_progress":
                continue
            child_gap = _ledger_gap(child)
            capped_child = is_capped(child.site_total_results, int(child.rows_seen or 0), cap)
            if capped_child and status != "pending":
                narrower = split_oversized_query(
                    dict(child.query_json or {}),
                    int(child.site_total_results if child.site_total_results is not None else child.rows_seen or cap),
                    result_cap=cap,
                    court_options=court_options,
                    available_roles=roles,
                    bench_options=bench_options,
                    search_map=search_map or {},
                )
                added = 0
                if narrower:
                    added = await self._enqueue_split_children(
                        child,
                        narrower,
                        int(child.site_total_results or child.rows_seen or cap),
                        cap,
                    )
                if added:
                    child.status = "split"
                    child.split_reason = (
                        f"parent walk cap={cap} split this child further; added={added}"
                    )[:500]
                    further += added
                    continue
            if child_gap > 0 and status in finished:
                _mark_requeued(child)
                requeued += 1
        try:
            page = int(cursor.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        resume = {"page": page, "rows_seen": int(rows_seen)}
        if cursor.get("next_url"):
            resume["next_url"] = cursor.get("next_url")
        cursor[PARENT_WALK_RESUME_KEY] = resume
        gap = compute_gap_size(site_total, rows_known, rows_seen, rows_unlinked=rows_unlinked)
        if requeued or further:
            reason = (
                f"parent walk cap={cap} progressed: requeued={requeued} further_splits={further}; "
                f"gap={gap} page={page}; rows_known={rows_known} site_total={site_total}"
            )
            logger.info(
                "PLS search harvest %s parent walk cap=%s progressed: requeued=%s further_splits=%s gap=%s page=%s",
                query_row.query_key,
                cap,
                requeued,
                further,
                gap,
                page,
            )
        else:
            reason = (
                f"parent walk cap={cap} terminal: no child gap to requeue or split; "
                f"gap={gap} page={page}; rows_known={rows_known} site_total={site_total}"
            )
            logger.info(
                "PLS search harvest %s parent walk cap=%s terminal: no child gap to requeue or split; gap=%s page=%s",
                query_row.query_key,
                cap,
                gap,
                page,
            )
        await self._stop_parent_walk_short(
            query_row,
            cursor,
            site_total=site_total,
            rows_seen=rows_seen,
            rows_known=rows_known,
            rows_unlinked=rows_unlinked,
            reason=reason,
        )

    async def _stop_parent_walk_short(
        self,
        query_row: PlsSearchHarvestQuery,
        cursor: Dict[str, Any],
        *,
        site_total: Optional[int],
        rows_seen: int,
        rows_known: int,
        rows_unlinked: int,
        reason: str,
    ) -> None:
        """Leave a parent walk that did not cover site_total. Do not mark it done.

        A parent that already has children goes back to split so the claimer
        does not walk it on every tick. A parent with no children stays failed
        so the same cap path cannot spin. ``requeue --apply`` may arm one more walk.
        """
        cursor.pop(PARENT_WALK_CURSOR_KEY, None)
        cursor[PARENT_WALK_DONE_CURSOR_KEY] = True
        await self.db.flush()
        found = (
            await self.db.execute(
                select(PlsSearchHarvestQuery.id).where(
                    PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                    PlsSearchHarvestQuery.parent_id == query_row.id,
                ).limit(1)
            )
        ).first()
        query_row.cursor_json = dict(cursor)
        query_row.rows_seen = rows_seen
        query_row.rows_known = rows_known
        query_row.site_total_results = site_total
        query_row.gap_size = compute_gap_size(
            site_total, rows_known, rows_seen, rows_unlinked=rows_unlinked
        )
        query_row.status = "split" if found is not None else "failed"
        query_row.last_error = reason[:1000]

    async def _enqueue_split_children(
        self,
        parent: PlsSearchHarvestQuery,
        children: List[Dict[str, Any]],
        site_total: int,
        cap: int,
    ) -> int:
        existing = {
            r.query_key
            for r in (await self.db.execute(select(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.source_name == SOURCE_NAME))).scalars().all()
        }
        added = 0
        for child_json in children:
            key = make_query_key(child_json)
            if key in existing:
                continue
            self.db.add(
                PlsSearchHarvestQuery(
                    source_name=SOURCE_NAME,
                    query_key=key,
                    query_json=child_json,
                    parent_id=parent.id,
                    status="pending",
                    priority=500 + int(site_total / max(cap, 1)),
                    split_reason=f"parent {parent.query_key} site_total={site_total}",
                )
            )
            existing.add(key)
            added += 1
        return added


async def _slot_state(db: AsyncSession, slot: int) -> Optional[str]:
    row = (
        await db.execute(
            select(BrowserSessionSlot).where(BrowserSessionSlot.source_name == SOURCE_NAME, BrowserSessionSlot.slot_number == slot)
        )
    ).scalars().first()
    return row.state if row is not None else None


async def run_search_harvest(
    db: AsyncSession,
    *,
    slot: Optional[int] = None,
    query_key: Optional[str] = None,
    dry_run: bool = False,
    max_pages: int = 0,
    priority_gaps: bool = False,
    redis_client=None,
    job_id=None,
) -> Dict[str, Any]:
    """One search-harvest tick on one login. Login 1 and login 2 harvest at the same time (owner's decision of
    13 October 2026, handbook R3.1): each tick holds its own slot's singleton lock, works only ledger rows of its own
    reporter share, and opens only its own login. A slot that has been logged out for
    PLS_SEARCH_HARVEST_TAKEOVER_MINUTES has its share taken over by the other. A tick queued with no slot (the CLI,
    or one queued before this change) takes the first ACTIVE slot whose harvest is free."""
    if not settings.login_scraping_effective:
        return {"skipped": True, "reason": "login scraping not permitted in this environment"}
    source = await _source_row(db)
    if source.state in ("HALTED", "DISABLED", "PAUSED"):
        return {"skipped": True, "reason": f"source state {source.state}"}
    slots = [int(slot)] if slot in SEARCH_HARVEST_SLOTS else list(SEARCH_HARVEST_SLOTS)

    harvest_lock: Optional[SessionLock] = None
    chosen: Optional[int] = None
    reasons: List[str] = []
    for n in slots:
        state = await _slot_state(db, n)
        if state != "ACTIVE":
            reasons.append(f"slot {n} is {state or 'missing'}; the other slot takes over its share after {settings.PLS_SEARCH_HARVEST_TAKEOVER_MINUTES} minutes")
            continue
        # one harvest per slot (R3.7): a second tick for the same slot exits at once
        candidate = SessionLock(f"{SOURCE_NAME}:search_harvest:slot{n}", redis_client, max_holders=1, **_harvest_lock_options())
        try:
            await _acquire_harvest_lock(candidate)
        except SessionLockHeld:
            await candidate.release()
            reasons.append(f"a search harvest is already running on slot {n}")
            continue
        harvest_lock, chosen = candidate, n
        break
    if harvest_lock is None or chosen is None:
        await db.commit()
        return {"skipped": True, "slot": slot, "reason": "; ".join(reasons) or "no login slot"}

    async with harvest_run_pg_lock(chosen) as pg_harvest_held:
        if not pg_harvest_held:
            await harvest_lock.release()
            await db.commit()
            return {
                "skipped": True,
                "slot": chosen,
                "reason": f"postgres harvest advisory lock held for slot {chosen}",
            }

        return await _run_search_harvest_locked(
            db,
            chosen=chosen,
            harvest_lock=harvest_lock,
            slot=slot,
            query_key=query_key,
            dry_run=dry_run,
            max_pages=max_pages,
            priority_gaps=priority_gaps,
            redis_client=redis_client,
            job_id=job_id,
        )


async def _run_search_harvest_locked(
    db: AsyncSession,
    *,
    chosen: int,
    harvest_lock: SessionLock,
    slot: Optional[int],
    query_key: Optional[str],
    dry_run: bool,
    max_pages: int,
    priority_gaps: bool,
    redis_client,
    job_id,
) -> Dict[str, Any]:
    query_lock: Optional[SessionLock] = None
    lock: Optional[SessionLock] = None
    slot_lock: Optional[SessionLock] = None
    runner: Optional[SearchHarvestRunner] = None
    query_row: Optional[PlsSearchHarvestQuery] = None
    took_over = False
    cross_slot_claim = False
    source = await _source_row(db)
    try:
        from scraper.pls_case_file_guard import reset_expired_pause, REOPEN_THROTTLE_KEY

        await reset_expired_pause(db)
        shared_cfg = await _source_config_fresh(db)
        pause_until = case_file_pause_active(shared_cfg)
        reopen_state = shared_cfg.get(REOPEN_THROTTLE_KEY)
        if not pause_until and isinstance(reopen_state, dict) and reopen_state.get("enabled") and reopen_state.get("stopped"):
            await db.commit()
            return {
                "skipped": True,
                "paused": True,
                "slot": chosen,
                "reason": "PLS reopen stopped on the first throttle; review before restarting",
            }
        if pause_until:
            await db.commit()
            return {
                "skipped": True,
                "paused": True,
                "slot": chosen,
                "reason": f"slot paused until {pause_until}: empty judgment bodies from POST /Login/GetCaseFile",
            }
        if query_key is None:
            # Reopen reporter-year work before claiming. Do not seed the plan here: seeding belongs
            # to the saturated-grid dispatcher, and a tick that only holds one slot must not insert
            # the other slot's reporters. A split parent whose children are all done is closed
            # from the corpus count, or given one direct walk, before the claim.
            await progress_finished_split_parents(db, dry_run=False, limit=2, slot=chosen)
            shard = chosen - 1
            await reopen_gapped_search_harvest_queries(db, reporter_shard=shard)
            if await _structured_pending_count(db, shard, current_band_only=True) <= 0:
                await reopen_finished_reporter_year_queries(db, reporter_shard=shard)
        if query_key:
            query_row = await pick_next_query(db, query_key=query_key)
            if query_row is not None:
                query_lock = _query_lock(query_row.id, redis_client)
                try:
                    await _acquire_harvest_lock(query_lock)
                except SessionLockHeld:
                    return {"skipped": True, "slot": chosen, "reason": f"query {query_key} is being run by another tick"}
                query_row.status, query_row.slot = "in_progress", chosen
                await db.commit()
        else:
            query_row, query_lock, took_over, cross_slot_claim = await try_claim_harvest_query_for_slot(
                db, chosen, redis_client=redis_client
            )
        if query_row is None:
            return {"skipped": True, "slot": chosen, "reason": f"no pending search harvest query in slot {chosen}'s share"}
        m = await active_map(db, SOURCE_NAME)
        if m is None:
            query_row.status = "pending"
            query_row.last_error = "no active search form map"
            await db.commit()
            return {"skipped": True, "slot": chosen, "reason": "no active search form map"}
        search_map = map_as_dict(m)
        dashboard_harvest = PakistanLawSitePipeline._is_dashboard_citation_fields(search_map)

        runner = SearchHarvestRunner(db, source, redis_client=redis_client, job_id=job_id, dry_run=dry_run)
        runner.harvest_mode = await get_harvest_mode(db)
        runner.pacing_profile = login_pacing_profile(runner.harvest_mode)
        runner.pipeline.harvest_mode = runner.harvest_mode
        runner.pipeline.pacing_profile = runner.pacing_profile

        active_slot_count = len([s for s in await runner.pipeline.manager.slots() if s.state == "ACTIVE"])
        max_holders = max(1, min(int(runner.pacing_profile.get("login_session_concurrency") or 1), active_slot_count))
        lock = SessionLock(SOURCE_NAME, redis_client, max_holders=max_holders)
        try:
            await lock.acquire()
        except SessionLockHeld:
            query_row.status = "pending"
            await db.commit()
            return {"skipped": True, "slot": chosen, "reason": "login session lock held"}
        # This tick's own login only, never the other (two browsers on one login end each other, R3.5).
        slot_lock = SessionLock(f"{SOURCE_NAME}:slot{chosen}", redis_client, max_holders=1)
        try:
            await slot_lock.acquire()
        except SessionLockHeld:
            query_row.status = "pending"
            await db.commit()
            return {"skipped": True, "slot": chosen, "reason": f"login slot {chosen} is in use by another job"}
        runner.pipeline._session_lock = lock
        runner.pipeline._slot_lock = slot_lock
        runner.pipeline.runner.preferred_slot_number = chosen
        runner.pipeline.runner.exclusive_slot = True
        runner.pipeline._run_locks.extend([harvest_lock, query_lock])
        runner.pipeline._assert_permitted()
        # This tick already required the slot state to be ACTIVE.
        runner.slot_is_active = True
        if not dashboard_harvest:
            await runner.pipeline.ensure_search_map()
            m = await active_map(db, SOURCE_NAME)
            search_map = map_as_dict(m) if m else search_map
        result = await runner.run_query(query_row, search_map, max_pages=max_pages)
        await db.commit()
        return {**result, "slot": chosen, "took_over": took_over, "cross_slot_claim": cross_slot_claim}
    except (PacingBudgetExceeded, PlsBrowserMemoryHardLimit, LoginRequired) as exc:
        if query_row is not None:
            query_row.status = "pending"
            query_row.last_error = str(exc)[:1000]
        await db.commit()
        return {"paused": True, "slot": chosen, "reason": str(exc), "query_key": query_row.query_key if query_row else None}
    finally:
        if runner is not None:
            try:
                await runner.pipeline.runner.close()
            except Exception:
                pass
            runner.pipeline._slot_lock = None
        for held in (slot_lock, lock, query_lock, harvest_lock):
            if held is not None:
                await held.release()


def _continue_slot(result: Dict[str, Any]) -> Optional[int]:
    """The slot whose next tick is queued at once: a tick that worked a row and was not paused (a spent page
    budget, a lost login, the memory guard) or skipped. Anything else waits for the beat."""
    if not settings.PLS_SEARCH_HARVEST_CONTINUE or drain_requested():
        return None
    if result.get("skipped") or result.get("paused") or not result.get("query_key"):
        return None
    slot = result.get("slot")
    return int(slot) if slot in SEARCH_HARVEST_SLOTS else None


SEED_SNOWBALL_TICK_HARD_CAP = 200


@shared_task(name="scraper.tasks.pls_search_harvest.pls_seed_snowball_tick")
def pls_seed_snowball_tick(limit: int = SEED_SNOWBALL_TICK_HARD_CAP) -> Dict[str, Any]:
    """Daily maintenance tick: insert citation lookups from promoted judgment text (DB-only, no login)."""
    capped = min(int(limit), SEED_SNOWBALL_TICK_HARD_CAP)

    async def _inner() -> Dict[str, Any]:
        async with SessionLocal() as db:
            out = await seed_snowball(db, dry_run=False, max_queries=capped)
            await db.commit()
            return out

    return run_async(_inner())


def queue_search_harvest_ticks(app, *, slots=SEARCH_HARVEST_SLOTS) -> List[int]:
    """Queue one search-harvest tick per login slot on the login queue. Harvest ticks never expire (R3.7): a tick
    that finds its slot's harvest already running exits at once, so queued ticks cannot pile up into work."""
    queued: List[int] = []
    for n in slots:
        app.send_task("scraper.tasks.pls_search_harvest.pls_search_harvest_tick", kwargs={"slot": int(n)}, queue="login_session")
        queued.append(int(n))
    return queued


@shared_task(name="scraper.tasks.pls_search_harvest.pls_search_harvest_tick")
def pls_search_harvest_tick(**kwargs) -> Dict[str, Any]:
    try:
        from scraper.tasks.deploy_hold import login_work_held

        if login_work_held():
            return {"skipped": True, "reason": "deploy_hold"}
        return _pls_search_harvest_tick_body(**kwargs)
    finally:
        from scraper.pls_lock_shutdown import release_on_worker_process_shutdown

        release_on_worker_process_shutdown()


def _pls_search_harvest_tick_body(**kwargs) -> Dict[str, Any]:
    async def _inner() -> Dict[str, Any]:
        from sqlalchemy import func, select

        from scraper.pls_grid_health import (
            SOURCE_NAME,
            pls_last_judgment_at,
            pls_search_harvest_may_run,
            pls_stall_verdict_live,
        )
        from scraper.models import PlsSearchHarvestQuery, ScraperSource

        async with SessionLocal() as db:
            source = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == SOURCE_NAME))).scalars().first()
            cfg = dict(source.config_json or {}) if source else {}
            pending = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(PlsSearchHarvestQuery)
                        .where(
                            PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                            PlsSearchHarvestQuery.status.in_(("pending", "in_progress")),
                        )
                    )
                ).scalar()
                or 0
            )
            stall_reason = None
            if pending > 0 and source is not None:
                last_j = await pls_last_judgment_at(db)
                stall_reason = (
                    await pls_stall_verdict_live(
                        db,
                        cfg,
                        last_promotion_at=last_j,
                        source_state=source.state,
                    )
                ).get("stalled_reason")
            slot = kwargs.get("slot")
            reporter_shard = int(slot) - 1 if slot in (1, 2) else None
            if not pls_search_harvest_may_run(
                cfg,
                pending_gaps=pending,
                stall_reason=stall_reason,
                reporter_shard=reporter_shard,
            ):
                return {"skipped": True, "reason": "PLS_SEARCH_HARVEST_ENABLED is not set and harvest is not stalled"}
            return await run_search_harvest(db, **kwargs)

    result = run_async(_inner())
    next_slot = _continue_slot(result)
    if next_slot is not None:
        from scraper.tasks.celery_app import app

        queue_search_harvest_ticks(app, slots=(next_slot,))
        result["queued_next_tick"] = next_slot
    return result



def _clear_lease_backoff(cursor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    body = dict(cursor or {})
    for key in ("harvest_attempts", "harvest_retry_after", "harvest_reclaim_open", "harvest_empty_passes"):
        body.pop(key, None)
    return body


def _query_year(query_json: Any) -> Optional[int]:
    raw = (query_json or {}).get("year")
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _row_matches_requeue(row: PlsSearchHarvestQuery, wanted: Set[str]) -> bool:
    status = (row.status or "").lower()
    if status == "failed" and "failed" in wanted:
        return True
    if status == "split" and "split" in wanted:
        return True
    paused = status == "paused" or (
        status in ("pending", "in_progress", "paused") and is_paused_harvest_error(row.last_error)
    )
    if paused and "paused" in wanted:
        return True
    if status == "pending" and "pending" in wanted and not is_paused_harvest_error(row.last_error):
        return True
    return False


def _row_is_pre_frontier(row: PlsSearchHarvestQuery) -> bool:
    year = _query_year(row.query_json)
    reporter = str((row.query_json or {}).get("reporter") or "").strip()
    if not reporter or year is None:
        return False
    frontier = priority_frontier_year(int(settings.PLS_EARLIEST_YEAR or 0))
    return year < frontier


def _gap0_operator_stamp_due(row: PlsSearchHarvestQuery) -> bool:
    """A current-band gap-0 row requeued before the operator flag existed.

    It is already pending, so a second ``requeue --apply`` would otherwise leave
    it inside the 6h window. Historical rows are exempt without the flag.
    """
    if (row.status or "").lower() != "pending":
        return False
    cursor = row.cursor_json or {}
    if cursor.get(OPERATOR_REQUEUE_CURSOR_KEY):
        return False
    if is_citation_only_query(row.query_json) or is_paused_harvest_error(row.last_error):
        return False
    if _ledger_gap(row) > 0 or _row_is_pre_frontier(row):
        return False
    if int(row.priority or 0) >= PRE_FRONTIER_PRIORITY_BASE:
        return False
    last = row.last_run_at
    if last is None:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return last >= datetime.now(timezone.utc) - GAPPED_REOPEN_COOLDOWN


def _needs_claim_refresh(row: PlsSearchHarvestQuery) -> bool:
    """A pending row is already queued unless a backoff is holding it.

    A current-band gap-0 row whose last run is still inside the 6h window is
    queued again once, so ``requeue --apply`` can stamp the operator exemption.
    """
    if (row.status or "").lower() != "pending":
        return True
    cursor = row.cursor_json or {}
    if cursor.get("harvest_retry_after") or cursor.get("harvest_reclaim_open"):
        return True
    if is_paused_harvest_error(row.last_error):
        return True
    if _gap0_operator_stamp_due(row):
        return True
    return False


def _mark_requeued(row: PlsSearchHarvestQuery) -> None:
    """Return a stuck row to pending without pretending its counts reconcile.

    The operator flag lets this gap-0 row past the 6h window on its next claim.
    """
    row.status = "pending"
    cursor = _clear_lease_backoff(row.cursor_json)
    cursor[OPERATOR_REQUEUE_CURSOR_KEY] = True
    row.cursor_json = cursor
    row.last_error = None


def _arm_parent_walk(row: PlsSearchHarvestQuery) -> None:
    """Queue one direct paged walk of a parent whose keyword children are finished.

    Counts and site_total stay. A walk that already reached the cap resumes at
    the stored page. Otherwise the page cursor starts at 1 so the walk is not a
    confirming reread of a short page. Lease attempts are cleared, including an
    attempts-exhausted failure that would otherwise fail again before a fetch.
    This does not stamp the gap-0 operator flag.
    """
    row.status = "pending"
    cursor = _clear_lease_backoff(row.cursor_json)
    resume = cursor.get(PARENT_WALK_RESUME_KEY)
    page = 1
    next_url = None
    if isinstance(resume, dict):
        try:
            page = int(resume.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        next_url = resume.get("next_url") or None
    if page < 1:
        page = 1
    cursor["page"] = page
    cursor["row_index"] = 0
    if next_url:
        cursor["next_url"] = next_url
    else:
        cursor.pop("next_url", None)
    cursor[PARENT_WALK_CURSOR_KEY] = True
    cursor.pop(PARENT_WALK_DONE_CURSOR_KEY, None)
    row.cursor_json = cursor
    if page <= 1 and not next_url:
        row.pages_enumerated = 0
    row.last_error = None


def _close_parent_from_coverage(row: PlsSearchHarvestQuery, covered: int) -> None:
    """Mark a split parent done from the corpus count. Children are kept.

    rows_seen is set equal to rows_known so the #408 reconciliation check passes,
    and only when ``covered`` is at least site_total.
    """
    row.status = "done"
    row.rows_seen = int(covered)
    row.rows_known = int(covered)
    row.gap_size = 0
    row.last_error = None
    row.cursor_json = cursor_reset_for_done(dict(row.cursor_json or {}))


async def count_primary_pls_citations(
    db: AsyncSession,
    *,
    reporter: str,
    year: int,
) -> int:
    """Distinct primary citations of this reporter and year on PakistanLawSite judgments.

    A child's rows_known sum is not coverage: keyword slices overlap. The judgment's
    own citation is the one promotion marks primary. In-text citations of other
    cases, and judgments from any other source, are not counted.
    """
    target = normalise_reporter(reporter)
    if not target:
        return 0
    reporter_sql = func.upper(
        func.regexp_replace(func.coalesce(Citation.reporter, ""), "[[:space:].]", "", "g")
    )
    stmt = (
        select(func.count(func.distinct(Citation.citation_string)))
        .select_from(Citation)
        .join(Judgment, Judgment.id == Citation.judgment_id)
        .where(
            Judgment.source_name == SOURCE_NAME,
            Citation.is_primary.is_(True),
            Citation.year == int(year),
            reporter_sql == target,
        )
    )
    return int((await db.execute(stmt)).scalar() or 0)


async def _apply_finished_split_parent(
    db: AsyncSession,
    parent: PlsSearchHarvestQuery,
    kids: List[PlsSearchHarvestQuery],
    *,
    dry_run: bool,
    force: bool,
) -> str:
    """Close a split parent whose children are all done, or arm one parent walk.

    Returns ``closed``, ``walk``, or ``kept``. ``kept`` means a child is still
    open, or an automatic pass already walked this parent and the corpus still
    does not cover site_total. ``force`` is the operator requeue: it arms another
    walk even after ``harvest_parent_walk_done``. The citation close applies
    only to an unfiltered reporter-year parent. A court or keyword parent is walked.
    """
    if not children_all_finished(kid.status for kid in kids):
        return "kept"
    site_total = parent.site_total_results
    if counts_reconcile_for_done(
        site_total=site_total,
        rows_seen=int(parent.rows_seen or 0),
        rows_known=int(parent.rows_known or 0),
    ):
        if not dry_run:
            parent.status = "done"
            parent.gap_size = 0
            parent.last_error = None
            parent.cursor_json = cursor_reset_for_done(dict(parent.cursor_json or {}))
        return "closed"
    year = _query_year(parent.query_json)
    reporter = str((parent.query_json or {}).get("reporter") or "")
    covered = 0
    # Year-wide primary citations cover an unfiltered reporter-year parent.
    # A court, month, or keyword parent is only a slice of that year.
    if (
        year is not None
        and reporter
        and site_total is not None
        and is_base_reporter_year_query(parent.query_json)
    ):
        covered = await count_primary_pls_citations(db, reporter=reporter, year=year)
        if covered >= int(site_total):
            if not dry_run:
                _close_parent_from_coverage(parent, covered)
            return "closed"
    cursor = dict(parent.cursor_json or {})
    if not force and cursor.get(PARENT_WALK_DONE_CURSOR_KEY):
        return "kept"
    if (parent.status or "").lower() == "pending" and cursor.get(PARENT_WALK_CURSOR_KEY):
        return "kept"
    if not dry_run:
        _arm_parent_walk(parent)
    return "walk"


def _mark_resplit(row: PlsSearchHarvestQuery) -> None:
    """A split parent with no children is searched again so the harvest can split it. It is not marked done."""
    row.status = "pending"
    row.pages_enumerated = 0
    row.rows_seen = 0
    row.rows_known = 0
    row.rows_new = 0
    row.gap_size = 0
    row.site_total_results = None
    row.split_reason = None
    row.cursor_json = {"page": 1, "row_index": 0, **{k: v for k, v in _clear_lease_backoff(row.cursor_json).items() if k not in ("page", "row_index")}}
    kept = fresh_cursor_keeping_annexure_state(row.cursor_json)
    for key in ("harvest_attempts", "harvest_retry_after", "harvest_reclaim_open", "harvest_empty_passes"):
        kept.pop(key, None)
    kept[OPERATOR_REQUEUE_CURSOR_KEY] = True
    row.cursor_json = kept
    row.last_error = None


async def requeue_reporter_year_queries(
    db: AsyncSession,
    *,
    statuses: str,
    years: str,
    dry_run: bool = True,
    reporters: Optional[str] = None,
) -> Dict[str, Any]:
    """Put stuck reporter-year ledger rows back on the queue.

    Failed and paused rows resume with their fetched counts intact. An
    attempts-exhausted failure (the lease reclaim, or a cap with nothing left to
    split on) is queued as one direct parent walk so the next tick fetches before
    it can fail again. A split parent keeps every child. Children that are failed,
    paused, or in progress are queued again. When every child is done or skipped
    and the parent still has a gap, an unfiltered reporter-year parent is marked
    done only if the distinct primary PakistanLawSite citations for that reporter
    and year cover site_total. A court, month, or keyword parent is walked instead.
    Otherwise one direct walk of the parent is queued. A split parent with no
    children is returned to pending so the next tick can split it. A done mark
    still requires the fetched count to reconcile with the known count. Running
    it twice does not queue a row that is already pending without a backoff.
    """
    wanted = parse_requeue_statuses(statuses)
    year_set = parse_requeue_years(years)
    reporter_filter = None
    if reporters:
        from scraper.pls_search_harvest_core import normalise_reporter

        reporter_filter = {normalise_reporter(part) for part in reporters.split(",") if part.strip()}
    sql_statuses = set()
    if "failed" in wanted:
        sql_statuses.add("failed")
    if "split" in wanted:
        sql_statuses.add("split")
    if "pending" in wanted or "paused" in wanted:
        sql_statuses.update({"pending", "in_progress"})
    if "paused" in wanted:
        sql_statuses.add("paused")
    reporter_text = PlsSearchHarvestQuery.query_json["reporter"].astext
    rows = (
        await db.execute(
            select(PlsSearchHarvestQuery).where(
                PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                PlsSearchHarvestQuery.status.in_(sorted(sql_statuses)),
                reporter_text.is_not(None),
                reporter_text != "",
            )
        )
    ).scalars().all()
    matched: List[PlsSearchHarvestQuery] = []
    for row in rows:
        year = _query_year(row.query_json)
        if year not in year_set:
            continue
        if reporter_filter is not None:
            from scraper.pls_search_harvest_core import normalise_reporter

            if normalise_reporter((row.query_json or {}).get("reporter")) not in reporter_filter:
                continue
        if not _row_matches_requeue(row, wanted):
            continue
        matched.append(row)

    split_parents = [row for row in matched if (row.status or "").lower() == "split"]
    children_by_parent: Dict[Any, List[PlsSearchHarvestQuery]] = {}
    if split_parents:
        parent_ids = [row.id for row in split_parents]
        kids = (
            await db.execute(
                select(PlsSearchHarvestQuery).where(
                    PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                    PlsSearchHarvestQuery.parent_id.in_(parent_ids),
                )
            )
        ).scalars().all()
        for kid in kids:
            children_by_parent.setdefault(kid.parent_id, []).append(kid)

    requeued = 0
    children_requeued = 0
    resplit = 0
    split_kept = 0
    parents_closed = 0
    parent_walks = 0
    unchanged = 0
    keys: List[str] = []
    touched: Set[Any] = set()

    def _queue(row: PlsSearchHarvestQuery, *, child: bool) -> None:
        nonlocal requeued, children_requeued, unchanged
        if row.id in touched:
            return
        if not _needs_claim_refresh(row):
            unchanged += 1
            touched.add(row.id)
            return
        touched.add(row.id)
        keys.append(row.query_key)
        exhausted = attempts_exhausted_error(row.last_error)
        if child:
            children_requeued += 1
        else:
            requeued += 1
        if not dry_run:
            if exhausted and not row.parent_id:
                _arm_parent_walk(row)
            else:
                _mark_requeued(row)

    for parent in split_parents:
        kids = children_by_parent.get(parent.id) or []
        touched.add(parent.id)
        if not kids:
            resplit += 1
            keys.append(parent.query_key)
            if not dry_run:
                _mark_resplit(parent)
            continue
        if children_all_finished(kid.status for kid in kids):
            action = await _apply_finished_split_parent(db, parent, kids, dry_run=dry_run, force=True)
            if action == "closed":
                parents_closed += 1
                keys.append(parent.query_key)
            elif action == "walk":
                parent_walks += 1
                keys.append(parent.query_key)
            else:
                split_kept += 1
            continue
        split_kept += 1
        for kid in kids:
            status = (kid.status or "").lower()
            if status in ("done", "done_unlinked", "skipped"):
                continue
            if status == "split":
                # A nested split is handled when it is itself in the matched set.
                continue
            _queue(kid, child=True)

    for row in matched:
        if row.id in touched:
            continue
        if (row.status or "").lower() == "split":
            continue
        _queue(row, child=bool(row.parent_id))

    if not dry_run and (requeued or children_requeued or resplit or parents_closed or parent_walks):
        await db.flush()
    return {
        "dry_run": dry_run,
        "matched": len(matched),
        "requeued": requeued,
        "children_requeued": children_requeued,
        "resplit": resplit,
        "split_kept": split_kept,
        "parents_closed": parents_closed,
        "parent_walks": parent_walks,
        "unchanged": unchanged,
        "query_keys": keys[:50],
    }


async def progress_finished_split_parents(
    db: AsyncSession,
    *,
    dry_run: bool = False,
    limit: int = 2,
    slot: Optional[int] = None,
) -> Dict[str, int]:
    """Close or walk split parents whose keyword children are all done.

    One automatic pass. A parent that already finished its walk stays split
    until an operator requeue forces another walk, or until the primary-citation
    count covers site_total.
    """
    reporter_text = PlsSearchHarvestQuery.query_json["reporter"].astext
    stmt = (
        select(PlsSearchHarvestQuery)
        .where(
            PlsSearchHarvestQuery.source_name == SOURCE_NAME,
            PlsSearchHarvestQuery.status == "split",
            reporter_text.is_not(None),
            reporter_text != "",
        )
        .order_by(PlsSearchHarvestQuery.id)
    )
    if slot in SEARCH_HARVEST_SLOTS:
        stmt = stmt.where(_share_filter(int(slot)))
    closed = 0
    walks = 0
    last_id = None
    while closed + walks < limit:
        page = stmt if last_id is None else stmt.where(PlsSearchHarvestQuery.id > last_id)
        parents = (await db.execute(page.limit(50))).scalars().all()
        if not parents:
            break
        last_id = parents[-1].id
        for parent in parents:
            if closed + walks >= limit:
                break
            kids = (
                await db.execute(
                    select(PlsSearchHarvestQuery).where(
                        PlsSearchHarvestQuery.source_name == SOURCE_NAME,
                        PlsSearchHarvestQuery.parent_id == parent.id,
                    )
                )
            ).scalars().all()
            if not kids:
                continue
            action = await _apply_finished_split_parent(db, parent, kids, dry_run=dry_run, force=False)
            if action == "closed":
                closed += 1
            elif action == "walk":
                walks += 1
    if not dry_run and (closed or walks):
        await db.flush()
    return {"parents_closed": closed, "parent_walks": walks}


def cli_requeue(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Requeue stuck PLS reporter-year harvest rows")
    parser.add_argument("--status", required=True, help="Comma list: failed, paused, pending, split")
    parser.add_argument("--years", required=True, help="Year or span, for example 2017-2026")
    parser.add_argument("--reporter", default="", help="Optional comma list of reporters")
    parser.add_argument("--dry-run", action="store_true", help="Count only (default unless --apply)")
    parser.add_argument("--apply", action="store_true", help="Write the requeue and commit")
    args = parser.parse_args(argv)
    dry_run = not (args.apply and not args.dry_run)

    async def _run():
        async with SessionLocal() as db:
            out = await requeue_reporter_year_queries(
                db,
                statuses=args.status,
                years=args.years,
                reporters=args.reporter or None,
                dry_run=dry_run,
            )
            if not dry_run:
                await db.commit()
            return out

    print(json.dumps(run_async(_run()), indent=2))
    return 0


def cli_seed_historical(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Insert pre-frontier PLS reporter-year rows at the low priority. "
            "PLS_EARLIEST_YEAR is that frontier (1990 in production), not a year cap. "
            "Dry-run unless --apply."
        )
    )
    parser.add_argument("--dry-run", action="store_true", help="Count only (this is the default)")
    parser.add_argument("--apply", action="store_true", help="Insert the missing rows and commit")
    args = parser.parse_args(argv)
    dry_run = not (args.apply and not args.dry_run)

    async def _run():
        async with SessionLocal() as db:
            out = await seed_historical_reporter_years(db, dry_run=dry_run)
            if not dry_run:
                await db.commit()
            return out

    print(json.dumps(run_async(_run()), indent=2))
    return 0


def cli_plan(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Count only; do not insert (default)")
    parser.add_argument("--apply", action="store_true", help="Insert missing plan rows and commit")
    args = parser.parse_args(argv)
    dry_run = not args.apply
    if args.dry_run:
        dry_run = True

    async def _run():
        async with SessionLocal() as db:
            out = await seed_search_harvest_plan(db, dry_run=dry_run)
            if not dry_run:
                await db.commit()
            return out

    print(json.dumps(run_async(_run()), indent=2))
    return 0


def cli_gap_report(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=200)
    args = parser.parse_args(argv)

    async def _run():
        async with SessionLocal() as db:
            return await gap_report_rows(db, limit=args.limit)

    print(json.dumps(run_async(_run()), indent=2))
    return 0


def cli_run(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--query-key", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-pages", type=int, default=0)
    parser.add_argument("--priority-gaps", action="store_true")
    args = parser.parse_args(argv)

    async def _run():
        async with SessionLocal() as db:
            return await run_search_harvest(
                db,
                query_key=args.query_key or None,
                dry_run=args.dry_run,
                max_pages=args.max_pages,
                priority_gaps=args.priority_gaps,
            )

    print(json.dumps(run_async(_run()), indent=2))
    return 0


def cli_extended_plan(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keyword", action="append", default=[])
    parser.add_argument("--party", action="append", default=[])
    args = parser.parse_args(argv)

    async def _run():
        async with SessionLocal() as db:
            out = await seed_extended_plan(db, dry_run=args.dry_run, keywords=args.keyword, parties=args.party)
            await db.commit()
            return out

    print(json.dumps(_run_sync(_run()), indent=2))
    return 0


def _run_sync(coro):
    return run_async(coro)


def cli_snowball(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=2000)
    args = parser.parse_args(argv)

    async def _run():
        async with SessionLocal() as db:
            out = await seed_snowball(db, limit=args.limit, dry_run=args.dry_run)
            await db.commit()
            return out

    print(json.dumps(run_async(_run()), indent=2))
    return 0


def cli_completeness(argv: Optional[List[str]] = None) -> int:
    async def _run():
        async with SessionLocal() as db:
            return await completeness_report(db)

    print(json.dumps(run_async(_run()), indent=2, default=str))
    return 0


def cli_reopen_premature_done(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    async def _run():
        async with SessionLocal() as db:
            out = await reopen_premature_done_queries(db, dry_run=args.dry_run)
            if not args.dry_run:
                await db.commit()
            return out

    print(json.dumps(run_async(_run()), indent=2))
    return 0
