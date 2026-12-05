#!/usr/bin/env python3
"""List stored judgments whose citation year or year column needs review.

Read-only. Prints CSV on stdout and does not write to the database. New Bot
uses the listing to correct rows in its own database.

Two issue codes:

- citation_year_case_id_mismatch: the stored citation's year is more than one
  year away from the year in the PLS case id (1997K39 versus PLD 1959 Lahore 566).
  Case ids like 20009S102 on PLD 2009 SC 102 are PLS typos and are not listed.
- year_not_citation_year: judgment.year is not the citation's reporter year
  (1993 CLC 1580 stored as 1949).

    python scripts/report_citation_year_mismatches.py
    python scripts/report_citation_year_mismatches.py --reporter CLC
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import select, text

from scraper.database import SessionLocal, run_async
from scraper.models import Judgment
from scraper.parsers.own_citation import case_id_from_source, citation_reporter_year, citation_year_issues


async def list_mismatches(reporter: Optional[str]) -> int:
    stmt = select(
        Judgment.id,
        Judgment.canonical_citation,
        Judgment.year,
        Judgment.reporter,
        Judgment.source_url,
    ).order_by(Judgment.canonical_citation)
    if reporter:
        stmt = stmt.where(Judgment.reporter == reporter)
    writer = csv.writer(sys.stdout)
    writer.writerow(
        [
            "id",
            "canonical_citation",
            "reporter",
            "stored_year",
            "citation_year",
            "case_id",
            "issues",
        ]
    )
    count = 0
    async with SessionLocal() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        result = await session.execute(stmt)
        for row in result:
            case_id = case_id_from_source(None, row.source_url)
            issues = citation_year_issues(
                canonical_citation=row.canonical_citation,
                stored_year=row.year,
                case_id=case_id,
            )
            if not issues:
                continue
            writer.writerow(
                [
                    row.id,
                    row.canonical_citation,
                    row.reporter or "",
                    row.year if row.year is not None else "",
                    citation_reporter_year(row.canonical_citation) or "",
                    case_id or "",
                    ";".join(issues),
                ]
            )
            count += 1
        await session.rollback()
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only report of citation-year mismatches.")
    parser.add_argument("--reporter", default="", help="Limit to one reporter, for example CLC.")
    args = parser.parse_args()
    reporter = args.reporter.strip() or None
    count = run_async(list_mismatches(reporter))
    print(f"# rows {count}", file=sys.stderr)


if __name__ == "__main__":
    main()
