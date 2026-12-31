"""Distinguish PLS judgment text from throttle and usage-limit messages."""
from __future__ import annotations

import html
import json
import re
from typing import Any, List, Tuple

_HIDDEN = re.compile(r"<(script|style)\b[^>]*>(.*?)</\1\s*>", re.I | re.S)
_ALERT = re.compile(r"""(?:alert|Swal\.fire|toastr\.error|toastr\.warning)\s*\(\s*(['"])(.*?)\1""", re.I | re.S)
_CITATION = re.compile(
    r"\b(?:18|19|20)\d{2}\s+(?:s\s*c\s*m\s*r|p\s*l\s*d|c\s*l\s*c|y\s*l\s*r|p\s*l\s*c|"
    r"p\s*t\s*d|p\s*c\s*r\s*l\s*j|m\s*l\s*d|c\s*l\s*d|p\s*t\s*c|s\s*c|lhc|shc)\b",
    re.I,
)
_BENCH = re.compile(
    r"\b(?:before\s+(?:mr\.?|mrs\.?|ms\.?|justice|the\s+honou?rable)|present\s*:|"
    r"honou?rable\s+(?:mr\.?|justice)|justice\s+\w+)",
    re.I,
)
_PARTIES = re.compile(r"\b(?:versus|petitioners?|respondents?|appellants?|applicant|accused)\b", re.I)
_DECISION = re.compile(
    r"\b(?:judgment|judgement|petition|appeal|court|tribunal|plaintiff|defendant|"
    r"leave to appeal|dismissed|ordered|order)\b",
    re.I,
)

THROTTLE_RE = re.compile(
    r"\b(?:too many requests|too quickly|rate[\s_-]*limit(?:ed|ing|s)?|"
    r"request(?:s)? (?:was|were|has been|have been) throttled)\b",
    re.I,
)
USAGE_RE = re.compile(
    r"\b(?:daily limit|usage limit|download limit|viewing limit|monthly limit|limit exceeded|"
    r"(?:daily|download|monthly|usage|viewing|your|account)\s+quota|"
    r"quota\s+(?:(?:has|have)\s+been\s+|is\s+|was\s+)?(?:exceeded|exhausted|reached|used up|over|expired|finished)|"
    r"(?:exceeded|exhausted|reached)\s+(?:the\s+|your\s+)?(?:\w+\s+)?quota|"
    r"(?:your|an?|active|valid|premium|paid)\s+subscription|"
    r"subscription\s+(?:(?:has|is|was)\s+)?(?:expired|required|needed|ended|inactive|limit)|"
    r"(?:upgrade|renew|purchase|requires?)\s+(?:your\s+|a\s+)?subscription)\b",
    re.I,
)
_LEADING_ALERT = re.compile(
    r"^\W*(?:(?:error|warning|sorry|alert|notice|access denied|429|503)\b[\s:!.-]*)*"
    r"(?:too many requests|rate[\s_-]*limit|you are sending requests|you(?:'ve| have)? "
    r"(?:exceeded|reached|exhausted)|daily limit|usage limit|quota exceeded|"
    r"your (?:daily |usage |download )?(?:quota|limit|subscription)|subscription)",
    re.I,
)


def visible_text(value: str) -> str:
    raw = _HIDDEN.sub(" ", value or "")
    raw = re.sub(r"<[^>]+>", " ", raw)
    return " ".join(html.unescape(raw).replace("\xa0", " ").split())


def is_judgment_body(value: Any) -> bool:
    text = visible_text(str(value or ""))
    if not text:
        return False
    head = text[:1500]
    citation = bool(_CITATION.search(head))
    bench = bool(_BENCH.search(head))
    parties = len(set(m.group(0).lower() for m in _PARTIES.finditer(head)))
    decisions = len(set(m.group(0).lower() for m in _DECISION.finditer(text[:4000])))
    score = (2 if citation else 0) + (2 if bench else 0) + min(parties, 2) + min(decisions, 3)

    # An explicit alert at the start remains an alert, even if a long error page follows it.
    if _LEADING_ALERT.search(text) and not (citation and bench):
        return False
    if len(text) >= 120 and score >= 4 and (citation or bench or parties >= 2):
        return True
    # Substantial non-alert content is a document even if its caption uses a different format.
    return len(text) > 2000


def response_parts(body: Any) -> Tuple[str, bool]:
    """Return visible message/document text and whether a known JSON throttle flag is set."""
    text = str(body or "")
    stripped = text.strip()
    parsed = None
    if stripped[:1] in ("{", "[", '"'):
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            parsed = None

    if parsed is not None:
        chunks: List[str] = []
        flagged = False

        def walk(v: Any, depth: int = 0) -> None:
            nonlocal flagged
            if depth > 5:
                return
            if isinstance(v, dict):
                if v.get("throttled") is True or str(v.get("throttled", "")).lower() == "true":
                    flagged = True
                for key, item in v.items():
                    if str(key).lower() in ("status", "statuscode", "status_code", "code") and str(item) == "429":
                        flagged = True
                    walk(item, depth + 1)
            elif isinstance(v, list):
                for item in v[:50]:
                    walk(item, depth + 1)
            elif isinstance(v, str):
                chunks.append(v)

        walk(parsed)
        text = "\n".join(chunks)
    else:
        flagged = bool(re.search(r'"throttled"\s*:\s*true', text, re.I))

    alerts = []
    for hidden in _HIDDEN.finditer(text):
        for alert in _ALERT.finditer(hidden.group(2)):
            alerts.append(alert.group(2))
    visible = visible_text(text)
    if alerts and not visible:
        visible = visible_text(" ".join(alerts))
    return visible, flagged
