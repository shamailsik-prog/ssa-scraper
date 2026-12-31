"""
Deterministic legal parsers wrapped as a StructuredExtractor (Amendment §1-D, §7-A).

These outputs are authoritative over anything an AI engine returns for citations, statutory
patterns, bench counting and deduplication keys. Every value carries a raw-text evidence
snippet so the validator can prove it.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup

from scraper.extractors.schemas import JudgmentExtraction, StatuteExtraction, InstrumentExtraction, SearchResultExtraction, SearchFormMapExtraction
from scraper.parsers.bench_parser import parse_bench
from scraper.parsers.citation_extractor import (
    canonicalise_statute_name,
    court_from_bracket,
    extract_citations,
    extract_instrument_mentions,
    extract_statute_mentions,
    extract_statutes,
    normalise_citation,
    score_confidence,
)
from scraper.parsers.case_metadata import judgment_caption_slice
from scraper.parsers.own_citation import case_id_from_source, choose_own_citation, citation_agrees_with_case_id
from scraper.parsers.statute_parser import (
    detect_statute_name,
    listed_title_supported_by_text,
    prefer_official_statute_title,
    split_into_sections,
)
from scraper.parsers.text_cleaner import clean_html

DETERMINISTIC_VERSION = "det-1.0"

MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
DATE_PATTERNS = [
    re.compile(rf"(?i)\b(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:of\s+)?({MONTHS})[,.]?\s+(\d{{4}})\b"),
    re.compile(rf"(?i)\b({MONTHS})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b"),
    re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b"),
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"),
]
DECIDED_HINT = re.compile(r"(?i)(decided on|date of (?:decision|judgment|hearing|order)|announced on|dated|judgment dated|order dated|heard on)[:\s]*")
TITLE_VERSUS = re.compile(r"(?im)^\s*(.{3,200}?)\s+(?:versus|vs\.?|v\.)\s+(.{3,200}?)\s*$")
TITLE_INLINE = re.compile(r"(?i)([A-Z][A-Za-z0-9&.,'()\- ]{2,160}?)\s+(?:versus|vs\.?|v\.)\s+([A-Z][A-Za-z0-9&.,'()\- ]{2,160})")
HEADNOTE = re.compile(r"(?is)\bhead\s*notes?\s*[:\-—]?\s*\n?(.{40,2500}?)(?:\n\s*\n|$)")
INSTRUMENT_TYPE = re.compile(r"(?i)\b(ordinance|amendment act|act|notification|s\.?r\.?o\.?|rules|regulations|bill|gazette)\b")
INSTRUMENT_NUMBER = re.compile(r"(?i)\b(?:act|ordinance|bill|s\.?r\.?o\.?)\s*(?:no\.?\s*)?([IVXLC]+|\d+)(?:\s*\(?[IVXLC]*\)?)?\s*(?:of\s+(\d{4}))?")
GAZETTE_REF = re.compile(r"(?i)gazette of pakistan[^\n]{0,120}")
_MONTH_IDX = {m: i % 12 + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def _to_date(parts, order: str) -> Optional[date]:
    try:
        if order == "dmy_name":
            d, mon, y = parts
            return date(int(y), _MONTH_IDX[mon[:3].lower()], int(d))
        if order == "mdy_name":
            mon, d, y = parts
            return date(int(y), _MONTH_IDX[mon[:3].lower()], int(d))
        if order == "dmy":
            d, m, y = parts
            return date(int(y), int(m), int(d))
        if order == "ymd":
            y, m, d = parts
            return date(int(y), int(m), int(d))
    except (ValueError, KeyError):
        return None
    return None


def find_dates(text: str) -> List[tuple]:
    """All dates in the text with their spans and evidence; earliest hint-anchored date first."""
    found: List[tuple] = []
    for pat, order in zip(DATE_PATTERNS, ("dmy_name", "mdy_name", "dmy", "ymd")):
        for m in pat.finditer(text):
            d = _to_date(m.groups(), order)
            if d and 1947 <= d.year <= 2100:
                found.append((d, m.start(), text[max(0, m.start() - 60) : m.end() + 10]))
    return found


def decision_date_from_text(text: str) -> tuple[Optional[date], Optional[str]]:
    if not text:
        return None, None
    head = text[:20000]
    best = None
    for m in DECIDED_HINT.finditer(head):
        window = head[m.end() : m.end() + 60]
        dates = find_dates(window)
        if dates:
            d, _, _ = dates[0]
            return d, head[m.start() : m.end() + 40].strip()
    dates = find_dates(head[:4000])
    if dates:
        best = dates[0]
        return best[0], best[2].strip()
    return None, None


def date_in_text(d: Optional[date], text: str) -> bool:
    if d is None or not text:
        return False
    return any(found == d for found, _, _ in find_dates(text))


def case_title_from_text(text: str, html: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    if html:
        soup = BeautifulSoup(html, "html.parser")
        for tag in ("h1", "h2", "title", "b", "strong"):
            for el in soup.find_all(tag):
                t = el.get_text(" ", strip=True)
                if TITLE_INLINE.search(t) and len(t) < 400:
                    return re.sub(r"\s+", " ", t), t[:200]
    head = (text or "")[:6000]
    m = TITLE_VERSUS.search(head) or TITLE_INLINE.search(head)
    if m:
        title = re.sub(r"\s+", " ", m.group(0)).strip(" .")
        return title, title[:200]
    lines = [ln.strip() for ln in head.split("\n") if ln.strip()]
    for i, ln in enumerate(lines):
        if not re.match(r"^(?:versus|vs\.?)$", ln, re.I):
            continue
        if i < 1 or i + 1 >= len(lines):
            continue
        pet = re.sub(r"\s*-{1,}.*$", "", lines[i - 1]).strip()
        res = re.sub(r"\s*-{1,}.*$", "", lines[i + 1]).strip()
        if len(pet) >= 3 and len(res) >= 3:
            title = re.sub(r"\s+", " ", f"{pet} versus {res}").strip(" .")
            return title, title[:200]
    return None, None


referred_after_citation = re.compile(
    r"\s*[,;]?\s*(?:ref|rel|fol|foll|distinguished|dist|considered|overruled|approved|referred|not\s+applicable)\b\.?",
    re.IGNORECASE,
)
_REF_LIST_MARKER = re.compile(
    r"\b(?:ref|rel|fol|foll|distinguished|dist|considered|overruled|approved|referred|not\s+applicable)\b\.?",
    re.IGNORECASE,
)
_HEADNOTE_TOPIC_LINE = re.compile(r"(?:^|\n)\s*\([a-z]\)\s", re.IGNORECASE)


def citation_referred_in_text(text: str, span_start: int, span_end: int) -> bool:
    """True when a cite is rel/ref/fol/dist — including a marker at the end of a ;/and citation list."""
    if not text:
        return False
    if referred_after_citation.match(text, span_end) is not None:
        return True
    from scraper.parsers.case_metadata import judgment_caption_slice

    if span_start < len(judgment_caption_slice(text)):
        return False
    line_start = text.rfind("\n", 0, span_start) + 1
    line_end = text.find("\n", span_end)
    if line_end < 0:
        line_end = len(text)
    line = text[line_start:line_end]
    ref_on_line = _REF_LIST_MARKER.search(line)
    if ref_on_line is not None and span_end - line_start <= ref_on_line.start():
        return True
    head_start = 0
    for m in _HEADNOTE_TOPIC_LINE.finditer(text[:span_start]):
        head_start = m.end()
    if head_start == 0:
        return False
    window_end = len(text)
    next_topic = _HEADNOTE_TOPIC_LINE.search(text, span_end)
    if next_topic is not None:
        window_end = next_topic.start()
    else:
        window_end = min(len(text), span_end + 1200)
    window = text[head_start:window_end]
    ref_in_window = _REF_LIST_MARKER.search(window)
    if ref_in_window is not None and span_start - head_start < ref_in_window.start():
        return True
    return False


def extract_judgment_deterministic(*, html: Optional[str], text: Optional[str], source_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    source_meta = source_meta or {}
    raw_text = text or (clean_html(html) if html else "")
    evidence: Dict[str, str] = {}
    cits = extract_citations(raw_text)
    own: List[str] = []
    own_end: Optional[int] = None
    cit_end: Dict[str, int] = {}
    cited: List[str] = []
    caption_end = len(judgment_caption_slice(raw_text))
    for c in cits:
        norm = c.get("normalized") or normalise_citation(c["raw"])
        cit_end.setdefault(norm, c["span"][1])
        # "Muhammad Ahmad Ameen 2006 SCMR 631 ref." in a headnote is a case the judgment cites, never its own
        # citation, however near the top it sits (staging 6404c66e was promoted as 2006 SCMR 631 that way)
        referred = citation_referred_in_text(raw_text, c["span"][0], c["span"][1])
        if c["span"][0] < caption_end and len(own) < 6 and not referred:
            own.append(norm)
            if own_end is None:
                own_end = c["span"][1]
            evidence.setdefault("citations", raw_text[max(0, c["span"][0] - 30) : c["span"][1] + 30].strip())
        else:
            cited.append(norm)
    hint = source_meta.get("citation")
    case_id = case_id_from_source(source_meta.get("case_id"), source_meta.get("url"))
    # Header cites only. The result-list citation leads when it agrees with the case id.
    # A body cite such as PLD 1959 Lah 566 is never the judgment's own citation.
    decision = choose_own_citation(metadata=hint, header=own, case_id=case_id)
    if decision.review_reason:
        cited.extend(own)
        own = []
        evidence["citation_review"] = decision.review_reason
    elif decision.citation:
        dropped = [
            item
            for item in own
            if item != decision.citation and citation_agrees_with_case_id(item, case_id) is False
        ]
        cited.extend(dropped)
        own = [decision.citation] + [item for item in own if item != decision.citation and item not in dropped]
        if decision.citation in cit_end:
            own_end = cit_end[decision.citation]
        evidence["citations"] = decision.citation
    else:
        cited.extend(own)
        own = []
    cited = [c for c in dict.fromkeys(cited) if c not in own]
    bench = parse_bench(raw_text)
    if bench.evidence:
        evidence["judge_names"] = bench.evidence
        evidence["bench_size"] = bench.explicit_phrase or bench.evidence
    title, title_ev = case_title_from_text(raw_text, html)
    if not title and source_meta.get("title"):
        title, title_ev = source_meta["title"], f"result row: {source_meta['title']}"
    if title_ev:
        evidence["case_title"] = title_ev
    court = source_meta.get("court")
    from scraper.parsers.pls_india_courts import resolve_displayed_court

    court, india_locked = resolve_displayed_court(
        grid_court=court,
        source_url=source_meta.get("url"),
        text=raw_text,
    )
    hint_court = None
    court_citation = (own[0] if own else None) or ""
    if not court and not india_locked and court_citation:
        # the judgment's own citation names its court ("2025 SHC KHI 608", "PLD 1997 Karachi 306");
        # a case the judgment cites must not decide it
        hint_hits = extract_citations(court_citation)
        hint_court = hint_hits[0].get("court") if hint_hits else None
    if court:
        evidence["court"] = f"result row: {court}"
    elif hint_court:
        court = hint_court
        evidence["court"] = court_citation
    from scraper.config import settings
    from scraper.parsers.pls_court_resolution import is_default_supreme_court_of_pakistan, resolve_pls_court

    if (
        not india_locked
        and settings.SSA_PLS_COURT_RESOLUTION
        and is_default_supreme_court_of_pakistan(court)
    ):
        resolved = resolve_pls_court(court, raw_text, citation_end=own_end)
        if resolved and resolved != court:
            evidence["court"] = (evidence.get("court") or "") + f" -> resolved: {resolved}"
            court = resolved
    if not court and not india_locked and own_end is not None:
        # year-first reporters print the court in brackets after the citation: "1983 P Cr. L J 2056 [Karachi]";
        # that bracket is this judgment's court, ahead of the court of a case it cites further down
        court = court_from_bracket(raw_text, own_end)
        if court:
            evidence["court"] = raw_text[own_end : own_end + 80].strip()
    if not court and not india_locked:
        for c in cits:
            if c["span"][0] >= caption_end:
                continue
            if c.get("court"):
                court = c["court"]
                evidence["court"] = c["raw"]
                break
    if not court and not india_locked:
        m = re.search(r"(?i)\b(supreme court of pakistan|lahore high court|high court of sindh|sindh high court|peshawar high court|balochistan high court|high court of balochistan|islamabad high court|federal shariat court)\b", raw_text[:5000])
        if m:
            court = m.group(1)
            evidence["court"] = m.group(0)
    ddate, dev = decision_date_from_text(raw_text)
    if dev:
        evidence["decision_date"] = dev
    # Reporter year of the judgment's own citation. A cited case (PLD 1949 inside a
    # 1993 CLC judgment) and the decision date do not supply this year.
    year = decision.year if decision.citation else None
    if year is not None:
        evidence["year"] = decision.citation or str(year)
    elif ddate and not decision.review_reason:
        year = ddate.year
        evidence["year"] = dev or str(ddate)
    statutes = []
    for s in extract_statutes(raw_text):
        name = s.get("act") or s.get("statute") or s.get("act_name")
        sec = s.get("section") or s.get("article") or s.get("rule")
        if name or sec:
            statutes.append({"statute_name": name, "section_number": str(sec) if sec is not None else None})
            evidence.setdefault("statutes_cited", s.get("raw", "")[:200])
    seen = set()
    statutes_unique = []
    for s in statutes:
        k = (s["statute_name"], s["section_number"])
        if k not in seen:
            seen.add(k)
            statutes_unique.append(s)
    hn = HEADNOTE.search(raw_text[:15000])
    headnotes = hn.group(1).strip() if hn else None
    pdf_links: List[str] = []
    doc_links: List[str] = []
    if html:
        soup = BeautifulSoup(html, "html.parser")
        base = source_meta.get("url") or ""
        for a in soup.find_all("a", href=True):
            href = urljoin(base, a["href"])
            if href.lower().endswith(".pdf") or "pdf" in a.get_text(" ", strip=True).lower():
                pdf_links.append(href)
            elif any(k in href.lower() for k in ("judgment", "judgement", "case", "detail")):
                doc_links.append(href)
    fields = {"citation": own[0] if own else None, "court": court, "year": year, "title": title, "judges": bench.judge_names, "content": raw_text}
    conf = score_confidence(fields)
    data = JudgmentExtraction(
        citations=own,
        case_title=title,
        court=court,
        judge_names=bench.judge_names,
        bench_size=bench.bench_size,
        bench_type=bench.bench_type,
        decision_date=ddate,
        year=year,
        full_text_candidate=raw_text,
        headnotes=headnotes,
        statutes_cited=statutes_unique,
        citations_cited=cited[:500],
        source_document_links=list(dict.fromkeys(doc_links))[:50],
        pdf_links=list(dict.fromkeys(pdf_links))[:50],
        field_evidence=evidence,
        extractor_confidence=conf,
    )
    out = data.model_dump(mode="json")
    out["_bench_conflict"] = bench.conflict
    return out


def extract_statute_deterministic(*, html: Optional[str], text: Optional[str], source_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    source_meta = source_meta or {}
    body = html or text or ""
    raw_text = text or (clean_html(html) if html else "")
    listed_title = source_meta.get("act_title") or source_meta.get("detail_title")
    if source_meta.get("source_name") == "PakistanCode" and listed_title and raw_text:
        return _extract_statute_by_contents(raw_text, listed_title, source_meta)
    source_url = str(source_meta.get("url") or "")
    target_name = str(listed_title or source_meta.get("statute_name") or "")
    from scraper.statute_quality.bundled_gazette import isolate_bundled_act

    isolation = isolate_bundled_act(body, target_name=target_name, source_url=source_url)
    if isolation.status == "isolated":
        body = isolation.text
        raw_text = isolation.text
    followup_split = False
    if isolation.status == "single" and raw_text:
        # AJK gazettes print "(ACT XXVIII OF 1995)" rather than the "ACT No."
        # headings handled above. Keep only the Act the target identifies.
        from scraper.statute_quality.bundled_act_guard import select_bundled_act

        selected, count = select_bundled_act(raw_text, target_name=target_name, source_url=source_url)
        if count > 1 and selected:
            body = selected
            raw_text = selected
            followup_split = True
    detected_name = source_meta.get("statute_name") or detect_statute_name(body, source_meta.get("url"))
    official_title = source_meta.get("act_title") or source_meta.get("detail_title")
    name = prefer_official_statute_title(detected_name, official_title)
    gazette_year: Optional[int] = None
    from scraper.parsers.assembly_pdf_sections import is_assembly_source, normalize_assembly_gazette_pdf_text

    if source_meta.get("source_name") in ("Senate", "AJKAssembly", "NationalAssembly"):
        from scraper.config import settings

        if settings.SSA_STATUTE_QUALITY_GAZETTE_HEADER and isolation.status != "unresolved":
            from scraper.statute_quality.gazette_header import extract_gazette_title_year

            gaz = extract_gazette_title_year(raw_text, source_name=source_meta.get("source_name"))
            if gaz:
                name, gazette_year = gaz
    if isolation.status == "isolated":
        name = prefer_official_statute_title(isolation.title or detected_name, official_title)
        if isolation.act_year is not None:
            gazette_year = isolation.act_year
    if is_assembly_source(source_meta.get("source_name")):
        body = normalize_assembly_gazette_pdf_text(body or "")
        raw_text = normalize_assembly_gazette_pdf_text(raw_text or "")
        from scraper.parsers.statute_parser import (
            SHALL_BE_CALLED_ACT_RE,
            _clean_called_act_title,
            _collapse_whitespace_flat,
            _is_plausible_act_title,
        )

        called = SHALL_BE_CALLED_ACT_RE.search(raw_text or "")
        official = _collapse_whitespace_flat(official_title or "")
        has_official = bool(official and _is_plausible_act_title(official))
        if called and not has_official:
            cleaned_title = _clean_called_act_title(called.group("title"), preamble=raw_text, repair_ocr=True)
            if _is_plausible_act_title(cleaned_title):
                name = cleaned_title
    from scraper.statute_quality.gok_multi_act_bleed import is_law_gok_source, truncate_at_second_act_heading

    unresolved = isolation.status == "unresolved"
    if unresolved and official_title:
        # The heading on the page may belong to a neighbouring Act. Keep the
        # listed title and do not take that neighbour's year.
        name = official_title
        gazette_year = None
    from scraper.statute_quality.bundled_gazette import (
        amendment_short_title_from_called_line,
        is_numeral_heading_name,
    )

    if not unresolved and is_numeral_heading_name(name or ""):
        # An ``Act No. … An Act`` line is the heading, not the short title.
        repaired = amendment_short_title_from_called_line(raw_text or "")
        if repaired:
            name = repaired
    if not unresolved and (source_meta.get("source_name") == "AJKAssembly" or is_law_gok_source(source_url)):
        body = truncate_at_second_act_heading(body or "", name)
        raw_text = truncate_at_second_act_heading(raw_text or "", name)
    from scraper.statute_quality.bundled_gazette import is_federal_gazette_source, strip_gazette_imprint_lines

    gazette_source = is_federal_gazette_source(source_url, source_meta.get("source_name"))
    if gazette_source and not unresolved:
        body = strip_gazette_imprint_lines(body or "")
        raw_text = strip_gazette_imprint_lines(raw_text or "")
    pab_amendment_label = ""
    pab_amended_upto = ""
    if not unresolved:
        from scraper.statute_quality.pab_consolidated import (
            amendment_label_from_source,
            consolidated_base_heading,
            is_pabalochistan_source,
        )

        if is_pabalochistan_source(source_url):
            # A consolidated reprint's first page names the base Act. The
            # listing row and the filename name the amending instrument.
            heading = consolidated_base_heading(raw_text or "")
            if heading is not None:
                name = heading.title
                gazette_year = heading.year
                pab_amendment_label = amendment_label_from_source(source_meta)
                pab_amended_upto = heading.marker
    assembly_name_unknown = ""
    if source_meta.get("source_name") in {"NationalAssembly", "Senate"}:
        from scraper.statute_quality.assembly_statute_title import apply_rejected_assembly_title

        # A body fragment or listing-chrome title is not the instrument. The
        # short-title clause, then the Act heading, replaces it before sections
        # are read. A name that is already a real instrument title is kept.
        name, gazette_year, assembly_name_unknown = apply_rejected_assembly_title(
            name=name,
            year=gazette_year,
            text=raw_text or "",
            listing_title=official_title if isinstance(official_title, str) else None,
            source_url=source_url,
        )
    sections = [] if unresolved else split_into_sections(body, name)
    from scraper.config import settings as _sq_settings

    if _sq_settings.SSA_STATUTE_QUALITY_SECTION_FILTER:
        from scraper.statute_quality.section_noise import filter_statute_quality_sections

        sections = filter_statute_quality_sections(sections, statute_name=name)
    if _sq_settings.SSA_STATUTE_QUALITY_ASSEMBLY_PARSER:
        from scraper.parsers.assembly_pdf_sections import (
            assembly_body_too_thin,
            clean_assembly_section_records,
            filter_assembly_pdf_sections,
            is_assembly_source,
        )

        if is_assembly_source(source_meta.get("source_name")):
            sections = filter_assembly_pdf_sections(sections)
            if assembly_body_too_thin(sections):
                sections = []
    if is_assembly_source(source_meta.get("source_name")):
        from scraper.parsers.assembly_pdf_sections import clean_assembly_section_records

        sections = clean_assembly_section_records(sections)
    evidence: Dict[str, str] = {}
    if unresolved:
        if isolation.marker_absent:
            evidence["bundled_gazette_marker_absent"] = "marker act is not in this pdf"
        evidence["bundled_gazette_unresolved"] = f"{isolation.segment_count} ACT No. boundaries"
    elif isolation.status == "isolated" and isolation.act_label:
        evidence["bundled_gazette_isolated"] = isolation.act_label
    elif followup_split:
        evidence["bundled_gazette_isolated"] = str(target_name or source_url)[:200]
    if name:
        evidence["statute_name"] = raw_text[:160]
    if assembly_name_unknown:
        evidence["name_unknown"] = assembly_name_unknown[:500]
    official = re.sub(r"\s+", " ", (official_title or "")).strip()
    name_norm = re.sub(r"\s+", " ", name or "").strip()
    if official and name_norm == official and not listed_title_supported_by_text(official, raw_text):
        evidence["listed_title_absent"] = official[:160]
    if pab_amendment_label:
        evidence["pab_amendment_label"] = pab_amendment_label
    if pab_amended_upto:
        evidence["pab_amended_upto"] = pab_amended_upto
    year: Optional[int] = gazette_year
    if year is None:
        m = re.search(r"\b(1[89]\d{2}|20\d{2})\b", name or "")
        if m:
            year = int(m.group(1))
            evidence["year_enacted"] = name
    stype = None
    mt = re.search(r"(?i)\b(act|ordinance|constitution|rules|regulations|order)\b", name or "")
    if mt:
        stype = mt.group(1).lower()
    from scraper.parsers.kpcode_sections import extract_kpcode_statute_sections, is_kpcode_statute_source
    from scraper.statute_quality_jurisdiction import resolve_statute_jurisdiction

    # A missing or Federal label is the statute column default. Provincial
    # assembly sources and pas.gov.pk keep the province. An act's own
    # "Sindh Act No." marker does too, but a federal source that only quotes
    # a provincial Act No. stays Federal. See resolve_statute_jurisdiction.
    act_no = source_meta.get("act_no")
    jurisdiction = resolve_statute_jurisdiction(
        source_name=source_meta.get("source_name"),
        source_url=source_meta.get("url"),
        detail_url=source_meta.get("detail_url"),
        explicit=source_meta.get("jurisdiction"),
        text=raw_text,
        act_no=act_no if isinstance(act_no, str) else None,
    )
    kpcode_sections = None
    if is_kpcode_statute_source(source_meta):
        kpcode_sections = extract_kpcode_statute_sections(html=html, text=raw_text, statute_name=name)
    if kpcode_sections is not None:
        sections = kpcode_sections
    if gazette_source:
        from scraper.statute_quality.bundled_gazette import prepare_gazette_sections
        from scraper.statute_quality.senate_integrity import is_gazette_non_act_title

        sections = [] if unresolved else prepare_gazette_sections(sections)
        if is_gazette_non_act_title(name or ""):
            sections = []
            evidence["gazette_chrome_title"] = (name or "")[:160]
    sec_models = []
    for s in sections:
        txt = s.get("section_text") or ""
        sec_models.append(
            {
                "statute_name": name,
                "short_name": None,
                "section_number": s.get("section_number"),
                "section_title": (s.get("section_title") or None),
                "section_text": txt,
                "chapter": s.get("chapter"),
                "year_enacted": year,
                "effective_from": None,
                "effective_to": None,
                "amending_instrument": _amending_footnote(txt),
                "jurisdiction": jurisdiction,
                "field_evidence": {"section_number": txt[:120]} if txt else {},
                "extractor_confidence": 0.9 if s.get("section_number") and len(txt) > 20 else 0.4,
            }
        )
    conf = 0.9 if (name and len(sec_models) >= 3) else (0.6 if sec_models else 0.2)
    data = StatuteExtraction(
        statute_name=name,
        short_name=None,
        jurisdiction=jurisdiction,
        year_enacted=year,
        statute_type=stype,
        sections=sec_models,
        field_evidence=evidence,
        extractor_confidence=conf,
    )
    return data.model_dump(mode="json")


def _extract_statute_by_contents(raw_text: str, listed_title: str, source_meta: Dict[str, Any]) -> Dict[str, Any]:
    """PakistanCode: read the statute against its own table of contents (scraper/parsers/statute_contents.py).
    The name is the official listing title; the verdict of the contents check travels in
    field_evidence["contents_check"] and promotion admits only a "verified" statute."""
    from scraper.parsers.statute_contents import read_statute

    result = read_statute(raw_text, listed_title)
    report = result["verification"]
    name = result["statute_name"]
    year = None
    m = re.search(r"\b(1[89]\d{2}|20\d{2})\b", name or "")
    if m:
        year = int(m.group(1))
    mt = re.search(r"(?i)\b(act|ordinance|constitution|rules|regulations|order)\b", name or "")
    from scraper.statute_quality_jurisdiction import resolve_statute_jurisdiction

    act_no = source_meta.get("act_no")
    jurisdiction = resolve_statute_jurisdiction(
        source_name=source_meta.get("source_name"),
        source_url=source_meta.get("url"),
        detail_url=source_meta.get("detail_url"),
        explicit=source_meta.get("jurisdiction"),
        text=raw_text,
        act_no=act_no if isinstance(act_no, str) else None,
    ) or "Federal"
    sections = []
    for sec in result["sections"]:
        if sec.get("omitted"):
            continue
        txt = sec.get("section_text") or ""
        sections.append(
            {
                "statute_name": name,
                "short_name": None,
                "section_number": sec["section_number"],
                "section_title": sec.get("section_title") or None,
                "section_text": txt,
                "chapter": None,
                "year_enacted": year,
                "effective_from": None,
                "effective_to": None,
                "amending_instrument": _amending_footnote(txt),
                "jurisdiction": jurisdiction,
                "field_evidence": {"section_number": txt[:120]} if txt else {},
                "extractor_confidence": 0.95 if report["verified"] else 0.3,
            }
        )
    expected = report["listed"] - report["omitted"] if report["method"] == "contents" else report["found"]
    if report["verified"]:
        verdict = f"verified ({report['method']}): {report['found']} of {expected} sections, title matches the document"
    else:
        verdict = f"failed ({report['method']}): {report.get('reason') or 'unverified'}"
    evidence = {"statute_name": (raw_text or "")[:160], "contents_check": verdict[:500]}
    if report.get("status"):
        evidence["listing_status"] = report["status"]
    data = StatuteExtraction(
        statute_name=name,
        short_name=None,
        jurisdiction=jurisdiction,
        year_enacted=year,
        statute_type=mt.group(1).lower() if mt else None,
        sections=sections,
        field_evidence=evidence,
        extractor_confidence=0.95 if report["verified"] else 0.2,
    )
    return data.model_dump(mode="json")


AMENDING = re.compile(r"(?i)(?:subs(?:tituted)?|ins(?:erted)?|added|omitted|amended)\s+by\s+([^.;\n]{4,120}?(?:act|ordinance|order)[^.;\n]{0,60})")


def _amending_footnote(text: str) -> Optional[str]:
    m = AMENDING.search(text or "")
    return m.group(0).strip() if m else None


def extract_instrument_deterministic(*, html: Optional[str], text: Optional[str], source_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    source_meta = source_meta or {}
    raw_text = text or (clean_html(html) if html else "")
    head = raw_text[:4000]
    evidence: Dict[str, str] = {}
    itype = None
    mt = INSTRUMENT_TYPE.search(head)
    if mt:
        token = mt.group(1).lower().replace(".", "")
        itype = {"amendment act": "amendment", "sro": "notification", "gazette": "gazette_notice"}.get(token, token)
        evidence["type"] = head[max(0, mt.start() - 40) : mt.end() + 40].strip()
    number = None
    mn = INSTRUMENT_NUMBER.search(head)
    if mn:
        number = mn.group(1) + (f" of {mn.group(2)}" if mn.group(2) else "")
        evidence["number"] = mn.group(0)
    d, dev = decision_date_from_text(head)
    if dev:
        evidence["date"] = dev
    title = None
    for line in head.split("\n"):
        line = line.strip()
        if 10 < len(line) < 300 and re.search(r"(?i)\b(act|ordinance|rules|regulations|notification|bill)\b", line):
            title = line
            evidence["title"] = line
            break
    gz = GAZETTE_REF.search(raw_text)
    affected = None
    aff_secs: List[str] = []
    ma = re.search(r"(?i)(?:amendment(?:s)? (?:to|of|in) the|in the)\s+([A-Z][A-Za-z ,]{3,120}?(?:Act|Ordinance|Code)[, ]*\d{4})", raw_text[:20000])
    if ma:
        affected = ma.group(1).strip(" ,")
        evidence["affected_statute"] = ma.group(0)
    citation_mentions = extract_instrument_mentions(raw_text[:50000])
    statute_mentions = extract_statute_mentions(raw_text[:50000])
    for s in statute_mentions:
        sec = s.get("section_number")
        if sec:
            aff_secs.append(str(sec))
        if affected is None and s.get("canonical_statute_name"):
            affected = str(s.get("canonical_statute_name"))
            evidence.setdefault("affected_statute", s.get("raw", "")[:200])
    if affected:
        affected = canonicalise_statute_name(affected) or affected
    if not number and citation_mentions:
        first = citation_mentions[0]
        if first.get("normalized"):
            number = str(first["normalized"])
            evidence.setdefault("number", first.get("raw", "")[:120])
    for s in extract_statutes(raw_text[:50000]):
        sec = s.get("section") or s.get("article")
        if sec:
            aff_secs.append(str(sec))
    conf = 0.85 if (itype and (number or title)) else 0.4
    data = InstrumentExtraction(
        type=itype,
        number=number,
        date=d,
        title=title,
        gazette_ref=gz.group(0).strip() if gz else None,
        full_text=raw_text,
        affected_statute=affected,
        affected_sections=list(dict.fromkeys(aff_secs))[:200],
        citation_mentions=citation_mentions[:200],
        statute_mentions=statute_mentions[:300],
        field_evidence=evidence,
        extractor_confidence=conf,
    )
    return data.model_dump(mode="json")


DASHBOARD_AJAX_ROW_SELECTOR = "#rightmenu table tr"


def enrich_dashboard_result_layout(result_layout: Dict[str, Any], limits: Dict[str, Any]) -> Dict[str, Any]:
    """Dashboard Citation Search POSTs results into #rightmenu; grid walk still uses #archivedpatientGrid."""
    layout = dict(result_layout or {})
    if (limits or {}).get("dashboard_citation_fields"):
        layout.setdefault("dashboard_row_selector", DASHBOARD_AJAX_ROW_SELECTOR)
    return layout


def _effective_result_row_selector(soup: BeautifulSoup, search_map: Dict[str, Any]) -> tuple[str, Dict[str, int]]:
    """Pick a row selector that matches rendered rows (dashboard AJAX vs full CitationSearch grid)."""
    layout = search_map.get("result_layout") or {}
    limits = search_map.get("limits") or {}
    cols = dict(layout.get("columns") or {})
    primary = layout.get("row_selector") or "table tr"
    candidates: List[str] = [primary]
    if limits.get("dashboard_citation_fields"):
        candidates.append(str(layout.get("dashboard_row_selector") or DASHBOARD_AJAX_ROW_SELECTOR))
        candidates.append(DASHBOARD_AJAX_ROW_SELECTOR)
    seen: set[str] = set()
    for sel in candidates:
        if not sel or sel in seen:
            continue
        seen.add(sel)
        try:
            hits = soup.select(sel)
        except Exception:
            continue
        data_rows = [tr for tr in hits if tr.find("td")]
        if data_rows:
            return sel, cols
    if soup.select("#rightmenu table tr td"):
        return DASHBOARD_AJAX_ROW_SELECTOR, {}
    return primary, cols


def extract_result_rows_deterministic(*, html: str, search_map: Optional[Dict[str, Any]] = None, base_url: str = "") -> Dict[str, Any]:
    """Parse a result table using the stored search map (selectors and column indexes), or fall back to
    generic table introspection. Every row needs at least a citation or a detail/PDF link."""
    soup = BeautifulSoup(html or "", "html.parser")
    search_map = search_map or {}
    layout = search_map.get("result_layout") or {}
    row_sel, cols = _effective_result_row_selector(soup, search_map)
    link_sel = layout.get("detail_link_selector")
    rows_out = []
    for tr in soup.select(row_sel):
        cells = tr.find_all(["td", "th"])
        if not cells or tr.find("th") and not tr.find("td"):
            continue
        texts = [c.get_text(" ", strip=True) for c in cells]
        row: Dict[str, Any] = {"citation": None, "title": None, "court": None, "date": None, "detail_url": None, "pdf_url": None, "case_id": None}
        if cols:
            for k in ("citation", "title", "court", "date"):
                idx = cols.get(k)
                if isinstance(idx, int) and idx < len(texts):
                    row[k] = texts[idx] or None
        else:
            for t in texts:
                if extract_citations(t) and not row["citation"]:
                    row["citation"] = normalise_citation(extract_citations(t)[0]["raw"])
                elif TITLE_INLINE.search(t) and not row["title"]:
                    row["title"] = t
            if not row["title"] and len(texts) > 1:
                row["title"] = texts[1]
            if len(texts) > 2 and not row["court"]:
                row["court"] = texts[2]
        anchors = tr.select(link_sel) if link_sel else tr.find_all("a", href=True)
        for a in anchors:
            href = urljoin(base_url, a.get("href", ""))
            if href.lower().endswith(".pdf"):
                row["pdf_url"] = row["pdf_url"] or href
            else:
                row["detail_url"] = row["detail_url"] or href
        if not row["detail_url"]:
            read_control = tr.select_one("input.courtWiseSearchBtn[casetypeid], .courtWiseSearchBtn[casetypeid], [casetypeid]")
            case_type_id = (read_control.get("casetypeid") or "").strip() if read_control else ""
            if not case_type_id:
                m_case = re.search(r"casetypeid\s*=\s*['\"]?([^'\"\s>]+)", str(tr), flags=re.IGNORECASE)
                if m_case:
                    case_type_id = m_case.group(1).strip()
            if case_type_id:
                parsed = urlsplit(base_url or "")
                origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
                row["detail_url"] = f"{origin}/Login/ReferenceCaseLawSearch?CaseName={quote(case_type_id)}&court=&Row=0&bookName=undefined"
        m = re.search(r"\b(\d{4}[A-Z]{1,3}\d{2,})\b", tr.decode())
        if m:
            row["case_id"] = m.group(1)
        if row["citation"] and not extract_citations(row["citation"]):
            row["citation"] = row["citation"] or None
        if row["citation"] or row["detail_url"] or row["pdf_url"] or row["case_id"]:
            rows_out.append(row)
    next_page = None
    pag = (search_map.get("pagination") or {}).get("next_selector")
    nxt = soup.select_one(pag) if pag else soup.find("a", string=re.compile(r"(?i)^\s*(next|›|»|>)\s*$"))
    if nxt and nxt.get("href"):
        next_page = urljoin(base_url, nxt["href"])
    page_no = None
    mp = re.search(r"(?i)page\s+(\d+)", soup.get_text(" ", strip=True)[:3000])
    if mp:
        page_no = int(mp.group(1))
    total = None
    mtot = re.search(r"(?i)(\d[\d,]*)\s+(?:results?|records?|cases?)\s+found", soup.get_text(" ", strip=True)[:3000])
    if mtot:
        total = int(mtot.group(1).replace(",", ""))
    data = SearchResultExtraction(result_rows=rows_out, next_page=next_page, page_number=page_no, total_results_if_shown=total, field_evidence={"result_rows": f"{len(rows_out)} rows via {row_sel}"}, extractor_confidence=0.95 if rows_out else 0.3)
    return data.model_dump(mode="json")


ROLE_HINTS = {
    "reporter": ("book", "journal", "reporter", "law_report"),
    "year": ("year",),
    "citation": ("citation_no", "cite_no", "citationnumber"),
    "page": ("page", "pg"),
    "court": ("court",),
    "category": ("category",),
    "statute": ("statute", "act", "law"),
    "section": ("section", "sec"),
    "keyword": ("keyword", "search", "q", "party", "text", "query", "words"),
    "judge": ("judge",),
}


def _control_descriptor(el) -> str:
    """Text that a person sees when identifying a form control."""
    bits = [
        el.get("name", ""),
        el.get("id", ""),
        el.get("aria-label", ""),
        el.attrs.get("place" + "holder", ""),
        el.get("title", ""),
    ]
    if el.get("id"):
        label = el.find_parent("form")
        if label:
            explicit = label.find("label", attrs={"for": el["id"]})
            if explicit:
                bits.append(explicit.get_text(" ", strip=True))
    return " ".join(str(bit) for bit in bits if bit).lower()


def _field_kind(el) -> Optional[str]:
    """Return a submission-safe control kind, never a control from a results filter."""
    tag = el.name
    input_type = (el.get("type") or ("select" if tag == "select" else "text")).lower()
    if el.has_attr("disabled") or el.has_attr("readonly"):
        return None
    if tag == "select":
        return "select"
    if tag == "textarea":
        return "text"
    if tag == "button" or input_type in ("submit", "button"):
        return "submit"
    if input_type in ("text", "search", "number", "date", "email", "tel", "url", "password", "checkbox", "radio"):
        return input_type if input_type in ("checkbox", "radio") else "text"
    return None


def _form_controls(form):
    """Controls owned by `form`, including HTML5 controls referenced with `form=`."""
    controls = list(form.find_all(["input", "select", "textarea", "button"]))
    form_id = form.get("id")
    if form_id:
        for control in form.find_all_previous(["input", "select", "textarea", "button"], attrs={"form": form_id}):
            if control not in controls:
                controls.append(control)
        for control in form.find_all_next(["input", "select", "textarea", "button"], attrs={"form": form_id}):
            if control not in controls:
                controls.append(control)
    return controls


# Live /Login/Check dashboard Citation Search panel (formless AJAX controls).
# layoutScript.js POSTs these to /Login/CitationSearch — they are not inside a <form>.
_DASHBOARD_CITATION_ROLES = {
    "Citation_Category_Search_dropdown": "reporter",
    "Citation_Year_Search_input": "year",
    "Citation_Court_Search_input": "court",
    "Citation_Code_Or_Page_Search_input": "page",
    "Citation_Judge_Search_input": "judge",
    "Citation_Party_Search_input": "party",
}


def search_map_uses_dashboard_citation_panel(search_map: Dict[str, Any]) -> bool:
    """True when Playwright must reveal the /Login/Check Citation Search tab before filling controls."""
    fields = search_map.get("fields") or {}
    markers = set(_DASHBOARD_CITATION_ROLES.keys())
    # Role entries are dicts; the map record also keeps every field under "_all" as a list of dicts
    # (scraper/tasks/search_map.build_map_record), which once crashed the search harvest here.
    entries = []
    for value in (fields.values() if isinstance(fields, dict) else fields):
        entries.extend(value if isinstance(value, list) else [value])
    for field in entries:
        sel = str(field.get("selector") or "") if isinstance(field, dict) else ""
        if any(marker in sel for marker in markers):
            return True
    return False


def _dashboard_citation_controls(soup: BeautifulSoup):
    """Map the authenticated dashboard Citation Search panel into field descriptors."""
    fields = []
    for control_id, role in _DASHBOARD_CITATION_ROLES.items():
        el = soup.find(id=control_id)
        if el is None:
            continue
        kind = _field_kind(el)
        if kind is None:
            continue
        option_els = el.find_all("option") if el.name == "select" else []
        options = [o.get("value") or o.get_text(strip=True) for o in option_els]
        option_labels = [
            [str(o.get("value") if o.get("value") is not None else o.get_text(strip=True)), o.get_text(" ", strip=True)]
            for o in option_els
        ][:200]
        fields.append(
            {
                "name": control_id,
                "selector": f"#{control_id}",
                "kind": kind,
                "options": [str(o) for o in options][:200],
                "option_labels": option_labels,
                "role": role,
            }
        )
    if not fields:
        return []
    submit = soup.select_one("button.Citation_Search_btn") or soup.select_one(".Citation_Search_btn")
    if submit is not None:
        fields.append(
            {
                "name": submit.get("name") or "Citation_Search_btn",
                "selector": "button.Citation_Search_btn, .Citation_Search_btn",
                "kind": "submit",
                "options": [],
                "option_labels": [],
                "role": "submit",
            }
        )
    return fields


def _search_form(soup: BeautifulSoup):
    """Return the actual CitationSearch query form, never generic grid/filter chrome."""
    candidates = []
    for form in soup.find_all("form"):
        identity = " ".join(
            str(form.get(key, "")) for key in ("id", "name", "action", "class")
        ).lower()
        controls = _form_controls(form)
        usable_fields = [control for control in controls if _field_kind(control) not in (None, "submit")]
        # PLS query submissions target CitationSearch. Requiring that explicit identity is
        # intentionally stricter than accepting a form merely because it has "search" in a
        # class/name: DataTables and result grids commonly use that wording for filters.
        if "citationsearch" in identity and usable_fields:
            candidates.append((form, controls))
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda candidate: (
            5 if any(_field_kind(control) == "submit" for control in candidate[1]) else 0
        ) + min(len(candidate[1]), 5),
    )[0]


def _has_archived_patient_grid(soup: BeautifulSoup) -> bool:
    for el in soup.find_all(id=True):
        if re.search(r"archivedpatientgrid", str(el.get("id") or ""), re.IGNORECASE):
            return True
    return False


def _has_logout_link(soup: BeautifulSoup) -> bool:
    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").lower()
        if "logout" in href or "logoff" in href:
            return True
        text = anchor.get_text(" ", strip=True).lower()
        if "log off" in text or "sign out" in text:
            return True
    return False


def _surface_classification(soup: BeautifulSoup, form) -> str:
    if form is not None:
        return "query_form"
    if soup.find(id="Citation_Category_Search_dropdown") is not None and soup.find(id="Citation_Year_Search_input") is not None:
        return "query_form"
    if _has_archived_patient_grid(soup):
        return "grid_surface_no_query_form"
    controls = soup.find_all(["input", "select", "textarea", "button"])
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if (soup.find("table") is not None and controls) or re.search(r"\bcitation\s*search\b", title, re.IGNORECASE):
        return "grid_surface_no_query_form"
    return "no_query_form"


def _css_selector(el) -> str:
    if el.get("id"):
        return f"#{el['id']}"
    if el.get("name"):
        return f'{el.name}[name="{el["name"]}"]'
    return el.name


def introspect_search_form(html: str) -> Dict[str, Any]:
    """Deterministic search-form introspection (Step 0). Returns a SearchFormMapExtraction dict."""
    soup = BeautifulSoup(html or "", "html.parser")
    fields = []
    form = _search_form(soup)
    surface = _surface_classification(soup, form)
    for el in _form_controls(form) if form else []:
        name = el.get("name") or el.get("id")
        if not name:
            continue
        kind = _field_kind(el)
        if kind is None:
            continue
        option_els = el.find_all("option") if el.name == "select" else []
        options = [o.get("value") or o.get_text(strip=True) for o in option_els]
        option_labels = [[str(o.get("value") if o.get("value") is not None else o.get_text(strip=True)), o.get_text(" ", strip=True)] for o in option_els][:200]
        role = None
        low = _control_descriptor(el)
        for r, hints in ROLE_HINTS.items():
            if any(h in low for h in hints):
                role = r
                break
        if kind == "submit":
            role = "submit"
        selector = _css_selector(el)
        fields.append({"name": name, "selector": selector, "kind": kind, "options": [str(o) for o in options][:200], "option_labels": option_labels, "role": role})
    # Authenticated /Login/Check dashboard: Citation Search is a formless AJAX panel.
    if not fields:
        dash = _dashboard_citation_controls(soup)
        if dash:
            fields = dash
            surface = "query_form"
    tables = soup.find_all("table")
    def table_score(table) -> int:
        headers = " ".join(th.get_text(" ", strip=True).lower() for th in table.find_all("th"))
        attrs = " ".join(str(table.get(key, "")) for key in ("id", "class")).lower()
        return (
            sum(5 for token in ("citation", "title", "court", "date") if token in headers)
            + (3 if any(table.find_all("td")) else 0)
            + (2 if any(token in attrs for token in ("result", "citation", "grid")) else 0)
        )
    table = max(tables, key=table_score) if tables else None
    row_sel = None
    columns: Dict[str, int] = {}
    if table:
        tid = table.get("id")
        row_sel = f"table#{tid} tr" if tid else "table tr"
        headers = [th.get_text(" ", strip=True).lower() for th in table.find_all("th")]
        for i, h in enumerate(headers):
            for k in ("citation", "title", "court", "date"):
                if k in h and k not in columns:
                    columns[k] = i
    nxt = soup.find("a", string=re.compile(r"(?i)^\s*(next|›|»|>)\s*$"))
    next_sel = None
    if nxt:
        next_sel = f"a#{nxt.get('id')}" if nxt.get("id") else ("a." + ".".join(nxt.get("class")) if nxt.get("class") else "a[rel=next]")
    data = SearchFormMapExtraction(fields=fields, result_row_selector=row_sel, result_columns=columns, pagination_next_selector=next_sel, page_size=None, detail_link_selector="a[href]" if table else None, extractor_confidence=0.9 if fields else 0.2)
    result = data.model_dump(mode="json")
    result["surface"] = surface
    return result
