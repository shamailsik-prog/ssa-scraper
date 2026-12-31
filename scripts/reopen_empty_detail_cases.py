
"""Reopen search-harvest queries whose detail pages came back with no judgment body.

Dry run by default: prints the queries and cases it would reopen and writes nothing.
Pass --apply to write. --backup saves the original ledger rows before any change.
--limit caps the number of distinct queries selected. --since/--until select a custom window.
--throttled enables a shared rate limit for the harvest that drains the reopened queries.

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
import os
import sys
from datetime import datetime, timezone, timedelta

from sqlalchemy import text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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
         coalesce((p.route_json->'cursor'->>'page')::int, 1) pg,
         p.route_json->'cursor'->>'next_url' next_url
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
select d.qk, min(d.pg) min_page, (array_agg(d.ridx order by d.pg, d.ridx))[1] min_row, count(distinct d.case_name) cases,
       (array_agg(d.next_url order by d.pg, d.ridx))[1] next_url
from d left join j on j.cn = d.case_name
where j.cn is null and d.qk is not null
group by d.qk
order by d.qk
"""


def parse_when(value: str) -> datetime:
    """Parse an ISO date or datetime; a value without a zone is Pakistan time."""
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid date or datetime: {value}") from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=PKT)


def positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if n <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return n


def throttle_rate(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("rate must be between 72 and 90") from exc
    if not 72 <= n <= 90:
        raise argparse.ArgumentTypeError("rate must be between 72 and 90 detail fetches per hour")
    return n


async def run(
    windows,
    apply,
    *,
    backup=None,
    limit=None,
    since=None,
    until=None,
    throttled=False,
    rate=80,
):
    from scraper import pls_case_file_guard as guard
    from scraper.database import SessionLocal
    from scraper.models import PlsSearchHarvestQuery
    from sqlalchemy import select

    if limit is not None and int(limit) <= 0:
        raise ValueError("limit must be positive")
    if since is not None and until is not None and until <= since:
        raise ValueError("--until must be after --since")
    selected_windows = dict(WINDOWS)
    if since is not None or until is not None:
        if since is None:
            raise ValueError("--until requires --since")
        selected_windows["custom"] = (since, until)
        windows = ["custom"]

    throttle_state = guard.new_reopen_throttle(rate=rate) if throttled else None
    report = {"apply": apply, "windows": {}, "throttled": bool(throttled)}
    if throttled:
        report["throttle"] = {
            "combined_detail_fetches_per_hour": throttle_state["rate_per_hour"],
            "cooldown_every_fetches": throttle_state["cooldown_every"],
            "cooldown_minutes": int(guard.REOPEN_COOLDOWN.total_seconds() // 60),
            "stop_on_first_429": True,
        }
    if limit is not None:
        report["limit"] = int(limit)

    async with SessionLocal() as db:
        if not apply:
            await db.execute(text("set transaction read only"))
        else:
            # A stable order between this script and the workers is not guaranteed otherwise;
            # lock the source row first, as the harvest's throttle recorder does.
            if throttled:
                await guard.source_config(db, lock=True)

        selected = []
        changes = []
        limited = False
        for name in windows:
            start, end = selected_windows[name]
            rows = (await db.execute(text(SQL), {"start": start, "end": end})).all()
            items = []
            for qk, min_page, min_row, cases, recorded_next_url in rows:
                if qk not in selected:
                    if limit is not None and len(selected) >= int(limit):
                        limited = True
                        continue
                    selected.append(qk)
                stmt = select(PlsSearchHarvestQuery).where(PlsSearchHarvestQuery.query_key == qk)
                if apply:
                    stmt = stmt.with_for_update()
                q = (await db.execute(stmt)).scalar_one_or_none()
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
                    original = {
                        c.name: getattr(q, c.name)
                        for c in PlsSearchHarvestQuery.__table__.columns
                    }
                    original["cursor_json"] = dict(q.cursor_json or {})
                    changes.append((q, name, new_page, new_row, current_page, recorded_next_url, original))
                    # Apply the planned cursor to the in-memory object only after... keep a pending
                    # copy so a second window seeing the same query computes from the first change.
                    _pending_change(q, cursor, name, new_page, new_row, current_page, recorded_next_url)
            report["windows"][name] = {
                "queries": len(items),
                "cases": sum(i["cases"] for i in items),
                "items": items,
            }
        report["limit_reached"] = limited

        if backup:
            if apply:
                source_cfg = await guard.source_config(db)
                first = {}
                for q, _name, _p, _r, _c, _u, original in changes:
                    first.setdefault(str(q.id), original)
                payload = {
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "pls_search_harvest_query": list(first.values()),
                    "source_config": {guard.REOPEN_THROTTLE_KEY: source_cfg.get(guard.REOPEN_THROTTLE_KEY)},
                }
                try:
                    fd = os.open(str(backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh, indent=2, default=str)
                        fh.flush()
                        os.fsync(fh.fileno())
                except Exception:
                    await db.rollback()
                    raise
                report["backup"] = {"path": str(backup), "queries": len(first), "written": True}
            else:
                report["backup"] = {"path": str(backup), "written": False, "note": "dry run; written only with --apply"}

        if apply:
            if throttled:
                try:
                    await guard.write_config(db, {guard.REOPEN_THROTTLE_KEY: throttle_state})
                except Exception:
                    await db.rollback()
                    raise
            await db.commit()
        else:
            await db.rollback()
    print(json.dumps(report, indent=2, default=str))
    return report


def _pending_change(q, cursor, name, new_page, new_row, current_page, recorded_next_url):
    cursor["page"] = new_page
    cursor["row_index"] = new_row
    if new_page != current_page:
        if new_page > 1 and recorded_next_url:
            cursor["next_url"] = recorded_next_url
        else:
            cursor.pop("next_url", None)
    cursor.pop("harvest_retry_after", None)
    cursor.pop("empty_body_streak", None)
    cursor["reopened_empty_detail"] = name
    q.cursor_json = cursor
    q.status = "pending"
    q.last_error = f"reopened: detail bodies empty ({name})"


async def disable_throttle(apply):
    from scraper import pls_case_file_guard as guard
    from scraper.database import SessionLocal

    async with SessionLocal() as db:
        if not apply:
            await db.execute(text("set transaction read only"))
        cfg = await guard.source_config(db, lock=apply)
        state = dict(cfg.get(guard.REOPEN_THROTTLE_KEY) or {})
        if apply:
            state["enabled"] = False
            await guard.write_config(db, {guard.REOPEN_THROTTLE_KEY: state})
            await db.commit()
        else:
            await db.rollback()
    print(json.dumps({"apply": apply, "disable_throttle": True, "throttle": state}, indent=2, default=str))


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--window", choices=["dec31", "dec30", "both"], default="both")
    ap.add_argument("--since", type=parse_when, help="custom window start (ISO date/time; PKT if no zone)")
    ap.add_argument("--until", type=parse_when, help="custom window end, exclusive (ISO date/time; PKT if no zone)")
    ap.add_argument("--date-window", nargs=2, metavar=("SINCE", "UNTIL"), type=parse_when,
                    help="custom window: start inclusive, end exclusive")
    ap.add_argument("--backup", help="write original ledger rows to this new JSON file before applying")
    ap.add_argument("--limit", type=positive_int, help="maximum number of distinct queries to reopen")
    ap.add_argument("--throttled", action="store_true",
                    help="drain reopened cases with a shared rate limit, periodic cool-downs and stop on first 429")
    ap.add_argument("--rate", type=throttle_rate, default=80, help="combined detail fetches per hour in throttled mode (72-90)")
    ap.add_argument("--disable-throttle", action="store_true", help="turn off throttled mode without reopening queries")
    ap.add_argument("--apply", action="store_true", help="write the reopen; default is dry run")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    since, until = args.since, args.until
    if args.date_window:
        if since or until:
            ap.error("use either --date-window or --since/--until")
        since, until = args.date_window
    if until is not None and since is None:
        ap.error("--until requires --since")
    if since is not None and until is not None and until <= since:
        ap.error("--until must be after --since")
    if args.rate != 80 and not args.throttled:
        ap.error("--rate requires --throttled")
    if args.disable_throttle:
        if args.throttled:
            ap.error("--disable-throttle cannot be combined with --throttled")
        asyncio.run(disable_throttle(args.apply))
        return
    windows = ["dec31", "dec30"] if args.window == "both" else [args.window]
    asyncio.run(run(
        windows, args.apply, backup=args.backup, limit=args.limit,
        since=since, until=until, throttled=args.throttled, rate=args.rate,
    ))


if __name__ == "__main__":
    main()
