"""Reopen search-harvest queries whose detail pages came back with no judgment body.

Dry run by default: prints the queries and cases it would reopen and writes nothing.
Pass --apply to write. Take a ledger backup before --apply.

Windows (PKT):
  dec31: from 2026-12-31 15:19:56
  dec30: after the last captured body at 2026-12-30 04:26:33 until the next one at 2026-12-31 04:03:43

A case counts when its ReferenceCaseLawSearch page has no captured modal text child and the case
is not in judgment. The query that fetched it is set back to pending with its cursor rewound to
the first empty row of that query, so the skipped cases are fetched again.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timezone, timedelta

from sqlalchemy import text

PKT = timezone(timedelta(hours=5))
WINDOWS = {
    "dec31": (datetime(2026, 12, 31, 15, 19, 56, tzinfo=PKT), None),
    "dec30": (datetime(2026, 12, 30, 4, 26, 33, tzinfo=PKT), datetime(2026, 12, 31, 4, 3, 43, tzinfo=PKT)),
}

SQL = """
with modal_parents as (
  select distinct parent_id from source_provenance where content_kind='text' and parent_id is not null
), d as (
  select p.fetched_at, upper(substring(p.source_url from 'CaseName=([^&]+)')) case_name,
         p.route_json->>'query_key' qk, (p.route_json->'cursor'->>'row_index')::int ridx,
         coalesce((p.route_json->'cursor'->>'page')::int, 1) pg
  from source_provenance p
  where p.source_name='PakistanLawSite' and p.content_kind='html'
    and p.source_url ilike '%ReferenceCaseLawSearch%'
    and p.route_json->>'harvest'='search_gap'
    and p.fetched_at >= :start
    and (cast(:end as timestamptz) is null or p.fetched_at < cast(:end as timestamptz))
    and p.id not in (select parent_id from modal_parents)
), j as (
  select distinct upper(substring(source_url from 'CaseName=([^&]+)')) cn
  from judgment where source_url ilike '%CaseName=%'
)
select d.qk, min(d.pg) min_page, (array_agg(d.ridx order by d.pg, d.ridx))[1] min_row, count(distinct d.case_name) cases
from d left join j on j.cn = d.case_name
where j.cn is null and d.qk is not null
group by d.qk
order by d.qk
"""


async def run(windows, apply):
    from scraper.database import SessionLocal
    from scraper.models import PlsSearchHarvestQuery
    from sqlalchemy import select

    report = {"apply": apply, "windows": {}}
    async with SessionLocal() as db:
        if not apply:
            await db.execute(text("set transaction read only"))
        for name in windows:
            start, end = WINDOWS[name]
            rows = (await db.execute(text(SQL), {"start": start, "end": end})).all()
            items = []
            for qk, min_page, min_row, cases in rows:
                q = (await db.execute(select(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.query_key == qk))).scalar_one_or_none()
                if q is None:
                    items.append({"query_key": qk, "cases": int(cases), "missing_ledger_row": True})
                    continue
                cursor = dict(q.cursor_json or {})
                target_page = int(min_page or 1)
                target = int(min_row or 0)
                current_page = int(cursor.get("page") or 1)
                current = int(cursor.get("row_index") or 0)
                new_page, new_row = target_page, target
                if q.status in ("pending", "in_progress") and (current_page, current) < (target_page, target):
                    # The query has not reached the first empty row yet: keep its earlier place.
                    new_page, new_row = current_page, current
                items.append({
                    "query_key": qk,
                    "status": q.status,
                    "cases": int(cases),
                    "page_now": current_page,
                    "row_index_now": current,
                    "page_after": new_page,
                    "row_index_after": new_row,
                })
                if apply:
                    cursor["page"] = new_page
                    cursor["row_index"] = new_row
                    if new_page != current_page:
                        cursor.pop("next_url", None)
                    cursor.pop("harvest_retry_after", None)
                    cursor.pop("empty_body_streak", None)
                    cursor["reopened_empty_detail"] = name
                    q.cursor_json = cursor
                    q.status = "pending"
                    q.last_error = f"reopened: detail bodies empty ({name})"
            report["windows"][name] = {
                "queries": len(items),
                "cases": sum(i["cases"] for i in items),
                "items": items,
            }
        if apply:
            await db.commit()
        else:
            await db.rollback()
    print(json.dumps(report, indent=2, default=str))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--window", choices=["dec31", "dec30", "both"], default="both")
    ap.add_argument("--apply", action="store_true", help="write the reopen; default is dry run")
    args = ap.parse_args()
    windows = ["dec31", "dec30"] if args.window == "both" else [args.window]
    asyncio.run(run(windows, args.apply))


if __name__ == "__main__":
    main()
