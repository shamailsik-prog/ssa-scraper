
"""Follow-up tests for the PR #444 audit findings."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from scraper import pls_case_file_guard as guard
from scraper.auth.session_manager import PageResult, classify_case_file_response
from scraper.models import PlsSearchHarvestQuery, ScraperSource, SourceProvenance
from scraper.security import ExplicitBlock
from scraper.tasks import pls_search_harvest as harvest
from scraper.tasks.pakistanlawsite import CaseFilePaused, PakistanLawSitePipeline
from tests.test_empty_detail_stall import _empty_harness, _pls_cfg


async def _query(db, key="followup", **kw):
    q = PlsSearchHarvestQuery(
        source_name="PakistanLawSite", query_key=key, query_json={}, status=kw.pop("status", "in_progress"), **kw
    )
    db.add(q)
    await db.flush()
    return q


async def _set(db, **patch):
    await guard.write_config(db, patch)
    await db.commit()


async def _expire(db):
    await _set(db, pls_case_file_pause_until=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())


def _clear_query_backoff(q):
    c = dict(q.cursor_json or {})
    c.pop("harvest_retry_after", None)
    q.cursor_json = c


# ---------------------------------------------------------------- M1

async def test_persistent_empty_case_goes_to_review_after_cap(db, monkeypatch):
    q = await _query(db)
    cap = harvest.EMPTY_CASE_MAX_ATTEMPTS
    for attempt in range(1, cap + 1):
        if harvest.case_file_pause_active(await _pls_cfg(db)) or (await _pls_cfg(db)).get(guard.PAUSE_KEY):
            await _expire(db)
        _clear_query_backoff(q)
        results = ["staged", "empty"] if attempt == 1 else ["empty"]
        runner = _empty_harness(db, monkeypatch, results)
        await runner.run_query(q, {})
        rec = await guard.get_case_record(db, "https://example.test/case/2")
        assert rec["attempts"] == attempt
        if attempt < cap:
            assert rec["state"] == "retrying"
            assert q.cursor_json["row_index"] == 1
        else:
            assert rec["state"] == "empty_after_retries"
            assert runner.pipeline.fetched_details[0] == "https://example.test/case/2"
            assert "https://example.test/case/3" in runner.pipeline.fetched_details

    samples = (q.cursor_json or {}).get("unresolved_samples") or []
    assert any(s.get("result") == "empty_after_retries" and s.get("detail_url") == "https://example.test/case/2" for s in samples)

    # A later walk through the same query skips the terminal case without fetching it.
    q.status = "in_progress"
    q.pages_enumerated = 0
    q.cursor_json = {"page": 1, "row_index": 0}
    runner = _empty_harness(db, monkeypatch, [])
    await runner.run_query(q, {})
    assert "https://example.test/case/2" not in runner.pipeline.fetched_details
    await db.rollback()


async def test_throttled_responses_do_not_exhaust_per_case_cap(db, monkeypatch):
    q = await _query(db)
    meta = {"case_file_status": 429, "case_file_reason": "throttled_429", "case_file_retry_after": "3600"}
    for _ in range(harvest.EMPTY_CASE_MAX_ATTEMPTS + 1):
        await _expire(db)
        _clear_query_backoff(q)
        runner = _empty_harness(db, monkeypatch, ["empty"], metadata=meta)
        out = await runner.run_query(q, {})
        assert out.get("paused") is True
        assert q.cursor_json["row_index"] == 0
    assert await guard.get_case_record(db, "https://example.test/case/1") is None
    await db.rollback()


async def test_expired_pause_resets_shared_and_query_streak(db, monkeypatch):
    q = await _query(db)
    for _ in range(3):
        runner = _empty_harness(db, monkeypatch, ["empty"])
        out = await runner.run_query(q, {})
    assert out["paused"] is True
    assert (await _pls_cfg(db))[guard.STREAK_KEY] == 3

    await _expire(db)
    _clear_query_backoff(q)
    runner = _empty_harness(db, monkeypatch, ["empty"])
    out = await runner.run_query(q, {})
    assert not out.get("paused")
    cfg = await _pls_cfg(db)
    assert cfg[guard.STREAK_KEY] == 1
    assert harvest.case_file_pause_active(cfg) is None
    assert q.cursor_json["empty_body_streak"] == 1
    await db.rollback()


async def test_tick_entry_clears_expired_pause(db):
    await _set(db, pls_case_file_pause_until=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
               pls_empty_body_streak=3)
    assert await guard.reset_expired_pause(db) is True
    cfg = await _pls_cfg(db)
    assert cfg[guard.STREAK_KEY] == 0
    assert cfg[guard.PAUSE_KEY] == ""
    # An active pause is left alone.
    await _set(db, pls_case_file_pause_until=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
               pls_empty_body_streak=2)
    assert await guard.reset_expired_pause(db) is False
    assert (await _pls_cfg(db))[guard.STREAK_KEY] == 2


# ---------------------------------------------------------------- M2

@pytest.mark.parametrize("mode", ["shared_pause", 429, 503, "explicit_429", "explicit_503"])
async def test_next_page_fetch_honours_pause_and_throttle(db, monkeypatch, mode):
    q = await _query(db)
    runner = _empty_harness(db, monkeypatch, [])
    original = runner.pipeline.fetch_detail
    next_calls = []

    async def fetch_detail(url):
        if url == "page2":
            next_calls.append(url)
            if mode in ("explicit_429", "explicit_503"):
                raise ExplicitBlock("block", "HTTP " + mode.split("_")[1])
            if mode in (429, 503):
                return PageResult(url=url, html="", status=mode)
        return await original(url)

    if mode == "shared_pause":
        original_sleep = runner._pace_sleep

        async def pace():
            await original_sleep()
            if len(runner.pipeline.fetched_details) >= 3 and not harvest.case_file_pause_active(await _pls_cfg(db)):
                await _set(db, pls_case_file_pause_until=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())

        runner._pace_sleep = pace

    runner.pipeline.fetch_detail = fetch_detail
    out = await runner.run_query(q, {})
    assert q.status == "pending"
    assert q.cursor_json["page"] == 2
    assert q.cursor_json["row_index"] == 0
    assert q.cursor_json["next_url"] == "page2"
    assert q.cursor_json.get("harvest_retry_after")
    if mode == "shared_pause":
        assert next_calls == []
    else:
        assert next_calls == ["page2"]
        assert harvest.case_file_pause_active(await _pls_cfg(db))
    assert not (q.cursor_json or {}).get("harvest_empty_passes")
    await db.rollback()


async def _pipeline(db, response=None):
    source = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))).scalar_one()
    p = PakistanLawSitePipeline(db, source)
    calls = []

    class Runner:
        browser = None

        async def run(self, op, **kw):
            return await op(Browser())

    class Browser:
        async def goto(self, url, **kw):
            calls.append(url)
            if isinstance(response, Exception):
                raise response
            return response or PageResult(url=url, html="<html>case</html>", status=200)

        async def download(self, url):
            calls.append(url)
            return b"pdf"

    async def charge():
        return None

    p.runner = Runner()
    p._charge_page = charge
    return p, calls


DETAIL = "https://www.pakistanlawsite.com/Login/ReferenceCaseLawSearch?CaseName=1986L3210"


@pytest.mark.parametrize("kind", ["detail", "next", "results", "index", "advance", "download"])
async def test_shared_pipeline_blocks_every_fetch_during_pause(db, kind):
    await _set(db, pls_case_file_pause_until=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    p, calls = await _pipeline(db)
    with pytest.raises(CaseFilePaused):
        if kind == "detail":
            await p.fetch_detail(DETAIL)
        elif kind == "next":
            await p.fetch_detail("https://www.pakistanlawsite.com/Login/CitationSearch?page=2")
        elif kind == "results":
            await p.fetch_results({}, {})
        elif kind == "index":
            await p.fetch_index_surface({})
        elif kind == "advance":
            await p.fetch_advance_surface({})
        else:
            await p.download("https://www.pakistanlawsite.com/x.pdf")
    assert calls == []


@pytest.mark.parametrize(
    "response",
    [
        PageResult(url=DETAIL, html="", status=429, metadata={"retry_after": "3600"}),
        PageResult(url=DETAIL, html="", status=503),
        PageResult(url=DETAIL, html="<html></html>", status=200,
                   metadata={"case_file_status": 429, "case_file_reason": "throttled_429", "case_file_retry_after": "7200"}),
        ExplicitBlock("block", "HTTP 429"),
    ],
)
async def test_other_tasks_record_throttle_and_stop(db, response):
    p, calls = await _pipeline(db, response)
    before = datetime.now(timezone.utc)
    with pytest.raises(CaseFilePaused):
        await p.fetch_detail(DETAIL)
    await db.rollback()
    until = harvest.case_file_pause_active(await _pls_cfg(db))
    assert until
    assert datetime.fromisoformat(until) >= before + timedelta(minutes=30)
    if isinstance(response, PageResult) and response.metadata.get("case_file_retry_after") == "7200":
        assert datetime.fromisoformat(until) >= before + timedelta(seconds=7200)
    with pytest.raises(CaseFilePaused):
        await p.fetch_detail(DETAIL)
    assert len(calls) == 1


async def test_citation_grid_result_page_stops_before_advancing(db, monkeypatch):
    p, calls = await _pipeline(db, PageResult(url=DETAIL, html="", status=503))

    async def extract_result_rows(self, *, html, search_map, base_url):
        return SimpleNamespace(data={"result_rows": [{"detail_url": DETAIL}], "next_page": "next"})

    async def no_map(*a, **k):
        return None

    monkeypatch.setattr("scraper.extractors.hybrid_extractor.HybridExtractor.extract_result_rows", extract_result_rows)
    monkeypatch.setattr("scraper.extractors.hybrid_extractor.HybridExtractor.__init__", lambda self, *a, **k: None)
    monkeypatch.setattr("scraper.tasks.pakistanlawsite.active_map", no_map)
    p.runner.browser = SimpleNamespace(slot_number=1)
    frontier = SimpleNamespace(tier=1, query_json={}, cursor_json={"row_index": 0})
    with pytest.raises(CaseFilePaused):
        await p.process_result_page(PageResult(url="page", html="<html>rows</html>"), {}, frontier)
    assert frontier.cursor_json == {"row_index": 0}


async def test_caseid_walk_entry_and_probe_honour_pause(db, monkeypatch):
    from scraper.tasks import pls_caseid_walk as walk

    source = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))).scalar_one()
    source.state = "ACTIVE"
    source.is_active = True
    await _set(db, pls_case_file_pause_until=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    monkeypatch.setattr(type(walk.settings), "login_scraping_effective", property(lambda self: True), raising=False)
    out = await walk.run_caseid_walk(db, probes=1)
    assert out.get("paused")

    source = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))).scalar_one()
    walker = walk.CaseIdWalker(db, source)
    calls = []

    async def fetch_detail(url):
        calls.append(url)
        return PageResult(url=url, html="", status=429)

    walker.pipeline = SimpleNamespace(fetch_detail=fetch_detail)
    with pytest.raises(CaseFilePaused):
        await walker.calibrate({}, {"1986L": {1, 2}})
    assert calls == []

    await _set(db, pls_case_file_pause_until="")
    async def known(db):
        return {"1986L": {1, 2}}
    monkeypatch.setattr(walk, "load_known", known)
    monkeypatch.setattr(walk, "_calibration_due", lambda *a: False)
    source = (await db.execute(select(ScraperSource).where(ScraperSource.source_name == "PakistanLawSite"))).scalar_one()
    await walk.merge_source_config(db, source, {walk.state_key(walker.partition): {"calibrated_at": datetime.now(timezone.utc).isoformat()}})
    await db.commit()
    with pytest.raises(CaseFilePaused):
        await walker.run(2)
    assert len(calls) == 1
    assert walker.stats["probes"] == 0
    assert harvest.case_file_pause_active(await _pls_cfg(db))


# ---------------------------------------------------------------- L1

@pytest.mark.parametrize(
    "status,body,expected",
    [
        (200, "<html><body>Too Many Requests</body></html>", "throttled_429"),
        (200, "<html><body>You have exceeded your rate limit</body></html>", "throttled_429"),
        (200, "<html><body>Rate-limit reached</body></html>", "throttled_429"),
        (503, "<html>Service Unavailable</html>", "throttled_503"),
        (502, "<html>Bad Gateway</html>", "server_error_502"),
        (200, "<div>Before Mr Justice X</div>" + "x" * 300, "ok"),
    ],
)
def test_more_throttle_classifications(status, body, expected):
    assert classify_case_file_response(status, body) == expected


@pytest.mark.parametrize(
    "metadata",
    [
        {"case_file_status": 503, "case_file_reason": "throttled_503"},
        {"case_file_status": 200, "case_file_reason": classify_case_file_response(200, "<p>Too many requests</p>")},
    ],
)
async def test_503_and_html_throttle_pause_on_first_response(db, monkeypatch, metadata):
    q = await _query(db)
    runner = _empty_harness(db, monkeypatch, ["empty"], metadata=metadata)
    out = await runner.run_query(q, {})
    assert out.get("paused") is True
    assert q.cursor_json["row_index"] == 0
    assert harvest.case_file_pause_active(await _pls_cfg(db))
    await db.rollback()


@pytest.mark.parametrize("name", ["Retry-After", "RETRY-AFTER", "retry-after", "Retry-after"])
def test_retry_after_header_is_case_insensitive(name):
    assert guard.retry_after_header({name: "3600", "Content-Type": "text/html"}) == "3600"
    assert guard.retry_after_header({"Content-Type": "text/html"}) is None


# ---------------------------------------------------------------- L2

def test_pause_comparison_uses_parsed_timestamps():
    now = datetime(2026, 12, 31, 15, 0, 0, tzinfo=timezone.utc)
    # 20:30 +05:00 is 15:30 UTC: still active.
    assert harvest.case_file_pause_active({guard.PAUSE_KEY: "2026-12-31T20:30:00+05:00"}, now=now)
    # 19:30 +05:00 is 14:30 UTC: expired, although the string sorts after the UTC string.
    assert harvest.case_file_pause_active({guard.PAUSE_KEY: "2026-12-31T19:30:00+05:00"}, now=now) is None
    assert harvest.case_file_pause_active({guard.PAUSE_KEY: "2026-12-31T15:00:30Z"}, now=now)
    assert harvest.case_file_pause_active({guard.PAUSE_KEY: "2026-12-31T14:59:59Z"}, now=now) is None
    assert harvest.case_file_pause_active({guard.PAUSE_KEY: "2026-12-31T15:00:00"}, now=now) is None


# ---------------------------------------------------------------- L3

async def test_empty_stop_restores_unlinked_snapshot_and_does_not_count_pass(db, monkeypatch):
    # page 1, row 1 or later keeps the previous unlinked keys as the snapshot.
    q = await _query(db, cursor_json={"page": 1, "row_index": 1, "unlinked_keys": ["before"], "rows_unlinked": 1})
    runner = _empty_harness(db, monkeypatch, ["empty"])
    seen = []

    real_note = harvest._note_search_yield

    def note(row, **kw):
        seen.append(dict(kw))
        return real_note(row, **kw)

    monkeypatch.setattr(harvest, "_note_search_yield", note)

    real_remember = harvest.remember_unmatched_gap_row

    def mutate(cursor, *a, **k):
        cursor["unlinked_keys"] = ["before", "this-pass"]
        cursor["rows_unlinked"] = 2
        return real_remember(cursor, *a, **k)

    monkeypatch.setattr(harvest, "remember_unmatched_gap_row", mutate)
    await runner.run_query(q, {})
    assert q.cursor_json["unlinked_keys"] == ["before"]
    assert q.cursor_json["rows_unlinked"] == 1
    assert seen and seen[-1]["out_of_time"] is True
    assert not q.cursor_json.get("harvest_empty_passes")
    assert not q.cursor_json.get("harvest_retry_after")
    assert q.cursor_json["row_index"] == 1
    await db.rollback()


# ---------------------------------------------------------------- L4

async def _empty_prov(db, key, n, when):
    content = f"{key}-{n}"
    db.add(SourceProvenance(
        source_name="PakistanLawSite",
        access_method="login_session",
        source_url=f"https://www.pakistanlawsite.com/Login/ReferenceCaseLawSearch?CaseName=CASE{n}",
        route_json={"harvest": "search_gap", "query_key": key, "cursor": {"page": 1, "row_index": 1}},
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        content_kind="html",
        raw_ref="/tmp/none",
        byte_size=len(content),
        http_status=200,
        fetched_at=when,
    ))


async def test_reopen_script_backup_limit_and_date_window(db, tmp_path, capsys):
    from scripts import reopen_empty_detail_cases as script

    when = script.parse_when("2027-01-02T10:00:00")
    assert when.utcoffset() == timedelta(hours=5)
    for n in range(3):
        key = f"reopen-{n}"
        await _query(db, key=key, status="done", cursor_json={"page": 1, "row_index": 5})
        await _empty_prov(db, key, n, when if n < 2 else when + timedelta(days=2))
    await db.commit()

    backup = tmp_path / "backup.json"
    since = script.parse_when("2027-01-02")
    until = script.parse_when("2027-01-03")
    dry = await script.run([], False, backup=str(backup), since=since, until=until, throttled=True)
    assert [i["query_key"] for i in dry["windows"]["custom"]["items"]] == ["reopen-0", "reopen-1"]
    assert not backup.exists()
    assert guard.REOPEN_THROTTLE_KEY not in await _pls_cfg(db)

    applied = await script.run([], True, backup=str(backup), limit=1, since=since, until=until, throttled=True, rate=72)
    assert applied["limit_reached"] is True
    assert [i["query_key"] for i in applied["windows"]["custom"]["items"]] == ["reopen-0"]
    saved = json.loads(backup.read_text())
    assert len(saved["pls_search_harvest_query"]) == 1
    assert saved["pls_search_harvest_query"][0]["status"] == "done"
    assert saved["pls_search_harvest_query"][0]["cursor_json"]["row_index"] == 5

    db.expire_all()
    rows = {r.query_key: r for r in (await db.execute(select(PlsSearchHarvestQuery))).scalars().all()}
    assert rows["reopen-0"].status == "pending"
    assert rows["reopen-0"].cursor_json["row_index"] == 1
    assert rows["reopen-1"].status == "done"
    assert rows["reopen-2"].status == "done"
    state = (await _pls_cfg(db))[guard.REOPEN_THROTTLE_KEY]
    assert state["enabled"] and state["rate_per_hour"] == 72

    # An existing backup is never overwritten, and the reopen is rolled back.
    with pytest.raises(FileExistsError):
        await script.run([], True, backup=str(backup), since=since, until=until)
    db.expire_all()
    rows = {r.query_key: r for r in (await db.execute(select(PlsSearchHarvestQuery))).scalars().all()}
    assert rows["reopen-1"].status == "done"


def test_reopen_script_cli_validation():
    from scripts import reopen_empty_detail_cases as script

    ap = script.build_parser()
    args = ap.parse_args(["--date-window", "2026-12-30", "2026-12-31", "--limit", "3"])
    assert args.date_window[0] < args.date_window[1]
    for bad in (["--limit", "0"], ["--throttled", "--rate", "91"], ["--until", "2026-12-31"],
                ["--date-window", "2026-12-31", "2026-12-30"]):
        with pytest.raises(SystemExit):
            script.main(bad)


async def test_reopen_throttle_is_shared_and_cools_down(db):
    state = guard.new_reopen_throttle(rate=80)
    await _set(db, **{guard.REOPEN_THROTTLE_KEY: state})
    now = datetime.now(timezone.utc)
    assert await guard.reserve_reopen_fetch(db, now=now) is None
    block = await guard.reserve_reopen_fetch(db, now=now + timedelta(seconds=1))
    assert block["reason"] == "reopen spacing"

    allowed = 1
    t = now
    for _ in range(100):
        t += timedelta(seconds=45)
        if t >= now + timedelta(hours=1):
            break
        if await guard.reserve_reopen_fetch(db, now=t) is None:
            allowed += 1
    assert allowed <= 80
    assert 72 <= allowed <= 90

    state = dict((await _pls_cfg(db))[guard.REOPEN_THROTTLE_KEY])
    state.update({"fetches": [], "batch_count": 174})
    await _set(db, **{guard.REOPEN_THROTTLE_KEY: state})
    t = now + timedelta(hours=2)
    assert await guard.reserve_reopen_fetch(db, now=t) is None
    block = await guard.reserve_reopen_fetch(db, now=t + timedelta(minutes=14))
    assert block["reason"] == "reopen cool-down"
    assert await guard.reserve_reopen_fetch(db, now=t + timedelta(minutes=15, seconds=1)) is None


async def test_reopen_throttle_stops_on_first_429(db):
    await _set(db, **{guard.REOPEN_THROTTLE_KEY: guard.new_reopen_throttle()})
    p, calls = await _pipeline(db, PageResult(url=DETAIL, html="", status=429))
    with pytest.raises(CaseFilePaused):
        await p.fetch_detail(DETAIL)
    state = (await _pls_cfg(db))[guard.REOPEN_THROTTLE_KEY]
    assert not state.get("stopped")

    # After the timed pause expires, the next request is allowed unless force-stopped.
    await _expire(db)
    cfg = await _pls_cfg(db)
    state = dict(cfg.get("pls_account_rate") or {})
    state["fetches"] = [(datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()]
    await _set(db, pls_account_rate=state)
    with pytest.raises(CaseFilePaused):
        await p.fetch_detail(DETAIL)
    assert len(calls) == 2


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("metadata", [
    {"case_file_status": 429, "case_file_reason": "throttled_429", "case_file_retry_after": "3600"},
    {"case_file_status": 503, "case_file_reason": "throttled_503"},
])
async def test_initial_or_resumed_page_stops_on_case_file_throttle(db, monkeypatch, resumed, metadata):
    q = await _query(db)
    if resumed:
        q.pages_enumerated = 1
        q.cursor_json = {"page": 2, "row_index": 0, "next_url": "page2"}
        await db.flush()
    runner = _empty_harness(db, monkeypatch, [])

    async def throttled(*args, **kwargs):
        return PageResult(url="page2", html="", status=200, metadata=dict(metadata))

    runner.pipeline.fetch_detail = throttled
    runner.pipeline.fetch_results = throttled
    before = datetime.now(timezone.utc)
    out = await runner.run_query(q, {})
    assert out.get("throttled") is True
    assert q.status == "pending"
    assert runner.pipeline.fetched_details == []
    shared = harvest.case_file_pause_active(await _pls_cfg(db))
    assert shared
    minimum = 3600 if metadata["case_file_status"] == 429 else 1800
    assert datetime.fromisoformat(shared) >= before + timedelta(seconds=minimum)
    if resumed:
        assert q.cursor_json["next_url"] == "page2"
    await db.rollback()


def test_full_judgment_mentioning_rate_limit_is_not_a_throttle():
    judgment = "<div>Before Mr Justice X. The dispute concerned a rate limit. " + ("The court considered the evidence. " * 100) + "</div>"
    assert classify_case_file_response(200, judgment) == "ok"
    assert classify_case_file_response(200, "<html><script>var x='rate limit';</script><body>Judgment text for the parties.</body></html>") == "ok"
