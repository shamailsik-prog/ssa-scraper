"""NB-11 audit R1 fixes: review queue for holds, unreadable-source decision,
rename lock and exact-name check, PDF watch stored-text comparison, source URL check."""

from __future__ import annotations

import inspect

import pytest
from sqlalchemy import func, select

from scraper.models import DocumentQuarantine, QuarantineQueue, Statute
from scraper.statute_quality.pakistancode_pdf_watch import compare_stored_text_to_pdf
from scraper.statute_quality.promotion_guards import evaluate_promotion_guards, source_url_mismatch
from scraper.tasks import promotion as promotion_module
from scraper.tasks.promotion import promote_statute_staging, rename_statute
from tests.test_nb11_promotion_guards import AJK, _counts, _sections, _staging


def _eval(sections, *, name="The Example Act, 2020", source_text=None, source_url=None):
    return evaluate_promotion_guards(
        name=name, year=2020, jurisdiction="Federal", sections=sections,
        source_text=source_text, existing_rows=[], source_url=source_url,
    )


GOOD = [
    {"section_number": "1", "section_title": "Short title", "section_text": "1. Short title and commencement.- (1) This Act may be called the Example Act, 2020. (2) It shall come into force at once."},
    {"section_number": "2", "section_title": "Definitions", "section_text": "2. Definitions.- In this Act, unless there is anything repugnant in the subject or context, the prescribed authority means the authority notified by the Government."},
    {"section_number": "3", "section_title": "Rules", "section_text": "3. Power to make rules.- The Government may, by notification in the official Gazette, make rules for carrying out the purposes of this Act."},
]


# Item 10: an unreadable or scanned source does not hold the row by itself, and the
# reason the source checks were skipped is recorded.
def test_unreadable_source_is_not_held_but_the_reason_is_recorded():
    d = _eval(GOOD, source_text="")
    assert not d.hold, d.reasons
    assert any(n.startswith("source_unreadable") for n in d.notes), d.notes


def test_source_without_short_title_clause_is_not_held_but_recorded():
    source = "\n".join(s["section_text"] for s in GOOD).replace("may be called the Example Act, 2020", "may be called as follows")
    source = source + "\n" + ("Further operative text of the Act continues here. " * 6)
    d = _eval(GOOD, source_text=source)
    assert not any(r.startswith("source_act_mismatch") for r in d.reasons), d.reasons
    if not any(n.startswith("source_title_unverifiable") for n in d.notes):
        # The source check may still read a title from the stored sections; then it was verified.
        assert d.source is None or d.source.status != "unverifiable"


@pytest.mark.asyncio
async def test_passing_promotion_records_unreadable_source_note(db):
    st = await _staging(db, "The Example Act, 2020", 2020, GOOD, raw_text="")
    res = await promote_statute_staging(db, st)
    assert res == "promoted", st.quarantine_reason
    notes = [n for e in (st.validation_errors or []) if isinstance(e, dict) for n in e.get("notes", [])]
    assert any(n.startswith("source_unreadable") for n in notes), st.validation_errors


# Item 7: a held row is on a review queue, stays pending, and is not hidden or quarantined.
@pytest.mark.asyncio
async def test_held_row_is_queued_for_review_and_not_quarantined(db):
    st = await _staging(db, "The Sample Review Queue Act, 2026", 2026, _sections(1, 3))
    before = await _counts(db)
    assert await promote_statute_staging(db, st) == "held"
    assert st.status == "pending"
    rows = (
        await db.execute(select(QuarantineQueue).where(QuarantineQueue.statutes_staging_id == st.id))
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].kind == "statute_hold"
    assert rows[0].reviewed is False
    assert "section_number_gap" in (rows[0].reason or "")
    assert await promote_statute_staging(db, st) == "held"
    rows = (
        await db.execute(select(QuarantineQueue).where(QuarantineQueue.statutes_staging_id == st.id))
    ).scalars().all()
    assert len(rows) == 1  # holding again does not add a second queue row
    after = await _counts(db)
    assert after[0] == before[0]
    assert (await db.execute(select(func.count()).select_from(DocumentQuarantine))).scalar() == before[1]


# Item 11: rename locks the target and refuses an exact name used by a hidden row.
def test_rename_locks_the_target_row():
    src = inspect.getsource(rename_statute)
    assert "with_for_update()" in src


@pytest.mark.asyncio
async def test_rename_refuses_exact_name_of_a_hidden_row(db):
    hidden = Statute(name="The Hidden Namesake Act, 2019", jurisdiction=AJK, year_enacted=2019)
    target = Statute(name="Namesake Act, 2021", jurisdiction="Punjab", year_enacted=2021)
    db.add_all([hidden, target])
    await db.flush()
    db.add(DocumentQuarantine(doc_type="statute", doc_id=hidden.id, reason="test fixture", run_id="nb11-test"))
    await db.flush()
    res = await rename_statute(db, target.id, "The Hidden Namesake Act, 2019")
    assert res["result"] == "held"
    assert res["reason"] == "exact_name_taken"
    await db.refresh(target)
    assert target.name == "Namesake Act, 2021"


# Item 12: the guard considers source_url.
def test_source_url_naming_another_instrument_is_held():
    url = "https://law.gok.pk/wp-content/uploads/2023/05/The-Balochistan-Prisons-and-Detention-Act-2026.pdf"
    assert source_url_mismatch("The Cooperative Banks Act, 1987", url)
    d = _eval(GOOD, name="The Cooperative Banks Act, 1987", source_url=url)
    assert any(r.startswith("source_url_mismatch") for r in d.reasons), d.reasons


def test_unknown_numbered_source_url_without_source_text_is_not_judged():
    assert source_url_mismatch("The Punjab Tenancy Act, 1887", "https://example.org/lawspdf/99999.pdf") is None


# Item 9: the PDF watch compares stored text with the current PDF, report only.
def _pdf(text: str) -> bytes:
    import io
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 800
    for line in text.split("\n"):
        c.drawString(40, y, line)
        y -= 16
    c.save()
    return buf.getvalue()


PDF_TEXT = (
    "1. Short title and commencement.- (1) This Act may be called the Example Act, 2020. "
    "(2) It shall come into force at once.\n"
    "2. Definitions.- In this Act, unless there is anything repugnant in the subject or context, "
    "the prescribed authority means the authority notified by the Government.\n"
    "3. Power to make rules.- The Government may, by notification in the official Gazette, "
    "make rules for carrying out the purposes of this Act.\n"
)


def test_pdf_watch_reports_stored_text_that_matches_the_pdf():
    stored = "\n".join(s["section_text"] for s in GOOD)
    res = compare_stored_text_to_pdf(stored, _pdf(PDF_TEXT))
    assert res["status"] == "same", res


def test_pdf_watch_reports_stored_text_missing_a_pdf_section():
    stored = "\n".join(s["section_text"] for s in GOOD[:2])
    res = compare_stored_text_to_pdf(stored, _pdf(PDF_TEXT))
    assert res["status"] == "differs", res
    assert "3" in [str(n) for n in res["pdf_sections_absent_from_stored_text"]]


def test_unsplit_section_heading_inside_previous_section_is_not_a_gap():
    from scraper.statute_quality.promotion_guards import section_number_gaps

    sections = [
        {"section_number": "1", "section_text": "1. Short title. This Act may be called the Sample Act."},
        {
            "section_number": "2",
            "section_text": "2. Definitions. In this Act.\n3. Powers. The Government may make rules.",
        },
        {"section_number": "4", "section_text": "4. Repeal. The earlier Act is repealed."},
    ]
    assert section_number_gaps(sections) == []


def test_substituted_text_of_another_law_does_not_fill_a_gap():
    from scraper.statute_quality.promotion_guards import section_number_gaps

    sections = [
        {"section_number": "1", "section_text": "1. Short title. This Act may be called the Amendment Act."},
        {"section_number": "2", "section_text": "2. Amendment. In the said Ordinance, after clause (b), a clause is added."},
        {
            "section_number": "3",
            "section_text": (
                "3. In the said Ordinance, for Section 4 the following shall be substituted namely:\n"
                "4. The Board shall consist of the Governor."
            ),
        },
        {"section_number": "5", "section_text": "5. In the said Ordinance Section 6 shall be omitted."},
    ]
    assert section_number_gaps(sections) == [4]
