"""Pure helpers for PakistanLawSite search-driven gap harvest (planner, splitter, accounting)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote

logger = logging.getLogger(__name__)

from scraper.config import KNOWN_REPORTERS
from scraper.keys import fit_key
from scraper.parsers.citation_extractor import normalise_citation
from scraper.pls_quality_guards import SHORT_TEXT_MIN_CHARS

_QUERY_KEY_ORDER = ("reporter", "year", "month", "court", "bench", "party_initial", "category", "keyword", "judge", "party", "statute", "section", "citation", "page_from", "page_to")

_ALPHA_KEYWORD_SPLITS = [chr(c) for c in range(ord("a"), ord("z") + 1)]


def normalize_query_json(query: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in query.items():
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        if key in ("year", "month", "page_from", "page_to"):
            out[key] = int(text)
        else:
            out[key] = text
    return out


SEARCH_HARVEST_SLOTS = (1, 2)


def normalise_reporter(reporter: Any) -> str:
    """A reporter name compared without case, spaces or dots: "P.Cr.L.J." and "PCrLJ" are one reporter."""
    return re.sub(r"[\s.]", "", str(reporter or "")).upper()


def slot1_reporter_share(csv: Optional[str]) -> FrozenSet[str]:
    """Login slot 1's reporters (PLS_SEARCH_HARVEST_SLOT1_REPORTERS), normalised. Slot 2 has everything else."""
    return frozenset(n for n in (normalise_reporter(p) for p in str(csv or "").split(",")) if n)


def search_harvest_slot_for(query_json: Dict[str, Any], slot1_share: FrozenSet[str]) -> int:
    """The login slot whose share holds a ledger row: slot 1 for its listed reporters, slot 2 for every other
    reporter and for rows with no reporter, so each row belongs to exactly one slot (handbook R3.1)."""
    return 1 if normalise_reporter((query_json or {}).get("reporter")) in slot1_share else 2


def citation_backlog_slot(query_key: str, slots: Sequence[int] = SEARCH_HARVEST_SLOTS) -> int:
    """Login slot that may claim a citation-only ledger row.

    Reporter rows stay on the reporter share. A citation lookup has no reporter, and its
    slot column stays NULL until a tick takes it, so the logins split that backlog with
    the first byte of md5(query_key). The claim SQL uses the same byte.
    """
    width = len(slots)
    if width <= 0:
        raise ValueError("citation backlog slots are empty")
    first = hashlib.md5(str(query_key).encode("utf-8")).digest()[0]
    return int(slots[first % width])


def make_query_key(query_json: Dict[str, Any]) -> str:
    normalized = normalize_query_json(query_json)
    parts = [f"{key}={normalized[key]}" for key in _QUERY_KEY_ORDER if key in normalized]
    if not parts:
        digest = hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()[:16]
        return f"search:empty:{digest}"
    return fit_key("search:" + "|".join(parts))


def reporters_for_plan(
    *,
    subscribed: Sequence[str],
    map_reporters: Sequence[str],
    fallback: Sequence[str] = KNOWN_REPORTERS,
) -> List[str]:
    if subscribed:
        return list(subscribed)
    if map_reporters:
        return list(map_reporters)
    return list(fallback)


def years_for_plan(earliest_year: int, current_year: int) -> List[int]:
    if earliest_year <= 0:
        earliest_year = current_year
    start = min(current_year, earliest_year)
    end = max(current_year, earliest_year)
    return list(range(end, start - 1, -1))


# First year each journal is known to cover on the PLS Citation Search list.
# PLD, SCMR and CLC are the years named by the 2026-12-05 harvest audit.
# PCrLJ's first printed volume is 1968. PLC's first volumes are the mid-1970s.
# PLC (C.S.) is in print by 1990 (a stored citation is 1990 PLC (CS) 733); 1980
# is a decade earlier so a late guess cannot skip the 1980s. MLD (Monthly Law
# Digest) starts in 1981. PLJ starts in 1973. YLR (1999), CLD (2002), PTD
# (1959), GBLR (2010), NLR (1981) and KLR (1982) are the first volumes in the
# Bluebook Pakistan table and the Lahore High Court library catalogue; seeding
# those from 1947 queued a page of empty years. A reporter that is not listed
# uses DEFAULT_REPORTER_EARLIEST_YEAR (1947) unless PLS_REPORTER_EARLIEST_YEARS
# or the search map's limits.reporter_earliest_years overrides it.
REPORTER_EARLIEST_YEARS = {
    "PLD": 1947,
    "SCMR": 1968,
    "CLC": 1979,
    "PCrLJ": 1968,
    "PLC": 1975,
    "PLC(CS)": 1980,
    "MLD": 1981,
    "PLJ": 1973,
    # First volumes from the Bluebook Pakistan table (T2) and the LHC library
    # catalogue. Seeding these from 1947 queued a page of empty years each.
    "YLR": 1999,
    "CLD": 2002,
    "PTD": 1959,
    "GBLR": 2010,
    "NLR": 1981,
    "KLR": 1982,
}
DEFAULT_REPORTER_EARLIEST_YEAR = 1947
# Years before this stay behind the 1990-current band. Production's
# PLS_EARLIEST_YEAR is 1990; when that setting is unset the same band is kept
# so a 1947 backfill cannot pass unfinished 1990-current rows.
SEARCH_HARVEST_PRIORITY_FRONTIER_YEAR = 1990
IN_FRONTIER_PRIORITY_BASE = 100
PRE_FRONTIER_PRIORITY_BASE = 10_000
_PAUSE_ERROR_RE = re.compile(
    r"pages_per_(?:hour|day)|pacing budget|login required|rss \d+ mib >= hard limit|\bpaused\b",
    re.IGNORECASE,
)
_ZERO_RESULT_PAGE_RE = re.compile(
    r"no\s+more\s+result\s+found\s+on\s+your\s+search|no\s+records?\s+found|no\s+results?\s+found|\b0\s+results?\b",
    re.IGNORECASE,
)
_REQUEUE_STATUSES = frozenset({"failed", "paused", "pending", "split"})
PARENT_WALK_CURSOR_KEY = "harvest_parent_walk"
PARENT_WALK_DONE_CURSOR_KEY = "harvest_parent_walk_done"
# Page the last capped walk reached. The next arm continues there instead of page 1.
PARENT_WALK_RESUME_KEY = "harvest_parent_walk_resume"
# ISO time of an exempt gap-0 claim. The window budget counts this after the row
# is done and after the operator flag has been consumed.
GAP0_EXEMPT_CLAIM_AT_KEY = "harvest_gap0_exempt_at"
# A split parent's children are finished when every one of these statuses is set.
# failed and pending are not finished: those children still have work.
_FINISHED_CHILD_STATUSES = frozenset({"done", "done_unlinked", "skipped"})
_EXHAUSTED_ERROR_RE = re.compile(r"exhausted", re.I)


def _reporter_year_key(reporter: Any) -> str:
    key = normalise_reporter(reporter)
    if key in {"PLCCS", "PLC_CS"}:
        return "PLC(CS)"
    return key


def _builtin_earliest_years() -> Dict[str, int]:
    return {_reporter_year_key(name): int(year) for name, year in REPORTER_EARLIEST_YEARS.items()}


def _year_overrides(raw: Optional[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for name, year in (raw or {}).items():
        text = str(year).strip()
        if not text or not text.lstrip("-").isdigit():
            continue
        value = int(text)
        if value <= 0:
            continue
        out[_reporter_year_key(name)] = value
    return out


def reporter_start_year(
    reporter: Any,
    *,
    overrides: Optional[Dict[str, Any]] = None,
    search_map: Optional[Dict[str, Any]] = None,
    default: int = DEFAULT_REPORTER_EARLIEST_YEAR,
) -> int:
    """Earliest year to queue for one reporter. Env overrides beat the search map, which beats the built-in floor."""
    key = _reporter_year_key(reporter)
    env_years = _year_overrides(overrides)
    if key in env_years:
        return env_years[key]
    limits = (search_map or {}).get("limits") or {}
    mapped = _year_overrides(limits.get("reporter_earliest_years") if isinstance(limits, dict) else None)
    if key in mapped:
        return mapped[key]
    builtin = _builtin_earliest_years()
    if key in builtin:
        return builtin[key]
    floor = int(default or 0)
    return floor if floor > 0 else DEFAULT_REPORTER_EARLIEST_YEAR


def priority_frontier_year(configured_earliest: int) -> int:
    """The firm's current harvest floor. Years before it are the lower-priority backfill."""
    year = int(configured_earliest or 0)
    if year <= 0:
        return SEARCH_HARVEST_PRIORITY_FRONTIER_YEAR
    return year


def base_query_priority(year: int, current_year: int, frontier_year: int) -> int:
    """Lower numbers are claimed first. Every pre-frontier year sorts after every frontier year."""
    year = int(year)
    current_year = int(current_year)
    frontier_year = int(frontier_year)
    if year >= frontier_year:
        return IN_FRONTIER_PRIORITY_BASE + max(0, current_year - year)
    return PRE_FRONTIER_PRIORITY_BASE + (frontier_year - year)


def iter_reporter_year_plan(
    reporters: Sequence[str],
    current_year: int,
    *,
    search_map: Optional[Dict[str, Any]] = None,
    overrides: Optional[Dict[str, Any]] = None,
    default_year: int = DEFAULT_REPORTER_EARLIEST_YEAR,
) -> Iterable[Dict[str, Any]]:
    """Reporter × year queries from each reporter's own start year through the current year, newest first."""
    for reporter in reporters:
        rep = str(reporter).strip()
        if not rep:
            continue
        start = reporter_start_year(rep, overrides=overrides, search_map=search_map, default=default_year)
        years = years_for_plan(start, int(current_year))
        yield from iter_base_plan_queries([rep], years)


def page_reports_zero_results(html: Optional[str]) -> bool:
    """True when the search page itself says the query matched nothing."""
    return bool(_ZERO_RESULT_PAGE_RE.search(html or ""))


def counts_reconcile_for_done(*, site_total: Optional[int], rows_seen: int, rows_known: int) -> bool:
    """A query is done only when the fetched rows equal the known rows and meet the site total.

    Soft-M2 (#408): an unknown total, a short fetch, or fetched rows that are not
    yet known must not be marked done. A year the site lists as empty reconciles
    as site_total=0, rows_seen=0, rows_known=0.
    """
    seen = int(rows_seen or 0)
    known = int(rows_known or 0)
    if site_total is None:
        return False
    total = int(site_total)
    if seen != known:
        return False
    return seen >= total


def is_paused_harvest_error(last_error: Optional[str]) -> bool:
    """True when a ledger error is a rate-limit, login, or memory pause, not a harvest failure."""
    if not last_error:
        return False
    return bool(_PAUSE_ERROR_RE.search(str(last_error)))


def children_all_finished(statuses: Iterable[str]) -> bool:
    """True when there is at least one child and every child is done or skipped.

    A failed or pending child is not finished. The parent stays split and that
    child is requeued, which is the case a mixed split already handled.
    """
    found = [str(status or "").strip().lower() for status in statuses]
    return bool(found) and all(status in _FINISHED_CHILD_STATUSES for status in found)


_NARROWING_QUERY_KEYS = frozenset({
    "month",
    "court",
    "bench",
    "party_initial",
    "category",
    "keyword",
    "judge",
    "party",
    "statute",
    "section",
    "citation",
    "page_from",
    "page_to",
})


def is_base_reporter_year_query(query: Optional[Dict[str, Any]]) -> bool:
    """True for a reporter-year search with no court, month, keyword, or other slice.

    A year-wide citation count covers this query. It does not cover a child that
    was split by court or keyword: those rows are only a slice of the year.
    """
    body = query or {}
    if not str(body.get("reporter") or "").strip():
        return False
    if body.get("year") in (None, ""):
        return False
    for key in _NARROWING_QUERY_KEYS:
        value = body.get(key)
        if value not in (None, "", []):
            return False
    return True


def parent_walk_cursor_state(cursor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Walk flags that must survive a page-cursor rebuild.

    The next-page cursor is rebuilt from gap diagnostics. Dropping the walk flag
    there makes page 2 count known rows again and skip the short-walk stop.
    """
    body = dict(cursor or {})
    kept: Dict[str, Any] = {}
    if body.get(PARENT_WALK_CURSOR_KEY):
        kept[PARENT_WALK_CURSOR_KEY] = True
    if body.get(PARENT_WALK_DONE_CURSOR_KEY):
        kept[PARENT_WALK_DONE_CURSOR_KEY] = True
    resume = body.get(PARENT_WALK_RESUME_KEY)
    if isinstance(resume, dict) and resume:
        kept[PARENT_WALK_RESUME_KEY] = dict(resume)
    return kept


def attempts_exhausted_error(last_error: Optional[str]) -> bool:
    """A failed row the lease reclaim or the cap path already gave up on.

    'harvest attempts exhausted after stale in_progress lease' and
    'capped at N results and no narrower dimension left to split on (exhausted)'
    both match. Flipping those rows to pending without a parent walk puts them
    straight back on the same exhausted path.
    """
    return bool(_EXHAUSTED_ERROR_RE.search(last_error or ""))


def parse_requeue_statuses(text: str) -> Set[str]:
    statuses = {part.strip().lower() for part in str(text or "").split(",") if part.strip()}
    unknown = statuses - _REQUEUE_STATUSES
    if unknown:
        raise ValueError(f"unknown requeue status: {', '.join(sorted(unknown))}")
    if not statuses:
        raise ValueError("requeue status is empty")
    return statuses


def parse_requeue_years(text: str) -> Set[int]:
    """'2017-2026' or '2017,2019' or a mix of both."""
    years: Set[int] = set()
    for part in str(text or "").split(","):
        piece = part.strip()
        if not piece:
            continue
        if "-" in piece:
            left, right = piece.split("-", 1)
            start, end = int(left), int(right)
            if start > end:
                start, end = end, start
            years.update(range(start, end + 1))
        else:
            years.add(int(piece))
    if not years:
        raise ValueError("requeue years are empty")
    return years


def iter_base_plan_queries(
    reporters: Sequence[str],
    years: Sequence[int],
    *,
    courts: Optional[Sequence[Optional[str]]] = None,
    keywords: Optional[Sequence[Optional[str]]] = None,
) -> Iterable[Dict[str, Any]]:
    """Generate systematic (reporter × year × optional court × optional keyword) queries."""
    court_values = list(courts) if courts is not None else [None]
    keyword_values = list(keywords) if keywords is not None else [None]
    for reporter in reporters:
        rep = str(reporter).strip()
        if not rep:
            continue
        for year in years:
            for court in court_values:
                for keyword in keyword_values:
                    q: Dict[str, Any] = {"reporter": rep, "year": int(year)}
                    if court:
                        q["court"] = str(court)
                    if keyword:
                        q["keyword"] = str(keyword)
                    yield normalize_query_json(q)


def _harvest_fill_search_map(search_map: Dict[str, Any]) -> Dict[str, Any]:
    fields = dict(search_map.get("fields") or {})
    fields.pop("_all", None)
    out = dict(search_map)
    out["fields"] = fields
    return out


def _prune_empty_harvest_values(values: Dict[str, str]) -> Dict[str, str]:
    return {k: v for k, v in values.items() if v is not None and str(v).strip() != ""}


def resolve_select_option_value(field_spec: Dict[str, Any], raw_value: str) -> str:
    """Resolve a form value against a select field's known options/option_labels.

    Matches exact option value first, then case-insensitive value, then
    case-insensitive label, then whitespace-stripped case-insensitive value/label
    (e.g. 'PCrLJ' -> 'PCRLJ', 'PLCN' -> 'PLC N'). Returns raw_value unchanged
    when no option list is present or no option matches.
    """
    val = str(raw_value or "")
    if not val or not isinstance(field_spec, dict) or field_spec.get("kind") != "select":
        return val
    options = [str(o) for o in (field_spec.get("options") or []) if o is not None]
    labels = field_spec.get("option_labels") or []
    if not options and not labels:
        return val
    if val in options:
        return val
    val_low = val.strip().lower()
    val_compact = "".join(val_low.split())
    for opt in options:
        if opt.strip().lower() == val_low:
            return opt
    for pair in labels:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            opt_val, opt_lbl = str(pair[0]), str(pair[1])
            if opt_lbl.strip().lower() == val_low or opt_val.strip().lower() == val_low:
                return opt_val
    for opt in options:
        if "".join(opt.lower().split()) == val_compact:
            return opt
    for pair in labels:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            opt_val, opt_lbl = str(pair[0]), str(pair[1])
            if "".join(opt_lbl.lower().split()) == val_compact or "".join(opt_val.lower().split()) == val_compact:
                return opt_val
    return val


def split_citation_lookup(citation: str) -> Optional[Dict[str, str]]:
    """Split a citation-only lookup into the dashboard Citation Search fields.

    The dashboard form (/Login/Check) pre-fills Year with the current year and leaves the
    reporter dropdown on its first option (CLC). Its script refuses to search without a
    numeric year. A citation-only lookup used to put the whole citation ("1971 PLC 24")
    into the Code/Page box and leave Year and reporter untouched, so the site searched
    year=<current year>, book=CLC, code="1971 PLC 24" and answered "No more result found"
    for every lookup, including citations the site holds (MAIN, 29-31 Dec 2026).

    Returns {"year", "reporter", "page"} with reporter spelled as the dropdown expects,
    or None when the citation cannot be split safely (the caller then leaves the query
    as it was rather than guessing a book).
    """
    text = re.sub(r"\s+", " ", str(citation or "")).strip()
    if not text:
        return None
    m = _PLD_CITATION_RE.match(text)
    if m:
        parts = {"year": m.group("year"), "reporter": "PLD", "page": m.group("page")}
        court = (m.group("court") or "").strip()
        if court:
            parts["court"] = court
        return parts
    m = _YEAR_FIRST_CITATION_RE.match(text)
    if not m:
        return None
    reporter = _citation_reporter_to_book(m.group("reporter"))
    if reporter is None:
        return None
    return {"year": m.group("year"), "reporter": reporter, "page": m.group("page")}


_PLD_CITATION_RE = re.compile(
    r"^PLD\s+(?P<year>(?:18|19|20)\d{2})\s+(?:(?P<court>[A-Za-z&().\- ]+?)\s+)?(?P<page>\d+\s*[A-Z]?)$",
    re.IGNORECASE,
)
_YEAR_FIRST_CITATION_RE = re.compile(
    r"^(?P<year>(?:18|19|20)\d{2})\s+(?P<reporter>[A-Za-z][A-Za-z().\s]*?)\s+(?P<page>\d+\s*[A-Z]?)$"
)
# Notes editions ("1974 PLC Note 10") are deliberately absent: on 31 Dec 2026 the notes books
# (PLC N, PCRLJN, CLCN) answered "No more result found" for 1974, 1979 and 1991, and searching the
# parent book would return the parent judgment, which is a different case.
_CITATION_BOOK_BY_REPORTER = {
    "CLC": "CLC",
    "CLD": "CLD",
    "GBLR": "GBLR",
    "MLD": "MLD",
    "PCRLJ": "PCRLJ",
    "PLC": "PLC",
    "PLD": "PLD",
    "PTD": "PTD",
    "SCMR": "SCMR",
    "YLR": "YLR",
    "PLCN": "PLC N",
    "YLRN": "YLRN",
    "CLCN": "CLCN",
    "PCRLJN": "PCRLJN",
    "PLCCS": "PLC(CS)",
    "PLCCST": "PLC(CS)",
    "PLCCSN": "PLC(CS)N",
    "PLCCSTN": "PLC(CS)N",
}


def _citation_reporter_to_book(reporter: str) -> Optional[str]:
    raw = re.sub(r"\s+", " ", str(reporter or "")).strip()
    if not raw or re.search(r"\bnote\b", raw, re.IGNORECASE):
        return None
    key = re.sub(r"[^A-Za-z]", "", raw).upper()
    return _CITATION_BOOK_BY_REPORTER.get(key)



def citation_lookup_split_applied(search_map: Dict[str, Any], query_json: Dict[str, Any]) -> bool:
    """True when a citation-only lookup is searched with Year + reporter + page filled in."""
    from scraper.search_form_roles import normalize_harvest_search_map

    if not is_citation_only_query(query_json):
        return False
    fields = (normalize_harvest_search_map(search_map) or {}).get("fields") or {}
    if not all(role in fields for role in ("year", "reporter", "citation")):
        try:
            fields = (_harvest_fill_search_map(normalize_harvest_search_map(search_map)) or {}).get("fields") or fields
        except Exception:
            pass
    if not all(role in fields for role in ("year", "reporter", "citation")):
        return False
    return split_citation_lookup(str((query_json or {}).get("citation") or "")) is not None


# PLS CaseName court codes (judgment table, PakistanLawSite rows): the result grid's court column is
# not parsed reliably, but the detail link carries the code, e.g. CaseName=1973S1 (Supreme Court).
_PLD_COURT_CASE_CODES = {
    "SC": {"S"},
    "SUPREMECOURT": {"S"},
    "LAHORE": {"L"},
    "KARACHI": {"K"},
    "SINDH": {"K"},
    "PESHAWAR": {"P"},
    "BALOCHISTAN": {"Q"},
    "QUETTA": {"Q"},
    "ISLAMABAD": {"I"},
    "FSC": {"FSC", "F"},
    "FCC": {"FCC"},
    "AJK": {"HCAJK", "HCA", "HC"},
    "AJ&K": {"HCAJK", "HCA", "HC"},
    "SCAJK": {"A", "SCAJK"},
    "SC(AJK)": {"A", "SCAJK"},
    "SC(AJ&K)": {"A", "SCAJK"},
}


def pld_court_case_codes(court: Optional[str]) -> Optional[Set[str]]:
    key = re.sub(r"\s+", "", str(court or "")).upper().replace("AZAD", "")
    if not key:
        return None
    return _PLD_COURT_CASE_CODES.get(key)


def row_matches_pld_court(row: Dict[str, Any], court: Optional[str]) -> bool:
    """Whether a result row belongs to the PLD court named in the citation."""
    codes = pld_court_case_codes(court)
    if not codes:
        return False
    # Older AJ&K links use "HC-A", which case_name_from_url does not capture, so read CaseName directly.
    m = re.search(r"[?&]CaseName=(\d{4}[A-Za-z\-]+?\d+)(?:&|$)", str(row.get("detail_url") or row.get("pdf_url") or ""))
    if not m:
        return False
    m = re.match(r"^\d{4}([A-Z][A-Z\-]*?)\d+$", m.group(1).upper())
    if not m:
        return False
    got = m.group(1).replace("-", "")
    return got in {c.replace("-", "") for c in codes}


def filter_rows_for_citation_lookup(rows: List[Dict[str, Any]], query_json: Dict[str, Any]) -> List[Dict[str, Any]]:
    """For a PLD citation-only lookup that names a court, keep only rows of that court.

    The court is not sent as a filter: court=SC makes PLS answer "No more result found". Without it,
    one PLD year+page can list several courts (PLD 1973 page 1 lists 7). 29 PLD year+page pairs in the
    MAIN lookup ledger occur under more than one court, so staging every row would stage other
    courts' judgments for this lookup.
    """
    if not is_citation_only_query(query_json):
        return rows
    parts = split_citation_lookup(str((query_json or {}).get("citation") or ""))
    if not parts or parts.get("reporter") != "PLD" or not parts.get("court"):
        return rows
    if not pld_court_case_codes(parts["court"]):
        return rows
    return [row for row in rows if row_matches_pld_court(row, parts["court"])]

def apply_citation_lookup_split(
    values: Dict[str, str],
    fields: Dict[str, Any],
    query_json: Dict[str, Any],
) -> Dict[str, str]:
    """For a citation-only lookup on a form with Year + reporter + Code/Page, fill all three."""
    if not is_citation_only_query(query_json):
        return values
    if not all(role in fields for role in ("year", "reporter", "citation")):
        return values
    parts = split_citation_lookup(str(query_json.get("citation") or ""))
    if not parts:
        return values
    out = dict(values)
    out["year"] = parts["year"]
    out["reporter"] = parts["reporter"]
    out["citation"] = parts["page"]
    # The PLD court token is not a court filter value: "PLD 1952 SC 45" with court=SC returned
    # "No more result found" while the same search without court returned the judgment.
    if str(out.get("court") or "").strip() and "court" not in query_json:
        out.pop("court", None)
    for role in ("party", "keyword"):
        if str(out.get(role) or "").strip() == str(query_json.get("citation") or "").strip():
            out.pop(role, None)
    return out


def build_harvest_form_values(
    search_map: Dict[str, Any],
    query_json: Dict[str, Any],
    cursor: Dict[str, Any],
) -> Dict[str, str]:
    """Map a harvest query onto search-form roles (extends tier frontier build_values)."""
    from scraper.search_form_roles import (
        apply_harvest_party_initial,
        apply_harvest_query_keyword,
        normalize_harvest_search_map,
    )
    from scraper.tasks.pakistanlawsite import build_values

    search_map = normalize_harvest_search_map(search_map)
    fill_map = _harvest_fill_search_map(search_map)
    fields = fill_map.get("fields") or {}
    tier_query = {k: query_json[k] for k in ("reporter", "year", "statute", "section", "keyword") if k in query_json}
    tier_cursor = dict(cursor)
    page = int(cursor.get("page") or cursor.get("page_no") or 1)
    if page > 1:
        if "page" in cursor and "page_no" not in tier_cursor:
            tier_cursor["page_no"] = cursor["page"]
    else:
        tier_cursor.pop("page_no", None)
    values = build_values(fill_map, tier_query, tier_cursor)
    for role in ("court", "category"):
        if role in fields and query_json.get(role):
            values[role] = str(query_json[role])
    apply_harvest_query_keyword(values, search_map, query_json)
    if "year" in fields and query_json.get("year") and "year" not in values:
        # court/judge/party x year seeds have no reporter: submit the year so each key is a distinct search
        values["year"] = str(query_json["year"])
    for role in ("month", "bench", "citation"):
        if role in fields and query_json.get(role) is not None:
            values[role] = str(query_json[role])
    apply_harvest_party_initial(values, search_map, query_json)
    for role in ("judge", "party", "citation"):
        if not query_json.get(role):
            continue
        if role in fields:
            values[role] = str(query_json[role])
        elif query_json.get("keyword"):
            continue
        elif "party" in fields and "party" not in values:
            values["party"] = str(query_json[role])
        elif "keyword" in fields:
            values["keyword"] = str(query_json[role])
    if "page" in fields and page > 1:
        values["page"] = str(page)
    values = apply_citation_lookup_split(values, fields, query_json)
    for role, val in list(values.items()):
        spec = fields.get(role)
        if isinstance(spec, dict) and spec.get("kind") == "select":
            values[role] = resolve_select_option_value(spec, str(val))
    return _prune_empty_harvest_values(values)


def unmapped_harvest_reason(search_map: Dict[str, Any], query_json: Dict[str, Any], cursor: Dict[str, Any]) -> Optional[str]:
    from scraper.search_form_roles import normalize_harvest_search_map, resolve_harvest_fields
    from scraper.tasks.pakistanlawsite import unmapped_query_reason

    search_map = normalize_harvest_search_map(search_map)
    express_fields = resolve_harvest_fields(search_map)
    express_map = dict(search_map)
    express_map["fields"] = express_fields
    tier_query = {k: query_json[k] for k in ("reporter", "year", "statute", "section", "keyword") if k in query_json}
    tier_cursor = dict(cursor)
    page = int(cursor.get("page") or cursor.get("page_no") or 1)
    if page > 1 and "page" in cursor and "page_no" not in tier_cursor:
        tier_cursor["page_no"] = cursor["page"]
    elif page <= 1:
        tier_cursor.pop("page_no", None)
    if any(k in tier_query for k in ("reporter", "statute", "keyword")):
        reason = unmapped_query_reason(express_map, tier_query, tier_cursor)
        if reason:
            return reason
    elif (search_map.get("surface") or (search_map.get("limits") or {}).get("surface")) == "grid_surface_no_query_form":
        if not any(
            role in express_fields
            for role in ("reporter", "year", "page", "keyword", "party", "statute", "section", "citation_no")
        ):
            return "CitationSearch surface is grid_surface_no_query_form; no query form is available"
    stored_fields = _harvest_fill_search_map(search_map).get("fields") or {}
    if query_json.get("court") and "court" not in stored_fields:
        return "search map cannot express court filter; missing role: court"
    if query_json.get("category") and "category" not in stored_fields:
        return "search map cannot express category filter; missing role: category"
    if query_json.get("year") and "reporter" not in query_json and "year" not in stored_fields:
        return "search map cannot express year filter; missing role: year"
    for role in ("month", "bench"):
        if query_json.get(role) is not None and role not in stored_fields:
            return f"search map cannot express {role} filter; missing role: {role}"
    if query_json.get("party_initial") is not None and not any(
        r in stored_fields or r in express_fields for r in ("party_initial", "party", "keyword")
    ):
        return "search map cannot express party_initial filter; missing role: party_initial, party, keyword"
    for role in ("judge", "party", "citation"):
        if query_json.get(role) and role not in stored_fields and "keyword" not in express_fields and "party" not in express_fields:
            return f"search map cannot express {role} query; missing roles: {role}, party/keyword"
    # A query is not narrowed if two independent text constraints write the same physical input.
    # Keyword splits alias to the party control on CitationSearch, where party/initial would overwrite it.
    text_roles = ("keyword", "party_initial", "party", "judge", "citation")
    active = [role for role in text_roles if query_json.get(role) is not None and str(query_json[role]).strip()]
    if len(active) > 1:
        base_query = {k: v for k, v in query_json.items() if k not in text_roles}
        base_values = build_harvest_form_values(search_map, base_query, cursor)
        physical_fields = ("keyword", "party_initial", "party", "judge", "citation")
        occupied: Dict[str, str] = {}
        for role in active:
            single = build_harvest_form_values(search_map, {**base_query, role: query_json[role]}, cursor)
            for field in physical_fields:
                if field not in single or single[field] == base_values.get(field):
                    continue
                previous = occupied.get(field)
                if previous is not None:
                    return (
                        f"search map cannot express {previous} and {role} independently; "
                        f"both target {field} control"
                    )
                occupied[field] = role
    if not build_harvest_form_values(search_map, query_json, cursor):
        return "search map cannot express harvest query; no usable mapped fields"
    return None


CASE_KEY_PREFIX = "case:"

# A glued notes-edition code and the older "Note" word are one citation for lookup.
# The stored string of the word form is left as it was; both keys count as held.
_NOTES_CODE_OF_WORD = {
    "CLC": "CLCN",
    "YLR": "YLRN",
    "PCrLJ": "PCrLJN",
    "PLC": "PLCN",
    "PLC (CS)": "PLC(CS)N",
}
_NOTES_WORD_OF_CODE = {code: word for word, code in _NOTES_CODE_OF_WORD.items()}
_GLUED_NOTES_KEY = re.compile(
    r"^(?P<year>(?:19|20)\d{2}) (?P<code>PLC\(CS\)N|PCrLJN|CLCN|YLRN|PLCN) (?P<page>\d+[A-Z]?)$"
)
_NOTE_WORD_KEY = re.compile(
    r"^(?P<year>(?:19|20)\d{2}) (?P<parent>PLC \(CS\)|PCrLJ|CLC|YLR|PLC) Note (?P<page>\d+[A-Z]?)$"
)


def notes_edition_alias_keys(citation: str) -> Set[str]:
    """The other stored spelling of a notes-edition citation, if this is one."""
    text = re.sub(r"\s+", " ", (citation or "").strip())
    glued = _GLUED_NOTES_KEY.match(text)
    if glued:
        word = _NOTES_WORD_OF_CODE[glued.group("code")]
        return {f"{glued.group('year')} {word} Note {glued.group('page')}"}
    word = _NOTE_WORD_KEY.match(text)
    if word:
        code = _NOTES_CODE_OF_WORD[word.group("parent")]
        return {f"{word.group('year')} {code} {word.group('page')}"}
    return set()


def citation_lookup_keys(citation: str) -> Set[str]:
    """Raw citation, its normalised form, and the notes-edition spelling alias."""
    keys: Set[str] = set()
    raw = str(citation or "").strip()
    if not raw:
        return keys
    keys.add(raw)
    normalized = normalise_citation(raw)
    if normalized:
        keys.add(normalized)
        keys |= notes_edition_alias_keys(normalized)
    keys |= notes_edition_alias_keys(raw)
    return {key for key in keys if key}


def citation_keys_for_row(row: Dict[str, Any]) -> Set[str]:
    """Keys that identify a result row's judgment: its citation (raw and normalised) and, from its detail link, its
    CaseName ("case:2025L8"). Search-harvest rows carry no citation column, so without the CaseName every row
    already held looked new and was fetched again. A notes-edition alias is included so YLRN and "YLR Note"
    are one held judgment. Parallel citations passed on the row are included the same way."""
    keys: Set[str] = set()
    raw = str(row.get("citation") or "").strip()
    if raw:
        keys |= citation_lookup_keys(raw)
    for extra in row.get("parallel_citations") or []:
        keys |= citation_lookup_keys(str(extra))
    name = case_name_from_url(row.get("detail_url") or row.get("pdf_url"))
    if name:
        keys.add(CASE_KEY_PREFIX + name)
    return keys


# Site CaseName codes: 4-digit year, court/journal letters (SC, HCAJK, SCAJK, L, …), trailing digits.
CASE_NAME_CODE_PATTERN = r"\d{4}[A-Za-z]{1,8}\d{1,6}"
# Terminator must allow '&' (query string); only block another code character.
CASE_NAME_URL_SUBSTRING_PATTERN = rf"CaseName=({CASE_NAME_CODE_PATTERN})(?![0-9A-Za-z])"
_CASE_NAME_RE = re.compile(CASE_NAME_URL_SUBSTRING_PATTERN)


def case_name_from_url(url: Optional[str]) -> Optional[str]:
    m = _CASE_NAME_RE.search(url or "")
    return m.group(1).upper() if m else None


def partition_rows_by_known(
    rows: Sequence[Dict[str, Any]],
    known_citations: Set[str],
) -> Tuple[int, List[Dict[str, Any]]]:
    known = 0
    new_rows: List[Dict[str, Any]] = []
    for row in rows:
        keys = citation_keys_for_row(row)
        if keys and keys & known_citations:
            known += 1
        else:
            new_rows.append(row)
    return known, new_rows


GAP_SAMPLES_LIMIT = 50


def row_gap_diagnostics(row: Dict[str, Any]) -> Dict[str, Any]:
    keys = sorted(citation_keys_for_row(row))
    return {
        "citation": row.get("citation"),
        "title": row.get("title"),
        "detail_url": row.get("detail_url"),
        "pdf_url": row.get("pdf_url"),
        "keys": keys,
    }


def append_gap_sample(cursor: Dict[str, Any], row: Dict[str, Any]) -> None:
    samples = list(cursor.get("gap_samples") or [])
    if len(samples) >= GAP_SAMPLES_LIMIT:
        return
    samples.append(row_gap_diagnostics(row))
    cursor["gap_samples"] = samples


def unlinked_row_identity(row: Dict[str, Any]) -> str:
    keys = sorted(citation_keys_for_row(row))
    if keys:
        return "|".join(keys)
    citation = str(row.get("citation") or "").strip()
    title = str(row.get("title") or "").strip()
    return f"{citation}\0{title}"


def reset_lap_gap_diagnostics(cursor: Dict[str, Any]) -> None:
    """Start a new enumeration lap: fresh gap samples and per-lap unlinked identities."""
    cursor["gap_samples"] = []
    cursor["unlinked_keys"] = []
    cursor["rows_unlinked"] = 0


def note_unlinked_row(cursor: Dict[str, Any], row: Dict[str, Any]) -> int:
    ident = unlinked_row_identity(row)
    keys = list(cursor.get("unlinked_keys") or [])
    if ident not in keys:
        keys.append(ident)
        cursor["unlinked_keys"] = keys
    n = len(keys)
    cursor["rows_unlinked"] = n
    return n


def rows_unlinked_from_cursor(cursor: Optional[Dict[str, Any]]) -> int:
    if not cursor:
        return 0
    stored = cursor.get("unlinked_keys")
    if stored is not None:
        return len(stored)
    return int(cursor.get("rows_unlinked") or 0)


# A linked gap the size of PLC|2017 (40 unmatched rows) has to fit. 20 dropped half of them.
UNRESOLVED_SAMPLES_LIMIT = 50
# A detail fetch that is not a missing judgment. Counting these known closes the gap.
# fetch_error (including Error Code 700) is not in this set. A narrow annexure stub
# is rewritten to non_judgment_annexure, which this set then counts as known, only
# after two qualifying misses on an active slot.
# "empty" is deliberately absent: an empty case-description body is what a throttled
# POST /Login/GetCaseFile leaves behind (HTTP 429, MAIN from 15:19:56 PKT 31 Dec 2026), so it is
# retried, not counted as resolved.
_DETAIL_KNOWN_RESULTS = frozenset({"non_judgment", "headnote"})
# Same wording as the short-text quarantine, so a short annexure body and a 700
# page can share one attempt counter.
ANNEXURE_SHORT_TEXT_REASON = f"judgment text shorter than {SHORT_TEXT_MIN_CHARS} characters"
_ANNEXURE_CASE_RE = re.compile(r"^\d{4}(SC|HC)-A\d{1,2}$")
_CASE_NAME_PARAM_RE = re.compile(r"(?i)(?:^|[?&#])CaseName=([^&#]*)")
_ANNEXURE_CURSOR_KEYS = ("annexure_stub_attempts", "non_judgment_annexures")
_LEGACY_FETCH_ERROR = "fetch_error"


def detail_result_counts_as_known(result: str) -> bool:
    """True when a non-staged detail is a non-judgment or an empty body.

    Those rows are finished for search harvest. A fetch error is not: the
    two-try unresolved stamp still applies.
    """
    text = str(result or "").strip().lower()
    if text.startswith("empty"):
        return False
    if text in _DETAIL_KNOWN_RESULTS:
        return True
    return text.startswith("non_judgment")


def search_gap_detail_result(
    document_type: str,
    document_type_reason: Optional[str],
    text: str,
) -> Optional[str]:
    """Result preserve_and_extract should return instead of staging, or None to stage.

    Empty case text and headnotes are not judgments the search harvester is missing.
    """
    if not str(text or "").strip() or document_type_reason == "case_description_modal_empty":
        return "empty"
    if str(document_type or "").strip().lower() == "headnote":
        return "non_judgment"
    return None


def _case_name_param(url: Optional[str]) -> str:
    match = _CASE_NAME_PARAM_RE.search(url or "")
    if not match:
        return ""
    return unquote(match.group(1)).strip().upper()


def is_annexure_stub_row(row: Dict[str, Any]) -> Optional[str]:
    """CaseName when every narrow annexure-stub condition holds, else None.

    The case name is a 1-2 digit ``YYYY(SC|HC)-A`` index. Real AJK judgments use
    a longer suffix (``1990HC-A2001``) and are not this shape. Title, citation,
    pdf, and keys must all say the row is an empty "Versus" stub.
    """
    name = _case_name_param(row.get("detail_url"))
    if not _ANNEXURE_CASE_RE.match(name):
        return None
    if str(row.get("title") or "").strip() != "Versus":
        return None
    if str(row.get("citation") or "").strip():
        return None
    if str(row.get("pdf_url") or "").strip():
        return None
    if citation_keys_for_row(row):
        return None
    return name


def annexure_short_text_reason(text: str) -> Optional[str]:
    """The short-text signal for a non-empty annexure body under 500 characters."""
    stripped = str(text or "").strip()
    if stripped and len(stripped) < SHORT_TEXT_MIN_CHARS:
        return ANNEXURE_SHORT_TEXT_REASON
    return None


def detail_is_annexure_failure(result: str, failure: Optional[str]) -> bool:
    """True for Error 700 or judgment text shorter than 500 characters."""
    blob = f"{result or ''}\n{failure or ''}".lower()
    if "pls_error_code_700" in blob:
        return True
    return ANNEXURE_SHORT_TEXT_REASON.lower() in blob


def mapped_annexure_names(cursor: Optional[Dict[str, Any]]) -> Set[str]:
    return {str(name) for name in ((cursor or {}).get("non_judgment_annexures") or [])}


def _remember_mapped_annexure(cursor: Dict[str, Any], case_name: str) -> None:
    names = [str(name) for name in (cursor.get("non_judgment_annexures") or [])]
    if case_name not in names:
        names.append(case_name)
    cursor["non_judgment_annexures"] = names


def _sample_counts_as_prior_annexure_attempt(sample: Dict[str, Any], detail_url: str) -> bool:
    if str(sample.get("detail_url") or "") != detail_url:
        return False
    result = str(sample.get("result") or "")
    failure = sample.get("failure")
    if failure:
        return detail_is_annexure_failure(result, str(failure))
    # Harvest stored Error 700 as result=fetch_error before it kept the reason.
    if result.strip().lower() == _LEGACY_FETCH_ERROR:
        return True
    return detail_is_annexure_failure(result, None)


def _record_annexure_attempt(cursor: Dict[str, Any], case_name: str, detail_url: str) -> int:
    attempts = dict(cursor.get("annexure_stub_attempts") or {})
    stored = int(attempts.get(case_name) or 0)
    legacy = 0
    if stored == 0:
        for sample in cursor.get("unresolved_samples") or []:
            if _sample_counts_as_prior_annexure_attempt(sample, detail_url):
                legacy = 1
                break
    count = stored + legacy + 1
    attempts[case_name] = count
    cursor["annexure_stub_attempts"] = attempts
    return count


def classify_persistent_annexure_stub(
    cursor: Dict[str, Any],
    row: Dict[str, Any],
    *,
    result: str,
    failure: Optional[str] = None,
    slot_active: bool = False,
) -> Optional[str]:
    """Map a linked-gap row to non_judgment_annexure on its second qualifying miss.

    The miss must be Error 700 or short judgment text, on an active slot, and the
    row must be the narrow annexure stub. One miss stays on the two-try path.
    A query-level linked_gap_attempts value does not by itself qualify a row.
    """
    if not slot_active:
        return None
    name = is_annexure_stub_row(row)
    if not name or not detail_is_annexure_failure(result, failure):
        return None
    if _record_annexure_attempt(cursor, name, str(row.get("detail_url") or "")) < 2:
        return None
    _remember_mapped_annexure(cursor, name)
    return "non_judgment_annexure"


def annexure_cursor_state(cursor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    body = dict(cursor or {})
    return {key: body[key] for key in _ANNEXURE_CURSOR_KEYS if body.get(key)}


def fresh_cursor_keeping_annexure_state(cursor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Page-1 cursor that still remembers annexure stubs, unmatched rows, and lease backoff.

    harvest_attempts, harvest_retry_after, harvest_reclaim_open, and harvest_empty_passes
    are the same keys gap_diagnostics_slice keeps. A reopen that builds a fresh page
    cursor must not drop them. harvest_empty_passes is the empty-search backoff count;
    it is not the failure budget.
    """
    kept = {"page": 1, "row_index": 0, **annexure_cursor_state(cursor), **lease_cursor_state(cursor)}
    samples = list((cursor or {}).get("unresolved_samples") or [])
    if samples:
        kept["unresolved_samples"] = samples
    stamp = (cursor or {}).get(GAP0_EXEMPT_CLAIM_AT_KEY)
    if stamp:
        kept[GAP0_EXEMPT_CLAIM_AT_KEY] = stamp
    for key in ("citation_form_split", "reporter_false_zero_retry"):
        # One-time reopen stamps: dropping them would re-queue the same row on every tick.
        if (cursor or {}).get(key):
            kept[key] = cursor[key]
    return kept


def remember_unmatched_gap_row(
    cursor: Dict[str, Any],
    row: Dict[str, Any],
    *,
    page: int,
    row_index: int,
    query_key: str,
    attempt: int,
    result: Optional[str] = None,
    failure: Optional[str] = None,
) -> None:
    """Upsert one unmatched search row into ``unresolved_samples``.

    CaseName, citation, page, row index, query key, and attempt are written as
    soon as the row is seen. A later call that does not yet know the detail
    result must leave a result already stored for that detail URL in place.
    """
    url = row.get("detail_url") or row.get("pdf_url")
    case_name = _case_name_param(url) or case_name_from_url(url) or None
    identity: Dict[str, Any] = {
        "citation": row.get("citation"),
        "detail_url": url,
        "page": int(page),
        "row_index": int(row_index),
        "query_key": query_key,
        "attempt": int(attempt),
    }
    if case_name:
        identity["case_name"] = case_name
    if result is not None:
        identity["result"] = result
    if failure:
        identity["failure"] = failure

    samples = list(cursor.get("unresolved_samples") or [])
    match_at: Optional[int] = None
    for index, existing in enumerate(samples):
        same_url = bool(url) and existing.get("detail_url") == url
        same_place = (
            not url
            and case_name
            and existing.get("case_name") == case_name
            and existing.get("query_key") == query_key
            and existing.get("page") == int(page)
            and existing.get("row_index") == int(row_index)
        )
        if same_url or same_place:
            match_at = index
            break
    if match_at is None:
        if len(samples) >= UNRESOLVED_SAMPLES_LIMIT:
            return
        samples.append(identity)
    else:
        merged = dict(samples[match_at])
        merged.update(identity)
        samples[match_at] = merged
    cursor["unresolved_samples"] = samples


def drop_unmatched_gap_row(cursor: Dict[str, Any], detail_url: Optional[str]) -> None:
    """A staged or duplicate detail is not an unmatched gap row."""
    if not detail_url:
        return
    kept = [sample for sample in (cursor.get("unresolved_samples") or []) if sample.get("detail_url") != detail_url]
    if kept:
        cursor["unresolved_samples"] = kept
    else:
        cursor.pop("unresolved_samples", None)


def append_unresolved_sample(cursor: Dict[str, Any], sample: Dict[str, Any]) -> None:
    samples = list(cursor.get("unresolved_samples") or [])
    if len(samples) >= UNRESOLVED_SAMPLES_LIMIT:
        return
    samples.append(dict(sample))
    cursor["unresolved_samples"] = samples


def stamp_unresolved_sample(cursor: Dict[str, Any], sample: Dict[str, Any]) -> None:
    """Record one sample for this detail URL, replacing any earlier sample of it."""
    samples = list(cursor.get("unresolved_samples") or [])
    url = sample.get("detail_url")
    kept: List[Dict[str, Any]] = []
    replaced = False
    for existing in samples:
        if url and existing.get("detail_url") == url:
            if not replaced:
                kept.append(dict(sample))
                replaced = True
            continue
        kept.append(existing)
    if not replaced:
        append_unresolved_sample(cursor, sample)
        return
    cursor["unresolved_samples"] = kept


_LEASE_CURSOR_KEYS = (
    "harvest_attempts",
    "harvest_retry_after",
    "harvest_reclaim_open",
    "harvest_empty_passes",
)


def lease_cursor_state(cursor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Attempt count and backoff that must survive a page-cursor rebuild.

    A repeated-page stop stores a new cursor built from gap_diagnostics_slice.
    Dropping these keys there made the next lease reclaim start again at attempt 1.
    """
    body = dict(cursor or {})
    return {key: body[key] for key in _LEASE_CURSOR_KEYS if body.get(key) not in (None, "", 0, False)}


def gap_diagnostics_slice(cursor: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if cursor.get("gap_samples"):
        out["gap_samples"] = cursor["gap_samples"]
    if cursor.get("unlinked_keys"):
        out["unlinked_keys"] = cursor["unlinked_keys"]
    if cursor.get("rows_unlinked"):
        out["rows_unlinked"] = cursor["rows_unlinked"]
    if cursor.get("unresolved_samples"):
        out["unresolved_samples"] = cursor["unresolved_samples"]
    if cursor.get("count_only_gap"):
        out["count_only_gap"] = cursor["count_only_gap"]
    out.update(annexure_cursor_state(cursor))
    out.update(lease_cursor_state(cursor))
    stamp = cursor.get(GAP0_EXEMPT_CLAIM_AT_KEY)
    if stamp:
        out[GAP0_EXEMPT_CLAIM_AT_KEY] = stamp
    for key in ("citation_form_split", "reporter_false_zero_retry"):
        # One-shot reopen stamps must survive the row being marked done.
        if cursor.get(key):
            out[key] = cursor[key]
    return out


def cursor_reset_for_done(cursor: Dict[str, Any]) -> Dict[str, Any]:
    """Preserve gap diagnostics when a query finishes."""
    return {"page": 1, "row_index": 0, **gap_diagnostics_slice(cursor)}


def unlinked_gap_credit(rows_seen: int, rows_known: int, rows_unlinked: int) -> int:
    """Linkless rows may only offset the seen-but-unknown portion of the gap."""
    seen_unknown = max(0, int(rows_seen) - int(rows_known))
    return min(max(0, int(rows_unlinked or 0)), seen_unknown)


UNRESOLVED_LINKED_GAP_PREFIX = "unresolved linked gap"
UNRESOLVED_SITE_TOTAL_GAP_PREFIX = "unresolved site total gap"
# A multi-page linked gap whose confirming reread did not see the unmatched rows.
# Not a CaseName sample and not a phantom close (PLC|2017, pages_enumerated=3).
MULTI_PAGE_UNMATCHED_RESULT = "multi_page_unmatched"


def _is_row_identity_sample(sample: Dict[str, Any]) -> bool:
    """True when a sample names a search row, not the multi-page count marker."""
    if sample.get("detail_url") or sample.get("case_name") or sample.get("citation"):
        return True
    return str(sample.get("result") or "") not in ("", MULTI_PAGE_UNMATCHED_RESULT)


def stamp_multi_page_linked_gap(
    cursor: Dict[str, Any],
    *,
    pages_enumerated: int,
    linked_unseen: int,
    query_key: str,
    attempt: int,
    rows_seen: int,
    rows_known: int,
    page: int,
) -> bool:
    """Stamp durable evidence for a multi-page linked gap with no row identity.

    A one-page confirming reread either stores CaseName samples or, when every
    fresh row is known and repeats explain the excess, closes a phantom gap.
    A multi-page ledger can finish that reread without observing the unmatched
    rows (PLC|2017: 3 pages, gap 40, ``unresolved_samples`` null). Leaving the
    list null makes every later attempt look the same. One marker records the
    unseen linked count. Real row samples are kept and the marker is removed.
    A single page, or a linked unseen of zero, never gains this marker.

    Returns True when the marker was written.
    """
    samples = [dict(sample) for sample in (cursor.get("unresolved_samples") or [])]
    real = [sample for sample in samples if _is_row_identity_sample(sample)]
    unseen = max(0, int(linked_unseen))
    if int(pages_enumerated) <= 1 or unseen <= 0 or real:
        if real:
            if len(real) != len(samples):
                cursor["unresolved_samples"] = real
        elif samples:
            cursor.pop("unresolved_samples", None)
        return False
    cursor["unresolved_samples"] = [
        {
            "result": MULTI_PAGE_UNMATCHED_RESULT,
            "reason": "confirming_reread_did_not_observe_row_identity",
            "query_key": query_key,
            "attempt": int(attempt),
            "page": int(page),
            "pages_enumerated": int(pages_enumerated),
            "linked_unseen": unseen,
            "rows_seen": int(rows_seen),
            "rows_known": int(rows_known),
        }
    ]
    return True


def is_citation_only_query(query_json: Any) -> bool:
    """A snowball citation lookup, not a reporter/year (or other structured) search."""
    body = dict(query_json or {})
    citation = str(body.get("citation") or "").strip()
    if not citation:
        return False
    return set(body.keys()) <= {"citation"}


def citation_only_sql_clause(model=None):
    """SQL form of is_citation_only_query: a non-empty citation and no other query key.

    A citation plus a year, reporter, court, or any other field is a structured search.
    Shared by claim and by the pending-harvest count so those two cannot disagree.
    ``model`` is the entity or alias whose ``query_json`` is tested.
    """
    from sqlalchemy import and_, func, or_

    from scraper.models import PlsSearchHarvestQuery

    body = (model or PlsSearchHarvestQuery).query_json
    citation = func.trim(body["citation"].astext)
    no_other_key = [
        or_(body[key].astext.is_(None), func.trim(body[key].astext) == "")
        for key in _QUERY_KEY_ORDER
        if key != "citation"
    ]
    return and_(citation.isnot(None), citation != "", *no_other_key)


def refreshed_rows_known(
    *,
    rows_seen: int,
    rows_known: int,
    known_on_page: int,
    detail_resolved: int,
    confirming_single_page: bool,
) -> int:
    """Known rows after this page, including detail fetches that staged or matched an existing body.

    A confirming reread of a one-page result must replace a stale ``rows_known`` (the CLD|2005
    tick kept 335 known of 372 seen). Later pages only add rows resolved on this page, because
    ``rows_known`` already includes earlier pages.
    """
    seen = max(0, int(rows_seen))
    resolved = max(0, int(detail_resolved))
    stored = max(0, int(rows_known))
    page_known = max(0, int(known_on_page)) + resolved
    if confirming_single_page and page_known >= stored:
        return min(seen, page_known)
    if confirming_single_page:
        # This read is shorter than the stored enumeration; do not wipe rows_known.
        return min(seen, stored)
    return min(seen, stored + resolved)


def close_phantom_linked_gap(
    cursor: Dict[str, Any],
    *,
    rows_seen: int,
    rows_known: int,
    rows_unlinked: int,
    rows_seen_stored: int,
    fresh_rows: int,
    known_on_page: int,
    repeated: int,
    confirming_single_page: bool,
) -> Tuple[int, int, bool]:
    """Remember a count-only gap and clear a linked gap that names no unmatched row.

    A confirming one-page reread used to keep a stale ``rows_seen`` after repeated
    citation keys were dropped. Every fresh row was already known, so nothing was
    written to ``unresolved_samples``, and the ledger finished "unresolved linked
    gap" (SCMR|2017|keyword=b gap 2, PLD|2017|keyword=i gap 12, 2026-11-03).

    Close only when this page saved no unmatched sample, every fresh row is already
    known, and the excess over the fresh count has repeat evidence (at least one
    repeated citation, or the whole excess is within that repeat count). A short
    page with ``repeated == 0`` keeps a real site-total gap. An empty read is left
    alone so a blank page cannot wipe an enumeration.

    Returns rows_seen, rows_known, and whether a count-only diagnostic was stored.
    """
    seen = max(0, int(rows_seen))
    known = max(0, int(rows_known))
    fresh = int(fresh_rows)
    if not confirming_single_page or fresh <= 0:
        return seen, known, False
    if cursor.get("unresolved_samples"):
        return seen, known, False
    if int(known_on_page) < fresh:
        return seen, known, False
    excess = int(rows_seen_stored) - fresh
    repeated_n = max(0, int(repeated))
    # excess > 0 keeps a stable reread (excess 0) from looking stale when repeated is 0.
    stale_evidence = excess > 0 and (repeated_n > 0 or excess <= repeated_n)
    if not stale_evidence:
        return seen, known, False
    unlinked = max(0, int(rows_unlinked or 0))
    linked_unseen = max(0, seen - known - unlinked)
    cursor["count_only_gap"] = {
        "reason": "count_only_gap",
        "rows_seen_stored": int(rows_seen_stored),
        "fresh_rows": fresh,
        "repeated": repeated_n,
    }
    if linked_unseen > 0:
        known = seen - unlinked
    return seen, known, True


def compute_gap_size(
    site_total: Optional[int],
    rows_known: int,
    rows_seen: int,
    *,
    rows_unlinked: int = 0,
) -> int:
    credited = unlinked_gap_credit(rows_seen, rows_known, rows_unlinked)
    if site_total is not None and site_total > rows_known:
        return max(0, int(site_total - rows_known - credited))
    if rows_seen > rows_known:
        return max(0, int(rows_seen - rows_known - credited))
    return 0


def unlinked_done_safety_error(rows_seen: int, rows_unlinked: int) -> str:
    if rows_unlinked <= 0:
        return ""
    if rows_unlinked > 25:
        return f"too many unmatched rows without detail_url ({rows_unlinked}>25)"
    if rows_seen > 0 and (rows_unlinked / rows_seen) > 0.05:
        return (
            f"unmatched-without-link ratio {rows_unlinked}/{rows_seen} exceeds 5%; not marking done"
        )
    return ""


def search_harvest_may_mark_done_unlinked(
    *,
    site_total: Optional[int],
    rows_seen: int,
    rows_known: int,
    rows_unlinked: int,
    pagination_confirmed: bool = False,
) -> Tuple[bool, str]:
    """Mark done_unlinked only after a confirmed last page when enumeration is complete (rows_seen meets or
    exceeds the site total, or the site showed no total) and every unseen row on the page is linkless."""
    if not pagination_confirmed or rows_unlinked <= 0:
        return False, ""
    safety = unlinked_done_safety_error(rows_seen, rows_unlinked)
    if safety:
        return False, safety
    if int(rows_seen) - int(rows_known) != int(rows_unlinked):
        return False, ""
    if site_total is not None and rows_seen < int(site_total):
        return False, ""
    return (
        True,
        f"pagination ended; {rows_unlinked} unmatched row(s) without detail_url on the last page",
    )


def parse_total_results_from_html(html: str) -> Optional[int]:
    text = (html or "")[:8000]
    match = re.search(r"(?i)(\d[\d,]*)\s+(?:results?|records?|cases?)\s+found", text)
    if match:
        return int(match.group(1).replace(",", ""))
    return None


SPLIT_ORDER = ("month", "court", "bench", "party_initial", "keyword")
_MONTHS = list(range(1, 13))
_LEGACY_ROLES = frozenset({"court", "keyword"})


def split_oversized_query(
    query_json: Dict[str, Any],
    site_total: int,
    *,
    result_cap: int,
    court_options: Sequence[str],
    keyword_splits: Optional[Sequence[str]] = None,
    available_roles: Optional[Iterable[str]] = None,
    bench_options: Sequence[str] = (),
    pagination_gap: bool = False,
    search_map: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """A result list that reaches the site's cap is NOT complete. Return narrower child queries, narrowing by the
    first dimension of SPLIT_ORDER (month, court, bench, party first letter, keyword) that the parent has not
    used yet and that the search form can express (`available_roles`; default is the legacy court/keyword pair).
    Returns [] only when every expressible dimension is already used; the caller must then mark the job failed
    (exhausted), never done.

    ``pagination_gap``: pagination ended before every site-reported row was seen (PLD false-gap / linkless stall)."""
    if not pagination_gap and site_total < result_cap:
        return []
    roles = set(available_roles) if available_roles is not None else set(_LEGACY_ROLES)
    normalized = normalize_query_json(query_json)
    for dim in SPLIT_ORDER:
        if dim in normalized or (dim == "month" and "month" not in roles):
            continue
        if dim == "month":
            return [normalize_query_json({**normalized, "month": m}) for m in _MONTHS]
        if dim == "court" and court_options:
            return [normalize_query_json({**normalized, "court": c}) for c in court_options if c]
        if dim == "bench" and "bench" in roles and bench_options:
            return [normalize_query_json({**normalized, "bench": b}) for b in bench_options if b]
        if dim == "party_initial" and "party_initial" in roles:
            return [normalize_query_json({**normalized, "party_initial": ch}) for ch in _ALPHA_KEYWORD_SPLITS]
        if dim == "keyword":
            if search_map is not None:
                from scraper.search_form_roles import keyword_splits_expressible

                if not keyword_splits_expressible(search_map):
                    logger.warning(
                        "PLS harvest skipping keyword split dimension: party/keyword control not expressible "
                        "on search map (query=%s)",
                        normalized,
                    )
                    continue
            splits = list(keyword_splits or _ALPHA_KEYWORD_SPLITS)
            return [normalize_query_json({**normalized, "keyword": kw}) for kw in splits]
    return []


def keyword_child_redundant_with_parent(
    *,
    parent_site_total: Optional[int],
    parent_rows_seen: int,
    child_site_total: Optional[int],
    child_rows_seen: int,
) -> bool:
    """True when a keyword/party letter child did not narrow vs its parent.

    When both parent and child ``site_total_results`` are known, redundancy is decided from equal totals
    (#340). When either total is unknown (common when the site omits the total element), fall back to
    equal enumerated ``rows_seen`` counts after pagination completed.
    """
    if parent_site_total is not None and child_site_total is not None:
        return int(child_site_total) == int(parent_site_total)
    if parent_site_total is None and child_site_total is None:
        return int(parent_rows_seen) == int(child_rows_seen)
    return False


def is_capped(site_total: Optional[int], rows_seen: int, result_cap: int) -> bool:
    """True when a result list must be treated as truncated: the site total reaches the cap, or (no total shown)
    the pages ended exactly at the cap."""
    if site_total is not None:
        return int(site_total) >= result_cap
    return rows_seen >= result_cap


def search_harvest_may_mark_done(
    *,
    site_total: Optional[int],
    rows_seen: int,
    rows_on_page: int,
) -> Tuple[bool, str]:
    """When the extractor reports no next-page link, decide if the query may be marked done.

    Done only for a genuinely empty page, or when the site total is known and every row was seen.
    An empty page whose site total is still larger than the rows fetched is not done: the fetched
    count does not reconcile with the known count (Soft-M2). Unlinkable rows use status
    done_unlinked via search_harvest_may_mark_done_unlinked instead.
    """
    if rows_on_page == 0:
        if site_total is not None and int(rows_seen) < int(site_total):
            return (
                False,
                f"empty page but rows_seen={rows_seen}<site_total={site_total}",
            )
        return True, ""
    if site_total is None:
        return False, "pagination ended without next link and site total unknown"
    if rows_seen < int(site_total):
        return (
            False,
            f"pagination ended without next link with rows_seen={rows_seen}<site_total={site_total}",
        )
    return True, ""


def iter_extended_plan_queries(
    *,
    years: Sequence[int],
    courts: Sequence[str] = (),
    judges: Sequence[str] = (),
    statutes: Sequence[Dict[str, Any]] = (),
    keywords: Sequence[str] = (),
    parties: Sequence[str] = (),
) -> Iterable[Dict[str, Any]]:
    """Phase-2 seed families beyond journal x year. Every value comes from data we hold (court directory, judge
    table, statute table, caller keyword list); nothing is invented."""
    for court in courts:
        for year in years:
            yield normalize_query_json({"court": court, "year": year})
    for judge in judges:
        for year in years:
            yield normalize_query_json({"judge": judge, "year": year})
    for st in statutes:
        name = st.get("statute")
        if not name:
            continue
        sections = st.get("sections") or [None]
        for sec in sections:
            yield normalize_query_json({"statute": name, "section": sec})
    for kw in keywords:
        for court in courts or [None]:
            yield normalize_query_json({"keyword": kw, "court": court})
    for word in parties:
        for year in years:
            yield normalize_query_json({"party": word, "year": year})


def cited_citations_in_text(text: str) -> List[str]:
    """Citations that appear verbatim in a judgment body (snowball candidates). Only strings the citation grammar
    matches in the text are returned; none are constructed."""
    from scraper.parsers.citation_extractor import extract_citations

    out: List[str] = []
    seen: Set[str] = set()
    for hit in extract_citations(text or ""):
        norm = hit.get("normalized")
        if norm and norm not in seen and hit.get("page"):
            seen.add(norm)
            out.append(norm)
    return out


def page_continuity_gaps(pages: Sequence[int], *, max_step: int = 60) -> List[Tuple[int, int]]:
    """Consecutive starting pages of one reporter-year that are further apart than `max_step` pages: a judgment
    is rarely longer than that, so the jump marks a probable hole (returned as (from_page, to_page))."""
    ordered = sorted({int(p) for p in pages if p is not None})
    return [(a, b) for a, b in zip(ordered, ordered[1:]) if b - a > max_step]


def gap_report_sort_key(entry: Dict[str, Any]) -> Tuple[int, int, str]:
    gap = int(entry.get("gap_size") or 0)
    site = int(entry.get("site_total_results") or 0)
    key = str(entry.get("query_key") or "")
    return (-gap, -site, key)
