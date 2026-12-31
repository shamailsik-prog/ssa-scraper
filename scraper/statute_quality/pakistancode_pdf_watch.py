"""Pakistan Code PDF change watch. Detects and flags only; never changes statute rows.

Each visible statute whose source_url is on pakistancode.gov.pk is resolved to its
PDF, downloaded and fingerprinted (SHA-256, ETag, Last-Modified). The fingerprint is
compared with a baseline JSON file. A changed PDF is reported for review. The
baseline only gains entries for PDFs it has not seen; an existing entry is never
rewritten here, so a change keeps being reported until a person reviews it.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from scraper.pakistancode_tls import verify_for_url
from scraper.statute_quality.source_pdf_checks import compare_pdf_fingerprint, fingerprint_pdf

REQUEST_DELAY_SECONDS = 1.0

PDF_LINK_RE = re.compile(r'''(?:href|src)=["']([^"']*pdffiles/[^"']+\.pdf)["']''', re.IGNORECASE)

ROWS_SQL = text(
    """
    SELECT s.id::text, s.name, s.source_url,
           (SELECT string_agg(v.section_text, E'\n' ORDER BY ss.sort_key)
              FROM statute_section ss
              JOIN statute_section_version v ON v.id = ss.current_version_id
             WHERE ss.statute_id = s.id) AS stored_text
    FROM statute s
    WHERE s.source_url ILIKE '%pakistancode.gov.pk%'
      AND NOT EXISTS (SELECT 1 FROM document_quarantine q WHERE q.doc_type = 'statute' AND q.doc_id = s.id)
    ORDER BY s.name
    """
)



def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]{3,}", (text or "").lower())


def compare_stored_text_to_pdf(stored_text: Optional[str], pdf_bytes: bytes) -> dict[str, Any]:
    """Report-only comparison of stored section text with the current PDF text.

    A PDF with no text layer (a scan) is reported as unreadable, not as a difference.
    The stored text differs when less than 80% of its words appear in the PDF text,
    or the PDF has a section heading the stored text does not contain.
    """
    if not pdf_bytes:
        return {"status": "unavailable"}
    try:
        from scraper.parsers.pdf_extractor import _pdfplumber_extract
        pdf_text, _pages, _scanned = _pdfplumber_extract(pdf_bytes)
    except Exception as exc:
        return {"status": "unavailable", "error": type(exc).__name__}
    if len((pdf_text or "").strip()) < 200:
        return {"status": "unreadable", "detail": "PDF has no usable text layer"}
    stored_words = _words(stored_text or "")
    if not stored_words:
        return {"status": "differs", "detail": "no stored text"}
    pdf_words = set(_words(pdf_text))
    coverage = sum(1 for w in stored_words if w in pdf_words) / len(stored_words)
    from scraper.statute_quality.source_completeness import source_section_numbers
    stored_heads = set(source_section_numbers(stored_text or ""))
    missing = [n for n in source_section_numbers(pdf_text) if n not in stored_heads]
    status = "differs" if coverage < 0.8 or missing else "same"
    return {
        "status": status,
        "word_coverage": round(coverage, 3),
        "pdf_sections_absent_from_stored_text": missing[:30],
    }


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
    report: dict[str, Any] = {"checked_at": now, "rows": [], "changed": [], "stored_text_differs": [], "applied": 0}
    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=True, verify=verify_for_url("https://pakistancode.gov.pk/"))
    try:
        for index, (sid, name, source_url, stored_text) in enumerate(rows):
            if index:
                await asyncio.sleep(REQUEST_DELAY_SECONDS)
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
            entry["stored_vs_pdf"] = compare_stored_text_to_pdf(stored_text, r.content if ok else b"")
            if entry["stored_vs_pdf"].get("status") == "differs":
                report.setdefault("stored_text_differs", []).append(entry)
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
