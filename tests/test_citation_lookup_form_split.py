"""Citation-only lookups must fill Year, reporter and page on the dashboard Citation Search form.

MAIN, 29-31 Dec 2026: every search:citation lookup returned site_total_results=0 because the whole
citation went into the Code/Page box while Year stayed at the form default (current year) and the
reporter dropdown stayed on CLC. Checked by hand on PLS with the existing sessions: 1971 PLC 24 and
1969 PLC 32 as the harvest sent them -> "No more result found"; 1971 PLC 24 split into
year=1971 book=PLC code=24 -> the judgment.
"""
import json
import pathlib

import pytest

from scraper.pls_search_harvest_core import (
    build_harvest_form_values,
    split_citation_lookup,
)

MAP = {
    "surface": "query_form",
    "fields": {
        "year": {"kind": "text", "name": "Citation_Year_Search_input", "selector": "#Citation_Year_Search_input"},
        "court": {"kind": "text", "name": "Citation_Court_Search_input", "selector": "#Citation_Court_Search_input"},
        "party": {"kind": "text", "name": "Citation_Party_Search_input", "selector": "#Citation_Party_Search_input"},
        "citation": {"kind": "text", "name": "Citation_Code_Or_Page_Search_input", "selector": "#Citation_Code_Or_Page_Search_input"},
        "reporter": {
            "kind": "select",
            "name": "Citation_Category_Search_dropdown",
            "selector": "#Citation_Category_Search_dropdown",
            "options": ["CLC", "CLCN", "CLD", "GBLR", "MLD", "PLD", "PCRLJ", "PCRLJN", "PLC", "PLC N", "PLC(CS)", "PLC(CS)N", "PTD", "SCMR", "YLR", "YLRN"],
            "option_labels": [["PLC N", "PLCN"]],
        },
        "submit": {"kind": "submit", "selector": ".Citation_Search_btn"},
    },
}


@pytest.mark.parametrize(
    "citation, expected",
    [
        ("1971 PLC 24", {"citation": "24", "year": "1971", "reporter": "PLC"}),
        ("1969 PLC 32", {"citation": "32", "year": "1969", "reporter": "PLC"}),
        ("1987 SCMR 370", {"citation": "370", "year": "1987", "reporter": "SCMR"}),
        ("1988 PCrLJ 591", {"citation": "591", "year": "1988", "reporter": "PCRLJ"}),
        ("1977 PLC 489", {"citation": "489", "year": "1977", "reporter": "PLC"}),
        ("1963 PTD 280", {"citation": "280", "year": "1963", "reporter": "PTD"}),
        ("1971 PLC (CS) 5", {"citation": "5", "year": "1971", "reporter": "PLC(CS)"}),
        ("1971 PLC (C.S.T.) 114", {"citation": "114", "year": "1971", "reporter": "PLC(CS)"}),
        ("PLD 1969 Lahore 249", {"citation": "249", "year": "1969", "reporter": "PLD"}),
        ("PLD 1986 Lahore 256", {"citation": "256", "year": "1986", "reporter": "PLD"}),
        # court=SC made PLS answer "No more result found"; the PLD court token is not sent.
        ("PLD 1952 SC 45", {"citation": "45", "year": "1952", "reporter": "PLD"}),
        ("1984 MLD 262", {"citation": "262", "year": "1984", "reporter": "MLD"}),
        ("1999 YLR 2209", {"citation": "2209", "year": "1999", "reporter": "YLR"}),
    ],
)
def test_citation_only_lookup_fills_year_reporter_and_page(citation, expected):
    assert build_harvest_form_values(MAP, {"citation": citation}, {"page": 1}) == expected


@pytest.mark.parametrize("citation", ["1974 PLC Note 10", "2018 YLR Note 114", "2020 LHC 2222", "garbage"])
def test_unsplittable_citation_is_left_as_before(citation):
    assert split_citation_lookup(citation) is None
    assert build_harvest_form_values(MAP, {"citation": citation}, {"page": 1}) == {"citation": citation}


def test_reporter_year_search_unchanged():
    assert build_harvest_form_values(MAP, {"reporter": "PCrLJ", "year": 1987}, {"page": 1}) == {"reporter": "PCRLJ", "year": "1987"}
    assert build_harvest_form_values(MAP, {"reporter": "PLC", "year": 1971}, {"page": 1}) == {"reporter": "PLC", "year": "1971"}


def test_structured_query_with_citation_is_not_split():
    values = build_harvest_form_values(MAP, {"citation": "1971 PLC 24", "year": 1971, "reporter": "PLC"}, {"page": 1})
    assert values["year"] == "1971" and values["reporter"] == "PLC"


def test_low_yield_classifier_reports_cause():
    from scraper.pls_grid_health import classify_low_yield

    unsplit = [{"kind": "citation", "zero": True, "split": False, "staged": 0}] * 30
    unsplit += [{"kind": "reporter", "zero": False, "split": False, "staged": 0}] * 5
    assert classify_low_yield(unsplit)["cause"] == "citation_lookups_unsplit"

    split_zero = [{"kind": "citation", "zero": True, "split": True, "staged": 0}] * 30
    assert classify_low_yield(split_zero)["cause"] == "zero_result_streak:citation"

    known = [{"kind": "reporter", "zero": False, "split": False, "staged": 0}] * 12
    known += [{"kind": "citation", "zero": True, "split": True, "staged": 0}] * 3
    assert classify_low_yield(known)["cause"] == "reporter_years_all_known"

    assert classify_low_yield(unsplit[:3])["cause"] == "too_few_runs"
    producing = [{"kind": "reporter", "zero": False, "split": False, "staged": 2}] * 12
    assert classify_low_yield(producing)["cause"] == "producing"


# ---------------------------------------------------------------- ledger behaviour (PostgreSQL)

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from scraper.models import PlsSearchHarvestQuery
from scraper.tasks import pls_search_harvest as harvest


def _row(key, query_json, **kw):
    body = dict(source_name="PakistanLawSite", query_key=key, query_json=query_json, status="done", priority=200)
    body.update(kw)
    return PlsSearchHarvestQuery(**body)


@pytest.mark.asyncio
async def test_unsplit_zero_citation_lookups_are_reopened_once(db):
    old_zero = _row("search:citation=1971 PLC 24", {"citation": "1971 PLC 24"}, site_total_results=0, rows_seen=0,
                    cursor_json={"page": 1, "row_index": 0, "harvest_empty_passes": 1})
    old_null = _row("search:citation=1969 PLC 32", {"citation": "1969 PLC 32"}, site_total_results=None, rows_seen=0)
    already_split = _row("search:citation=1958 PLC 87", {"citation": "1958 PLC 87"}, site_total_results=0, rows_seen=0,
                         cursor_json={"citation_form_split": "v1"})
    found = _row("search:citation=1987 SCMR 370", {"citation": "1987 SCMR 370"}, site_total_results=1, rows_seen=1)
    pending = _row("search:citation=1972 PLC 432", {"citation": "1972 PLC 432"}, status="pending")
    reporter = _row("search:reporter=PLC|year=1971", {"reporter": "PLC", "year": 1971}, site_total_results=0, rows_seen=0)
    db.add_all([old_zero, old_null, already_split, found, pending, reporter])
    await db.commit()

    assert await harvest.reopen_citation_lookups_searched_unsplit(db) == 2
    await db.commit()
    db.expire_all()
    rows = {r.query_key: r for r in (await db.execute(select(PlsSearchHarvestQuery))).scalars().all()}
    assert rows["search:citation=1971 PLC 24"].status == "pending"
    assert rows["search:citation=1971 PLC 24"].site_total_results is None
    assert rows["search:citation=1971 PLC 24"].cursor_json["citation_form_split"] == "v1"
    assert "harvest_empty_passes" not in rows["search:citation=1971 PLC 24"].cursor_json
    assert rows["search:citation=1969 PLC 32"].status == "pending"
    assert rows["search:citation=1958 PLC 87"].status == "done"
    assert rows["search:citation=1987 SCMR 370"].status == "done"
    assert rows["search:reporter=PLC|year=1971"].status == "done"

    # A reopened lookup that runs again with the split form and is still missing stays done.
    again = rows["search:citation=1971 PLC 24"]
    again.status = "done"
    again.site_total_results = 0
    await db.commit()
    assert await harvest.reopen_citation_lookups_searched_unsplit(db) == 0


@pytest.mark.asyncio
async def test_slot1_false_zero_reporter_years_are_reopened_once(db):
    inside = datetime(2026, 12, 30, 17, 0, tzinfo=timezone.utc)  # 22:00 PKT 30 Dec
    outside = datetime(2026, 12, 31, 1, 0, tzinfo=timezone.utc)
    false_zero = _row("search:reporter=CLC|year=1980", {"reporter": "CLC", "year": 1980}, site_total_results=0,
                      rows_seen=0, slot=1, last_run_at=inside)
    slot2_zero = _row("search:reporter=GBLR|year=2022", {"reporter": "GBLR", "year": 2022}, site_total_results=0,
                      rows_seen=0, slot=2, last_run_at=inside)
    later = _row("search:reporter=MLD|year=2021", {"reporter": "MLD", "year": 2021}, site_total_results=0,
                 rows_seen=0, slot=1, last_run_at=outside)
    with_rows = _row("search:reporter=PLD|year=1987", {"reporter": "PLD", "year": 1987}, site_total_results=None,
                     rows_seen=400, slot=1, last_run_at=inside)
    db.add_all([false_zero, slot2_zero, later, with_rows])
    await db.commit()

    assert await harvest.reopen_reporter_years_falsely_zero(db) == 1
    await db.commit()
    db.expire_all()
    rows = {r.query_key: r for r in (await db.execute(select(PlsSearchHarvestQuery))).scalars().all()}
    assert rows["search:reporter=CLC|year=1980"].status == "pending"
    assert rows["search:reporter=CLC|year=1980"].cursor_json["reporter_false_zero_retry"] == "v1"
    assert rows["search:reporter=GBLR|year=2022"].status == "done"
    assert rows["search:reporter=MLD|year=2021"].status == "done"
    assert rows["search:reporter=PLD|year=1987"].status == "done"

    again = rows["search:reporter=CLC|year=1980"]
    again.status = "done"
    again.site_total_results = 0
    again.last_run_at = inside
    await db.commit()
    assert await harvest.reopen_reporter_years_falsely_zero(db) == 0


@pytest.mark.asyncio
async def test_citation_group_zero_streak_backs_off_that_reporter_year(db):
    now = datetime.now(timezone.utc)
    rows = []
    for i in range(5):
        rows.append(_row(f"search:citation=1969 PLC {900 + i}", {"citation": f"1969 PLC {900 + i}"},
                         site_total_results=0, rows_seen=0, last_run_at=now - timedelta(minutes=10 * i),
                         cursor_json={"citation_form_split": "v1"}))
    for i in range(4):
        rows.append(_row(f"search:citation=1971 PLC {900 + i}", {"citation": f"1971 PLC {900 + i}"},
                         site_total_results=0, rows_seen=0, last_run_at=now - timedelta(minutes=10 * i),
                         cursor_json={"citation_form_split": "v1"}))
    pend_1969 = _row("search:citation=1969 PLC 12", {"citation": "1969 PLC 12"}, status="pending")
    pend_1971 = _row("search:citation=1971 PLC 12", {"citation": "1971 PLC 12"}, status="pending")
    db.add_all(rows + [pend_1969, pend_1971])
    await db.commit()

    deferred = await harvest.defer_citation_groups_after_zero_streak(db, now=now)
    await db.commit()
    assert deferred == {"PLC|1969": 1}
    db.expire_all()
    got = {r.query_key: r for r in (await db.execute(select(PlsSearchHarvestQuery))).scalars().all()}
    assert got["search:citation=1969 PLC 12"].cursor_json["harvest_retry_after"] > now.isoformat()
    assert got["search:citation=1969 PLC 12"].cursor_json["citation_group_backoff"] == "PLC|1969"
    assert "harvest_retry_after" not in (got["search:citation=1971 PLC 12"].cursor_json or {})


@pytest.mark.asyncio
async def test_unsplit_zeros_do_not_trigger_group_backoff(db):
    now = datetime.now(timezone.utc)
    db.add_all([
        _row(f"search:citation=1969 PLC {800 + i}", {"citation": f"1969 PLC {800 + i}"},
             site_total_results=0, rows_seen=0, last_run_at=now - timedelta(minutes=i))
        for i in range(6)
    ] + [_row("search:citation=1969 PLC 13", {"citation": "1969 PLC 13"}, status="pending")])
    await db.commit()
    assert await harvest.defer_citation_groups_after_zero_streak(db, now=now) == {}


@pytest.mark.asyncio
async def test_watchdog_low_yield_view_reads_recent_ledger_rows(db):
    from scraper.pls_grid_health import search_harvest_low_yield_view

    now = datetime.now(timezone.utc)
    db.add_all([
        _row(f"search:citation=1970 PLC {i}", {"citation": f"1970 PLC {i}"}, site_total_results=0, rows_seen=0,
             last_run_at=now - timedelta(minutes=i))
        for i in range(20)
    ])
    await db.commit()
    view = await search_harvest_low_yield_view(db, now=now)
    assert view["cause"] == "citation_lookups_unsplit"
    assert view["by_kind"]["citation"]["zero"] == 20
