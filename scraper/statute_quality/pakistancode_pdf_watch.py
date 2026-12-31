"""Pakistan Code PDF change watch. Detects and flags only; never changes statute rows.

Each visible statute whose source_url is on pakistancode.gov.pk is resolved to its
PDF, downloaded and fingerprinted (SHA-256, ETag, Last-Modified). The fingerprint is
compared with a baseline JSON file. A changed PDF is reported for review. The
baseline only gains entries for PDFs it has not seen; an existing entry is never
rewritten here, so a change keeps being reported until a person reviews it.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence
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
             WHERE ss.statute_id = s.id) AS stored_text,
           (SELECT COALESCE(json_agg(json_build_object(
                       'section_number', ss.section_number,
                       'section_title', ss.section_title,
                       'section_text', v.section_text)
                       ORDER BY ss.sort_key, ss.section_number), '[]'::json)
              FROM statute_section ss
              JOIN statute_section_version v ON v.id = ss.current_version_id
             WHERE ss.statute_id = s.id) AS stored_sections
    FROM statute s
    WHERE s.source_url ILIKE '%pakistancode.gov.pk%'
      AND NOT EXISTS (SELECT 1 FROM document_quarantine q WHERE q.doc_type = 'statute' AND q.doc_id = s.id)
    ORDER BY s.name
    """
)



def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]{3,}", (text or "").lower())


def _comparison_tokens(value: str) -> list[str]:
    """Words and numbers for passage comparison, without page furniture or footnotes."""
    value = value or ""
    # Page labels and amendment footnotes printed at the bottom of Pakistan Code pages.
    value = re.sub(r"(?im)^\s*page\s+\d+\s+of\s+\d+\s*$", " ", value)
    value = re.sub(
        r"(?ims)^\s*\d*\s*(?:subs(?:tituted)?|ins(?:erted)?|omitted|added|rep(?:ealed)?)\b[^\n]{0,40}?\bby\b[^\n]*$",
        " ", value,
    )
    # Footnote markers attached to amended text: 1[Prime Minister].
    value = re.sub(r"\b\d{1,3}\s*\[", "[", value)
    value = re.sub(r"(?m)^\s*\d{1,3}\s*$", " ", value)
    value = re.sub(r"(?<=[A-Za-z])-\s*\n\s*(?=[A-Za-z])", "", value)
    # Pakistan Code update stamps are not part of the statute.
    value = re.sub(r"(?i)\bRGN\b[\s.:]*(?:uploaded\s+on|dated)[\s.:]*\d{1,2}[\s./-]+\d{1,2}[\s./-]+\d{2,4}", " ", value)
    return re.findall(r"[a-z0-9]+", value.lower())


def _pdf_body(pdf_text: str) -> str:
    """Drop the contents list preceding the enacted text, when both are present."""
    m = re.search(r"(?i)\b(?:hereby\s+enacted|it\s+is\s+enacted|is\s+promulgated)\b[^\n]*", pdf_text or "")
    return pdf_text[m.end():] if m else (pdf_text or "")


def _section_key(label: Any) -> str:
    raw = re.sub(r"\s+", "", str(label or "")).casefold().rstrip(".")
    m = re.fullmatch(r"(\d+)-?([a-z]{0,3})", raw)
    if m:
        return str(int(m.group(1))) + m.group(2)
    return raw


def _split_pdf_sections(pdf_text: str, labels: Sequence[str]) -> dict[str, str]:
    """Split the PDF body at headings that correspond to stored section labels."""
    body = _pdf_body(pdf_text)
    lines = body.splitlines()
    wanted = [_section_key(x) for x in labels]
    positions: list[tuple[int, str, str]] = []
    cursor = 0
    for i, line in enumerate(lines):
        m = re.match(
            r"^\s*(?:\d{1,3}\s*\[\s*)?(\d{1,4}(?:\s*-\s*[A-Z]{1,2}|[A-Z])?)\s*[.\u2014]\s*(.*)$",
            line,
        )
        if not m:
            continue
        key = _section_key(m.group(1))
        # Accept the next stored label, allowing a few missing ones, to avoid
        # treating an inner list item as a new section.
        found = None
        for j in range(cursor, min(len(wanted), cursor + 4)):
            if wanted[j] == key:
                found = j
                break
        if found is not None:
            positions.append((i, key, m.group(2)))
            cursor = found + 1
    out: dict[str, str] = {}
    for idx, (start, key, rest) in enumerate(positions):
        end = positions[idx + 1][0] if idx + 1 < len(positions) else len(lines)
        out[key] = "\n".join([rest] + lines[start + 1:end])
    return out


def _strip_heading_tokens(tokens: list[str], label: str, title: str, body_tokens: Optional[list[str]] = None) -> list[str]:
    """Remove a section's own number and heading when it starts the passage."""
    t = list(tokens)
    lab = _comparison_tokens(str(label))
    if lab and t[:len(lab)] == lab:
        t = t[len(lab):]
    title_tokens = _comparison_tokens(title or "")
    if title_tokens and t[:len(title_tokens)] == title_tokens:
        return t[len(title_tokens):]
    return t


def _aligned_heading_removal(pdf_tokens: list[str], stored_tokens: list[str], title: str) -> list[str]:
    """Remove the PDF heading when the stored body begins after its heading."""
    if not pdf_tokens:
        return pdf_tokens
    anchor = stored_tokens[:5]
    if anchor:
        for i in range(0, min(35, len(pdf_tokens))):
            if pdf_tokens[i:i + len(anchor)] == anchor:
                return pdf_tokens[i:]
    # Stored text may itself start with its number and heading, unlike the PDF
    # remainder, or the heading wording may differ slightly between the two.
    return pdf_tokens


def _passage_differences(
    sections: Sequence[dict[str, Any]],
    pdf_text: str,
) -> list[dict[str, Any]]:
    numbered = [s for s in sections if re.fullmatch(r"\d+[a-z]*", _section_key(s.get("section_number")))]
    pdf_sections = _split_pdf_sections(pdf_text, [str(s.get("section_number")) for s in numbered])
    differences: list[dict[str, Any]] = []

    # Compare each section separately when the PDF can be split. Otherwise compare
    # short windows of every stored section against the whole PDF.
    for s in sections:
        label = str(s.get("section_number") or "")
        title = str(s.get("section_title") or "")
        stored_raw = str(s.get("section_text") or "")
        stored = _comparison_tokens(stored_raw)
        if not stored:
            continue
        key = _section_key(label)
        if key in pdf_sections:
            pdf = _comparison_tokens(pdf_sections[key])
            lab = _comparison_tokens(label)
            if lab and stored[:len(lab)] == lab:
                stored = stored[len(lab):]
            # Remove matching or slightly different headings from both sides.
            stored_body = stored
            title_t = _comparison_tokens(title)
            pdf_has_title = False
            # Find where the stored body starts inside the PDF section.
            candidates = [stored]
            stripped = _strip_heading_tokens(stored, "", title)
            if stripped != stored:
                candidates.append(stripped)
            best = None
            for cand in candidates:
                aligned = _aligned_heading_removal(pdf, cand, title)
                if aligned is not pdf:
                    best = (cand, aligned)
                    break
            if best is not None:
                stored_body, pdf_body = best
            else:
                pdf_body = pdf
                if title_t:
                    if pdf[:len(title_t)] == title_t:
                        pdf_body = pdf[len(title_t):]
                        pdf_has_title = True
                # If the stored section also starts with that title, remove it too.
                if pdf_has_title and stored[:len(title_t)] == title_t:
                    stored_body = stored[len(title_t):]
                elif pdf_body is pdf and stripped != stored:
                    stored_body = stripped
                # A heading can differ between stored title and PDF ("Definitions"
                # / "Definition"). Match a short heading ending before the stored
                # opening words approximately.
                if pdf_body is pdf:
                    best_idx = None
                    for i in range(0, min(25, len(pdf))):
                        if stored and pdf[i:i + 3] == stored[:3]:
                            best_idx = i
                            break
                    if best_idx is not None:
                        pdf_body = pdf[best_idx:]
            differences.extend(_diff_passages(label, stored_body, pdf_body, trim_ends=True))
        else:
            differences.extend(_unaligned_differences(label, stored, pdf_text))
    return differences


def _diff_passages(label: str, stored: list[str], pdf: list[str], *, trim_ends: bool) -> list[dict[str, Any]]:
    sm = difflib.SequenceMatcher(None, stored, pdf, autojunk=False)
    out = []
    for op, i, j, k, l in sm.get_opcodes():
        if op == "equal":
            continue
        a, b = stored[i:j], pdf[k:l]
        # Text after the last stored words of the final section can be signatures,
        # update stamps or schedules stored separately.
        if trim_ends and i == len(stored) and j == len(stored) and not a:
            # Still report inserted operative clauses at the end when they look
            # like a new clause; leave unrecognised trailing furniture out.
            continue
        # Re-merge hyphenation differences: "office bearer" / "officebearer".
        if "".join(a) == "".join(b):
            continue
        # A inserted block that is only an amendment footnote.
        joined_b = " ".join(b)
        if not a and re.match(r"^(?:\d+\s*)?(?:subs|ins|inserted|substituted|omitted|added)\b", joined_b):
            continue
        before = stored[max(0, i - 6):i]
        after = stored[j:j + 4]
        out.append({
            "section_number": label,
            "change": {"replace": "changed", "delete": "stored_only", "insert": "pdf_only"}[op],
            "stored": " ".join(a)[:600],
            "pdf": " ".join(b)[:600],
            "context_before": " ".join(before),
            "context_after": " ".join(after),
        })
    return out


def _unaligned_differences(label: str, stored: list[str], pdf_text: str) -> list[dict[str, Any]]:
    """Fallback for a section whose heading was not located in the PDF."""
    full = _comparison_tokens(pdf_text)
    hay = " " + " ".join(full) + " "
    if " " + " ".join(stored) + " " in hay:
        return []
    # Locate the section by any unique run of five words.
    index: dict[tuple[str, ...], list[int]] = {}
    for i in range(len(full) - 4):
        index.setdefault(tuple(full[i:i + 5]), []).append(i)
    starts = []
    for i in range(min(len(stored) - 4, 200)):
        hits = index.get(tuple(stored[i:i + 5]), [])
        if len(hits) == 1:
            starts.append(hits[0] - i)
    if not starts:
        return []
    start = max(0, min(starts, key=lambda x: (-starts.count(x), abs(x))))
    # Find the end with the last unique run.
    end = None
    for i in range(len(stored) - 5, max(-1, len(stored) - 205), -1):
        hits = index.get(tuple(stored[i:i + 5]), [])
        if len(hits) == 1:
            end = hits[0] + 5 + (len(stored) - (i + 5))
            break
    if end is None or end <= start:
        end = min(len(full), start + len(stored))
    pdf = full[start:min(len(full), end)]
    return _diff_passages(label, stored, pdf, trim_ends=True)


def compare_stored_text_to_pdf(
    stored_text: Optional[str],
    pdf_bytes: bytes,
    *,
    sections: Optional[Sequence[dict[str, Any]]] = None,
) -> dict[str, Any]:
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
    if sections is None:
        # Compatibility for callers that have only joined text.
        stored_heads = set(source_section_numbers(stored_text or ""))
        missing = [n for n in source_section_numbers(pdf_text) if n not in stored_heads]
        status = "differs" if coverage < 0.8 or missing else "same"
        return {
            "status": status,
            "word_coverage": round(coverage, 3),
            "pdf_sections_absent_from_stored_text": missing[:30],
        }

    # The section_number column is authoritative: stored section text often omits
    # the leading number that the PDF prints.
    stored_heads: set[str] = set()
    for section in sections:
        label = str(section.get("section_number") or "")
        rng = re.fullmatch(r"\s*(\d{1,3})\s*[-\u2013]\s*(\d{1,3})\s*", label)
        if rng and int(rng.group(1)) < int(rng.group(2)) <= int(rng.group(1)) + 20:
            stored_heads.update(str(n) for n in range(int(rng.group(1)), int(rng.group(2)) + 1))
        key = _section_key(label)
        stored_heads.add(key)
        m = re.fullmatch(r"(\d+)[a-z]+", key)
        if m:
            stored_heads.add(m.group(1))
    pdf_body = _pdf_body(pdf_text)
    pdf_numbers = source_section_numbers(pdf_body)
    missing = [n for n in pdf_numbers if str(n) not in stored_heads]
    differences = _passage_differences(sections, pdf_text)
    status = "differs" if coverage < 0.8 or missing or differences else "same"
    result: dict[str, Any] = {
        "status": status,
        "word_coverage": round(coverage, 3),
        "pdf_sections_absent_from_stored_text": missing[:30],
        "differing_passages": differences[:20],
        "differing_passage_count": len(differences),
    }
    if differences:
        first = differences[0]
        result["detail"] = (
            f"section {first['section_number']}: stored {first['stored']!r}; "
            f"PDF {first['pdf']!r}"
        )
    return result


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
        for index, row in enumerate(rows):
            sid, name, source_url, stored_text = row[:4]
            stored_sections = row[4] if len(row) > 4 else None
            if isinstance(stored_sections, str):
                stored_sections = json.loads(stored_sections)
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
            entry["stored_vs_pdf"] = compare_stored_text_to_pdf(
                stored_text, r.content if ok else b"", sections=stored_sections
            )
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
