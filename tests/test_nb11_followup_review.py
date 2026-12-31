"""Database tests for audited reviewer overrides, rename locking and near-duplicate holds."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select, text

from scraper.models import DocumentQuarantine, ExtractionAudit, QuarantineQueue, Statute
from scraper.routers.review import Resolution, resolve
from scraper.statute_quality import pakistancode_pdf_watch as watch
from scraper.tasks.promotion import promote_statute_staging, rename_statute
from tests.test_nb11_audit_r1_fixes import GOOD
from tests.test_nb11_promotion_guards import AJK, _sections, _staging

CASES = json.loads((Path(__file__).parent / "fixtures" / "nb11" / "r2_hold_cases.json").read_text())


async def _held(db, name="The Sample Review Override Act, 2026", sections=None):
    st = await _staging(db, name, 2026, sections or _sections(1, 3))
    assert await promote_statute_staging(db, st) == "held"
    item = (
        await db.execute(select(QuarantineQueue).where(QuarantineQueue.statutes_staging_id == st.id))
    ).scalar_one()
    return st, item


async def _audits(db, st):
    return (
        await db.execute(
            select(ExtractionAudit).where(
                ExtractionAudit.staging_id == st.id,
                ExtractionAudit.extractor == "reviewer_override",
            )
        )
    ).scalars().all()


@pytest.mark.asyncio
async def test_reviewer_override_promotes_once_and_records_audit(db):
    st, item = await _held(db)
    reason = "Compared with the official gazette; section 2 was never printed in this copy."
    res = await resolve(
        str(item.id),
        Resolution(resolution="promoted", reviewer="reviewer-a", notes=reason, override_guards=True),
        db,
    )
    assert res == {"result": "promoted"}, st.quarantine_reason
    statute = (await db.execute(select(Statute).where(Statute.name == "The Sample Review Override Act, 2026"))).scalar_one()
    assert st.promoted_to_id == statute.id
    assert item.reviewed and item.reviewed_by == "reviewer-a"
    assert item.resolution == "promoted" and item.resolution_notes == reason
    recorded = item.details["reviewer_override"]
    assert recorded["reviewer"] == "reviewer-a"
    assert recorded["reason"] == reason
    assert "section_number_gap: missing 2" in recorded["overridden_reasons"]
    assert recorded["promoted_to_id"] == str(statute.id)
    audits = await _audits(db, st)
    assert len(audits) == 1
    assert audits[0].reconciled_json["reviewer"] == "reviewer-a"
    assert audits[0].reconciled_json["queue_id"] == str(item.id)
    assert not (await db.execute(select(DocumentQuarantine))).scalars().all()

    with pytest.raises(HTTPException) as exc:
        await resolve(
            str(item.id),
            Resolution(resolution="promoted", reviewer="reviewer-b", notes="again", override_guards=True),
            db,
        )
    assert exc.value.status_code == 409

    # A later staging record of the same incomplete Act is still guarded.
    later = await _staging(db, "The Later Review Override Act, 2026", 2026, _sections(1, 3))
    assert await promote_statute_staging(db, later) == "held"


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewer,notes", [("reviewer-a", None), ("reviewer-a", "   "), ("  ", "Checked the gazette.")])
async def test_override_requires_reviewer_and_written_reason(db, reviewer, notes):
    st, item = await _held(db)
    item_id = str(item.id)
    await db.commit()
    with pytest.raises(HTTPException) as exc:
        await resolve(
            item_id,
            Resolution(resolution="promoted", reviewer=reviewer, notes=notes, override_guards=True),
            db,
        )
    assert exc.value.status_code == 422
    await db.refresh(item)
    await db.refresh(st)
    assert not item.reviewed
    assert st.status == "pending"
    assert not await _audits(db, st)


@pytest.mark.asyncio
async def test_approval_without_override_rechecks_guards(db):
    st, item = await _held(db)
    first = await resolve(str(item.id), Resolution(resolution="promoted", reviewer="reviewer-a"), db)
    assert first == {"result": "held"}
    assert not item.reviewed and st.status == "pending"
    queue = (
        await db.execute(select(QuarantineQueue).where(QuarantineQueue.statutes_staging_id == st.id))
    ).scalars().all()
    assert len(queue) == 1

    data = copy.deepcopy(st.reconciled_json)
    data["statute_name"] = "The Example Act, 2020"
    data["year_enacted"] = 2020
    data["sections"] = copy.deepcopy(GOOD)
    st.reconciled_json = data
    await db.flush()
    second = await resolve(
        str(item.id),
        Resolution(resolution="promoted", reviewer="reviewer-a", notes="Corrected the missing section."),
        db,
    )
    assert second == {"result": "promoted"}, st.quarantine_reason
    assert item.reviewed
    assert "reviewer_override" not in item.details
    assert not await _audits(db, st)


@pytest.mark.asyncio
async def test_override_cannot_be_used_to_reject(db):
    st, item = await _held(db)
    item_id = str(item.id)
    await db.commit()
    with pytest.raises(HTTPException) as exc:
        await resolve(
            item_id,
            Resolution(resolution="rejected", reviewer="reviewer-a", notes="No.", override_guards=True),
            db,
        )
    assert exc.value.status_code == 422
    await db.refresh(item)
    assert not item.reviewed
    assert not (await db.execute(select(DocumentQuarantine))).scalars().all()


@pytest.mark.asyncio
async def test_promotion_holds_rawlakot_near_duplicate_and_changes_no_existing_row(db):
    a, b = CASES["cc9c5485"], CASES["a1a4fa29"]
    complete = await _staging(
        db, b["name"], b["year"], copy.deepcopy(b["sections"]), jurisdiction=b["jurisdiction"],
        raw_text="\n".join(s["section_text"] for s in b["sections"]),
    )
    assert await promote_statute_staging(db, complete) == "promoted", complete.quarantine_reason
    existing_id = complete.promoted_to_id
    incoming = copy.deepcopy(b["sections"])
    st = await _staging(
        db, a["name"], a["year"], incoming, jurisdiction=a["jurisdiction"],
        raw_text="\n".join(s["section_text"] for s in incoming),
    )
    assert await promote_statute_staging(db, st) == "held"
    assert "duplicate_normalized_title_year_jurisdiction" in st.quarantine_reason
    rows = (await db.execute(select(Statute))).scalars().all()
    assert [(r.id, r.name) for r in rows] == [(existing_id, b["name"])]
    assert not (await db.execute(select(DocumentQuarantine))).scalars().all()


@pytest.mark.asyncio
async def test_rename_locks_near_duplicate_candidates_for_update(db):
    a, b = CASES["cc9c5485"], CASES["a1a4fa29"]
    existing = Statute(name=b["name"], jurisdiction=b["jurisdiction"], year_enacted=b["year"])
    target = Statute(name="Unrelated Housing Act, 1985", jurisdiction=AJK, year_enacted=1985)
    db.add_all([existing, target])
    await db.flush()

    statements = []
    conn = (await db.connection()).sync_connection

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    event.listen(conn, "before_cursor_execute", capture)
    try:
        res = await rename_statute(db, target.id, a["name"])
    finally:
        event.remove(conn, "before_cursor_execute", capture)

    assert res["result"] == "held", res
    assert res["reason"] == "duplicate_normalized_title_year_jurisdiction"
    assert res["duplicate_ids"] == [str(existing.id)]
    assert "pg_advisory_xact_lock" in statements[0][0]
    candidate_locks = [
        (sql, params) for sql, params in statements
        if "FOR UPDATE" in sql and "ORDER BY statute.id" in sql
    ]
    assert len(candidate_locks) == 1, statements
    assert str(existing.id).replace("-", "") in str(candidate_locks[0][1]).replace("-", "")
    await db.refresh(target)
    await db.refresh(existing)
    assert target.name == "Unrelated Housing Act, 1985"
    assert existing.name == b["name"]


@pytest.mark.asyncio
async def test_pdf_watch_query_returns_stored_section_numbers(db, monkeypatch):
    from scraper.parsers import pdf_extractor

    sections = [
        {"section_number": "1", "section_title": "Short title", "section_text": "This Act may be called the Example Act, 2020."},
        {"section_number": "2", "section_title": "Definitions", "section_text": "In this Act the prescribed authority means the authority notified by the Government."},
        {"section_number": "3", "section_title": "Rules", "section_text": "The Government may by notification make rules for carrying out the purposes of this Act."},
    ]
    st = await _staging(db, "The Example Act, 2020", 2020, copy.deepcopy(sections))
    assert await promote_statute_staging(db, st) == "promoted", st.quarantine_reason
    await db.execute(
        text("UPDATE statute SET source_url = :url WHERE id = :id"),
        {"url": "https://pakistancode.gov.pk/pdffiles/example.pdf", "id": st.promoted_to_id},
    )
    rows = (await db.execute(watch.ROWS_SQL)).all()
    assert len(rows) == 1
    stored = rows[0].stored_sections
    if isinstance(stored, str):
        stored = json.loads(stored)
    assert [s["section_number"] for s in stored] == ["1", "2", "3"]
    pdf = "\n".join(s["section_number"] + ". " + s["section_title"] + ".- " + s["section_text"] for s in sections)
    monkeypatch.setattr(pdf_extractor, "_pdfplumber_extract", lambda b: (pdf, 1, False))
    res = watch.compare_stored_text_to_pdf(rows[0].stored_text, b"%PDF-test", sections=stored)
    assert res["status"] == "same", res
