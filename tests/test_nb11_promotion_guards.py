"""NB-11: statute promotion guards (duplicate, section gaps, source-Act mismatch) and guarded rename."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from scraper.models import DocumentQuarantine, QuarantineQueue, Statute, StatuteSection
from scraper.statute_quality.promotion_guards import (
    check_source_act,
    evaluate_promotion_guards,
    normalize_statute_title,
    section_number_gaps,
    source_short_title,
)
from scraper.tasks.promotion import promote_statute_staging, promote_staging_records, rename_statute
from tests.test_b3_statute_promotion import _make_statute_staging

AJK = "Azad Jammu and Kashmir"


def _sections(*nums, body="Section text with enough operative words to be a real provision of the Act."):
    return [
        {"section_number": str(n), "section_title": f"Section {n}", "section_text": f"{n}. {body}"}
        for n in nums
    ]


async def _staging(db, name, year, sections, *, jurisdiction=AJK, raw_text="body"):
    st = await _make_statute_staging(
        db,
        {"statute_name": name, "year_enacted": year, "jurisdiction": jurisdiction, "sections": sections},
    )
    st.raw_text = raw_text
    return st


async def _counts(db):
    statutes = (await db.execute(select(func.count()).select_from(Statute))).scalar()
    hidden = (await db.execute(select(func.count()).select_from(DocumentQuarantine))).scalar()
    queued = (await db.execute(select(func.count()).select_from(QuarantineQueue))).scalar()
    return statutes, hidden, queued


# ------------------------------------------------------------------ pure helpers
def test_normalized_title_ignores_case_punctuation_and_leading_junk():
    a = normalize_statute_title("{ the Azad Jammu and Kashmir Flood Plain Regulation Act, 2026")
    b = normalize_statute_title("The Azad Jammu and Kashmir Flood Plain Regulation Act 2026")
    c = normalize_statute_title("AZAD JAMMU AND KASHMIR FLOOD-PLAIN REGULATION ACT, 2026")
    assert a == b == c


def test_section_gaps_detected_and_lettered_inserts_allowed():
    assert section_number_gaps(_sections(2, 3, 5)) == [4]
    assert section_number_gaps(_sections(1, 2, 3, 4, 5)) == []
    assert section_number_gaps(_sections("5", "5A", "6", "7")) == []
    assert section_number_gaps(["PREAMBLE", "1", "2", "THE SCHEDULE"]) == []
    assert section_number_gaps(_sections(302, "302A", "302B")) == []


def test_source_short_title_reads_called_clause():
    text = "1. Short title and commencement.- (1) This Act may be called the Women University of Azad Jammu and Kashmir Bagh (Amendment) Act, 2026.\n(2) It shall come into force at once."
    assert source_short_title(text) == ("The Women University of Azad Jammu and Kashmir Bagh (Amendment) Act, 2026", 2026)
    ppc = "This Act shall be called the Pakistan Penal Code, and shall take effect throughout Pakistan. Substituted by Act II of 1997."
    assert source_short_title(ppc) == ("The Pakistan Penal Code", None)
    punjab = "This Ordinance may be called the 2[Punjab] Arms Ordinance 1965."
    assert source_short_title(punjab) == ("The Punjab Arms Ordinance 1965", 1965)


def test_source_act_mismatch_on_title_or_year():
    src = "This Act may be called the Women University of Azad Jammu and Kashmir Bagh (Amendment) Act, 2026."
    assert check_source_act("and Kashmir Bagh Act, 2014", 2014, src).status == "mismatch"
    assert check_source_act("The Women University of Azad Jammu and Kashmir Bagh (Amendment) Act, 2026", 2026, src).status == "match"
    assert check_source_act("The Punjab Tenancy Act, 1887 (Act XVI of 1887)", 1887, "This Act may be called the Punjab Tenancy Act, 1887.").status == "match"
    assert check_source_act("The Punjab Tenancy Act, 1887 (Act XVI of 1887)", 1887, "This Act may be called the Punjab Laws Act, 1872.").status == "mismatch"
    assert check_source_act("Anything", 2000, "no clause here").status == "unverifiable"


def test_evaluate_collects_all_reasons():
    d = evaluate_promotion_guards(
        name="Employees Act, 2026",
        year=2026,
        jurisdiction=AJK,
        sections=_sections(1, 3),
        source_text="This Act may be called the Azad Jammu and Kashmir Regularization of the Services of Ad-hoc and Contract Employees Act, 2026.",
        existing_rows=[("x", "employees act 2026", 2026, AJK)],
    )
    assert d.hold
    joined = " ".join(d.reasons)
    assert "duplicate_normalized_title_year_jurisdiction" in joined
    assert "section_number_gap" in joined
    assert "source_act_mismatch" in joined


# ------------------------------------------------------------------ promotion
@pytest.mark.asyncio
async def test_promotion_holds_normalized_duplicate_without_hiding(db):
    existing = Statute(name="The Azad Jammu and Kashmir Legislative Assembly (Speaker) Act, 1975", jurisdiction=AJK, year_enacted=1975)
    db.add(existing)
    await db.flush()
    st = await _staging(db, "The Azad Jammu and Kashmir Legislative Assembly Speaker Act, 1975", 1975, _sections(1, 2, 3))
    before = await _counts(db)
    res = await promote_statute_staging(db, st)
    assert res == "held", st.quarantine_reason
    assert st.status == "pending"
    assert "duplicate_normalized_title_year_jurisdiction" in (st.quarantine_reason or "")
    await db.refresh(existing)
    assert existing.quality_flag_duplicate_name is not True  # existing visible row is not written
    after = await _counts(db)
    assert after[:2] == before[:2]  # no new statute, nothing hidden
    assert after[2] == before[2] + 1  # held row is on the review queue


@pytest.mark.asyncio
async def test_promotion_allows_same_title_in_another_jurisdiction_or_year(db):
    db.add(Statute(name="The Tenancy Act, 1887", jurisdiction="Punjab", year_enacted=1887))
    await db.flush()
    st = await _staging(db, "Tenancy Act, 1887", 1887, _sections(1, 2), jurisdiction="Khyber Pakhtunkhwa")
    assert await promote_statute_staging(db, st) == "promoted"


@pytest.mark.asyncio
async def test_promotion_holds_section_number_gap(db):
    st = await _staging(db, "The Sample Gap Act, 2026", 2026, _sections(2, 3, 5))
    before = await _counts(db)
    assert await promote_statute_staging(db, st) == "held"
    assert "section_number_gap: missing 4" in (st.quarantine_reason or "")
    assert st.status == "pending"
    after = await _counts(db)
    assert after[:2] == before[:2]  # no new statute, nothing hidden
    assert after[2] == before[2] + 1  # held row is on the review queue


@pytest.mark.asyncio
async def test_promotion_holds_source_act_mismatch(db):
    raw = (
        "An Act further to amend the Women University of Azad Jammu and Kashmir Bagh Act, 2014.\n"
        "1. Short title and commencement.- (1) This Act may be called the Women University of Azad Jammu and Kashmir Bagh (Amendment) Act, 2026."
    )
    st = await _staging(db, "and Kashmir Bagh Act, 2014", 2014, _sections(1, 2, 3), raw_text=raw)
    before = await _counts(db)
    assert await promote_statute_staging(db, st) == "held"
    assert "source_act_mismatch" in (st.quarantine_reason or "")
    after = await _counts(db)
    assert after[:2] == before[:2]  # no new statute, nothing hidden
    assert after[2] == before[2] + 1  # held row is on the review queue


@pytest.mark.asyncio
async def test_promotion_passes_when_source_matches(db):
    raw = "1. Short title.- (1) This Act may be called the Azad Jammu and Kashmir Finance Act, 2026."
    # The promoted sections must end at the same section as the source.
    raw += "\n" + "\n".join(s["section_text"] for s in _sections(2, 3))
    st = await _staging(db, "Azad Jammu and Kashmir Finance Act, 2026", 2026, _sections(1, 2, 3), raw_text=raw)
    assert await promote_statute_staging(db, st) == "promoted"


@pytest.mark.asyncio
async def test_held_row_is_not_picked_up_again_by_batch(db):
    st = await _staging(db, "The Sample Gap Act, 2026", 2026, _sections(1, 3))
    await db.commit()
    counts = await promote_staging_records(limit=50)
    assert counts["statutes_held"] == 1
    await db.refresh(st)
    assert st.status == "pending"
    counts2 = await promote_staging_records(limit=50)
    assert counts2["statutes_held"] == 0


@pytest.mark.asyncio
async def test_repromotion_onto_same_row_is_not_a_duplicate(db):
    st = await _staging(db, "The Sample Same Act, 2020", 2020, _sections(1, 2))
    assert await promote_statute_staging(db, st) == "promoted"
    st2 = await _staging(db, "The Sample Same Act, 2020", 2020, _sections(1, 2, 3))
    assert await promote_statute_staging(db, st2) in ("promoted", "duplicate")


# ------------------------------------------------------------------ rename
@pytest.mark.asyncio
async def test_rename_held_and_flagged_when_it_would_duplicate(db):
    a = Statute(name="(MIST), Muzaffarabad Act, 2026", jurisdiction=AJK, year_enacted=2026)
    b = Statute(name="The Muzaffarabad Institute of Science and Technology (MIST), Muzaffarabad Act, 2026", jurisdiction=AJK, year_enacted=2026)
    db.add_all([a, b])
    await db.flush()
    res = await rename_statute(db, a.id, b.name)
    assert res["result"] == "held"
    await db.refresh(a)
    await db.refresh(b)
    assert a.name == "(MIST), Muzaffarabad Act, 2026"
    assert a.quality_flag_duplicate_name is not True and b.quality_flag_duplicate_name is not True
    assert (await db.execute(select(func.count()).select_from(DocumentQuarantine))).scalar() == 0


@pytest.mark.asyncio
async def test_rename_applies_when_no_duplicate(db):
    a = Statute(name="Employees Act, 2026", jurisdiction=AJK, year_enacted=2026, canonical_name_key="employees act, 2026")
    db.add(a)
    await db.flush()
    new = "The Azad Jammu and Kashmir Regularization of the Services of Ad-hoc and Contract Employees Act, 2026"
    res = await rename_statute(db, a.id, new)
    assert res["result"] == "renamed"
    await db.refresh(a)
    assert a.name == new
    assert a.canonical_name_key and a.canonical_name_key != "employees act, 2026"
    assert (await db.execute(select(func.count()).select_from(StatuteSection))).scalar() == 0
