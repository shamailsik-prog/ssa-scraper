"""Pakistan Code PDF change watch. Detects and flags only; never changes statute rows.

Each visible statute whose source_url is on pakistancode.gov.pk is resolved to its
PDF, downloaded and fingerprinted (SHA-256, ETag, Last-Modified). The fingerprint is
compared with a baseline JSON file. A changed PDF is reported for review. The
baseline only gains entries for PDFs it has not seen; an existing entry is never
rewritten here, so a change keeps being reported until a person reviews it.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from scraper.statute_quality.source_pdf_checks import compare_pdf_fingerprint, fingerprint_pdf

PDF_LINK_RE = re.compile(r'''(?:href|src)=["']([^"']*pdffiles/[^"']+\.pdf)["']''', re.IGNORECASE)

ROWS_SQL = text(
    """
    SELECT s.id::text, s.name, s.source_url
    FROM statute s
    WHERE s.source_url ILIKE '%pakistancode.gov.pk%'
      AND NOT EXISTS (SELECT 1 FROM document_quarantine q WHERE q.doc_type = 'statute' AND q.doc_id = s.id)
    ORDER BY s.name
    """
)


def clean_url(value: Optional[str]) -> str:
    return (value or "").split("|", 1)[0].strip()


def pdf_link_from_page(page_url: str, html: str) -> Optional[str]:
    m = PDF_LINK_RE.search(html or "")
    return urljoin(page_url, m.group(1)) if m else None


async def resolve_pdf_url(client: httpx.AsyncClient, source_url: str) -> Optional[str]:
    url = clean_url(source_url)
    if url.lower().split("?", 1)[0].endswith(".pdf"):
        return url
    r = await client.get(url)
    if r.status_code != 200:
        return None
    return pdf_link_from_page(url, r.text)


async def check_pakistancode_pdfs(
    db: AsyncSession,
    baseline_path: Path,
    *,
    record_baseline: bool = False,
    limit: int = 0,
    client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    baseline: dict[str, Any] = json.loads(baseline_path.read_text()) if baseline_path.exists() else {}
    rows = (await db.execute(ROWS_SQL)).all()
    if limit:
        rows = rows[:limit]
    now = datetime.now(timezone.utc).isoformat()
    report: dict[str, Any] = {"checked_at": now, "rows": [], "changed": [], "applied": 0}
    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=True, verify=False)
    try:
        for sid, name, source_url in rows:
            entry: dict[str, Any] = {"id": sid, "name": name, "source_url": source_url}
            try:
                pdf = await resolve_pdf_url(client, source_url)
                if not pdf:
                    entry["status"] = "unavailable"
                    report["rows"].append(entry)
                    continue
                r = await client.get(pdf)
                ok = r.status_code == 200 and r.content[:4] == b"%PDF"
                fp = fingerprint_pdf(r.content if ok else b"", dict(r.headers))
                entry["pdf_url"] = pdf
                entry["current"] = fp.as_dict()
            except Exception as exc:  # network errors are reported, not raised
                entry["status"] = "unavailable"
                entry["error"] = type(exc).__name__
                report["rows"].append(entry)
                continue
            change = compare_pdf_fingerprint(baseline.get(pdf), fp)
            entry["status"] = change.status
            entry["reasons"] = change.reasons
            if change.status == "changed":
                entry["baseline"] = baseline.get(pdf)
                report["changed"].append(entry)
            if record_baseline and fp.sha256 and pdf not in baseline:
                baseline[pdf] = {**fp.as_dict(), "statute_id": sid, "recorded_at": now}
            report["rows"].append(entry)
    finally:
        if own:
            await client.aclose()
    if record_baseline:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(baseline, indent=1, sort_keys=True))
    return report
