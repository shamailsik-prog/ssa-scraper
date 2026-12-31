#!/usr/bin/env python3
"""Periodic Pakistan Code PDF change check. Detects and flags only; never changes statute rows.

    python scripts/check_pakistancode_pdf_changes.py --baseline data/pakistancode_pdf_baseline.json \
        --report /tmp/pakistancode_pdf_changes.json [--record-baseline] [--limit N]

The database session is read-only. See scraper/statute_quality/pakistancode_pdf_watch.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scraper.database import SessionLocal  # noqa: E402
from scraper.statute_quality.pakistancode_pdf_watch import check_pakistancode_pdfs  # noqa: E402


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--record-baseline", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        report = await check_pakistancode_pdfs(
            db, Path(args.baseline), record_baseline=args.record_baseline, limit=args.limit
        )
    Path(args.report).write_text(json.dumps(report, indent=1))
    print(json.dumps({"checked": len(report["rows"]), "changed": len(report["changed"]), "applied": 0}))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
