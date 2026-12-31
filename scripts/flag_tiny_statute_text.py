#!/usr/bin/env python3
"""Report visible Acts whose stored text is tiny compared with their source PDF.

Read-only: the database session is READ ONLY and no row is changed. For each visible
statute with a PDF source_url, the PDF text is extracted (pdftotext; OCR is not run,
so scanned PDFs with no text layer are reported as "no_text_layer"). A row is flagged
when the PDF has at least 2000 characters and the stored sections hold less than
25% of that.

    python scripts/flag_tiny_statute_text.py --report /tmp/tiny_statute_text.json [--cache DIR]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import httpx
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scraper.database import SessionLocal  # noqa: E402
from scraper.statute_quality.source_pdf_checks import text_chars, tiny_against_source  # noqa: E402

ROWS_SQL = text(
    """
    SELECT s.id::text, s.name, s.jurisdiction, s.year_enacted, s.source_url,
           COALESCE(SUM(length(regexp_replace(v.section_text, '\\s+', ' ', 'g'))), 0) AS stored_chars,
           COUNT(ss.id) AS sections
    FROM statute s
    LEFT JOIN statute_section ss ON ss.statute_id = s.id
    LEFT JOIN statute_section_version v ON v.id = ss.current_version_id
    WHERE s.source_url ILIKE '%.pdf%'
      AND NOT EXISTS (SELECT 1 FROM document_quarantine q WHERE q.doc_type = 'statute' AND q.doc_id = s.id)
    GROUP BY s.id
    ORDER BY s.name
    """
)


def pdf_text(path: Path) -> str:
    out = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, timeout=120)
    return out.stdout.decode("utf-8", "replace")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--cache", default="/tmp/tiny_pdf_cache")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)

    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        rows = (await db.execute(ROWS_SQL)).all()
    if args.limit:
        rows = rows[: args.limit]

    flagged, no_text, failed = [], [], []
    checked = 0
    async with httpx.AsyncClient(timeout=90, follow_redirects=True, verify=False) as client:
        for sid, name, juris, year, source_url, stored_chars, sections in rows:
            url = (source_url or "").split("|", 1)[0].strip()
            path = cache / (hashlib.sha256(url.encode()).hexdigest() + ".pdf")
            if not path.exists():
                try:
                    r = await client.get(url)
                    if r.status_code != 200 or r.content[:4] != b"%PDF":
                        failed.append({"id": sid, "name": name, "url": url, "status": r.status_code})
                        continue
                    path.write_bytes(r.content)
                except Exception as exc:
                    failed.append({"id": sid, "name": name, "url": url, "error": type(exc).__name__})
                    continue
            try:
                src_chars = text_chars(pdf_text(path))
            except Exception as exc:
                failed.append({"id": sid, "name": name, "url": url, "error": type(exc).__name__})
                continue
            checked += 1
            item = {
                "id": sid, "name": name, "jurisdiction": juris, "year": year, "url": url,
                "sections": sections, "stored_chars": int(stored_chars), "source_chars": src_chars,
                "ratio": round(int(stored_chars) / src_chars, 3) if src_chars else None,
            }
            if src_chars < 500:
                no_text.append(item)
            elif tiny_against_source(int(stored_chars), src_chars):
                flagged.append(item)
    report = {"checked": checked, "flagged": flagged, "no_text_layer": no_text, "failed": failed, "rows_changed": 0}
    Path(args.report).write_text(json.dumps(report, indent=1))
    print(json.dumps({"checked": checked, "flagged": len(flagged), "no_text_layer": len(no_text), "failed": len(failed)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
