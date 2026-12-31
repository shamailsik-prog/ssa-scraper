import html
from pathlib import Path

import pytest

from scraper import pls_case_file_guard as guard
from scraper import worker_drain
from scraper.auth.session_manager import PageResult, classify_case_file_response
from scraper.models import PlsSearchHarvestQuery
from scraper.tasks import pls_search_harvest as harvest
from tests.test_empty_detail_stall import _empty_harness, _pls_cfg

JUDGMENT = (Path(__file__).parent / "fixtures" / "pls_1985_scmr_689.txt").read_text(encoding="utf-8")


def test_1985_scmr_689_employment_quota_is_a_judgment():
    assert len(JUDGMENT) == 7281
    assert "1985 S C M R 689" in JUDGMENT
    assert "quota" in JUDGMENT
    assert classify_case_file_response(200, JUDGMENT) == "ok"
    wrapped = "<html><body>" + html.escape(JUDGMENT).replace("\n", "<br>") + "</body></html>"
    assert classify_case_file_response(200, wrapped) == "ok"
    page = PageResult(
        url="https://example.test/case",
        html=wrapped + "<p>rate limit exceeded</p>",
        status=200,
        metadata={
            "case_file_status": 200,
            "case_file_reason": classify_case_file_response(200, JUDGMENT),
            "case_description_modal_text": JUDGMENT,
        },
    )
    assert guard.page_throttle_reason(page) is None
    assert harvest.search_page_throttle_reason(page) is None


async def test_1985_scmr_689_harvest_continues_without_pause(db, monkeypatch):
    q = PlsSearchHarvestQuery(
        source_name="PakistanLawSite", query_key="judgment-quota", query_json={}, status="in_progress"
    )
    db.add(q)
    await db.flush()
    metadata = {"case_file_status": 200, "case_file_reason": classify_case_file_response(200, JUDGMENT)}
    runner = _empty_harness(db, monkeypatch, ["staged"] * 6, metadata=metadata)
    out = await runner.run_query(q, {})
    assert not out.get("paused")
    assert harvest.case_file_pause_active(await _pls_cfg(db)) is None
    assert "https://example.test/case/1" in runner.pipeline.fetched_details
    await db.rollback()


@pytest.mark.parametrize(
    "body,expected",
    [
        ('{"throttled":true,"message":"You are sending requests too quickly. Please wait a minute and try again."}', "throttled_429"),
        ('{"message":"Too many requests"}', "throttled_429"),
        ("<html><script>alert('Rate limit exceeded');</script><body></body></html>", "throttled_429"),
        ("<p>Your daily limit has been reached.</p>", "usage_limit"),
        ('{"error":"Quota exceeded"}', "usage_limit"),
        ("<div>You need an active subscription to view this document.</div>", "usage_limit"),
        ("Usage limit", "usage_limit"),
    ],
)
def test_actual_limit_messages_are_still_detected(body, expected):
    assert classify_case_file_response(200, body) == expected


@pytest.mark.parametrize("phrase", ["too many requests", "rate limit", "too quickly", "daily limit", "subscription", "usage limit"])
def test_judgment_text_never_becomes_a_textual_throttle(phrase):
    body = JUDGMENT + "\nThe court also referred to " + phrase + "."
    assert classify_case_file_response(200, body) == "ok"
    assert classify_case_file_response(200, "", captured_body=body) == "ok"


def test_short_judgment_and_http_throttle_statuses():
    short = (
        "1985 SCMR 689. Before Mr Justice Abdul Kadir Shaikh. "
        "The petitioner versus the respondent. The petitioner claimed consideration against an employment quota. "
        "The appeal is dismissed."
    )
    assert classify_case_file_response(200, short) == "ok"
    assert classify_case_file_response(429, JUDGMENT) == "throttled_429"
    assert classify_case_file_response(503, "") == "throttled_503"


@pytest.fixture
def drain_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_drain, "_marker", lambda pid: str(tmp_path / f"drain-{pid}"))
    yield
    worker_drain.clear_drain()


async def test_warm_shutdown_stops_harvest_after_current_case_and_resumes(db, monkeypatch, drain_marker):
    from scraper.tasks import celery_app
    from celery.signals import worker_shutting_down

    q = PlsSearchHarvestQuery(
        source_name="PakistanLawSite", query_key="drain", query_json={}, status="in_progress"
    )
    db.add(q)
    await db.flush()
    runner = _empty_harness(db, monkeypatch, ["staged"] * 6)
    original = runner.pipeline.preserve_and_extract

    async def preserve(detail, route, row):
        result = await original(detail, route, row)
        if result == "staged" and not worker_drain.drain_requested():
            worker_shutting_down.send(sender="scraper-login@test", sig="SIGTERM", how="Warm", exitcode=0)
        return result

    runner.pipeline.preserve_and_extract = preserve
    out = await runner.run_query(q, {})
    assert runner.pipeline.fetched_details == ["https://example.test/case/1"]
    assert q.cursor_json["page"] == 1
    assert q.cursor_json["row_index"] == 1
    assert q.status == "in_progress"
    assert not (q.cursor_json or {}).get("harvest_empty_passes")
    assert harvest._continue_slot({**out, "query_key": q.query_key, "slot": 1}) is None

    celery_app._clear_stale_drain_marker()
    assert not worker_drain.drain_requested()
    resumed = _empty_harness(db, monkeypatch, ["staged"] * 6)
    await resumed.run_query(q, {})
    assert resumed.pipeline.fetched_details[0] == "https://example.test/case/2"


def test_parent_shutdown_marker_is_visible_to_child(drain_marker, monkeypatch):
    monkeypatch.setattr(worker_drain.os, "getpid", lambda: 101)
    monkeypatch.setattr(worker_drain.os, "getppid", lambda: 1)
    assert not worker_drain.drain_requested()
    worker_drain.request_drain()
    monkeypatch.setattr(worker_drain.os, "getpid", lambda: 202)
    monkeypatch.setattr(worker_drain.os, "getppid", lambda: 101)
    assert worker_drain.drain_requested()
    monkeypatch.setattr(worker_drain.os, "getpid", lambda: 101)
    worker_drain.clear_drain()
    assert not worker_drain.drain_requested()
