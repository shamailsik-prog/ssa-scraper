"""Periodic Pakistan Code PDF change check (Celery). Detects and flags only.

Fingerprints each visible Pakistan Code statute's PDF (SHA-256, ETag, Last-Modified)
and compares it with a baseline JSON file. Changed PDFs are logged and written to a
report for review. It never updates, hides or quarantines a statute, and never
rewrites an existing baseline entry. The database session is read-only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from sqlalchemy import text

from scraper.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

BASELINE = os.environ.get("PAKISTANCODE_PDF_BASELINE", "data/pakistancode_pdf_baseline.json")
REPORT_DIR = os.environ.get("PAKISTANCODE_PDF_REPORT_DIR", "data/pakistancode_pdf_reports")


async def _run() -> dict:
    from scraper.database import SessionLocal
    from scraper.statute_quality.pakistancode_pdf_watch import check_pakistancode_pdfs

    report_dir = Path(REPORT_DIR)
    report_dir.mkdir(parents=True, exist_ok=True)
    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        report = await check_pakistancode_pdfs(db, Path(BASELINE), record_baseline=True)
    (report_dir / "latest.json").write_text(json.dumps(report, indent=1))
    for item in report["changed"]:
        logger.warning(
            "Pakistan Code PDF changed: statute %s %s (%s) reasons=%s; flagged for review, not applied",
            item["id"], item["name"], item.get("pdf_url"), item.get("reasons"),
        )
    return {"checked": len(report["rows"]), "changed": len(report["changed"]), "applied": 0}


@celery_app.task(name="scraper.tasks.pakistancode_pdf_changes.check_pakistancode_pdf_changes")
def check_pakistancode_pdf_changes() -> dict:
    return asyncio.run(_run())
