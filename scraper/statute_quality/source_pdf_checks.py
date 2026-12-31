"""Source-PDF checks that only detect and report. Nothing here writes to statute rows.

* `tiny_against_source`: a visible Act whose stored text is tiny compared with the
  text of its source PDF (for example the Balochistan Prisons Act 2026 stored as a
  few Schedule rows).
* `compare_pdf_fingerprint`: a Pakistan Code PDF whose bytes (SHA-256), ETag or
  Last-Modified differ from the recorded baseline. A change is flagged for review;
  it is never applied to the corpus.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Optional

TINY_RATIO = 0.25
TINY_MIN_SOURCE_CHARS = 2000


def text_chars(text: Optional[str]) -> int:
    return len(" ".join((text or "").split()))


def tiny_against_source(
    stored_chars: int,
    source_chars: int,
    *,
    ratio: float = TINY_RATIO,
    min_source_chars: int = TINY_MIN_SOURCE_CHARS,
) -> bool:
    """True when the source PDF has real text and the stored text is below `ratio` of it."""
    if source_chars < min_source_chars:
        return False
    return stored_chars < ratio * source_chars


@dataclass
class PdfFingerprint:
    sha256: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    size: Optional[int] = None

    def as_dict(self) -> dict[str, Any]:
        return {"sha256": self.sha256, "etag": self.etag, "last_modified": self.last_modified, "size": self.size}


def fingerprint_pdf(body: bytes, headers: Optional[dict[str, str]] = None) -> PdfFingerprint:
    lower = {k.lower(): v for k, v in (headers or {}).items()}
    return PdfFingerprint(
        sha256=hashlib.sha256(body).hexdigest() if body else None,
        etag=lower.get("etag"),
        last_modified=lower.get("last-modified"),
        size=len(body) if body is not None else None,
    )


@dataclass
class PdfChange:
    status: str  # "unchanged" | "changed" | "new" | "unavailable"
    reasons: list[str] = field(default_factory=list)


def compare_pdf_fingerprint(baseline: Optional[dict[str, Any]], current: Optional[PdfFingerprint]) -> PdfChange:
    """Compare a recorded baseline with the current fingerprint. Pure; never applies anything."""
    if current is None or not current.sha256:
        return PdfChange("unavailable", ["source PDF could not be fetched"])
    if not baseline:
        return PdfChange("new", ["no baseline recorded yet"])
    reasons = []
    if baseline.get("sha256") and baseline["sha256"] != current.sha256:
        reasons.append("sha256 differs")
    if baseline.get("etag") and current.etag and baseline["etag"] != current.etag:
        reasons.append("etag differs")
    if (
        baseline.get("last_modified")
        and current.last_modified
        and baseline["last_modified"] != current.last_modified
        and not baseline.get("sha256")
    ):
        reasons.append("last-modified differs")
    return PdfChange("changed", reasons) if reasons else PdfChange("unchanged")
